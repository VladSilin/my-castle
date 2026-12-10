"""Translate saved local interactive Codex launches into resume commands."""

from agent_state.adapters.harnesses.codex import interactive_launch

from ..core import SavedPane


class CodexResume:
    def command(self, pane: SavedPane, conversation_id):
        if pane.executable != "codex" or not interactive_launch(pane.arguments):
            return None
        if any(arg == "--remote" or arg.startswith("--remote=")
               for arg in pane.arguments):
            return None
        if conversation_id:
            return ("codex", "resume", conversation_id)
        # Never substitute --last. Several panes can share one directory.
        return ("codex", "resume")
