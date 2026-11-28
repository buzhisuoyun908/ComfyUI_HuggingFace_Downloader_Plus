"""Task pause flags shared by queue workers and the dedicated downloader."""
import threading

_context = threading.local()
_tasks = {}
_tasks_lock = threading.Lock()


def bind_task(task_id, destination):
    _context.task_id = task_id
    _context.destination = destination


def set_paused(task_id, paused):
    with _tasks_lock:
        _tasks[task_id] = bool(paused)


def is_paused(task_id):
    with _tasks_lock:
        return _tasks.get(task_id, False)


def clear_task(task_id):
    with _tasks_lock:
        _tasks.pop(task_id, None)
