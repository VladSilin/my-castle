"""Deliver attention events through the local desktop or tmux."""

import platform
import subprocess
from typing import Callable, Optional

from ..ports import LaunchKey
from ..reducer import AttentionEvent, AttentionKind
from .tmux_adapter import TmuxAdapter


TITLE = "👾 Agent"
FRONTMOST = 'tell application "System Events" to get name of first process whose frontmost is true'
NOTIFICATION = """on run argv
  display notification (item 1 of argv) with title (item 2 of argv) sound name "Glass"
end run"""


def _output(*args: str) -> Optional[str]:
    try:
        result = subprocess.run(args, capture_output=True, text=True, errors="replace",
                                timeout=2, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result.stdout.strip() if result.returncode == 0 else None


class DesktopAttention:
    def __init__(self, tmux: TmuxAdapter, *, system: Optional[str] = None,
                 terminal_app: str = "ghostty", output: Callable = _output):
        self.tmux = tmux
        self.system = system or platform.system()
        self.terminal_app = terminal_app
        self.output = output

    def notify(self, launch: LaunchKey, event: AttentionEvent) -> None:
        server, pane_id = launch.server, launch.pane_id
        label = self.tmux.attention_label(server, pane_id)
        if not label:
            return
        suffix = "needs input" if event.kind == AttentionKind.BLOCKER else "is waiting"
        message = f"{label} {suffix}"
        if self.system == "Darwin":
            frontmost = self.output("osascript", "-e", FRONTMOST)
            if frontmost and frontmost.casefold() == self.terminal_app.casefold():
                return
            if self.output("osascript", "-e", NOTIFICATION, "--", message, TITLE) is not None:
                return
        elif self.system == "Linux" and self.output("notify-send", "--", TITLE, message) is not None:
            return
        self.tmux.display_attention(server, pane_id, suffix)
