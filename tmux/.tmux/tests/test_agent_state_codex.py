"""Replay recorded Codex 0.172.0 hooks and interactive screens."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from dataclasses import asdict

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from agent_state.adapters.harnesses.codex import (
        CodexScreenClassifier, hook_context_is_local, hook_environment, translate_hook,
    )
    from agent_state.adapters.harnesses.codex_rollout import CodexRolloutRecovery
    from agent_state.adapters.screen_probe import ScreenProbe
    from agent_state.ports import LaunchKey, LaunchRegistration, ProbeRequest, ServerInstance, Viewport
    from agent_state.reducer import ObservationKind as Kind, Phase, Snapshot, reduce
finally:
    sys.path.pop(0)


FIXTURE = json.loads((Path(__file__).parent / "fixtures/agent-state/codex.json").read_text())["scenarios"]
KEY = LaunchKey(ServerInstance("/tmp/test-tmux", 123, 456), "%1", "current")
LAUNCH = LaunchRegistration(KEY, "codex", 321, "started", "/dev/tty")


class CodexTests(unittest.TestCase):
    def setUp(self):
        self.state = Snapshot()
        self.classifier = CodexScreenClassifier()

    def hook(self, scenario, name, *, last=False):
        events = [e for e in FIXTURE[scenario]["events"] if e["hook_event_name"] == name]
        envelope = translate_hook(KEY, events[-1] if last else events[0])
        self.assertIsNotNone(envelope)
        if envelope.observation:
            self.state, effects = reduce(self.state, envelope.observation)
            self.assertEqual(effects, ())
        return envelope

    def screen(self, scenario, name):
        view = Viewport(100, tuple(FIXTURE[scenario]["screens"][name]))
        return self.apply_screen(view)

    def apply_screen(self, view):
        effects = []
        for observation in self.classifier(ProbeRequest(LAUNCH, self.state), view):
            self.state, emitted = reduce(self.state, observation)
            effects.extend(emitted)
        return effects

    def test_stale_turn_recovers_only_from_the_matching_bound_rollout(self):
        session = "019ae04e-1111-7111-8111-111111111111"
        turn = "019ae04e-2222-7222-8222-222222222222"
        other_turn = "019ae04e-3333-7333-8333-333333333333"
        editor = "› Ask Codex to do anything"
        viewport = Viewport(100, (editor, "  Custom footer"))
        with tempfile.TemporaryDirectory() as root:
            sessions = Path(root)
            directory = sessions / "2026/12/17"
            directory.mkdir(parents=True)
            rollout = directory / f"rollout-test-{session}.jsonl"
            recovery = CodexRolloutRecovery(editor, sessions)
            probe = ScreenProbe(lambda _: viewport, self.classifier, fallback=recovery)
            state = Snapshot(phase=Phase.UNKNOWN, turn_id=turn)

            def write(*events):
                rollout.write_text("".join(
                    json.dumps({"type": "event_msg", "payload": {
                        "type": kind, "turn_id": key, "last_agent_message": "fixture",
                    }}) + "\n" for kind, key in events
                ))

            write(("task_complete", turn), ("task_started", other_turn))
            request = ProbeRequest(LAUNCH, state, session)
            self.assertEqual(probe.sample(request)[0].kind, Kind.EVIDENCE_INCONCLUSIVE)
            write(("task_complete", other_turn))
            self.assertEqual(probe.sample(request)[0].kind, Kind.EVIDENCE_INCONCLUSIVE)
            write(("task_complete", turn))
            self.assertEqual(probe.sample(ProbeRequest(LAUNCH, state))[0].kind, Kind.EVIDENCE_INCONCLUSIVE)
            self.assertEqual(recovery(ProbeRequest(LAUNCH, Snapshot(phase=Phase.WORKING, turn_id=turn), session),
                                      viewport), ())
            observed, = probe.sample(request)
            self.assertEqual((observed.kind, observed.turn_id), (Kind.COMPLETION_CONFIRMED, turn))
            hidden = ScreenProbe(lambda _: None, self.classifier, fallback=recovery)
            self.assertEqual(hidden.sample(request), (observed,))
            self.assertEqual(hidden.sample(ProbeRequest(LAUNCH, Snapshot(), session))[0].kind,
                             Kind.EVIDENCE_INCONCLUSIVE)
            recovered, attention = reduce(state, observed)
            self.assertTrue(recovered.unseen_completion)
            self.assertEqual(len(attention), 1)
            self.assertEqual(recovery(ProbeRequest(LAUNCH, recovered, session), viewport), ())

            quiet, = probe.sample(ProbeRequest(LAUNCH, Snapshot(), session))
            self.assertEqual(quiet.kind, Kind.EDITOR_OBSERVED)
            self.assertEqual(reduce(Snapshot(), quiet)[1], ())
            write(("turn_aborted", turn))
            observed, = probe.sample(request)
            self.assertEqual(observed.kind, Kind.TURN_CANCELLED)
            self.assertEqual(reduce(state, observed)[1], ())

    def test_hook_metadata_bindings_and_candidates(self):
        session = self.hook("completion", "SessionStart")
        self.assertTrue(session.bind_session)
        self.assertEqual(session.session_id, "session-1")
        start = self.hook("completion", "UserPromptSubmit")
        self.assertEqual(start.observation.turn_id, "turn-1")
        stop = self.hook("completion", "Stop")
        self.assertEqual(stop.observation.kind, Kind.COMPLETION_CANDIDATE)
        self.assertIs(self.state.phase, Phase.WORKING)

    def test_hook_only_retains_normalized_metadata(self):
        payload = dict(FIXTURE["completion"]["events"][1], prompt="private text",
                       tool_input={"command": "discard this"}, cwd="/sensitive/location")
        message = asdict(translate_hook(KEY, payload))
        self.assertEqual(message["session_id"], "session-1")
        self.assertEqual(message["observation"]["turn_id"], "turn-1")
        for text in ("private text", "discard this", "/sensitive/location"):
            self.assertNotIn(text, json.dumps(message))

    def test_shared_or_remote_codex_cannot_enable_native_hook_reporting(self):
        self.assertFalse(hook_context_is_local(hook_environment(())))
        self.assertFalse(hook_context_is_local(hook_environment(("--", "--no-daemon"))))
        self.assertFalse(hook_context_is_local(hook_environment(("--no-daemon", "--remote=ws://host"))))
        self.assertTrue(hook_context_is_local(hook_environment(("--no-daemon", "--model", "fixture"))))

    def test_compaction_and_subagent_callbacks_do_not_rebind(self):
        start = FIXTURE["completion"]["events"][0]
        self.assertIsNone(translate_hook(KEY, dict(start, source="compact")))
        self.assertIsNone(translate_hook(KEY, dict(start, agent_id="child")))
        self.assertTrue(translate_hook(KEY, dict(start, source="resume")).bind_session)
        self.assertIsNone(translate_hook(KEY, dict(start, hook_event_name="SessionEnd")))

    def test_continuation_keeps_working_then_emits_only_one_edge(self):
        self.screen("completion", "startup")
        self.hook("continuation", "UserPromptSubmit")
        self.hook("continuation", "Stop")
        self.assertEqual(self.screen("continuation", "continuing"), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertFalse(self.state.completion_pending)

        self.hook("continuation", "Stop", last=True)
        self.assertEqual(len(self.screen("continuation", "continued-completion")), 1)
        self.assertIs(self.state.phase, Phase.IDLE)
        self.assertEqual(self.screen("continuation", "continued-completion"), [])

    def test_old_worked_for_visible_after_new_prompt_is_not_new_completion(self):
        self.screen("completion", "completion")
        self.hook("error", "UserPromptSubmit")
        self.assertEqual(self.screen("completion", "completion"), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertEqual(self.screen("error", "api-error"), [])
        self.assertIs(self.state.phase, Phase.IDLE)
        self.assertEqual(self.state.outcome.value, "failed")

    def test_first_frame_after_hook_can_match_current_prompt_without_a_baseline(self):
        for scenario, screen, prompt, expected in (
            ("completion", "completion", "Complete the trusted fixture turn.", "completed"),
            ("error", "api-error", "Run the API failure fixture.", "failed"),
        ):
            with self.subTest(scenario=scenario):
                self.state = Snapshot()
                self.classifier = CodexScreenClassifier()
                payload = next(item for item in FIXTURE[scenario]["events"]
                               if item["hook_event_name"] == "UserPromptSubmit")
                message = translate_hook(KEY, dict(payload, prompt=prompt))
                self.state, _ = reduce(self.state, message.observation)
                self.assertEqual(self.screen("completion", "startup"), [])
                self.screen(scenario, screen)
                self.assertIs(self.state.phase, Phase.IDLE)
                self.assertEqual(self.state.outcome.value, expected)

    def test_repeated_prompt_does_not_reuse_visible_completion_from_previous_turn(self):
        self.screen("completion", "startup")
        payload = {"hook_event_name": "UserPromptSubmit", "session_id": "session-1",
                   "prompt": "Complete the trusted fixture turn.", "turn_id": "original"}
        self.state, _ = reduce(self.state, translate_hook(KEY, payload).observation)
        self.assertEqual(len(self.screen("completion", "completion")), 1)
        self.state, _ = reduce(self.state, translate_hook(KEY, dict(payload, turn_id="repeated")).observation)
        self.assertEqual(self.screen("completion", "completion"), [])
        self.assertIs(self.state.phase, Phase.WORKING)

    def test_fast_hooked_completion_after_startup_is_confirmed_by_current_turn_marker(self):
        self.screen("completion", "startup")
        self.hook("completion", "UserPromptSubmit")
        self.hook("completion", "Stop")
        self.assertEqual(len(self.screen("completion", "completion")), 1)
        self.assertTrue(self.state.unseen_completion)

    def test_screen_only_completion_with_filled_working_bullet(self):
        self.screen("completion", "startup")
        self.apply_screen(Viewport(100, (
            "› Complete the trusted fixture turn.",
            "• Working (2s • esc to interrupt)",
            "› Ask Codex to do anything",
            "  ← for agents · ? for shortcuts",
        )))
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertEqual(len(self.screen("completion", "completion")), 1)
        self.assertTrue(self.state.unseen_completion)

    def test_screen_only_fast_turns_emit_one_completion_per_new_marker(self):
        editor = ("› Ask Codex to do anything", "  ← for agents · ? for shortcuts")
        first = ("› Quick check.", "• First answer.", "  Worked for <1s • 1:04 PM")
        second = ("› Quick check.", "• Second answer.", "  Worked for <1s • 1:04 PM")

        def view(transcript=(), *, columns=100):
            return Viewport(columns, transcript + ("",) * (12 - len(transcript)) + editor)

        self.assertEqual(self.apply_screen(view()), [])
        self.assertEqual(len(self.apply_screen(view(first))), 1)
        self.assertTrue(self.state.unseen_completion)
        self.assertEqual(self.apply_screen(view(first)), [])
        self.assertEqual(len(self.apply_screen(view(first + second))), 1)
        self.assertEqual(self.apply_screen(view(first)), [])
        self.assertEqual(self.apply_screen(view(first + second)), [])
        self.assertEqual(self.apply_screen(view(first + second, columns=110)), [])

    def test_screen_only_existing_completion_is_quiet_until_a_new_one_is_appended(self):
        editor = ("› Ask Codex to do anything", "  ← for agents · ? for shortcuts")
        previous = ("› Earlier check.", "• Earlier answer.", "  Worked for 7s • 12:54 PM")
        new = ("› New check.", "• New answer.", "  Worked for 2s • 1:02 PM")
        self.assertEqual(self.apply_screen(Viewport(100, previous + ("",) * 3 + editor)), [])
        self.assertFalse(self.state.unseen_completion)
        self.assertEqual(len(self.apply_screen(Viewport(100, previous + new + editor))), 1)

    def test_folded_completion_before_the_final_answer_marks_the_active_turn_done(self):
        editor = ("› Ask Codex to do anything", "  ← for agents · ? for shortcuts")
        prompt = "› Check the fixture."
        self.apply_screen(Viewport(100, (prompt, "• Working (5s • esc to interrupt)", *editor)))
        self.assertIs(self.state.phase, Phase.WORKING)
        finished = Viewport(100, (
            prompt, "▸ Worked for 3m 56s • 1:16 PM", "• Final answer.", *editor,
        ))
        self.assertEqual(len(self.apply_screen(finished)), 1)
        self.assertTrue(self.state.unseen_completion)
        self.assertEqual(self.apply_screen(finished), [])

    def test_folded_completion_can_be_appended_between_polls(self):
        editor = ("› Ask Codex to do anything", "  ← for agents · ? for shortcuts")
        earlier = ("› Earlier prompt.", "• Earlier answer.", "  Worked for 40s • 10:37 AM")
        folded = ("› New prompt.", "▸ Worked for 3m 56s • 1:16 PM", "• Final answer.")
        expanded = (folded[0], "▾ Worked for 3m 56s • 1:16 PM", "  Tool detail.", folded[2])

        def view(transcript):
            return Viewport(100, transcript + ("",) * (12 - len(transcript)) + editor)

        self.assertEqual(self.apply_screen(view(earlier)), [])
        self.assertEqual(len(self.apply_screen(view(earlier + folded))), 1)
        self.assertEqual(self.apply_screen(view(earlier + expanded)), [])
        self.assertEqual(self.apply_screen(view(earlier + folded)), [])

    def test_interrupt_and_terminal_cancellation_each_stay_quiet(self):
        self.hook("cancelled", "UserPromptSubmit")
        self.screen("cancelled", "working")
        self.hook("cancelled", "Interrupt")
        self.assertEqual(self.screen("cancelled", "cancelled"), [])
        self.assertEqual(self.state.outcome.value, "cancelled")

        self.state = Snapshot()
        self.classifier = CodexScreenClassifier()
        self.assertEqual(self.screen("cancelled", "working"), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertEqual(self.screen("cancelled", "cancelled"), [])
        self.assertEqual(self.state.outcome.value, "cancelled")

    def test_permission_candidate_waits_for_modal_and_dismissal_is_quiet(self):
        self.hook("approval", "UserPromptSubmit")
        self.hook("approval", "PermissionRequest")
        self.assertIs(self.state.phase, Phase.WORKING)
        events = self.screen("approval", "approval")
        self.assertEqual(len(events), 1)
        self.assertIs(self.state.phase, Phase.BLOCKED)
        self.assertEqual(self.state.blocker.reason, "permission")
        self.assertEqual(self.screen("approval", "approval"), [])
        self.assertEqual(self.screen("approval", "approval-dismissed"), [])
        self.assertIs(self.state.phase, Phase.IDLE)
        self.assertFalse(self.state.needs_attention)

    def test_mcp_tool_approval_is_detected_without_a_hook(self):
        rows = (
            "› Use the browser fixture.",
            "  Field 1/1",
            "  Allow the browser tool?",
            "  › 1. Allow   Run the tool and continue",
            "    2. Cancel  Cancel this tool call",
            "  enter to submit | esc to cancel",
        )
        events = self.apply_screen(Viewport(100, rows))
        self.assertEqual(len(events), 1)
        self.assertIs(self.state.phase, Phase.BLOCKED)
        self.assertEqual(self.state.blocker.reason, "permission")
        moved = (*rows[:3], rows[3].replace("›", " "), rows[4].replace("   ", "  ›", 1), rows[5])
        self.assertEqual(self.apply_screen(Viewport(100, moved)), [])
        editor = Viewport(100, (
            *rows, "› Ask Codex to do anything", "  ← for agents · ? for shortcuts",
        ))
        self.assertEqual(self.apply_screen(editor), [])
        self.assertIs(self.state.phase, Phase.BLOCKED)
        self.assertEqual(self.apply_screen(editor), [])
        self.assertIs(self.state.phase, Phase.IDLE)

    def test_permissions_overlay_is_detected_without_a_hook(self):
        events = self.apply_screen(Viewport(100, (
            "› Use the browser fixture.",
            "  Would you like to grant these permissions?",
            "  Reason: Browser access",
            "› 1. Yes, grant these permissions for this turn",
            "  2. No, continue without permissions",
            "  Press enter to confirm or esc to cancel",
        )))
        self.assertEqual(len(events), 1)
        self.assertIs(self.state.phase, Phase.BLOCKED)

    def test_mcp_question_with_same_footer_is_not_a_permission(self):
        self.assertEqual(self.apply_screen(Viewport(100, (
            "  Field 1/1",
            "  Which tab should I use?",
            "  › 1. First",
            "    2. Second",
            "  enter to submit | esc to cancel",
        ))), [])
        self.assertIsNot(self.state.phase, Phase.BLOCKED)

    def test_one_editor_frame_between_modal_samples_does_not_realert(self):
        self.hook("approval", "UserPromptSubmit")
        self.hook("approval", "PermissionRequest")
        self.assertEqual(len(self.screen("approval", "approval")), 1)
        self.assertEqual(self.screen("completion", "startup"), [])
        self.assertIs(self.state.phase, Phase.BLOCKED)
        self.assertEqual(self.screen("approval", "approval"), [])
        self.assertIs(self.state.phase, Phase.BLOCKED)

    def test_untrusted_hooks_still_allow_quiet_editor_and_screen_only_turns(self):
        self.assertEqual(self.screen("no-active-hooks", "untrusted-hooks"), [])
        self.assertIs(self.state.phase, Phase.UNKNOWN)
        self.screen("no-active-hooks", "startup-untrusted")
        self.assertIs(self.state.phase, Phase.IDLE)
        self.assertEqual(len(self.screen("no-active-hooks", "completion-untrusted")), 1)
        self.assertTrue(self.state.needs_attention)
        self.assertEqual(self.screen("no-active-hooks", "completion-untrusted"), [])

        self.screen("cancelled", "working")
        self.assertTrue(self.state.turn_id.startswith("screen-"))
        completed = Viewport(100, (
            "› Start the cancellation fixture.", "• Fixture complete.",
            "  Worked for 2s • [time]", "› Ask Codex to do anything",
            "  ← for agents · ? for shortcuts",
        ))
        self.assertEqual(len(self.apply_screen(completed)), 1)
        self.assertIs(self.state.phase, Phase.IDLE)

    def test_auto_review_is_screen_only_work_and_never_a_human_blocker(self):
        path = SCRIPTS.parent / "tests/fixtures/agent-state/codex-auto-review.json"
        fixture = json.loads(path.read_text())
        active, completed = (Viewport(fixture["columns"], tuple(fixture["screens"][name]))
                             for name in ("reviewing", "completed"))
        self.assertEqual(self.apply_screen(active), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertFalse(self.state.needs_attention)
        self.assertEqual(len(self.apply_screen(completed)), 1)
        self.assertEqual(self.apply_screen(completed), [])
        self.assertIs(self.state.phase, Phase.IDLE)

    def test_hook_command_is_neutral_when_monitor_or_hook_context_is_missing(self):
        real_event = FIXTURE["completion"]["events"][-1]
        with tempfile.TemporaryDirectory(prefix="as-codex-", dir="/tmp") as root:
            env = {name: val for name, val in os.environ.items() if not name.startswith("TMUX_AGENT_")}
            full_env = dict(env, TMUX_AGENT_SOCKET=KEY.server.socket_path, TMUX_AGENT_PANE=KEY.pane_id,
                            TMUX_AGENT_TOKEN=KEY.token, TMUX_AGENT_SERVER_PID=str(KEY.server.pid),
                            TMUX_AGENT_SERVER_STARTED_AT=str(KEY.server.started_at),
                            TMUX_AGENT_CODEX_EMBEDDED="1")
            for payload, context in ((json.dumps(real_event), env), (json.dumps(real_event), full_env),
                                     ("bad JSON", full_env)):
                result = subprocess.run(
                    [sys.executable, "-B", str(SCRIPTS / "agent-state-cli.py"), "hook", "codex",
                     "--runtime-dir", root], input=payload, env=context, capture_output=True, text=True,
                    timeout=2,
                )
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_hook_config_prints_the_standalone_codex_entries(self):
        config = json.loads(subprocess.check_output(
            [sys.executable, "-B", str(SCRIPTS / "agent-state-cli.py"), "hook-config", "codex"],
            text=True, timeout=2,
        ))
        self.assertEqual(set(config["hooks"]),
                         {"SessionStart", "UserPromptSubmit", "PermissionRequest", "Stop", "Interrupt"})
        for entries in config["hooks"].values():
            self.assertTrue(entries[0]["hooks"][0]["command"].endswith("hook codex"))
