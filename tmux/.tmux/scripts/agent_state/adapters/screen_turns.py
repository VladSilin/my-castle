"""Correlate shared screen cues for one logical turn and dialog at a time."""

from collections import OrderedDict, deque
from dataclasses import dataclass, field
import hashlib
import hmac
from typing import Callable, Deque, Optional, Tuple
from uuid import uuid4

from ..ports import LaunchKey, ProbeRequest, Viewport
from ..reducer import Blocker, Observation, ObservationKind as Kind, Phase


def fingerprint(rows: Tuple[str, ...]) -> str:
    return hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest()

def prompt_key(launch: LaunchKey, value: object) -> Optional[str]:
    """Match the first visible prompt line without carrying prompt text."""
    if not isinstance(value, str) or not value.strip():
        return None
    line = value.splitlines()[0].strip()
    if not line:
        return None
    return hmac.new(launch.token.encode("utf-8"), line.encode("utf-8", errors="replace"), "sha256").hexdigest()



@dataclass(frozen=True)
class ScreenReading:
    kind: str
    prompt: Optional[str]
    dialog: Optional[str] = None
    reason: Optional[str] = None
    draft: Optional[str] = None
    completions: Tuple[str, ...] = ()


@dataclass
class _History:
    columns: int
    turn: Optional[str] = None
    prompt: Optional[str] = None
    baseline: Optional[ScreenReading] = None
    last_reading: Optional[ScreenReading] = None
    last_height: Optional[int] = None
    dialog: Optional[str] = None
    blocker: Optional[Blocker] = None
    seen_completions: Deque[str] = field(default_factory=lambda: deque(maxlen=32))

    def clear_dialog(self) -> None:
        self.dialog = None
        self.blocker = None


class ScreenTurnClassifier:
    """Keep a bounded per-launch baseline of UI cues without retaining prompt text."""

    def __init__(self, read: Callable[[Viewport, LaunchKey], Optional[ScreenReading]]):
        self.read = read
        self._history: OrderedDict[LaunchKey, _History] = OrderedDict()

    def __call__(self, request: ProbeRequest, view: Viewport) -> Tuple[Observation, ...]:
        reading = self.read(view, request.launch.key)
        if reading is None:
            return ()
        key = request.launch.key
        state = request.snapshot
        history = self._history.pop(key, None)
        if (history is None or history.columns != view.columns
                or (state.phase == Phase.UNKNOWN and state.turn_id is None and state.blocker is None)):
            history = _History(view.columns)
        self._history[key] = history
        if len(self._history) > 128:
            self._history.popitem(last=False)

        if state.turn_id != history.turn:
            history.turn = state.turn_id
            history.prompt = None
            history.baseline = history.last_reading
        previous = history.last_reading
        same_height = history.last_height == len(view.rows)
        history.last_height = len(view.rows)
        history.last_reading = reading
        new_completion = bool(reading.completions and reading.completions[-1] not in history.seen_completions)
        for marker in reading.completions:
            if marker not in history.seen_completions:
                history.seen_completions.append(marker)
        turn = state.turn_id if state.turn_active else None
        fresh_prompt = bool(reading.prompt and history.baseline is not None
                            and reading.prompt != history.baseline.prompt)
        native_match = bool(reading.prompt and reading.prompt == state.turn_evidence_key)
        same_terminal_baseline = (
            history.baseline is not None and history.baseline.prompt == reading.prompt
            and history.baseline.kind in ("complete", "cancelled", "failed")
        )
        current_prompt = bool(reading.prompt and (
            reading.prompt == history.prompt
            or (native_match and not same_terminal_baseline)
            or (state.turn_evidence_key is None and fresh_prompt)
        ))

        if reading.dialog is not None:
            if state.outcome is not None and state.blocker is None and history.dialog == reading.dialog:
                return ()
            if history.dialog != reading.dialog or history.blocker is None:
                history.dialog = reading.dialog
                history.blocker = Blocker(uuid4().hex, reading.reason)
            if turn and reading.prompt:
                history.prompt = reading.prompt
            return (Observation(Kind.BLOCKER_CONFIRMED, turn, history.blocker),)

        if (turn is not None and reading.draft is not None
                and reading.draft in (history.prompt, state.turn_evidence_key)
                and reading.kind in ("ready", "complete")):
            # Escape can restore the sent prompt while an older completion remains on screen.
            history.clear_dialog()
            return (Observation(Kind.TURN_CANCELLED, turn),)

        if reading.kind == "working":
            if turn is not None:
                history.clear_dialog()
                if native_match or current_prompt or (state.turn_evidence_key is None and previous != reading):
                    history.prompt = reading.prompt
                return (Observation(Kind.WORKING_OBSERVED, turn),)
            elif previous != reading:
                history.clear_dialog()
                history.turn = "screen-" + uuid4().hex
                history.prompt = reading.prompt
                return (Observation(Kind.TURN_STARTED, history.turn),)
            return ()

        if reading.kind == "continued" and turn is not None and current_prompt:
            history.clear_dialog()
            history.prompt = reading.prompt
            return (Observation(Kind.WORKING_OBSERVED, turn),)

        if turn is not None and current_prompt:
            if reading.kind == "complete":
                history.clear_dialog()
                return (Observation(Kind.COMPLETION_CONFIRMED, turn),)
            if reading.kind == "cancelled":
                history.clear_dialog()
                return (Observation(Kind.TURN_CANCELLED, turn),)
            if reading.kind == "failed":
                history.clear_dialog()
                return (Observation(Kind.TURN_FAILED, turn), Observation(Kind.EDITOR_OBSERVED, turn))

        if (state.phase == Phase.IDLE and turn is None and reading.kind == "complete"
                and reading.prompt and new_completion and previous and same_height
                and ((previous.kind == "ready" and previous.prompt is None and len(reading.completions) == 1)
                     or (previous.completions and previous.completions[-1] in reading.completions[:-1]))):
            # Two stable frames show a newly appended completed turn. Publish
            # the start and completion together when working fell between polls.
            turn = "screen-" + uuid4().hex
            return (Observation(Kind.TURN_STARTED, turn, turn_evidence_key=reading.prompt),
                    Observation(Kind.COMPLETION_CONFIRMED, turn))

        if state.blocker is not None:
            if previous != reading:
                return ()
            history.clear_dialog()
            return (Observation(Kind.BLOCKER_DISMISSED, turn, state.blocker),
                    Observation(Kind.EDITOR_OBSERVED, turn))
        history.clear_dialog()
        if turn is not None:
            return ()
        return (Observation(Kind.EDITOR_OBSERVED, turn),)
