"""Recover uncertain Codex pane state from a hook-bound local session."""

from functools import lru_cache
import json
import os
from pathlib import Path
import time
from typing import Optional, Tuple
from uuid import UUID

from ...ports import ProbeRequest, Viewport
from ...reducer import Observation, ObservationKind as Kind, Phase


MAX_TAIL_BYTES = 256 * 1024
LIFECYCLE_EVENTS = {"task_started", "task_complete", "turn_aborted"}


@lru_cache(maxsize=128)
def _rollout(sessions: Path, session_id: str, lookup_window: int) -> Optional[Path]:
    return next(sessions.glob(f"*/*/*/rollout-*-{session_id}.jsonl"), None)


def _latest_outcome(path: Path) -> Optional[Tuple[str, str, bool]]:
    """Read complete records from a bounded tail and retain lifecycle metadata only."""
    latest = None
    with path.open("rb") as stream:
        size = stream.seek(0, os.SEEK_END)
        offset = max(0, size - MAX_TAIL_BYTES)
        stream.seek(offset)
        data = stream.read(size - offset)
    rows = data.split(b"\n")
    first_complete_row = 1 if offset else 0
    for row in rows[first_complete_row:-1]:
        try:
            record = json.loads(row)
        except (ValueError, RecursionError):
            continue
        if not isinstance(record, dict) or record.get("type") != "event_msg":
            continue
        event = record.get("payload")
        if not isinstance(event, dict):
            continue
        kind, turn = event.get("type"), event.get("turn_id")
        if isinstance(kind, str) and kind in LIFECYCLE_EVENTS and isinstance(turn, str) and turn:
            answer = event.get("last_agent_message")
            latest = (kind, turn, isinstance(answer, str) and bool(answer.strip()))
    return latest


class CodexRolloutRecovery:
    def __init__(self, editor: str, sessions: Optional[Path] = None):
        home = os.environ.get("CODEX_HOME")
        self.sessions = sessions if sessions is not None else (
            (Path(home).expanduser() if home else Path.home() / ".codex") / "sessions"
        )
        self.editor = editor

    def __call__(self, request: ProbeRequest, viewport: Optional[Viewport]) -> Tuple[Observation, ...]:
        state = request.snapshot
        if state.phase != Phase.UNKNOWN or not request.session_id:
            return ()
        if not state.turn_active and (
            viewport is None or not any(row.rstrip() == self.editor for row in viewport.rows[-8:])
        ):
            return ()
        try:
            session_id = str(UUID(request.session_id))
            path = _rollout(self.sessions, session_id, int(time.monotonic() // 15))
            latest = _latest_outcome(path) if path is not None else None
        except (OSError, ValueError):
            return ()
        if latest is None:
            return ()
        kind, turn, answered = latest
        if kind == "task_started":
            return ()
        if not state.turn_active:
            return (Observation(Kind.EDITOR_OBSERVED),)
        if turn != state.turn_id:
            return ()
        if kind == "turn_aborted":
            return (Observation(Kind.TURN_CANCELLED, turn),)
        if answered:
            return (Observation(Kind.COMPLETION_CONFIRMED, turn),)
        return ()
