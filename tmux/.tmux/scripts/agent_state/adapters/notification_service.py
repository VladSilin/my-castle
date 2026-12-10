"""Coordinate the notification worker for a single tmux server instance."""

import os
from pathlib import Path
import select
import subprocess
import sys
import uuid

from .local_runtime import acquire_lock, open_lock, private_directory
from .unix_ingress import endpoint_for


HANDOFF_TIMEOUT = 8


class NotificationServiceError(RuntimeError):
    pass


def ensure_worker(tmux, server, cli: Path, runtime_dir, *, restart=False) -> str:
    # Changing the ingress directory cannot create a second notification worker.
    endpoint = endpoint_for(server)
    private_directory(endpoint.parent)
    control_fd = open_lock(endpoint.with_suffix(".control.lock"))
    try:
        if not acquire_lock(control_fd, HANDOFF_TIMEOUT):
            raise NotificationServiceError("another notification operation is still running")
        worker_fd = open_lock(endpoint.with_suffix(".worker.lock"))
        try:
            return _ensure_locked(tmux, server, cli, runtime_dir, worker_fd, restart)
        finally:
            os.close(worker_fd)
    finally:
        os.close(control_fd)


def _ensure_locked(tmux, server, cli, runtime_dir, worker_fd, restart):
    held = acquire_lock(worker_fd)
    worker_token = os.pread(worker_fd, 80, 0)
    current = tmux.notification_worker(server)
    if current is None:
        raise NotificationServiceError("tmux server changed during notification startup")
    if (not held and not restart and current.startswith("monitor:")
            and worker_token == current.encode()):
        return "monitor notifications already active"
    if held:
        ingress = endpoint_for(server, runtime_dir)
        private_directory(ingress.parent)
        ingress_fd = open_lock(ingress.with_suffix(".lock"))
        try:
            if not acquire_lock(ingress_fd):
                raise NotificationServiceError("stop the standalone monitor before starting notifications")
        finally:
            os.close(ingress_fd)

    # Changing the token asks the current worker to stop. The shared lock
    # prevents overlap even while an old worker finishes an alert.
    token = f"monitor:{uuid.uuid4().hex}"
    if not tmux.set_notification_worker(server, token):
        raise NotificationServiceError("could not claim notification worker for tmux server")
    if not held and not acquire_lock(worker_fd, HANDOFF_TIMEOUT):
        tmux.set_notification_worker(server, "")
        raise NotificationServiceError("previous notification worker has not stopped")
    os.ftruncate(worker_fd, 0)
    os.pwrite(worker_fd, token.encode(), 0)

    argv = [sys.executable, "-B", str(cli), "_notification-worker", token, str(worker_fd),
            "--socket", server.socket_path]
    if runtime_dir:
        argv.extend(("--runtime-dir", runtime_dir))
    try:
        child = subprocess.Popen(argv, pass_fds=(worker_fd,), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL)
        with child.stdout as ready:
            readable, _, _ = select.select([ready], [], [], HANDOFF_TIMEOUT)
            if not readable or ready.readline() != b"ready\n":
                raise NotificationServiceError("monitor notification worker did not start")
    except (OSError, NotificationServiceError):
        tmux.set_notification_worker(server, "")
        raise
    return f"monitor notifications {'restarted' if restart else 'started'}"


def owns_worker_lock(server, token, fd):
    path = endpoint_for(server).with_suffix(".worker.lock")
    return (os.path.samestat(path.lstat(), os.fstat(fd))
            and acquire_lock(fd) and os.pread(fd, 80, 0) == token.encode())
