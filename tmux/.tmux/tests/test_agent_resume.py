"""Resume commands in tmux-resurrect snapshots."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from agent_resume.adapters.claude import ClaudeResume
from agent_resume.adapters.codex import CodexResume
from agent_resume.core import Conversation, rewrite_layout


CLAUDE_ID = "d14744c3-24e3-432b-8bf7-f70da6ca7db8"
CODEX_ID = "f84c67cb-dd20-4006-ba83-6598439d7dcc"


class AgentResumeTests(unittest.TestCase):
    def rewrite(self, rows, *, bindings=None, claude_records=None):
        snapshot = "\n".join(
            f"pane\twork\t0\t1\t:*\t{index}\tdev\t:/tmp\t1\t{foreground}\t:{command}"
            for index, (foreground, command) in enumerate(rows)
        ) + "\n"
        adapters = {
            "claude": ClaudeResume({("work", "0", str(index)): CLAUDE_ID
                                   for index in (claude_records or ())}),
            "codex": CodexResume(),
        }
        conversations = {("work", "0", str(index)): binding
                         for index, binding in (bindings or {}).items()}
        output = rewrite_layout(snapshot, adapters, conversations)
        self.assertTrue(output.endswith("\n"))
        return [line.split("\t")[-1][1:] for line in output.splitlines()]

    def test_claude_keeps_absolute_and_versioned_resume_support(self):
        commands = self.rewrite([
            ("2.1.332", "/opt/bin/claude --resume old"),
            ("2.1.332", "/opt/claude/versions/2.1.332"),
            ("claude", "claude"),
            ("claude", "/opt/bin/claude"),
            ("3.4.5", "/opt/tools/3.4.5"),
            ("vim", "vim notes.md"),
        ], bindings={2: Conversation("claude", CLAUDE_ID)}, claude_records={0, 1, 5})
        self.assertEqual(commands, [
            *([f"claude --resume {CLAUDE_ID}"] * 3), "claude --resume",
            "/opt/tools/3.4.5", "vim notes.md",
        ])

    def test_codex_uses_only_the_live_conversation_or_picker(self):
        commands = self.rewrite([
            ("codex", "/opt/bin/codex --no-daemon"),
            ("codex", "codex resume --last"),
            ("codex", "codex"),
            ("codex", "codex exec task"),
            ("codex", "codex --remote unix:/tmp/shared"),
            ("vim", "vim notes.md"),
        ], bindings={0: Conversation("codex", CODEX_ID),
                     2: Conversation("codex", "not an ID"),
                     5: Conversation("codex", CODEX_ID)})
        self.assertEqual(commands, [
            f"codex resume {CODEX_ID}", "codex resume", "codex resume",
            "codex exec task", "codex --remote unix:/tmp/shared", "vim notes.md",
        ])
