"""Feed a trustworthy viewport to the configured harness classifier."""

from dataclasses import dataclass
from typing import Callable, Optional, Sequence

from ..ports import LaunchKey, ProbeRequest, Viewport
from ..reducer import Observation, ObservationKind


@dataclass(frozen=True)
class ScreenProbe:
    capture: Callable[[LaunchKey], Optional[Viewport]]
    classify: Callable[[ProbeRequest, Viewport], Sequence[Observation]]
    fallback: Optional[Callable[[ProbeRequest, Optional[Viewport]], Sequence[Observation]]] = None

    def sample(self, request: ProbeRequest) -> Sequence[Observation]:
        viewport = self.capture(request.launch.key)
        observations = self.classify(request, viewport) if viewport is not None else ()
        # Establish the fallback baseline even on frames the primary can classify.
        hint = self.fallback(request, viewport) if self.fallback else ()
        if any(item.kind != ObservationKind.EVIDENCE_INCONCLUSIVE for item in observations):
            return observations
        return hint or observations or (Observation(ObservationKind.EVIDENCE_INCONCLUSIVE),)
