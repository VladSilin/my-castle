"""Serialize observation, status publication, and attention for one server."""

from dataclasses import dataclass, field
import time
from typing import Callable, Dict, Mapping, Optional, Sequence, Set

from .ports import (
    AttentionDelivery, LaunchKey, LaunchRegistration, LaunchRegistry, ObservationEnvelope,
    ObservationInput, PaneVisibility, ProbeProfile, ProbeRequest, PublishedStatus,
    ServerInstance, StatusProjection,
)
from .reducer import Observation, ObservationKind, Phase, Snapshot, reduce


MAX_PROBES_PER_TICK = 4
PROBE_BUDGET_SECONDS = 0.25


@dataclass
class _Tracked:
    launch: LaunchRegistration
    snapshot: Snapshot = Snapshot()
    source: Optional[str] = None
    session_id: Optional[str] = None
    retired_sessions: Set[str] = field(default_factory=set)
    started_turns: Set[str] = field(default_factory=set)
    dirty: bool = True
    probe_requested: bool = False
    last_probe_at: Optional[float] = None
    pending_since: Optional[float] = None
    evidence_lost_since: Optional[float] = None


class Monitor(ObservationInput):
    """Single-threaded application service with an injected monotonic clock."""

    def __init__(
        self, server: ServerInstance, generation: str, registry: LaunchRegistry,
        projection: StatusProjection, visibility: PaneVisibility, *,
        attention: Optional[AttentionDelivery] = None,
        probes: Optional[Mapping[str, ProbeProfile]] = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.server = server
        self.generation = generation
        self.registry = registry
        self.projection = projection
        self.visibility = visibility
        self.attention = attention
        self.probes = dict(probes or {})
        self.clock = clock
        self._tracked: Dict[LaunchKey, _Tracked] = {}

    def tick(self) -> bool:
        """Renew the lease, reconcile registrations and visits, and run due probes."""
        if not self.projection.renew_lease(self.server, self.generation):
            return False
        self._sync_launches()
        visible = self.visibility.selected_launches() if self._tracked else set()
        now = self.clock()
        due = []
        for key, tracked in self._tracked.items():
            if key in visible:
                self._acknowledge(tracked)
            self._publish(tracked)
            profile = self.probes.get(tracked.launch.harness)
            if profile and self._probe_due(tracked, profile, now):
                due.append((tracked, profile))

        due.sort(key=lambda item: (item[0].last_probe_at is not None, item[0].last_probe_at or 0))
        # Recheck an outstanding dialog or direct hint promptly. The other
        # slots stay in age order so busy servers keep sampling every pane.
        urgent = next((index for index, (tracked, _) in enumerate(due)
                       if tracked.snapshot.phase == Phase.BLOCKED or tracked.probe_requested), None)
        if urgent is not None:
            due.insert(0, due.pop(urgent))
        deadline = self.clock() + PROBE_BUDGET_SECONDS
        for index, (tracked, profile) in enumerate(due[:MAX_PROBES_PER_TICK]):
            # Always give the oldest remaining pane a slot, even if the
            # first tmux capture took most of the budget.
            if index >= 2 and self.clock() >= deadline:
                break
            tracked.last_probe_at = self.clock()
            tracked.probe_requested = False
            request = ProbeRequest(tracked.launch, tracked.snapshot, tracked.session_id)
            self.accept_probe(request, profile.probe.sample(request))
        return True

    def _probe_due(self, tracked: _Tracked, profile: ProbeProfile, now: float) -> bool:
        interval = profile.interval_seconds
        if tracked.pending_since is not None:
            if now - tracked.pending_since >= profile.stale_after_seconds:
                self._apply(tracked, (Observation(ObservationKind.RECONCILIATION_EXPIRED),), "probe")
            else:
                interval = 1.0 if interval is None else min(1.0, interval)
        if tracked.probe_requested:
            return True
        return interval is not None and (
            tracked.last_probe_at is None or now - tracked.last_probe_at >= interval
        )

    def submit(self, message: ObservationEnvelope) -> None:
        if message.launch.server != self.server:
            return
        if message.launch not in self._tracked:
            self._sync_launches()
        tracked = self._tracked.get(message.launch)
        if tracked is None:
            return

        session = message.session_id
        if message.bind_session:
            if session and session != tracked.session_id and session not in tracked.retired_sessions:
                if tracked.session_id:
                    tracked.retired_sessions.add(tracked.session_id)
                tracked.session_id = session
                tracked.snapshot = Snapshot(revision=tracked.snapshot.revision + 1)
                tracked.started_turns.clear()
                tracked.source = None
                tracked.dirty = True
                tracked.probe_requested = False
                tracked.last_probe_at = None
                tracked.pending_since = None
                tracked.evidence_lost_since = None
                self._publish(tracked)
            return

        if session in tracked.retired_sessions or (tracked.session_id and session != tracked.session_id):
            return
        if message.reconcile:
            tracked.probe_requested = True
            return
        if message.observation is None:
            return
        if session and session != tracked.session_id:
            tracked.session_id = session
            tracked.dirty = True
        self._apply(tracked, (message.observation,), "native")

    def probe_request(self, key: LaunchKey) -> Optional[ProbeRequest]:
        tracked = self._tracked.get(key)
        return ProbeRequest(tracked.launch, tracked.snapshot, tracked.session_id) if tracked else None

    def accept_probe(self, request: ProbeRequest, observations: Sequence[Observation]) -> None:
        tracked = self._tracked.get(request.launch.key)
        if tracked is None or tracked.snapshot.revision != request.snapshot.revision:
            return
        if any(item.kind != ObservationKind.EVIDENCE_INCONCLUSIVE for item in observations):
            tracked.evidence_lost_since = None
            self._apply(tracked, observations, "probe")
            return

        reason = next((item.uncertainty_reason for item in observations if item.uncertainty_reason), None)
        kind = ObservationKind.EVIDENCE_INCONCLUSIVE
        profile = self.probes.get(tracked.launch.harness)
        if profile is not None and profile.interval_seconds is not None:
            now = self.clock()
            if tracked.evidence_lost_since is None:
                tracked.evidence_lost_since = now
            if now - tracked.evidence_lost_since >= profile.stale_after_seconds:
                kind = ObservationKind.EVIDENCE_EXPIRED
        self._apply(tracked, (Observation(kind, uncertainty_reason=reason),), "probe")

    def _sync_launches(self) -> None:
        live = {launch.key: launch for launch in self.registry.list_live()
                if launch.key.server == self.server}
        for key in self._tracked.keys() - live.keys():
            del self._tracked[key]
            self.registry.retire(key)
        for key, launch in live.items():
            if key not in self._tracked:
                self._tracked[key] = _Tracked(launch)

    def _apply(self, tracked: _Tracked, observations: Sequence[Observation], source: str) -> None:
        attention = []
        for observation in observations:
            prior = tracked.snapshot
            if observation.kind == ObservationKind.TURN_STARTED and observation.turn_id in tracked.started_turns:
                continue
            updated, emitted = reduce(prior, observation)
            if updated != prior:
                if observation.kind == ObservationKind.TURN_STARTED and updated.turn_id:
                    tracked.started_turns.add(updated.turn_id)
                self._update_probe_timers(tracked, updated, source)
                tracked.snapshot = updated
                tracked.source = source
                tracked.dirty = True
                attention.extend(emitted)

        visible = bool(attention) and tracked.launch.key in self.visibility.selected_launches()
        if visible:
            self._acknowledge(tracked)
        if self._publish(tracked) and self.attention and not visible:
            for event in attention:
                self.attention.notify(tracked.launch.key, event)

    def _update_probe_timers(self, tracked: _Tracked, updated: Snapshot, source: str) -> None:
        prior = tracked.snapshot
        if source == "native" and (updated.turn_id != prior.turn_id or updated.phase != prior.phase):
            tracked.evidence_lost_since = None
        if not (updated.blocker_pending or updated.completion_pending):
            tracked.pending_since = None
            tracked.probe_requested = False
            return
        if tracked.pending_since is None:
            tracked.pending_since = self.clock()
        if (updated.blocker_pending and not prior.blocker_pending
                or updated.completion_pending and not prior.completion_pending):
            tracked.probe_requested = True

    @staticmethod
    def _acknowledge(tracked: _Tracked) -> None:
        snapshot, _ = reduce(tracked.snapshot, Observation(ObservationKind.PANE_VISITED))
        if snapshot != tracked.snapshot:
            tracked.snapshot = snapshot
            tracked.dirty = True

    def _publish(self, tracked: _Tracked) -> bool:
        if not tracked.dirty:
            return True
        snapshot = tracked.snapshot
        status = PublishedStatus(
            tracked.launch.key, snapshot.phase, self.generation,
            reason=snapshot.display_reason,
            needs_attention=snapshot.needs_attention, source=tracked.source,
            conversation_id=tracked.session_id,
        )
        published = self.projection.publish(status)
        tracked.dirty = not published
        return published
