"""Viewport trust and capture failure tests without a tmux server."""

from dataclasses import asdict, replace
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
try:
    from agent_state.adapters.screen_probe import ScreenProbe
    from agent_state.adapters.tmux_adapter import TmuxAdapter, _encode
    from agent_state.ports import LaunchKey, LaunchRegistration, ProbeRequest, ServerInstance, Viewport
    from agent_state.reducer import Observation, ObservationKind, Snapshot
finally:
    sys.path.pop(0)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.tmux = TmuxAdapter("/tmp/test-tmux", process_starts=lambda pids: {1234: "started"})
        server = ServerInstance(self.tmux.socket_path, 123, 456)
        self.key = LaunchKey(server, "%1", "current")
        self.launch = LaunchRegistration(self.key, "codex", 1234, "started", "/dev/tty1")

    def pane_fields(self, *, width="80", height="2", mode="0", dead="0", token=None):
        launch = replace(self.launch, key=replace(self.key, token=token)) if token else self.launch
        return "\t".join((
            "123", "456", "$0", "0", "%1", "/dev/tty1", dead,
            _encode(asdict(launch)), "", "", width, height, mode,
        )) + "\n"

    def capture_with_responses(self, *responses):
        with patch.object(self.tmux, "_run", side_effect=responses) as command:
            viewport = self.tmux.capture_viewport(self.key)
        return viewport, command

    def test_captures_only_visible_rows_on_registered_pane(self):
        meta = self.pane_fields()
        view, command = self.capture_with_responses(meta, "output\n\n", meta)
        self.assertEqual(view, Viewport(80, ("output", "")))
        command.assert_any_call("capture-pane", "-p", "-t", "%1", timeout=0.2)

    def test_missing_dead_or_copy_mode_pane_skips_capture(self):
        for response in (None, self.pane_fields(dead="1"), self.pane_fields(mode="1")):
            with self.subTest(response=response):
                view, command = self.capture_with_responses(response)
                self.assertIsNone(view)
                self.assertEqual(command.call_count, 1)

    def test_empty_or_failed_sample_is_inconclusive(self):
        for output in (None, "\n \n", "one incomplete row\n"):
            with self.subTest(output=output):
                view, _ = self.capture_with_responses(self.pane_fields(), output, self.pane_fields())
                self.assertIsNone(view)

    def test_resize_mode_change_and_pane_reuse_invalidate_capture(self):
        for after in (self.pane_fields(width="81"), self.pane_fields(height="3"),
                      self.pane_fields(mode="1"), self.pane_fields(token="next"), None):
            with self.subTest(after=after):
                view, _ = self.capture_with_responses(self.pane_fields(), "output\n\n", after)
                self.assertIsNone(view)

    def test_lost_owner_is_inconclusive(self):
        self.tmux.process_starts = lambda pids: {}
        view, _ = self.capture_with_responses(self.pane_fields(), "output\n\n", self.pane_fields())
        self.assertIsNone(view)

    def test_capture_timeout_is_bounded_and_uses_explicit_socket(self):
        def run(args, **kwargs):
            self.assertEqual(args[:3], ["tmux", "-S", os.path.realpath("/tmp/test-tmux")])
            self.assertEqual(kwargs["timeout"], 0.2)
            if args[3] == "capture-pane":
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return subprocess.CompletedProcess(args, 0, self.pane_fields(), "")

        with patch("agent_state.adapters.tmux_adapter.subprocess.run", side_effect=run):
            self.assertIsNone(self.tmux.capture_viewport(self.key))

    def test_shared_probe_passes_the_same_revision_and_viewport_to_classifier(self):
        request = ProbeRequest(self.launch, Snapshot(revision=12))
        view = Viewport(80, ("output", ""))
        expected = (Observation(ObservationKind.EDITOR_OBSERVED),)
        classify = Mock(return_value=expected)
        with patch.object(self.tmux, "capture_viewport", return_value=view) as capture:
            self.assertEqual(ScreenProbe(self.tmux.capture_viewport, classify).sample(request), expected)
        capture.assert_called_once_with(self.key)
        classify.assert_called_once_with(request, view)

    def test_shared_probe_reports_inconclusive_if_capture_or_classifier_has_no_evidence(self):
        request = ProbeRequest(self.launch, Snapshot())
        for view in (None, Viewport(80, ("output", ""))):
            probe = ScreenProbe(lambda _: view, lambda *_: ())
            self.assertEqual(probe.sample(request), (Observation(ObservationKind.EVIDENCE_INCONCLUSIVE),))
