#!/usr/bin/env python3
"""CLI entry point and adapter wiring for tmux agent status."""

import argparse
from dataclasses import asdict
import json
import os
from pathlib import Path
import shlex
import signal
import sys
import time
from typing import Mapping, Optional
import uuid

from agent_state.adapters.harnesses import claude, codex
from agent_state.adapters.desktop_attention import DesktopAttention
from agent_state.adapters.hook_setup import MANAGED_FLAG, hook_diagnostics, hook_targets, update_hooks
from agent_state.adapters.notification_service import (
    NotificationServiceError, ensure_worker, owns_worker_lock,
)
from agent_state.adapters.tmux_adapter import PANE_ID, TmuxAdapter
from agent_state.adapters.unix_ingress import (
    MAX_FRAME_BYTES, MonitorAlreadyRunning, UnixIngress, decode_message, endpoint_for,
    send_observation,
)
from agent_state.monitor import Monitor
from agent_state.ports import AttentionDelivery, LaunchKey, LaunchRegistration, ProbeProfile, ServerInstance


HOOK_ADAPTERS = {"claude": claude, "codex": codex}
MAX_HOOK_BYTES = 1024 * 1024


def _tmux_socket():
    value = os.environ.get("TMUX", "").rsplit(",", 2)
    if len(value) == 3 and value[0] and value[1].isdigit() and value[2].isdigit():
        return value[0]
    return None


def _foreground_tty():
    try:
        if os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp():
            return os.ttyname(sys.stdin.fileno())
    except OSError:
        pass
    return None


def _launch_warning(harness, reason):
    print(f"{harness}: {reason}. Launch will continue. "
          "Run python3 -B ~/.tmux/scripts/agent-state-cli.py doctor.",
          file=sys.stderr)


def _register(harness, *, diagnose=False):
    socket, pane = _tmux_socket(), os.environ.get("TMUX_PANE", "")
    tty = _foreground_tty()
    if not socket or not PANE_ID.fullmatch(pane) or not tty:
        return None, None
    adapter = TmuxAdapter(socket)
    if (os.environ.get("TMUX_AGENT_TOKEN") and os.environ.get("TMUX_AGENT_PANE") == pane
            and os.environ.get("TMUX_AGENT_SOCKET") == adapter.socket_path):
        return None, None

    server = adapter.server_instance()
    if server is None:
        if diagnose:
            _launch_warning(harness, "tmux status socket unavailable")
        return None, None

    pid = os.getpid()
    started = adapter.process_starts({pid}).get(pid)
    key = LaunchKey(server, pane, uuid.uuid4().hex)
    if started and adapter.register(LaunchRegistration(key, harness, pid, started, tty)):
        if diagnose and adapter.monitor_generation() is None:
            _launch_warning(harness, "tmux agent monitor unavailable")
        return adapter, key
    if diagnose and adapter.pane_tty(pane) == tty:
        _launch_warning(harness, "could not register this pane for tmux status")
    return None, None


def launch(harness, command, *, if_interactive=False):
    eligible = not if_interactive or (
        sys.stdin.isatty() and sys.stdout.isatty()
        and HOOK_ADAPTERS[harness].interactive_launch(command[1:])
    )
    adapter, key = _register(harness, diagnose=if_interactive) if eligible else (None, None)
    env = dict(os.environ)
    if harness == "codex":
        env.pop(codex.EMBEDDED_ENV, None)
    if key:
        env.update(TMUX_AGENT_TOKEN=key.token, TMUX_AGENT_PANE=key.pane_id,
                   TMUX_AGENT_SOCKET=key.server.socket_path,
                   TMUX_AGENT_SERVER_PID=str(key.server.pid),
                   TMUX_AGENT_SERVER_STARTED_AT=str(key.server.started_at))
        if harness == "codex":
            if if_interactive:
                command = codex.tracked_command(tuple(command))
            env.update(codex.hook_environment(tuple(command[1:])))
    try:
        # Keep the same PID, foreground process group, and exit status.
        os.execvpe(command[0], command, env)
    except OSError as error:
        if key:
            adapter.retire(key)
        print(f"agent-state-cli: {command[0]}: {error.strerror}", file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126


def run_monitor(socket, runtime_dir, *, attention: Optional[AttentionDelivery] = None,
                probes: Optional[Mapping[str, ProbeProfile]] = None, should_run=lambda: True,
                ready=lambda: None):
    tmux = TmuxAdapter(socket)
    server = tmux.server_instance()
    if server is None:
        return 1
    if probes is None:
        probes = {name: adapter.profile(tmux.capture_viewport) for name, adapter in HOOK_ADAPTERS.items()}
    monitor = Monitor(server, uuid.uuid4().hex, tmux, tmux, tmux, attention=attention, probes=probes)
    running = True

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        with UnixIngress(endpoint_for(server, runtime_dir), monitor) as ingress:
            try:
                if running and should_run() and monitor.tick():
                    ready()
                    next_tick = time.monotonic() + 1
                    while running:
                        now = time.monotonic()
                        if now >= next_tick:
                            if not should_run() or not monitor.tick():
                                break
                            next_tick = now + 1
                        ingress.poll(max(0, next_tick - time.monotonic()))
            finally:
                tmux.release_lease(server, monitor.generation)
    except MonitorAlreadyRunning:
        pass
    except OSError as error:
        print(f"agent-state-cli: {error}", file=sys.stderr)
        return 1
    return 0


def notification_service(socket, runtime_dir, action):
    tmux = TmuxAdapter(socket)
    server = tmux.server_instance()
    if server is None:
        return 1
    try:
        message = ensure_worker(tmux, server, Path(__file__).resolve(), runtime_dir,
                                restart=action == "restart")
    except (OSError, NotificationServiceError) as error:
        message = str(error)
        result = 1
    else:
        result = 0
    if action == "restart" or result:
        tmux.show_notification_service_result(server, f"agent status: {message}")
    print(message, file=sys.stderr if result else sys.stdout)
    return result


def notification_worker(socket, runtime_dir, token, fd):
    tmux = TmuxAdapter(socket)
    server = tmux.server_instance()
    if not server or not owns_worker_lock(server, token, fd):
        return 1

    def owned():
        return tmux.notification_worker(server) == token

    def ready():
        print("ready", flush=True)

    if not token.startswith("monitor:") or not owned():
        return 1
    attention = DesktopAttention(tmux)
    return run_monitor(socket, runtime_dir, attention=attention, should_run=owned, ready=ready)


def submit(runtime_dir):
    # A hook gets the same neutral exit if the event is dropped or delivered.
    try:
        observation = decode_message(sys.stdin.buffer.read(MAX_FRAME_BYTES + 1))
    except (OSError, ValueError):
        return 0
    send_observation(endpoint_for(observation.launch.server, runtime_dir), observation)
    return 0


def _hook_launch() -> Optional[LaunchKey]:
    socket = os.environ.get("TMUX_AGENT_SOCKET", "")
    pane = os.environ.get("TMUX_AGENT_PANE", "")
    token = os.environ.get("TMUX_AGENT_TOKEN", "")
    if not os.path.isabs(socket) or not PANE_ID.fullmatch(pane) or not token:
        return None
    try:
        pid = int(os.environ.get("TMUX_AGENT_SERVER_PID", ""))
        started = int(os.environ.get("TMUX_AGENT_SERVER_STARTED_AT", ""))
    except ValueError:
        return None
    if pid <= 0 or started <= 0:
        return None
    return LaunchKey(ServerInstance(socket, pid, started), pane, token)


def report_hook(harness, runtime_dir):
    launch = _hook_launch()
    adapter = HOOK_ADAPTERS[harness]
    if launch is None or not adapter.hook_context_is_local(os.environ):
        return 0
    try:
        raw = sys.stdin.buffer.read(MAX_HOOK_BYTES + 1)
        if len(raw) > MAX_HOOK_BYTES:
            return 0
        payload = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return 0

    if isinstance(payload, dict):
        message = adapter.translate_hook(launch, payload)
        if message is not None:
            send_observation(endpoint_for(launch.server, runtime_dir), message)
    return 0


def _hook_command(harness, *, runtime_dir=None, managed=False):
    argv = [sys.executable, "-B", str(Path(__file__).resolve()), "hook", harness]
    if runtime_dir:
        argv.extend(("--runtime-dir", runtime_dir))
    if managed:
        argv.append(MANAGED_FLAG)
    return shlex.join(argv)


def setup_hooks(harness, *, install, dry_run, allow_linked_config):
    result = 0
    for target in hook_targets(HOOK_ADAPTERS, harness):
        try:
            status = update_hooks(target, _hook_command(target.harness, managed=True),
                                  install=install, dry_run=dry_run, allow_linked_config=allow_linked_config)
            path = str(target.config)
            if target.linked:
                path += f" -> {target.config.resolve()}"
        except (OSError, ValueError, RuntimeError) as error:
            print(f"{target.label}: could not update {target.config}: {error}", file=sys.stderr)
            result = 1
            continue
        print(f"{target.harness}: {status} ({path})")
    return result


def doctor(harness, socket):
    for target in hook_targets(HOOK_ADAPTERS, harness):
        print("\n".join(hook_diagnostics(target)))
    if not socket:
        print("monitor: no tmux socket selected (provide --socket or run inside tmux)")
    elif TmuxAdapter(socket).monitor_generation():
        print(f"monitor: active on {socket}")
    else:
        print(f"monitor: unavailable on {socket}")
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    start = commands.add_parser("launch")
    start.add_argument("--if-interactive", action="store_true",
                       help="Only track interactive foreground harness commands")
    start.add_argument("harness", help="Canonical harness name")
    start.add_argument("command", nargs=argparse.REMAINDER)
    inventory = commands.add_parser("inventory")
    inventory.add_argument("--socket", default=_tmux_socket())
    monitor = commands.add_parser("monitor", help="Run one monitor for this tmux server")
    monitor.add_argument("--socket", default=_tmux_socket())
    monitor.add_argument("--runtime-dir")
    service = commands.add_parser("service", help="Start or restart the selected server's notifications")
    service.add_argument("operation", choices=("ensure", "restart"))
    service.add_argument("--socket", default=_tmux_socket())
    service.add_argument("--runtime-dir")
    worker = commands.add_parser("_notification-worker", add_help=False)
    worker.add_argument("token")
    worker.add_argument("lock_fd", type=int)
    worker.add_argument("--socket", required=True)
    worker.add_argument("--runtime-dir")
    sender = commands.add_parser("submit", help="Send a normalized v1 JSON observation from stdin")
    sender.add_argument("--runtime-dir")
    hook = commands.add_parser("hook", help="Report a native hook payload without steering the harness")
    hook.add_argument("harness", choices=HOOK_ADAPTERS)
    hook.add_argument("--runtime-dir")
    hook.add_argument(MANAGED_FLAG, action="store_true", help=argparse.SUPPRESS)
    config = commands.add_parser("hook-config", help="Print standalone hook entries for a harness")
    config.add_argument("harness", choices=HOOK_ADAPTERS)
    config.add_argument("--runtime-dir")
    setup = commands.add_parser("setup", help="Install or remove this project's native status hooks")
    setup.add_argument("operation", nargs="?", choices=("install", "uninstall"), default="install")
    setup.add_argument("--harness", choices=HOOK_ADAPTERS)
    setup.add_argument("--dry-run", action="store_true")
    setup.add_argument("--allow-linked-config", action="store_true",
                       help="Allow setup to change the resolved target of a linked config")
    diagnostics = commands.add_parser("doctor", help="Inspect hook setup and tmux monitor availability")
    diagnostics.add_argument("--harness", choices=HOOK_ADAPTERS)
    diagnostics.add_argument("--socket", default=_tmux_socket())
    args = parser.parse_args()
    if args.action == "launch":
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command:
            start.error("a command is required")
        if args.if_interactive and args.harness not in HOOK_ADAPTERS:
            start.error("--if-interactive requires a supported harness")
        return launch(args.harness, command, if_interactive=args.if_interactive)

    if args.action == "submit":
        return submit(args.runtime_dir)
    if args.action == "hook":
        return report_hook(args.harness, args.runtime_dir)
    if args.action == "hook-config":
        command = _hook_command(args.harness, runtime_dir=args.runtime_dir)
        print(json.dumps(HOOK_ADAPTERS[args.harness].hook_config(command), indent=2))
        return 0
    if args.action == "setup":
        return setup_hooks(args.harness, install=args.operation == "install", dry_run=args.dry_run,
                           allow_linked_config=args.allow_linked_config)
    if args.action == "doctor":
        return doctor(args.harness, args.socket)
    if args.action == "monitor":
        if not args.socket:
            monitor.error("provide --socket or run inside tmux")
        return run_monitor(args.socket, args.runtime_dir)
    if args.action == "service":
        if not args.socket:
            service.error("provide --socket or run inside tmux")
        return notification_service(args.socket, args.runtime_dir, args.operation)
    if args.action == "_notification-worker":
        return notification_worker(args.socket, args.runtime_dir, args.token, args.lock_fd)

    if not args.socket:
        inventory.error("provide --socket or run inside tmux")
    print(json.dumps([asdict(view) for view in TmuxAdapter(args.socket).read_all()]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
