"""Exercise delivery policy without sending local desktop notifications."""

from pathlib import Path
import sys
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
try:
    from agent_state.adapters.desktop_attention import DesktopAttention, FRONTMOST, NOTIFICATION, TITLE
    from agent_state.ports import LaunchKey, ServerInstance
    from agent_state.reducer import AttentionEvent, AttentionKind
finally:
    sys.path.pop(0)


SERVER = ServerInstance("/tmp/attention-test", 1, 2)
LAUNCH = LaunchKey(SERVER, "%3", "launch")
EVENT = AttentionEvent(AttentionKind.BLOCKER)


class DesktopAttentionTests(unittest.TestCase):
    def setUp(self):
        self.tmux = Mock()
        self.tmux.attention_label.return_value = 'A "quoted" name:1.2'
        self.output = Mock()

    def notify(self, system):
        DesktopAttention(self.tmux, system=system, output=self.output).notify(LAUNCH, EVENT)

    def test_macos_terminal_focus_suppresses_desktop_and_fallback(self):
        self.output.return_value = "Ghostty"
        self.notify("Darwin")
        self.output.assert_called_once_with("osascript", "-e", FRONTMOST)
        self.tmux.display_attention.assert_not_called()

    def test_macos_uses_the_existing_title_and_sound_with_literal_arguments(self):
        self.output.side_effect = ["Finder", ""]
        self.notify("Darwin")
        self.assertIn('sound name "Glass"', NOTIFICATION)
        self.assertEqual(self.output.call_args.args,
                         ("osascript", "-e", NOTIFICATION, "--", 'A "quoted" name:1.2 needs input', TITLE))
        self.tmux.display_attention.assert_not_called()

    def test_linux_uses_notify_send(self):
        self.output.return_value = ""
        self.notify("Linux")
        self.output.assert_called_once_with("notify-send", "--", TITLE, 'A "quoted" name:1.2 needs input')
        self.tmux.display_attention.assert_not_called()

    def test_failed_or_missing_desktop_delivery_uses_the_server_and_pane(self):
        for platform in ("Darwin", "Linux", "FreeBSD"):
            with self.subTest(platform=platform):
                self.output.return_value = None
                self.tmux.display_attention.reset_mock()
                self.notify(platform)
                self.tmux.display_attention.assert_called_once_with(SERVER, "%3", "needs input")

    def test_disappeared_pane_never_delivers_an_alert(self):
        self.tmux.attention_label.return_value = None
        self.notify("Linux")
        self.output.assert_not_called()
        self.tmux.display_attention.assert_not_called()
