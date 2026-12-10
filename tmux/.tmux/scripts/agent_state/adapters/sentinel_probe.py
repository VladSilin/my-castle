"""An opt-in, display-only hint from a harness's live status-line region."""

from collections import OrderedDict
from dataclasses import dataclass
from typing import Callable, Optional, Tuple

from ..ports import LaunchKey, ProbeRequest, Viewport
from ..reducer import Observation, ObservationKind


POSSIBLE_BLOCKER = "possible_blocker"


@dataclass
class _Baseline:
    size: Tuple[int, int]
    seen: bool = False
    misses: int = 0


class SentinelFallback:
    """Recognize the marker only after a live baseline at the same pane size.

    The region selector returns None for ambiguous UI and an empty tuple for
    a known live region whose status row is absent.
    """

    def __init__(self, marker: str,
                 status_rows: Callable[[Viewport], Optional[Tuple[str, ...]]]):
        self.marker = marker
        self.status_rows = status_rows
        self._baselines: OrderedDict[LaunchKey, _Baseline] = OrderedDict()

    def __call__(self, request: ProbeRequest, viewport: Optional[Viewport]) -> Tuple[Observation, ...]:
        key = request.launch.key
        baseline = self._baselines.pop(key, None)
        if viewport is not None:
            size = (viewport.columns, len(viewport.rows))
            if baseline is None or baseline.size != size:
                baseline = _Baseline(size)
        if baseline is None:
            return (Observation(ObservationKind.EVIDENCE_INCONCLUSIVE),)

        self._baselines[key] = baseline
        if len(self._baselines) > 128:
            self._baselines.popitem(last=False)

        rows = self.status_rows(viewport) if viewport is not None else None
        if rows is None:
            baseline.misses = 0
        elif any(row.split(maxsplit=1)[:1] == [self.marker] for row in rows):
            baseline.seen = True
            baseline.misses = 0
        elif baseline.seen:
            baseline.misses = min(2, baseline.misses + 1)

        reason = POSSIBLE_BLOCKER if baseline.misses == 2 else None
        return (Observation(ObservationKind.EVIDENCE_INCONCLUSIVE, uncertainty_reason=reason),)
