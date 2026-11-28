"""Expose the upstream dashboard through a narrow ComfyUI proxy."""

import atexit
import json
from datetime import datetime, timezone
import asyncio
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from urllib.request import urlopen

from aiohttp import ClientSession, ClientTimeout, BasicAuth, WSMsgType, web

from .go_download import BINARY, stop, set_backend_suspended
from .file_manager import get_comfy_root

PREFIX = "/hf_downloader/dashboard"
_lock = threading.Lock()
_process = None
_port = None
_password = None


def manage(action):
    global _process, _port, _password
    with _lock:
        if action == "restart":
            set_backend_suspended(True)
        if action in {"stop", "restart"} and _process:
            stop(_process)
            _process = None
        if action in {"start", "restart"} and (_process is None or _process.poll() is not None):
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                _port = listener.getsockname()[1]
            _password = secrets.token_urlsafe(24)
            command = [
                str(BINARY), "serve", "--addr", "127.0.0.1", "--port", str(_port),
                "--auth-user", "comfyui", "--auth-pass", _password,
                "--cache-dir", os.path.join(get_comfy_root(), "user", "hfdownloader-dashboard-cache"),
                
            ]
            config_dir = os.path.join(get_comfy_root(), "user", "hfdownloader-dashboard-config")
            os.makedirs(config_dir, mode=0o700, exist_ok=True)
            _process = subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        env={**os.environ, "HF_TOKEN": "", "HF_DOWNLOADER_CONFIG_DIR": config_dir,
                                             "HF_DOWNLOADER_PARENT_PID": str(os.getpid())})
            # Health check includes credentials and does not mistake a different listener for ours.
            import base64
            from urllib.request import Request
            auth = base64.b64encode(f"comfyui:{_password}".encode()).decode()
            request = Request(f"http://127.0.0.1:{_port}/api/health",
                              headers={"Authorization": f"Basic {auth}"})
            for _ in range(30):
                if _process.poll() is not None:
                    raise RuntimeError("Dashboard process exited during startup.")
                try:
                    with urlopen(request, timeout=0.25):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                stop(_process)
                raise RuntimeError("Dashboard failed its startup health check.")
        if action in {"start", "stop", "restart"}:
            set_backend_suspended(action == "stop")
        return {"running": _process is not None and _process.poll() is None, "url": PREFIX + "/"}


atexit.register(manage, "stop")


async def control(request):
    payload = await request.json()
    action = payload.get("action")
    if action not in {"start", "stop", "restart", "status"}:
        return web.json_response({"error": "Invalid action"}, status=400)
    try:
        return web.json_response(await asyncio.to_thread(manage, action))
    except (OSError, RuntimeError) as exc:
        return web.json_response({"error": str(exc)}, status=503)


def allowed(method, path):
    if method == "GET":
        return path in {"/", "/css/style.css", "/js/app.js", "/api/health", "/api/jobs",
                        "/api/ws", "/api/cache", "/api/settings"} or bool(re.fullmatch(
            r"/api/(?:analyze|cache)/[\w.-]+/[\w.-]+|/api/jobs/[a-f0-9]{12}", path))
    if method == "DELETE":
        return bool(re.fullmatch(r"/api/jobs/[a-f0-9]{12}", path))
    if method == "POST":
        return path in {"/api/download", "/api/plan", "/api/settings"} or bool(re.fullmatch(
            r"/api/jobs/[a-f0-9]{12}/(?:pause|resume|dismiss)", path))
    return False


def managed_jobs(snapshot):
    jobs = []
    for task_id, entry in snapshot.items():
        if not re.fullmatch(r"(?:dl|resumed)_[0-9]+_[a-f0-9]{8}", task_id):
            continue
        status = entry.get("status")
        shown = status if status in {"completed", "failed", "cancelled", "queued", "paused"} else "running"
        if status == "interrupted":
            shown = "paused"
        total = entry.get("total_bytes") or 0
        downloaded = total if shown == "completed" else entry.get("downloaded_bytes") or 0
        created = entry.get("queued_at") or entry.get("started_at") or 0
        jobs.append({
            "id": task_id, "repo": entry.get("display_name") or entry.get("filename") or "ComfyUI",
            "revision": "ComfyUI · " + (entry.get("folder") or "models"),
            "status": shown, "createdAt": datetime.fromtimestamp(created, timezone.utc).isoformat(),
            "error": entry.get("message", "") if shown == "failed" else "",
            "progress": {"totalBytes": total, "downloadedBytes": downloaded,
                         "bytesPerSecond": entry.get("speed_bps") or 0,
                         "activity": entry.get("phase") or ""},
        })
    return jobs


async def proxy(request, jobs, manage_job):
    path = "/" + request.match_info["tail"]
    match = re.fullmatch(r"/api/jobs/((?:dl|resumed)_[0-9]+_[a-f0-9]{8})(?:/(pause|resume|dismiss))?", path)
    if match:
        task_id, action = match.groups()
        if request.method == "POST" and action:
            return await manage_job(task_id, action)
        if request.method == "DELETE" and action is None:
            return await manage_job(task_id, "cancel")
        raise web.HTTPMethodNotAllowed(request.method, ("POST", "DELETE"))
    if not allowed(request.method, path):
        return web.json_response({"error": "This dashboard operation is unavailable through ComfyUI."}, status=403)
    with _lock:
        if _process is None or _process.poll() is not None:
            return web.json_response({"error": "Start the Hugging Face dashboard from the toolbar."}, status=503)
        port, password = _port, _password
    async with ClientSession(timeout=ClientTimeout(total=45), trust_env=False) as client:
        auth = BasicAuth("comfyui", password)
        host = f"127.0.0.1:{port}"
        if path == "/api/ws":
            async with client.ws_connect("ws://" + host + path, auth=auth) as upstream:
                downstream = web.WebSocketResponse(heartbeat=20)
                await downstream.prepare(request)

                async def forward(source, target):
                    async for message in source:
                        if message.type == WSMsgType.TEXT:
                            await target.send_str(message.data)

                async def publish_comfy_jobs():
                    previous = {}
                    while not downstream.closed:
                        current = {job["id"]: job for job in jobs()}
                        for key, job in current.items():
                            if previous.get(key) != job:
                                await downstream.send_json({"type": "job_update", "data": job})
                        previous = current
                        await asyncio.sleep(1)

                running = [asyncio.create_task(forward(upstream, downstream)),
                           asyncio.create_task(forward(downstream, upstream)),
                           asyncio.create_task(publish_comfy_jobs())]
                try:
                    await asyncio.wait(running, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    for task in running:
                        task.cancel()
                    await asyncio.gather(*running, return_exceptions=True)
                    await downstream.close()
                return downstream
        body = None
        if request.method == "POST":
            if request.content_length is None or request.content_length > 1024 * 1024:
                raise web.HTTPBadRequest()
            try:
                body = await request.json()
            except (ValueError, json.JSONDecodeError):
                return web.json_response({"error": "Invalid JSON request."}, status=400)
            if path == "/api/settings" and isinstance(body.get("token"), str) and body["token"].startswith("********"):
                body.pop("token")
        async with client.request(request.method, "http://" + host + path, auth=auth,
                                  params=request.query, json=body, allow_redirects=False) as response:
            content = await response.read()
            if path == "/api/settings" and request.method == "POST" and response.ok:
                try:
                    saved = json.loads(content)
                except ValueError:
                    return web.json_response({"error": "Download service returned invalid settings JSON."}, status=502)
                if body.get("connections") is not None:
                    from .downloader import _get_candidate_settings_paths
                    candidates = _get_candidate_settings_paths()
                    target = next((p for p in candidates if os.path.isfile(p)), candidates[0])
                    settings = {}
                    if os.path.isfile(target):
                        with open(target, encoding="utf-8") as stream:
                            settings = json.load(stream)
                    settings["downloader.go_connections"] = body["connections"]
                    temporary = target + ".hfd-tmp"
                    with open(temporary, "w", encoding="utf-8") as stream:
                        json.dump(settings, stream, indent=2)
                    os.replace(temporary, target)
                return web.json_response(saved)
            if path == "/api/jobs" and response.ok:
                payload = json.loads(content)
                payload["jobs"] = (payload.get("jobs") or []) + jobs()
                return web.json_response(payload)
            if path == "/":
                content = content.replace(b'href="/css/', f'href="{PREFIX}/css/'.encode())
                content = content.replace(b'src="/js/', f'src="{PREFIX}/js/'.encode())
            elif path == "/js/app.js":
                content = content.replace(b'/api/ws', f'{PREFIX}/api/ws'.encode())
                content = content.replace(b'fetch(`/api', f'fetch(`{PREFIX}/api'.encode())
            return web.Response(body=content, status=response.status, content_type=response.content_type)
