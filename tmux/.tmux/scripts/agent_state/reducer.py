"""Harness-independent state and attention rules for one registered launch."""

from dataclasses import dataclass, replace
from enum import Enum
from typing import FrozenSet, Optional, Tuple


class Phase(str, Enum):
    UNKNOWN = "unknown"
    IDLE = "idle"
    WORKING = "working"
    BLOCKED = "blocked"


class TurnOutcome(str, Enum):
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


class ObservationKind(str, Enum):
    EDITOR_OBSERVED = "editor_observed"
    TURN_STARTED = "turn_started"
    WORKING_OBSERVED = "working_observed"
    COMPLETION_CANDIDATE = "completion_candidate"
    COMPLETION_CONFIRMED = "completion_confirmed"
    TURN_CANCELLED = "turn_cancelled"
    TURN_FAILED = "turn_failed"
    BLOCKER_CANDIDATE = "blocker_candidate"
    BLOCKER_CONFIRMED = "blocker_confirmed"
    BLOCKER_DISMISSED = "blocker_dismissed"
    PANE_VISITED = "pane_visited"
    EVIDENCE_INCONCLUSIVE = "evidence_inconclusive"
    EVIDENCE_EXPIRED = "evidence_expired"
    RECONCILIATION_EXPIRED = "reconciliation_expired"


class AttentionKind(str, Enum):
    COMPLETION = "completion"
    BLOCKER = "blocker"


@dataclass(frozen=True)
class Blocker:
    """An opaque key for one dialog occurrence and its optional display reason."""

    key: str
    reason: Optional[str] = None


@dataclass(frozen=True)
class Observation:
    """Normalized evidence for a launch the caller has already correlated.

    A turn ID identifies a logical turn, even when its native harness provides
    no ID. The caller orders turn starts and discards observations from old
    launch or session bindings. A caller can attach the snapshot revision to
    a delayed probe result or timeout so intervening changes invalidate it.
    """

    kind: ObservationKind
    turn_id: Optional[str] = None
    blocker: Optional[Blocker] = None
    based_on_revision: Optional[int] = None
    uncertainty_reason: Optional[str] = None
    turn_evidence_key: Optional[str] = None


@dataclass(frozen=True)
class Snapshot:
    phase: Phase = Phase.UNKNOWN
    turn_id: Optional[str] = None
    outcome: Optional[TurnOutcome] = None
    completion_pending: bool = False
    blocker_pending: bool = False
    blocker: Optional[Blocker] = None
    unseen_completion: bool = False
    seen_blockers: FrozenSet[str] = frozenset()
    revision: int = 0
    uncertainty_reason: Optional[str] = None
    turn_evidence_key: Optional[str] = None

    @property
    def needs_attention(self) -> bool:
        return self.phase == Phase.BLOCKED or (
            self.phase == Phase.IDLE and self.unseen_completion
        )

    @property
    def turn_active(self) -> bool:
        return self.turn_id is not None and self.outcome is None

    @property
    def display_reason(self) -> Optional[str]:
        if self.phase == Phase.BLOCKED and self.blocker is not None:
            return self.blocker.reason
        return self.uncertainty_reason if self.phase == Phase.UNKNOWN else None


@dataclass(frozen=True)
class AttentionEvent:
    """A new completion or blocker, emitted once for the matching transition."""

    kind: AttentionKind
    turn_id: Optional[str] = None
    blocker: Optional[Blocker] = None


Transition = Tuple[Snapshot, Tuple[AttentionEvent, ...]]


def reduce(state: Snapshot, observation: Observation) -> Transition:
    """Apply one observation without reads, writes, clocks, or notifications."""
    if observation.based_on_revision not in (None, state.revision):
        return state, ()

    next_state, attention = _transition(state, observation)
    if next_state == state:
        return state, ()
    return replace(next_state, revision=state.revision + 1), attention


def _transition(state: Snapshot, observation: Observation) -> Transition:
    kind = observation.kind
    turn_id = observation.turn_id

    if kind == ObservationKind.TURN_STARTED:
        if not turn_id or turn_id == state.turn_id:
            return state, ()
        return Snapshot(phase=Phase.WORKING, turn_id=turn_id, revision=state.revision,
                        turn_evidence_key=observation.turn_evidence_key), ()

    if turn_id is not None and turn_id != state.turn_id:
        return state, ()

    if kind == ObservationKind.PANE_VISITED:
        return replace(state, unseen_completion=False), ()

    if kind == ObservationKind.EDITOR_OBSERVED:
        # The editor can remain visible throughout a live Codex turn.
        if state.phase == Phase.UNKNOWN and not state.turn_active:
            return replace(state, phase=Phase.IDLE, uncertainty_reason=None), ()
        return state, ()

    if kind in (ObservationKind.BLOCKER_CONFIRMED, ObservationKind.BLOCKER_DISMISSED):
        return _update_blocker(state, observation)

    if kind == ObservationKind.RECONCILIATION_EXPIRED:
        if state.blocker_pending or state.completion_pending:
            phase = Phase.BLOCKED if state.phase == Phase.BLOCKED else Phase.UNKNOWN
            return replace(state, phase=phase, blocker_pending=False, completion_pending=False), ()
        return state, ()

    if kind == ObservationKind.EVIDENCE_INCONCLUSIVE:
        if state.phase == Phase.UNKNOWN:
            return replace(state, uncertainty_reason=observation.uncertainty_reason), ()
        return state, ()

    if kind == ObservationKind.EVIDENCE_EXPIRED:
        if state.phase == Phase.IDLE and state.unseen_completion:
            return state, ()
        return replace(state, phase=Phase.UNKNOWN, blocker_pending=False, completion_pending=False,
                       uncertainty_reason=observation.uncertainty_reason), ()

    if not state.turn_active or turn_id is None:
        return state, ()

    if kind == ObservationKind.WORKING_OBSERVED:
        return replace(state, phase=Phase.WORKING, completion_pending=False,
                       blocker_pending=False, blocker=None, uncertainty_reason=None), ()
    if kind == ObservationKind.COMPLETION_CANDIDATE:
        return replace(state, completion_pending=True), ()
    if kind == ObservationKind.BLOCKER_CANDIDATE:
        return replace(state, blocker_pending=True), ()

    if kind == ObservationKind.COMPLETION_CONFIRMED:
        finished = _end_turn(state, Phase.IDLE, TurnOutcome.COMPLETED)
        return replace(finished, unseen_completion=True), (
            AttentionEvent(AttentionKind.COMPLETION, turn_id),
        )
    if kind == ObservationKind.TURN_CANCELLED:
        return _end_turn(state, Phase.IDLE, TurnOutcome.CANCELLED), ()
    if kind == ObservationKind.TURN_FAILED:
        return _end_turn(state, Phase.UNKNOWN, TurnOutcome.FAILED), ()
    return state, ()


def _update_blocker(state: Snapshot, observation: Observation) -> Transition:
    blocker = observation.blocker
    current_turn = state.turn_id if state.turn_active else None
    if not blocker or not blocker.key or observation.turn_id != current_turn:
        return state, ()

    if observation.kind == ObservationKind.BLOCKER_DISMISSED:
        if state.blocker is None:
            if not state.blocker_pending or blocker.key in state.seen_blockers:
                return state, ()
            return replace(state, blocker_pending=False,
                           seen_blockers=state.seen_blockers | {blocker.key}), ()
        if state.blocker.key != blocker.key:
            return state, ()
        phase = Phase.WORKING if state.turn_active else Phase.UNKNOWN
        return replace(state, phase=phase, blocker=None, blocker_pending=False, uncertainty_reason=None), ()

    if blocker.key in state.seen_blockers:
        if state.blocker and state.blocker.key == blocker.key and state.phase == Phase.UNKNOWN:
            return replace(state, phase=Phase.BLOCKED, uncertainty_reason=None), ()
        return state, ()
    return replace(state, phase=Phase.BLOCKED, blocker=blocker, blocker_pending=False,
                   completion_pending=False, seen_blockers=state.seen_blockers | {blocker.key},
                   uncertainty_reason=None), (
        AttentionEvent(AttentionKind.BLOCKER, current_turn, blocker),
    )


def _end_turn(state: Snapshot, phase: Phase, outcome: TurnOutcome) -> Snapshot:
    return replace(state, phase=phase, outcome=outcome, completion_pending=False,
                   blocker_pending=False, blocker=None, unseen_completion=False, uncertainty_reason=None)
