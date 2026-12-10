"""Recognize Claude invocations and read its pane-local process records."""

import json
import os
from pathlib import Path
import re
import subprocess
from typing import Mapping, Tuple

from agent_state.adapters.harnesses.claude import interactive_launch

from ..core import PaneLocation, SavedPane, local_session_id


VERSION = re.compile(r"\d+(?:\.\d+){2}(?:[-+][\w.-]+)?")


class ClaudeResume:
    def __init__(self, process_sessions: Mapping[PaneLocation, str]):
        self.process_sessions = process_sessions

    def command(self, pane: SavedPane, conversation_id):
        session = self.process_sessions.get(pane.location) or conversation_id
        versioned = pane.executable == pane.foreground and VERSION.fullmatch(pane.executable)
        if pane.executable == "claude" and not interactive_launch(pane.arguments):
            return None
        if session and (pane.executable == "claude" or versioned):
            return ("claude", "--resume", session)
        if pane.executable == "claude" and not pane.arguments:
            return ("claude", "--resume")
        return None


def process_sessions(pane_pids: Mapping[int, Tuple[PaneLocation, ...]]) -> Mapping[PaneLocation, str]:
    if not pane_pids:
        return {}
    try:
        output = subprocess.check_output(("ps", "-A", "-o", "pid=,ppid="), text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return {}
    parents = {int(pid): int(parent) for pid, parent in (line.split() for line in output.splitlines())}
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").expanduser()
    records = []
    for path in (config / "sessions").glob("*.json"):
        try:
            record = json.loads(path.read_text())
            if not isinstance(record, dict) or record.get("entrypoint") != "cli":
                continue
            pid, started = record.get("pid"), record.get("startedAt", 0)
            session = local_session_id(record.get("sessionId"))
            if session and type(pid) is int and type(started) in (int, float):
                records.append((started, pid, session))
        except (OSError, ValueError, RecursionError):
            continue

    found = {}
    for _, pid, session in sorted(records):  # newest wins within each pane
        while pid in parents and pid not in pane_pids and parents[pid] != pid:
            pid = parents[pid]
        for location in pane_pids.get(pid, ()):
            found[location] = session
    return found
