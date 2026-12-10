"""Bounded local transport for versioned, normalized observations."""

from contextlib import suppress
from dataclasses import asdict, dataclass, field
import hashlib
import json
import os
from pathlib import Path
import re
import selectors
import socket
import stat
import time
from typing import Callable, Optional

from ..ports import LaunchKey, ObservationEnvelope, ObservationInput, ServerInstance
from ..reducer import Blocker, Observation, ObservationKind
from .local_runtime import acquire_lock, open_lock, private_directory


MAX_FRAME_BYTES = 4096
MAX_CLIENTS = 16
READ_DEADLINE = 0.25
TIMEOUT = 0.15


class MonitorAlreadyRunning(RuntimeError):
    pass


def endpoint_for(server: ServerInstance, runtime_dir: Optional[str] = None) -> Path:
    directory = Path(runtime_dir) if runtime_dir else Path("/tmp") / f"tmux-agent-{os.getuid()}"
    identity = json.dumps(asdict(server), sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()[:24]
    return directory / f"{digest}.sock"


def _string(value, *, optional=False):
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > 1024 or "\x00" in value:
        raise ValueError("invalid observation string")
    return value


def decode_message(frame: bytes) -> ObservationEnvelope:
    if not frame or len(frame) > MAX_FRAME_BYTES:
        raise ValueError("invalid frame size")
    try:
        data = json.loads(frame)
        if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
            raise ValueError("unknown observation protocol version")
        launch = data["launch"]
        identity = launch["server"]
        socket_path = _string(identity["socket_path"])
        pid, started = identity["pid"], identity["started_at"]
        if not os.path.isabs(socket_path) or not all(type(n) is int and n > 0 for n in (pid, started)):
            raise ValueError("invalid server identity")
        pane = _string(launch["pane_id"])
        if not re.fullmatch(r"%[0-9]+", pane):
            raise ValueError("invalid pane ID")
        key = LaunchKey(ServerInstance(socket_path, pid, started), pane, _string(launch["token"]))
        session = _string(data.get("session_id"), optional=True)
        bind = data.get("bind_session", False)
        reconcile = data.get("reconcile", False)
        raw = data.get("observation")
        if type(bind) is not bool or type(reconcile) is not bool:
            raise ValueError("invalid observation mode")
        if bind or reconcile:
            if not session or raw is not None or (bind and reconcile):
                raise ValueError("invalid session binding or probe hint")
            return ObservationEnvelope(key, session_id=session, bind_session=bind, reconcile=reconcile)

        kind = ObservationKind(raw["kind"])
        if (kind in (ObservationKind.PANE_VISITED, ObservationKind.RECONCILIATION_EXPIRED,
                     ObservationKind.EVIDENCE_INCONCLUSIVE, ObservationKind.EVIDENCE_EXPIRED)
                or raw.get("based_on_revision") is not None):
            raise ValueError("internal observation")
        turn = _string(raw.get("turn_id"), optional=True)
        evidence = _string(raw.get("turn_evidence_key"), optional=True)
        if evidence and (kind != ObservationKind.TURN_STARTED or not re.fullmatch(r"[0-9a-f]{64}", evidence)):
            raise ValueError("invalid turn evidence key")
        modal = raw.get("blocker")
        blocker = None
        if modal is not None:
            blocker = Blocker(_string(modal["key"]), _string(modal.get("reason"), optional=True))
        if kind in (ObservationKind.BLOCKER_CONFIRMED, ObservationKind.BLOCKER_DISMISSED) and not blocker:
            raise ValueError("missing blocker identity")
        if kind in (ObservationKind.TURN_STARTED, ObservationKind.COMPLETION_CANDIDATE,
                    ObservationKind.COMPLETION_CONFIRMED, ObservationKind.TURN_CANCELLED,
                    ObservationKind.TURN_FAILED, ObservationKind.WORKING_OBSERVED,
                    ObservationKind.BLOCKER_CANDIDATE) and not turn:
            raise ValueError("missing turn identity")
        return ObservationEnvelope(key, Observation(kind, turn, blocker, turn_evidence_key=evidence), session)
    except (TypeError, AttributeError, KeyError, RecursionError, UnicodeError) as error:
        raise ValueError("invalid observation") from error


def send_observation(endpoint: Path, message: ObservationEnvelope) -> bool:
    """Best effort. An unavailable monitor must not stall an agent hook."""
    payload = json.dumps({"version": 1, **asdict(message)}, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_FRAME_BYTES:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(TIMEOUT)
            client.connect(str(endpoint))
            client.sendall(payload + b"\n")
    except OSError:
        return False
    return True


@dataclass
class _Client:
    connection: socket.socket
    deadline: float
    buffer: bytearray = field(default_factory=bytearray)


class UnixIngress:
    def __init__(self, endpoint: Path, receiver: ObservationInput, *,
                 clock: Callable[[], float] = time.monotonic):
        self.endpoint = endpoint
        self.receiver = receiver
        self.clock = clock
        self._clients = {}
        self._selector = None
        self._listener = None
        self._lock = None
        self._bound = False

    def __enter__(self):
        private_directory(self.endpoint.parent)
        self._lock = open_lock(self.endpoint.with_suffix(".lock"))
        try:
            if not acquire_lock(self._lock):
                raise MonitorAlreadyRunning(str(self.endpoint))
            try:
                existing = self.endpoint.lstat()
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISSOCK(existing.st_mode):
                    raise PermissionError("agent monitor endpoint is not a socket")
                self.endpoint.unlink()
            self._selector = selectors.DefaultSelector()
            self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self._listener.setblocking(False)
            self._listener.bind(str(self.endpoint))
            self._bound = True
            self.endpoint.chmod(0o600)
            self._listener.listen(MAX_CLIENTS)
            self._selector.register(self._listener, selectors.EVENT_READ)
            return self
        except BaseException:
            self.__exit__(None, None, None)
            raise

    def __exit__(self, *_):
        try:
            for client in tuple(self._clients.values()):
                self._close_client(client)
            if self._selector is not None:
                self._selector.close()
                self._selector = None
            if self._listener is not None:
                self._listener.close()
                self._listener = None
            if self._bound:
                self._bound = False
                with suppress(FileNotFoundError):
                    self.endpoint.unlink()
        finally:
            if self._lock is not None:
                os.close(self._lock)
                self._lock = None

    def poll(self, timeout: float) -> None:
        self._expire_clients()
        if self._clients:
            next_deadline = min(client.deadline for client in self._clients.values())
            timeout = min(timeout, max(0, next_deadline - self.clock()))

        messages = []
        for key, _ in self._selector.select(timeout)[:MAX_CLIENTS]:
            if key.data is None:
                self._accept()
            else:
                message = self._read(key.data)
                if message is not None:
                    messages.append(message)
        self._expire_clients()
        for message in messages:
            self.receiver.submit(message)

    def _accept(self) -> None:
        try:
            connection, _ = self._listener.accept()
        except BlockingIOError:
            return
        if len(self._clients) >= MAX_CLIENTS:
            connection.close()
            return
        connection.setblocking(False)
        client = _Client(connection, self.clock() + READ_DEADLINE)
        self._clients[connection] = client
        self._selector.register(connection, selectors.EVENT_READ, client)

    def _read(self, client: _Client) -> Optional[ObservationEnvelope]:
        if self.clock() >= client.deadline:
            self._close_client(client)
            return None
        try:
            data = client.connection.recv(MAX_FRAME_BYTES + 2 - len(client.buffer))
        except BlockingIOError:
            return None
        except OSError:
            data = b""
        client.buffer.extend(data)
        if b"\n" in client.buffer:
            self._close_client(client)
            frame, _, trailing = client.buffer.partition(b"\n")
            if not trailing:
                try:
                    return decode_message(bytes(frame))
                except ValueError:
                    pass
        elif not data or len(client.buffer) > MAX_FRAME_BYTES:
            self._close_client(client)
        return None

    def _close_client(self, client: _Client) -> None:
        connection = client.connection
        self._selector.unregister(connection)
        del self._clients[connection]
        connection.close()

    def _expire_clients(self) -> None:
        now = self.clock()
        for client in tuple(self._clients.values()):
            if now >= client.deadline:
                self._close_client(client)
