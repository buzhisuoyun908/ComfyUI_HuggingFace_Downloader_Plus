"""Adapter for the pinned hfdownloader build with exact path selection."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import uuid

from huggingface_hub import HfApi

from .task_control import _context, is_paused
from .file_manager import get_comfy_root


BINARY = Path(__file__).resolve().parent / "bin" / "hfdownloader"
_lock = threading.Lock()
_suspended = threading.Event()
_running = set()
_running_condition = threading.Condition()


def set_backend_suspended(suspended):
    if suspended:
        _suspended.set()
        deadline = time.monotonic() + 8
        with _running_condition:
            while _running and time.monotonic() < deadline:
                _running_condition.wait(timeout=0.1)
            if _running:
                raise RuntimeError("Download workers are still stopping.")
    else:
        _suspended.clear()


def task_directory(task_id):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", task_id):
        raise ValueError("Invalid download task ID")
    return Path(get_comfy_root()) / "user" / "hfdownloader-tasks" / task_id


def cleanup(task_id):
    directory = task_directory(task_id)
    if directory.exists():
        shutil.rmtree(directory)


def stop(process):
    if process.poll() is None:
        process.send_signal(signal.SIGINT)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def transfer(parsed, token, settings, progress=None, cancelled=None, *, file="", directory=""):
    task_id = getattr(_context, "task_id", "") or uuid.uuid4().hex
    stage = task_directory(task_id)
    if not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*/[a-zA-Z0-9_][a-zA-Z0-9_.-]*", parsed["repo"]):
        raise ValueError("Invalid Hugging Face repository")
    endpoint = parsed.get("endpoint") or "https://huggingface.co"
    if endpoint not in {"https://huggingface.co", "https://hf-mirror.com"}:
        raise ValueError("Unsupported Hugging Face endpoint")
    # A token issued by Hugging Face is never sent to the public mirror.
    token = token if endpoint == "https://huggingface.co" else None

    def check_cancelled():
        if cancelled and cancelled():
            raise InterruptedError("Download cancelled")

    def report(status, done=0, total=0, speed=0, phase=None):
        if progress:
            progress(dict(status=status, pausable=True, downloaded_bytes=done,
                          total_bytes=total, speed_bps=speed, phase=phase or status))

    try:
        check_cancelled()
        stage.mkdir(mode=0o700, parents=True, exist_ok=True)
        spec_path = stage / "selection.json"
        requested_revision = parsed.get("revision") or "main"
        settings = engine_settings(settings)
        connections = max(1, min(16, int(settings.get("downloader.go_connections", 4))))
        selection = {"repo": parsed["repo"], "endpoint": endpoint, "requested_revision": requested_revision,
                     "file": file, "directory": directory, "url": parsed.get("url")}
        if spec_path.is_file():
            saved = json.loads(spec_path.read_text())
            saved["selection"].setdefault("url", None)
            if saved["selection"] != selection:
                raise RuntimeError("Download selection changed; remove the old task and queue again")
            commit = saved["commit"]
            connections = saved["connections"]
        elif parsed.get("url"):
            commit = ""
        else:
            commit = HfApi(endpoint=endpoint).model_info(parsed["repo"], revision=requested_revision,
                                                        token=token or False, timeout=20).sha
            if not commit or not re.fullmatch(r"[0-9a-f]{40}", commit):
                raise RuntimeError("Download source did not return an immutable commit")
            temp = spec_path.with_suffix(".tmp")
            temp.write_text(json.dumps(dict(selection=selection, commit=commit, connections=connections)))
            temp.replace(spec_path)
        command = [
            str(BINARY), "--json", "download", "--repo=" + parsed["repo"], "--local-dir", str(stage / "files"),
            "--endpoint", endpoint, "--revision", commit, "--connections", str(connections),
            "--max-active", str(settings.get("max-active", 2)), "--no-manifest", "--adaptive",
        ]
        if parsed.get("url"):
            command.extend(["--url", parsed["url"], "--destination", str(stage / "files" / parsed["repo"] / file)])
        elif file:
            command.extend(["--file", file])
        if directory:
            command.extend(["--directory", directory])
        env = dict(os.environ)
        env["HF_TOKEN"] = token or settings.get("token", "") if endpoint == "https://huggingface.co" and not parsed.get("url") else ""
        env["HF_DOWNLOADER_PARENT_PID"] = str(os.getpid())
        # Isolate the upstream tool from shared CLI settings and cache.
        env["HF_DOWNLOADER_CONFIG_DIR"] = str(stage / "config")
        env["HF_HOME"] = str(stage / "hub")
        if token is None:
            env.pop("HUGGING_FACE_HUB_TOKEN", None)
        if engine_config().is_file():
            command.extend(["--config", str(engine_config())])
        done, total = 0, 0
        while True:
            check_cancelled()
            if _suspended.is_set() or is_paused(task_id):
                report("paused", done, total, phase="backend_stopped" if _suspended.is_set() else "paused")
                while _suspended.is_set() or is_paused(task_id):
                    check_cancelled()
                    time.sleep(0.2)
            with _event_reader(stage) as reader:
                # Separate file positions for the producer and consumer.
                writer, source = reader
                with subprocess.Popen(command, stdout=writer, stderr=subprocess.DEVNULL, env=env) as worker:
                    sizes, received = {}, {}
                    previous_time, previous_done, speed = time.monotonic(), 0, 0
                    phase = "downloading"
                    with _running_condition:
                        _running.add(worker.pid)
                    try:
                        while True:
                            check_cancelled()
                            while line := source.readline():
                                if not line.endswith(b"\n"):
                                    source.seek(-len(line), os.SEEK_CUR)
                                    break
                                event = json.loads(line)
                                kind, path = event["event"], event.get("path", "")
                                if kind == "plan_item":
                                    sizes[path] = event.get("total", 0)
                                elif kind == "file_progress":
                                    received[path] = event.get("downloaded", 0)
                                    phase = "downloading"
                                elif kind == "file_done":
                                    received[path] = sizes.get(path, received.get(path, 0))
                                elif kind in {"retry", "file_verify", "file_assemble"}:
                                    phase = kind.removeprefix("file_")
                            now = time.monotonic()
                            done, total = sum(received.values()), sum(sizes.values())
                            if now - previous_time >= 0.8:
                                speed = max(0, int((done - previous_done) / (now - previous_time)))
                                previous_time, previous_done = now, done
                                report("downloading", done, total, speed, phase)
                            paused = _suspended.is_set() or is_paused(task_id)
                            if worker.poll() is not None or paused:
                                break
                            time.sleep(0.2)
                    finally:
                        try:
                            stop(worker)
                        finally:
                            with _running_condition:
                                _running.discard(worker.pid)
                                _running_condition.notify_all()
                    if worker.returncode == 0:
                        return stage / "files" / parsed["repo"]
                    if not paused:
                        raise RuntimeError("Go download failed. Check the source, repository access and available disk space.")
    except Exception:
        cleanup(task_id)
        raise


@contextmanager
def _event_reader(stage):
    with tempfile.NamedTemporaryFile(dir=stage) as writer, open(writer.name, "rb") as reader:
        yield writer, reader

def engine_config():
    return Path(get_comfy_root()) / "user" / "hfdownloader-dashboard-config" / "hfdownloader.json"


def engine_settings(settings):
    merged = dict(settings)
    try:
        saved = json.loads(engine_config().read_text())
    except (FileNotFoundError, ValueError, OSError):
        saved = {}
    merged.update(saved)
    merged["downloader.go_connections"] = settings.get("downloader.go_connections", saved.get("connections", 4))
    return merged
