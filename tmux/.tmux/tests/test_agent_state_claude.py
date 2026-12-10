"""Replay Claude Code hooks and terminal evidence recorded on 2.1.332."""

from dataclasses import asdict
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from agent_state.adapters.harnesses.claude import ClaudeScreenClassifier, hook_config, translate_hook
    from agent_state.ports import LaunchKey, LaunchRegistration, ProbeRequest, ServerInstance, Viewport
    from agent_state.reducer import ObservationKind as Kind, Phase, Snapshot, reduce
finally:
    sys.path.pop(0)


FIXTURES = Path(__file__).parent / "fixtures/agent-state"
FIXTURE = json.loads((FIXTURES / "claude.json").read_text())["scenarios"]
KEY = LaunchKey(ServerInstance("/tmp/test-tmux", 123, 456), "%1", "current")
LAUNCH = LaunchRegistration(KEY, "claude", 321, "started", "/dev/tty")


class ClaudeTests(unittest.TestCase):
    def setUp(self):
        self.state = Snapshot()
        self.classifier = ClaudeScreenClassifier()

    def hook(self, scenario, event, *, last=False):
        candidates = [item for item in FIXTURE[scenario]["events"] if item["hook_event_name"] == event]
        message = translate_hook(KEY, candidates[-1] if last else candidates[0])
        self.assertIsNotNone(message)
        if message.observation is not None:
            self.state, attention = reduce(self.state, message.observation)
            self.assertEqual(attention, ())
        return message

    def screen(self, scenario, name):
        return self.apply_view(Viewport(100, tuple(FIXTURE[scenario]["screens"][name])))

    def apply_view(self, view):
        attention = []
        for observation in self.classifier(ProbeRequest(LAUNCH, self.state), view):
            self.state, events = reduce(self.state, observation)
            attention.extend(events)
        return attention

    def test_independent_callbacks_share_the_turn_via_session_scoped_probe_hints(self):
        first = self.hook("completion", "SessionStart")
        self.assertTrue(first.bind_session)
        self.screen("completion", "startup")
        start = self.hook("completion", "UserPromptSubmit")
        self.assertTrue(start.observation.turn_id.startswith("claude-"))
        self.assertIs(start.observation.kind, Kind.TURN_STARTED)
        stop = self.hook("completion", "Stop")
        self.assertTrue(stop.reconcile)
        self.assertEqual(stop.session_id, start.session_id)
        self.assertIsNone(stop.observation)
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertEqual(len(self.screen("completion", "completion")), 1)
        self.assertEqual(self.state.turn_id, start.observation.turn_id)
        self.assertEqual(self.screen("completion", "completion"), [])

    def test_session_rebind_and_background_notifications(self):
        start = FIXTURE["completion"]["events"][0]
        for source in ("resume", "clear", "fork"):
            with self.subTest(source=source):
                message = translate_hook(KEY, dict(start, source=source, session_id="another"))
                self.assertTrue(message.bind_session)
                self.assertEqual(message.session_id, "another")
        self.assertIsNone(translate_hook(KEY, dict(start, source="compact")))
        self.assertIsNone(translate_hook(KEY, dict(start, agent_id="child")))
        self.assertIsNone(translate_hook(KEY, dict(start, hook_event_name="SubagentStop")))
        self.assertIsNone(translate_hook(
            KEY, dict(start, hook_event_name="Notification", notification_type="idle_prompt"),
        ))
        stop = dict(start, hook_event_name="Stop", background_tasks=[{"status": "running"}])
        message = translate_hook(KEY, stop)
        self.assertTrue(message.reconcile)
        self.assertIsNone(message.observation)
        self.assertNotIn("background_tasks", asdict(message))

    def test_escape_restores_draft_without_completing_the_turn(self):
        self.hook("cancelled", "UserPromptSubmit")
        self.assertEqual(self.screen("cancelled", "working"), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertEqual(self.screen("cancelled", "cancelled"), [])
        self.assertEqual(self.state.outcome.value, "cancelled")
        self.assertIs(self.state.phase, Phase.IDLE)
        self.hook("completion", "Stop")
        self.screen("cancelled", "cancelled")
        self.assertFalse(self.state.needs_attention)

    def test_continuation_and_stop_failure_use_evidence_for_current_turn_only(self):
        self.screen("completion", "startup")
        self.hook("continuation", "UserPromptSubmit")
        self.hook("continuation", "Stop")
        self.assertEqual(self.screen("continuation", "continuing"), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.hook("continuation", "Stop", last=True)
        self.assertEqual(len(self.screen("continuation", "continued-completion")), 1)

        self.hook("error", "UserPromptSubmit")
        self.assertEqual(self.screen("continuation", "continued-completion"), [])
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertTrue(self.hook("error", "StopFailure").reconcile)
        self.assertEqual(self.screen("error", "api-error"), [])
        self.assertEqual(self.state.outcome.value, "failed")
        self.assertFalse(self.state.needs_attention)

    def test_permission_requires_a_rendered_prompt_and_escape_ends_quietly(self):
        self.hook("approval", "UserPromptSubmit")
        self.assertTrue(self.hook("approval", "PermissionRequest").reconcile)
        self.assertIs(self.state.phase, Phase.WORKING)
        self.assertEqual(len(self.screen("approval", "approval")), 1)
        self.assertEqual(self.state.blocker.reason, "permission")
        self.assertEqual(self.screen("approval", "approval"), [])
        self.assertEqual(self.screen("approval", "approval-dismissed"), [])
        self.assertEqual(self.state.outcome.value, "cancelled")
        self.assertFalse(self.state.needs_attention)

    def test_no_hook_initial_completion_is_quiet_but_observed_work_is_tracked(self):
        self.assertEqual(self.screen("no-active-hooks", "completion-no-hooks"), [])
        self.assertIs(self.state.phase, Phase.IDLE)
        self.assertFalse(self.state.needs_attention)
        self.screen("cancelled", "working")
        self.assertTrue(self.state.turn_id.startswith("screen-"))
        self.assertEqual(self.screen("cancelled", "cancelled"), [])
        self.assertEqual(self.state.outcome.value, "cancelled")

    def test_fast_unhooked_turns_complete_once_even_if_working_was_never_visible(self):
        editor = ("─" * 100, "❯", "─" * 100, "  👾 fixture", "  ? for shortcuts")
        first = ("❯ Quick fixture prompt", "⏺ First answer.", "✻ Worked for 0s · done 4:34 PM")
        second = ("❯ Quick fixture prompt", "⏺ Second answer.", "✻ Worked for 0s · done 4:34 PM")

        def view(transcript=(), *, columns=100):
            return Viewport(columns, transcript + ("",) * (12 - len(transcript)) + editor)

        self.assertEqual(self.apply_view(view()), [])
        self.assertEqual(len(self.apply_view(view(first))), 1)
        self.assertTrue(self.state.unseen_completion)
        self.assertEqual(self.apply_view(view(first)), [])
        self.assertEqual(len(self.apply_view(view(first + second))), 1)
        self.assertEqual(self.apply_view(view(first)), [])
        self.assertEqual(self.apply_view(view(first + second)), [])
        self.assertEqual(self.apply_view(view(first + second, columns=110)), [])
        third = ("❯ Another prompt", "⏺ Third answer.", "✻ Worked for 0s · done 4:35 PM")
        taller = view(first + second + third, columns=110)
        self.assertEqual(self.apply_view(Viewport(taller.columns, taller.rows + ("",))), [])

    def test_question_and_plan_dialogs_are_distinct_blockers_from_real_viewports(self):
        fixture = json.loads((FIXTURES / "claude-dialogs.json").read_text())
        for reason, rows in fixture["screens"].items():
            with self.subTest(reason=reason):
                self.state = Snapshot()
                self.classifier = ClaudeScreenClassifier()
                self.hook("completion", "UserPromptSubmit")
                view = Viewport(fixture["columns"], tuple(rows))
                self.assertEqual(len(self.apply_view(view)), 1)
                self.assertIs(self.state.phase, Phase.BLOCKED)
                self.assertEqual(self.state.blocker.reason, reason)
                self.assertEqual(self.apply_view(view), [])

    def test_declining_a_question_or_plan_quietly_settles_the_current_turn(self):
        shadow = json.loads((FIXTURES / "claude-shadow.json").read_text())
        dialogs = json.loads((FIXTURES / "claude-dialogs.json").read_text())
        for reason in ("question", "plan"):
            with self.subTest(reason=reason):
                self.state = Snapshot()
                self.classifier = ClaudeScreenClassifier()
                self.hook("completion", "UserPromptSubmit")
                self.assertEqual(len(self.apply_view(Viewport(100, tuple(dialogs["screens"][reason])))), 1)
                rows = tuple(shadow["screens"][reason])
                # The synthetic fixture prompts differed between the two capture runs.
                rows = tuple(row.replace("Open the ", "Run the ") for row in rows)
                self.assertEqual(self.apply_view(Viewport(100, rows)), [])
                self.assertIs(self.state.phase, Phase.IDLE)
                self.assertFalse(self.state.needs_attention)

    def test_clear_screen_does_not_create_an_unseen_agent_turn(self):
        fixture = json.loads((FIXTURES / "claude-shadow.json").read_text())
        rows = tuple(row.replace("manual mode on", "manual mode on · esc to interrupt")
                     for row in fixture["screens"]["session"])
        self.assertEqual(self.apply_view(Viewport(100, rows)), [])
        self.assertIs(self.state.phase, Phase.IDLE)
        self.assertIsNone(self.state.turn_id)

    def test_hook_config_does_not_take_tool_decisions_and_reporter_is_silent(self):
        events = {"SessionStart", "UserPromptSubmit", "PermissionRequest", "Stop",
                  "StopFailure", "SessionEnd", "PreToolUse"}
        self.assertEqual(events, set(hook_config("my-reporter")["hooks"]))
        payload = dict(FIXTURE["error"]["events"][-1], error_details="private text")
        self.assertNotIn("private text", repr(asdict(translate_hook(KEY, payload))))
        with tempfile.TemporaryDirectory(prefix="as-claude-", dir="/tmp") as root:
            env = dict(os.environ, TMUX_AGENT_SOCKET=KEY.server.socket_path, TMUX_AGENT_PANE=KEY.pane_id,
                       TMUX_AGENT_TOKEN=KEY.token, TMUX_AGENT_SERVER_PID=str(KEY.server.pid),
                       TMUX_AGENT_SERVER_STARTED_AT=str(KEY.server.started_at))
            result = subprocess.run(
                [sys.executable, "-B", str(SCRIPTS / "agent-state-cli.py"), "hook", "claude",
                 "--runtime-dir", root], input=json.dumps(payload), env=env, text=True,
                capture_output=True, timeout=2,
            )
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
