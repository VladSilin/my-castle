"""Pane-local launch registry and status projection for one tmux socket."""

import base64
import binascii
from dataclasses import asdict, dataclass
import json
import os
import re
import shlex
import subprocess
import time
from typing import Callable, Collection, Dict, List, Mapping, Optional, Set, Tuple

from ..ports import (
    LaunchKey, LaunchRegistration, PaneStatus, PaneTarget, PublishedStatus, ServerInstance, Viewport,
)
from ..reducer import Phase


LAUNCH_OPTION = "@agent_launch"
STATUS_OPTION = "@agent_snapshot"
LEASE_OPTION = "@agent_status_lease"
NOTIFY_WORKER_OPTION = "@agent_notify_worker"
CAPTURE_TIMEOUT = 0.2

PANE_ID = re.compile(r"%[0-9]+")
SESSION_ID = re.compile(r"\$[0-9]+")
SERVER_FORMAT = "#{pid}\t#{start_time}"
PANE_LABEL = "#{session_name}:#{window_index}.#{pane_index}"
PANE_FORMAT = "\t".join((
    SERVER_FORMAT, "#{session_id}", "#{window_index}", "#{pane_id}",
    "#{pane_tty}", "#{pane_dead}", f"#{{{LAUNCH_OPTION}}}",
    f"#{{{STATUS_OPTION}}}", f"#{{{LEASE_OPTION}}}",
    "#{pane_width}", "#{pane_height}", "#{pane_in_mode}",
))
NAVIGATION_FORMAT = "\t".join((
    SERVER_FORMAT, "#{session_id}", "#{window_index}", "#{pane_id}", "#{pane_index}",
    # Literal ranges keep control characters out of labels without adding
    # a colon from a POSIX character class to the tmux format modifier.
    *(f"#{{s|[\x01-\x1f\x7f]| |:{field}}}"
      for field in ("session_name", "window_name", "pane_current_command")),
))


@dataclass(frozen=True)
class NavigationPane:
    server: ServerInstance
    target: PaneTarget
    pane_index: int
    session_name: str
    window_name: str
    command: str


@dataclass(frozen=True)
class NavigationInventory:
    rows: Tuple[PaneStatus, ...]
    monitor_active: bool


@dataclass(frozen=True)
class _Pane:
    server: ServerInstance
    target: PaneTarget
    tty: str
    dead: bool
    launch: str
    status: str
    lease: str
    columns: int
    rows: int
    in_mode: bool

    @property
    def pane_id(self) -> str:
        return self.target.pane_id


def _encode(data: dict) -> str:
    raw = json.dumps({"v": 1, **data}, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode(value: str) -> dict:
    # Allow only characters safe inside a tmux format expression or command.
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,8192}", value):
        return {}
    try:
        data = json.loads(base64.urlsafe_b64decode(value + "=" * (-len(value) % 4)))
    except (ValueError, binascii.Error, RecursionError):
        return {}
    return data if isinstance(data, dict) and data.get("v") == 1 else {}


def _process_starts(pids: Collection[int]) -> Mapping[int, str]:
    """Read process birth markers in one pass, including when some PIDs exited."""
    if not pids:
        return {}
    try:
        result = subprocess.run(
            ["ps", "-ww", "-o", "pid=", "-o", "stat=", "-o", "lstart=",
             "-p", ",".join(map(str, sorted(pids)))],
            env=dict(os.environ, LC_ALL="C", TZ="UTC"), capture_output=True, text=True,
            check=False, timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {}
    starts = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and not fields[1].startswith(("Z", "X")):
            starts[int(fields[0])] = fields[2].strip()
    return starts


class TmuxAdapter:
    def __init__(
        self, socket_path: str, *, clock: Callable[[], float] = time.time,
        lease_seconds: float = 5,
        process_starts: Callable[[Collection[int]], Mapping[int, str]] = _process_starts,
    ):
        self.socket_path = os.path.realpath(socket_path)
        self.clock = clock
        self.lease_seconds = lease_seconds
        self.process_starts = process_starts

    def server_instance(self) -> Optional[ServerInstance]:
        output = self._run("display-message", "-p", SERVER_FORMAT)
        if output:
            pid, separator, started_at = output.strip().partition("\t")
            if separator and pid.isdigit() and started_at.isdigit():
                return ServerInstance(self.socket_path, int(pid), int(started_at))
        return None

    def monitor_generation(self) -> Optional[str]:
        lease = self._run("show-options", "-gqv", LEASE_OPTION)
        return self._generation(lease.strip()) if lease else None

    def pane_tty(self, pane_id: str) -> Optional[str]:
        output = self._run("display-message", "-p", "-t", pane_id, "#{pane_tty}")
        return output.strip() if output else None

    def navigation_panes(self) -> Tuple[NavigationPane, ...]:
        output = self._run("list-panes", "-a", "-F", NAVIGATION_FORMAT) or ""
        panes = []
        for line in output.split("\n"):
            fields = line.split("\t")
            if len(fields) != 9:
                continue
            pid, started, session, window, pane, index, session_name, window_name, command = fields
            if (all(value.isdigit() for value in (pid, started, window, index))
                    and SESSION_ID.fullmatch(session) and PANE_ID.fullmatch(pane)):
                panes.append(NavigationPane(ServerInstance(self.socket_path, int(pid), int(started)),
                                            PaneTarget(session, int(window), pane), int(index),
                                            session_name, window_name, command))
        return tuple(panes)

    def navigation_context(self, client: str) -> Tuple[str, str]:
        target = ("-c", client) if client else ()
        result = self._run("display-message", "-p", *target, "#{session_id}\t#{pane_id}") or ""
        session, _, pane = result.strip().partition("\t")
        return session, pane

    def select_navigation_pane(self, pane: NavigationPane, client: str) -> bool:
        if pane.server.socket_path != self.socket_path:
            return False
        args = ("-c", client) if client else ()
        command = shlex.join(("switch-client", *args, "-t", pane.target.address))
        return self._conditional_write(self._server_matches(pane.server), command, pane.target.address)

    def show_navigation_message(self, message: str, client: str) -> None:
        target = ("-c", client) if client else ()
        self._run("display-message", *target, "-l", message)

    def notification_worker(self, server: ServerInstance) -> Optional[str]:
        return self._server_value(server, f"#{{{NOTIFY_WORKER_OPTION}}}")

    def set_notification_worker(self, server: ServerInstance, worker: str) -> bool:
        return self._conditional_write(
            self._server_matches(server), f"set-option -g {NOTIFY_WORKER_OPTION} {shlex.quote(worker)}",
        )

    def show_notification_service_result(self, server: ServerInstance, message: str) -> None:
        self._conditional_write(self._server_matches(server), f"display-message -l {shlex.quote(message)}")

    def attention_label(self, server: ServerInstance, pane_id: str) -> Optional[str]:
        if not PANE_ID.fullmatch(pane_id):
            return None
        return self._server_value(server, PANE_LABEL, "-t", pane_id)

    def display_attention(self, server: ServerInstance, pane_id: str, suffix: str) -> bool:
        if not PANE_ID.fullmatch(pane_id):
            return False
        message = shlex.quote(f"👾 {PANE_LABEL} {suffix}")
        return self._conditional_write(self._server_matches(server), f"display-message {message}", pane_id)

    def _server_value(self, server: ServerInstance, format_string: str, *args: str) -> Optional[str]:
        if server.socket_path != self.socket_path:
            return None
        prefix = f"{server.pid}\t{server.started_at}\t"
        output = self._run("display-message", "-p", *args, SERVER_FORMAT + "\t" + format_string)
        return output[len(prefix):].removesuffix("\n") if output and output.startswith(prefix) else None

    def register(self, launch: LaunchRegistration) -> bool:
        pane = self._pane(launch.key)
        if pane is None or pane.dead or pane.tty != launch.owner_tty:
            return False
        previous = self._registration(pane)
        pids = {launch.owner_pid}
        if previous:
            pids.add(previous.owner_pid)
        starts = self.process_starts(pids)
        if not launch.owner_started_at or starts.get(launch.owner_pid) != launch.owner_started_at:
            return False
        if previous and self._owner_is_live(previous, starts):
            return previous == launch
        command = f"set-option -p -t {pane.pane_id} {LAUNCH_OPTION} {_encode(asdict(launch))}"
        return self._write_pane(pane, command)

    def retire(self, launch: LaunchKey) -> bool:
        pane = self._pane(launch)
        previous = self._registration(pane)
        if pane is None or previous is None or previous.key != launch:
            return False
        return self._write_pane(
            pane, f"set-option -pu -t {pane.pane_id} {LAUNCH_OPTION} ; "
                  f"set-option -pqu -t {pane.pane_id} {STATUS_OPTION}",
        )

    def list_live(self) -> Tuple[LaunchRegistration, ...]:
        return tuple(self._live(self._panes() or ()).values())

    def renew_lease(self, server: ServerInstance, generation: str) -> bool:
        if server.socket_path != self.socket_path or not generation:
            return False
        lease = _encode({"generation": generation, "issued_at": self.clock()})
        command = f"set-option -g {LEASE_OPTION} {lease}"
        return self._conditional_write(self._server_matches(server), command)

    def release_lease(self, server: ServerInstance, generation: str) -> None:
        lease = self._server_value(server, f"#{{{LEASE_OPTION}}}")
        if (not lease or not re.fullmatch(r"[A-Za-z0-9_-]+", lease)
                or _decode(lease).get("generation") != generation):
            return
        guard = f"#{{&&:{self._server_matches(server)},#{{==:#{{{LEASE_OPTION}}},{lease}}}}}"
        self._conditional_write(guard, f"set-option -gu {LEASE_OPTION}")

    def publish(self, snapshot: PublishedStatus) -> bool:
        pane = self._pane(snapshot.launch)
        launch = self._registration(pane)
        if pane is None or launch is None or launch.key != snapshot.launch:
            return False
        if not self._owner_is_live(launch, self.process_starts({launch.owner_pid})):
            return False
        if not snapshot.generation or self._generation(pane.lease) != snapshot.generation:
            return False
        command = f"set-option -p -t {pane.pane_id} {STATUS_OPTION} {_encode(asdict(snapshot))}"
        return self._write_pane(pane, command, guard_lease=True)

    def read_all(self) -> Tuple[PaneStatus, ...]:
        return self._project(self._panes() or (), self.clock())

    def navigation_inventory(self) -> Optional[NavigationInventory]:
        panes = self._panes()
        if panes is None:
            return None
        now = self.clock()
        generation = self._generation(panes[0].lease, now) if panes else self.monitor_generation()
        return NavigationInventory(self._project(panes, now), generation is not None)

    def _project(self, panes: Tuple[_Pane, ...], now: float) -> Tuple[PaneStatus, ...]:
        live = self._live(panes)
        targets: Dict[str, List[PaneTarget]] = {pane_id: [] for pane_id in live}
        status: Dict[str, PublishedStatus] = {}
        for pane in panes:
            if pane.pane_id in live:
                targets[pane.pane_id].append(pane.target)
                if pane.pane_id not in status:
                    status[pane.pane_id] = self._status(pane, live[pane.pane_id].key, now)
        return tuple(PaneStatus(launch, status[pane_id], tuple(targets[pane_id]))
                     for pane_id, launch in live.items())

    def selected_launches(self) -> Set[LaunchKey]:
        output = self._run("list-clients", "-F", SERVER_FORMAT + "\t#{pane_id}") or ""
        selected = set(output.splitlines())
        keys = (launch.key for launch in self.list_live())
        return {key for key in keys
                if f"{key.server.pid}\t{key.server.started_at}\t{key.pane_id}" in selected}

    def capture_viewport(self, key: LaunchKey) -> Optional[Viewport]:
        before = self._pane(key, timeout=CAPTURE_TIMEOUT)
        launch = self._registration(before)
        if before is None or before.dead or before.in_mode or launch is None or launch.key != key:
            return None

        output = self._run("capture-pane", "-p", "-t", key.pane_id, timeout=CAPTURE_TIMEOUT)
        if output is None or not output.strip():
            return None
        rows = tuple(output.removesuffix("\n").split("\n"))
        after = self._pane(key, timeout=CAPTURE_TIMEOUT)
        if (after is None or after.dead or after.in_mode or self._registration(after) != launch
                or (after.columns, after.rows) != (before.columns, before.rows)
                or len(rows) != before.rows
                or not self._owner_is_live(launch, self.process_starts({launch.owner_pid}))):
            return None
        return Viewport(before.columns, rows)

    def _run(self, *args: str, timeout: float = 2) -> Optional[str]:
        try:
            result = subprocess.run(["tmux", "-S", self.socket_path, *args], capture_output=True,
                                    text=True, errors="replace", check=False, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired):
            return None
        return result.stdout if result.returncode == 0 else None

    def _panes(self, pane_id: Optional[str] = None, *, timeout: float = 2) -> Optional[Tuple[_Pane, ...]]:
        args = ("display-message", "-p", "-t", pane_id) if pane_id else ("list-panes", "-a", "-F")
        output = self._run(*args, PANE_FORMAT, timeout=timeout)
        if output is None:
            return None
        panes = []
        for line in output.splitlines():
            fields = line.split("\t")
            if len(fields) != 13:
                continue
            pid, started, session, window, target, tty, dead, launch, status, lease, cols, rows, mode = fields
            if (all(value.isdigit() for value in (pid, started, window, cols, rows))
                    and PANE_ID.fullmatch(target)):
                panes.append(_Pane(ServerInstance(self.socket_path, int(pid), int(started)),
                                   PaneTarget(session, int(window), target), tty, dead == "1",
                                   launch, status, lease, int(cols), int(rows), mode != "0"))
        return tuple(panes) if panes or not output.strip() else None

    def _pane(self, launch: LaunchKey, *, timeout: float = 2) -> Optional[_Pane]:
        if launch.server.socket_path != self.socket_path or not PANE_ID.fullmatch(launch.pane_id):
            return None
        return next((pane for pane in (self._panes(launch.pane_id, timeout=timeout) or ())
                     if pane.server == launch.server and pane.pane_id == launch.pane_id), None)

    def _registration(self, pane: Optional[_Pane]) -> Optional[LaunchRegistration]:
        if pane is None:
            return None
        data = _decode(pane.launch)
        key = data.get("key")
        if not isinstance(key, dict) or key.get("server") != asdict(pane.server):
            return None
        token, harness, owner_pid, started_at = (key.get("token"), data.get("harness"),
                                                data.get("owner_pid"), data.get("owner_started_at"))
        if (key.get("pane_id") != pane.pane_id or data.get("owner_tty") != pane.tty
                or type(owner_pid) is not int or owner_pid <= 0
                or not all(isinstance(value, str) and value for value in (token, harness, started_at))):
            return None
        return LaunchRegistration(LaunchKey(pane.server, pane.pane_id, token), harness,
                                  owner_pid, started_at, pane.tty)

    @staticmethod
    def _owner_is_live(launch: LaunchRegistration, starts: Mapping[int, str]) -> bool:
        return starts.get(launch.owner_pid) == launch.owner_started_at

    def _live(self, panes: Tuple[_Pane, ...]) -> Dict[str, LaunchRegistration]:
        registrations = {}
        for pane in panes:
            if not pane.dead and pane.pane_id not in registrations:
                launch = self._registration(pane)
                if launch:
                    registrations[pane.pane_id] = launch
        starts = self.process_starts({launch.owner_pid for launch in registrations.values()})
        return {pane: launch for pane, launch in registrations.items()
                if self._owner_is_live(launch, starts)}

    def _generation(self, lease: str, now: Optional[float] = None) -> Optional[str]:
        data = _decode(lease)
        generation, issued = data.get("generation"), data.get("issued_at")
        now = self.clock() if now is None else now
        if (isinstance(generation, str) and generation and type(issued) in (int, float)
                and now - self.lease_seconds < issued <= now):
            return generation
        return None

    def _status(self, pane: _Pane, key: LaunchKey, now: float) -> PublishedStatus:
        unknown = PublishedStatus(key, Phase.UNKNOWN)
        generation = self._generation(pane.lease, now)
        data = _decode(pane.status)
        if generation is None or data.get("generation") != generation or data.get("launch") != asdict(key):
            return unknown
        try:
            phase = Phase(data.get("phase"))
        except ValueError:
            return unknown
        reason, source = data.get("reason"), data.get("source")
        if any(value is not None and not isinstance(value, str) for value in (reason, source)):
            return unknown
        conversation = data.get("conversation_id")
        return PublishedStatus(
            key, phase, generation, reason, data.get("needs_attention") is True, source,
            conversation if isinstance(conversation, str) else None,
        )

    @staticmethod
    def _server_matches(server: ServerInstance) -> str:
        return f"#{{&&:#{{==:#{{pid}},{server.pid}}},#{{==:#{{start_time}},{server.started_at}}}}}"

    def _write_pane(self, pane: _Pane, command: str, *, guard_lease: bool = False) -> bool:
        # Compare and write on tmux's queue so a delayed writer cannot touch a new launch.
        if any(value and not re.fullmatch(r"[A-Za-z0-9_-]+", value)
               for value in (pane.launch, pane.lease if guard_lease else "")):
            return False
        guard = f"#{{&&:{self._server_matches(pane.server)},#{{==:#{{{LAUNCH_OPTION}}},{pane.launch}}}}}"
        if guard_lease:
            guard = f"#{{&&:{guard},#{{==:#{{{LEASE_OPTION}}},{pane.lease}}}}}"
        return self._conditional_write(guard, command, pane.pane_id)

    def _conditional_write(self, guard: str, command: str, pane_id: Optional[str] = None) -> bool:
        target = ("-t", pane_id) if pane_id else ()
        output = self._run("if-shell", "-F", *target, guard, f"{command} ; display-message -p applied")
        return output == "applied\n"
