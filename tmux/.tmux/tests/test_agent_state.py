"""Reducer contract tests. Run with python3 -B -m unittest discover -s tmux/.tmux/tests."""

import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
try:
    from agent_state.reducer import (
        AttentionEvent,
        AttentionKind,
        Blocker,
        Observation,
        ObservationKind as Kind,
        Phase,
        Snapshot,
        TurnOutcome,
        reduce,
    )
finally:
    sys.path.pop(0)


FIXTURES = Path(__file__).parent / "fixtures" / "agent-state"


def recorded_scenario(harness, name):
    return json.loads((FIXTURES / f"{harness}.json").read_text())["scenarios"][name]


def start_turn(turn_id="turn-1", state=Snapshot()):
    return reduce(state, Observation(Kind.TURN_STARTED, turn_id))[0]


class ReducerTests(unittest.TestCase):
    def test_initial_editor_is_idle_without_attention(self):
        state, events = reduce(Snapshot(), Observation(Kind.EDITOR_OBSERVED))
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())

    def test_codex_placeholder_during_continuation_does_not_complete_turn(self):
        scenario = recorded_scenario("codex", "continuation")
        first, final = [event for event in scenario["events"] if event["hook_event_name"] == "Stop"]
        self.assertIn("› Ask Codex to do anything", scenario["screens"]["continuing"])
        self.assertEqual(first["turn_id"], final["turn_id"])

        turn = first["turn_id"]
        state = start_turn(turn)
        for kind in [Kind.COMPLETION_CANDIDATE, Kind.EDITOR_OBSERVED]:
            state, events = reduce(state, Observation(kind, turn))
            self.assertEqual(state.phase, Phase.WORKING)
            self.assertEqual(events, ())
        self.assertTrue(state.completion_pending)

        state, events = reduce(state, Observation(Kind.WORKING_OBSERVED, turn))
        self.assertFalse(state.completion_pending)
        self.assertEqual(events, ())
        state, events = reduce(state, Observation(Kind.COMPLETION_CANDIDATE, final["turn_id"]))
        self.assertEqual(events, ())
        state, events = reduce(state, Observation(Kind.COMPLETION_CONFIRMED, final["turn_id"]))
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertTrue(state.needs_attention)
        self.assertEqual(events, (AttentionEvent(AttentionKind.COMPLETION, turn),))

    def test_claude_cancel_without_stop_ignores_a_late_completion(self):
        scenario = recorded_scenario("claude", "cancelled")
        self.assertEqual([event["hook_event_name"] for event in scenario["events"]],
                         ["UserPromptSubmit"])
        self.assertTrue(any("Start the cancellation fixture." in line
                            for line in scenario["screens"]["cancelled"]))

        state = start_turn()
        state, events = reduce(state, Observation(Kind.TURN_CANCELLED, state.turn_id))
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertEqual(state.outcome, TurnOutcome.CANCELLED)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())
        for kind in (Kind.COMPLETION_CANDIDATE, Kind.COMPLETION_CONFIRMED):
            self.assertEqual(reduce(state, Observation(kind, state.turn_id)), (state, ()))

    def test_native_completion_needs_no_candidate_or_probe(self):
        state = start_turn()
        state, events = reduce(state, Observation(Kind.COMPLETION_CONFIRMED, state.turn_id))
        self.assertEqual(state.outcome, TurnOutcome.COMPLETED)
        self.assertTrue(state.unseen_completion)
        self.assertEqual(events, (AttentionEvent(AttentionKind.COMPLETION, state.turn_id),))

    def test_duplicate_completion_does_not_realert_after_visit(self):
        state = start_turn()
        done = Observation(Kind.COMPLETION_CONFIRMED, state.turn_id)
        state, _ = reduce(state, done)
        self.assertEqual(reduce(state, done), (state, ()))
        state, events = reduce(state, Observation(Kind.PANE_VISITED))
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())
        self.assertEqual(reduce(state, done), (state, ()))

    def test_next_turn_clears_unseen_completion_and_rejects_old_turn_evidence(self):
        state = start_turn()
        state, _ = reduce(state, Observation(Kind.COMPLETION_CONFIRMED, state.turn_id))
        next_turn = start_turn("turn-2", state)
        self.assertFalse(next_turn.needs_attention)
        self.assertEqual(next_turn.phase, Phase.WORKING)
        self.assertEqual(reduce(next_turn, Observation(Kind.TURN_STARTED, "turn-2")), (next_turn, ()))
        self.assertEqual(reduce(next_turn, Observation(Kind.COMPLETION_CONFIRMED, state.turn_id)),
                         (next_turn, ()))

    def test_candidate_requires_confirmation_to_raise_a_blocker(self):
        state = start_turn()
        state, events = reduce(state, Observation(Kind.BLOCKER_CANDIDATE, state.turn_id))
        self.assertEqual(state.phase, Phase.WORKING)
        self.assertTrue(state.blocker_pending)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())

        blocker = Blocker("approval-1", "permission")
        state, events = reduce(state, Observation(Kind.BLOCKER_CONFIRMED, state.turn_id, blocker))
        self.assertEqual(state.phase, Phase.BLOCKED)
        self.assertEqual(state.blocker, blocker)
        self.assertFalse(state.blocker_pending)
        self.assertTrue(state.needs_attention)
        self.assertEqual(events, (AttentionEvent(AttentionKind.BLOCKER, state.turn_id, blocker),))

    def test_duplicate_blocker_stays_quiet_through_visit_and_dismissal(self):
        state = start_turn()
        blocker = Blocker("approval-1", "permission")
        confirmed = Observation(Kind.BLOCKER_CONFIRMED, state.turn_id, blocker)
        state, _ = reduce(state, confirmed)
        self.assertEqual(reduce(state, confirmed), (state, ()))
        self.assertEqual(reduce(state, Observation(Kind.PANE_VISITED)), (state, ()))
        wrong_dialog = Observation(Kind.BLOCKER_DISMISSED, state.turn_id,
                                   Blocker("approval-2", "permission"))
        self.assertEqual(reduce(state, wrong_dialog), (state, ()))
        state, events = reduce(state, Observation(Kind.BLOCKER_DISMISSED, state.turn_id, blocker))
        self.assertEqual(state.phase, Phase.WORKING)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())
        self.assertEqual(reduce(state, confirmed), (state, ()))

        second = Blocker("approval-2", "permission")
        state, events = reduce(state, Observation(Kind.BLOCKER_CONFIRMED, state.turn_id, second))
        self.assertEqual(events, (AttentionEvent(AttentionKind.BLOCKER, state.turn_id, second),))
        self.assertEqual(reduce(state, confirmed), (state, ()))

    def test_dismissing_candidate_invalidates_an_in_flight_modal_capture(self):
        state = start_turn()
        turn = state.turn_id
        blocker = Blocker("approval-1", "permission")
        state, _ = reduce(state, Observation(Kind.BLOCKER_CANDIDATE, turn))
        capture = Observation(Kind.BLOCKER_CONFIRMED, turn, blocker, state.revision)

        state, events = reduce(state, Observation(Kind.BLOCKER_DISMISSED, turn, blocker))
        self.assertEqual(state.phase, Phase.WORKING)
        self.assertFalse(state.blocker_pending)
        self.assertEqual(events, ())
        self.assertEqual(reduce(state, capture), (state, ()))
        self.assertEqual(reduce(state, Observation(Kind.BLOCKER_CONFIRMED, turn, blocker)),
                         (state, ()))

    def test_working_evidence_clears_unconfirmed_blocker(self):
        state = start_turn()
        state, _ = reduce(state, Observation(Kind.BLOCKER_CANDIDATE, state.turn_id))
        state, events = reduce(state, Observation(Kind.WORKING_OBSERVED, state.turn_id))
        self.assertFalse(state.blocker_pending)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())

    def test_screen_can_confirm_a_modal_without_turn_hooks(self):
        blocker = Blocker("plan-1", "plan")
        state, events = reduce(Snapshot(), Observation(Kind.BLOCKER_CONFIRMED, blocker=blocker))
        self.assertEqual(state.phase, Phase.BLOCKED)
        self.assertEqual(events, (AttentionEvent(AttentionKind.BLOCKER, None, blocker),))

    def test_startup_modal_dismissal_waits_for_editor_evidence(self):
        blocker = Blocker("question-1", "question")
        state, _ = reduce(Snapshot(), Observation(Kind.BLOCKER_CONFIRMED, blocker=blocker))
        state, events = reduce(state, Observation(Kind.BLOCKER_DISMISSED, blocker=blocker))
        self.assertEqual(state.phase, Phase.UNKNOWN)
        self.assertEqual(events, ())
        state, events = reduce(state, Observation(Kind.EDITOR_OBSERVED))
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertEqual(events, ())

    def test_failure_clears_work_and_returning_to_editor_never_alerts(self):
        state = start_turn()
        turn = state.turn_id
        state, events = reduce(state, Observation(Kind.TURN_FAILED, turn))
        self.assertEqual(state.phase, Phase.UNKNOWN)
        self.assertEqual(state.outcome, TurnOutcome.FAILED)
        self.assertEqual(events, ())
        state, events = reduce(state, Observation(Kind.EDITOR_OBSERVED, turn))
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())
        self.assertEqual(reduce(state, Observation(Kind.COMPLETION_CONFIRMED, turn)), (state, ()))

    def test_inconclusive_sample_does_not_override_known_work_or_create_attention(self):
        state = start_turn()
        for _ in range(10):
            result = reduce(state, Observation(Kind.EVIDENCE_INCONCLUSIVE, based_on_revision=state.revision))
            self.assertEqual(result, (state, ()))

    def test_expiry_downgrades_a_pending_transition_but_leaves_quiet_work_intact(self):
        state = start_turn()
        expiry = Observation(Kind.RECONCILIATION_EXPIRED, state.turn_id)
        self.assertEqual(reduce(state, expiry), (state, ()))
        state, _ = reduce(state, Observation(Kind.COMPLETION_CANDIDATE, state.turn_id))
        state, events = reduce(state, expiry)
        self.assertEqual(state.phase, Phase.UNKNOWN)
        self.assertFalse(state.completion_pending)
        self.assertFalse(state.needs_attention)
        self.assertEqual(events, ())

    def test_expired_blocker_can_be_reconfirmed_without_a_second_alert(self):
        state = start_turn()
        blocker = Blocker("approval", "permission")
        opening = Observation(Kind.BLOCKER_CONFIRMED, state.turn_id, blocker)
        state, first_events = reduce(state, opening)
        state, expired_events = reduce(state, Observation(Kind.EVIDENCE_EXPIRED))
        self.assertEqual(state.phase, Phase.UNKNOWN)
        self.assertFalse(state.needs_attention)
        self.assertEqual(expired_events, ())
        state, repeated_events = reduce(state, opening)
        self.assertEqual(state.phase, Phase.BLOCKED)
        self.assertTrue(state.needs_attention)
        self.assertEqual(len(first_events), 1)
        self.assertEqual(repeated_events, ())

    def test_screen_evidence_expiry_does_not_remove_a_confirmed_completion(self):
        state = start_turn()
        state, _ = reduce(state, Observation(Kind.COMPLETION_CONFIRMED, state.turn_id))
        self.assertEqual(reduce(state, Observation(Kind.EVIDENCE_EXPIRED)), (state, ()))

    def test_capture_started_before_a_newer_transition_cannot_overwrite_it(self):
        state = start_turn()
        stale = Observation(Kind.COMPLETION_CONFIRMED, state.turn_id, based_on_revision=state.revision)
        state, _ = reduce(state, Observation(Kind.COMPLETION_CANDIDATE, state.turn_id))
        self.assertGreater(state.revision, stale.based_on_revision)
        self.assertEqual(reduce(state, stale), (state, ()))
        fresh = Observation(Kind.COMPLETION_CONFIRMED, state.turn_id, based_on_revision=state.revision)
        state, events = reduce(state, fresh)
        self.assertEqual(state.phase, Phase.IDLE)
        self.assertEqual(len(events), 1)


if __name__ == "__main__":
    unittest.main()
