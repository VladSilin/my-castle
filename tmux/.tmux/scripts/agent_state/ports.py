"""Contracts and shared records at the agent status application boundary."""

from dataclasses import dataclass
from typing import Optional, Protocol, Sequence, Set, Tuple

from .reducer import AttentionEvent, Observation, Phase, Snapshot


@dataclass(frozen=True)
class ServerInstance:
    socket_path: str
    pid: int
    started_at: int


@dataclass(frozen=True)
class LaunchKey:
    server: ServerInstance
    pane_id: str
    token: str


@dataclass(frozen=True)
class LaunchRegistration:
    key: LaunchKey
    harness: str
    owner_pid: int
    owner_started_at: str
    owner_tty: str


@dataclass(frozen=True)
class PaneTarget:
    session_id: str
    window_index: int
    pane_id: str

    @property
    def address(self) -> str:
        return f"{self.session_id}:{self.window_index}.{self.pane_id}"


@dataclass(frozen=True)
class PublishedStatus:
    launch: LaunchKey
    phase: Phase
    generation: Optional[str] = None
    reason: Optional[str] = None
    needs_attention: bool = False
    source: Optional[str] = None
    conversation_id: Optional[str] = None


@dataclass(frozen=True)
class PaneStatus:
    launch: LaunchRegistration
    status: PublishedStatus
    targets: Tuple[PaneTarget, ...]


@dataclass(frozen=True)
class ObservationEnvelope:
    """Message from a native reporter for one launch's foreground session.

    A binding message establishes a new root session with no status inference.
    A reporter can use a normal observation to establish the initial session
    when the monitor starts after the harness. A reconcile hint requests a
    probe without claiming a turn outcome.
    """

    launch: LaunchKey
    observation: Optional[Observation] = None
    session_id: Optional[str] = None
    bind_session: bool = False
    reconcile: bool = False


@dataclass(frozen=True)
class ProbeRequest:
    launch: LaunchRegistration
    snapshot: Snapshot
    session_id: Optional[str] = None


@dataclass(frozen=True)
class Viewport:
    columns: int
    rows: Tuple[str, ...]


class ObservationInput(Protocol):
    def submit(self, message: ObservationEnvelope) -> None: ...


class LaunchRegistry(Protocol):
    def register(self, launch: LaunchRegistration) -> bool: ...
    def list_live(self) -> Sequence[LaunchRegistration]: ...
    def retire(self, launch: LaunchKey) -> bool: ...


class ReconciliationProbe(Protocol):
    def sample(self, request: ProbeRequest) -> Sequence[Observation]: ...


@dataclass(frozen=True)
class ProbeProfile:
    probe: ReconciliationProbe
    interval_seconds: Optional[float] = None
    stale_after_seconds: float = 5.0


class StatusProjection(Protocol):
    def publish(self, snapshot: PublishedStatus) -> bool: ...
    def renew_lease(self, server: ServerInstance, generation: str) -> bool: ...
    def read_all(self) -> Sequence[PaneStatus]: ...


class PaneVisibility(Protocol):
    def selected_launches(self) -> Set[LaunchKey]: ...


class AttentionDelivery(Protocol):
    def notify(self, launch: LaunchKey, event: AttentionEvent) -> None: ...
