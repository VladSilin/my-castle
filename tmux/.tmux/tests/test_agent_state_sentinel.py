"""The sentinel fallback emits display hints from a verified live region."""

from dataclasses import replace
import json
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    from agent_state.adapters.harnesses.claude import profile, status_rows
    from agent_state.adapters.screen_probe import ScreenProbe
    from agent_state.adapters.sentinel_probe import POSSIBLE_BLOCKER, SentinelFallback
    from agent_state.ports import LaunchKey, LaunchRegistration, ProbeRequest, ServerInstance, Viewport
    from agent_state.reducer import Observation, ObservationKind as Kind, Phase, Snapshot, reduce
finally:
    sys.path.pop(0)


LAUNCH = LaunchRegistration(LaunchKey(ServerInstance("/tmp/test", 1, 1), "%0", "launch"),
                            "claude", 2, "started", "/dev/tty")
PRESENT = Viewport(80, ("history", "👾 active"))
ABSENT = Viewport(80, ("👾 old history", "active"))
INCONCLUSIVE = Observation(Kind.EVIDENCE_INCONCLUSIVE)
POSSIBLE = Observation(Kind.EVIDENCE_INCONCLUSIVE, uncertainty_reason=POSSIBLE_BLOCKER)


class SentinelTests(unittest.TestCase):
    def setUp(self):
        self.request = ProbeRequest(LAUNCH, Snapshot())
        self.sentinel = SentinelFallback("👾", lambda view: view.rows[-1:])

    def sample(self, viewport):
        return self.sentinel(self.request, viewport)

    def test_historical_marker_cannot_establish_a_baseline(self):
        self.assertEqual([self.sample(ABSENT) for _ in range(4)], [(INCONCLUSIVE,)] * 4)

    def test_known_marker_then_two_clean_absences_reports_only_a_hint(self):
        self.assertEqual(self.sample(PRESENT), (INCONCLUSIVE,))
        self.assertEqual(self.sample(ABSENT), (INCONCLUSIVE,))
        self.assertEqual(self.sample(ABSENT), (POSSIBLE,))

        state, attention = reduce(Snapshot(), POSSIBLE)
        self.assertIs(state.phase, Phase.UNKNOWN)
        self.assertEqual(state.uncertainty_reason, POSSIBLE_BLOCKER)
        self.assertFalse(state.needs_attention)
        self.assertEqual(attention, ())
        state, attention = reduce(state, self.sample(PRESENT)[0])
        self.assertIs(state.phase, Phase.UNKNOWN)
        self.assertIsNone(state.uncertainty_reason)
        self.assertEqual(attention, ())
        self.assertEqual(self.sample(ABSENT), (INCONCLUSIVE,))

    def test_unavailable_or_untrusted_viewport_breaks_absence_streak(self):
        for untrusted in (None, Viewport(80, ("history", "untrusted"))):
            with self.subTest(untrusted=untrusted):
                probe = SentinelFallback("👾", lambda view: None if "untrusted" in view.rows else view.rows[-1:])
                probe(self.request, PRESENT)
                probe(self.request, ABSENT)
                self.assertEqual(probe(self.request, untrusted), (INCONCLUSIVE,))
                self.assertEqual(probe(self.request, ABSENT), (INCONCLUSIVE,))
                self.assertEqual(probe(self.request, ABSENT), (POSSIBLE,))

    def test_resize_or_new_launch_requires_new_baseline(self):
        self.sample(PRESENT)
        self.sample(ABSENT)
        self.assertEqual(self.sample(Viewport(72, ABSENT.rows)), (INCONCLUSIVE,))
        self.assertEqual(self.sample(Viewport(72, ABSENT.rows)), (INCONCLUSIVE,))
        self.sample(PRESENT)
        self.request = replace(self.request, launch=replace(LAUNCH, key=replace(LAUNCH.key, token="replacement")))
        self.assertEqual([self.sample(ABSENT) for _ in range(3)], [(INCONCLUSIVE,)] * 3)

    def test_shared_probe_prefers_positive_classification_and_observes_baseline_once(self):
        capture = Mock(side_effect=[PRESENT, ABSENT, ABSENT, ABSENT, None])
        editor = Observation(Kind.EDITOR_OBSERVED)
        classifier = Mock(side_effect=[(editor,), (), (editor,), ()])
        probe = ScreenProbe(capture, classifier, fallback=self.sentinel)
        self.assertEqual(probe.sample(self.request), (editor,))
        self.assertEqual(probe.sample(self.request), (INCONCLUSIVE,))
        self.assertEqual(probe.sample(self.request), (editor,))
        self.assertEqual(probe.sample(self.request), (POSSIBLE,))
        self.assertEqual(probe.sample(self.request), (INCONCLUSIVE,))
        self.assertEqual(capture.call_count, 5)

    def test_claude_profile_observes_real_marker_but_confirmed_modal_wins(self):
        path = Path(__file__).parent / "fixtures/agent-state/claude-sentinel.json"
        frames = json.loads(path.read_text())["screens"]
        present = Viewport(100, tuple(frames["present"]))
        missing = Viewport(100, tuple(frames["missing"]))
        capture = Mock(side_effect=[present, missing, missing])
        probe = profile(capture).probe
        self.assertEqual(probe.sample(self.request), (Observation(Kind.EDITOR_OBSERVED),))
        for _ in range(2):
            observations = probe.sample(self.request)
            self.assertEqual(observations[0].kind, Kind.BLOCKER_CONFIRMED)
            self.assertEqual(observations[0].blocker.reason, "permission")

    def test_claude_status_region_ignores_history_and_falls_back_on_an_unknown_dialog(self):
        frames = json.loads((Path(__file__).parent / "fixtures/agent-state/claude-sentinel.json").read_text())
        present = Viewport(100, tuple(frames["screens"]["present"]))
        unknown = Viewport(100, tuple(row.replace("Do you want to proceed?", "Unrecognized fixture dialog")
                                      for row in frames["screens"]["missing"]))
        old_marker = Viewport(100, ("👾 old history",) + tuple(
            row.replace("👾 Sentinel fixture", "Ordinary status") for row in present.rows[1:]
        ))
        self.assertEqual(status_rows(old_marker), ("  Ordinary status",))
        self.assertEqual(status_rows(present), ("  👾 Sentinel fixture",))
        capture = Mock(side_effect=[old_marker, unknown, unknown, present, unknown, unknown, present])
        probe = profile(capture).probe
        self.assertEqual(probe.sample(self.request), (Observation(Kind.EDITOR_OBSERVED),))
        self.assertEqual(probe.sample(self.request), (INCONCLUSIVE,))
        self.assertEqual(probe.sample(self.request), (INCONCLUSIVE,))
        self.assertEqual(probe.sample(self.request), (Observation(Kind.EDITOR_OBSERVED),))
        self.assertEqual(probe.sample(self.request), (INCONCLUSIVE,))
        self.assertEqual(probe.sample(self.request), (POSSIBLE,))
        self.assertEqual(probe.sample(self.request), (Observation(Kind.EDITOR_OBSERVED),))
