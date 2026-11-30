"""Run with: python3 -B -m unittest discover -s tmux/.tmux/tests"""

import importlib.util
from pathlib import Path
import subprocess
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location(
    "clipboard_edit", Path(__file__).parents[1] / "scripts" / "clipboard-edit.py")
opener = importlib.util.module_from_spec(spec)
spec.loader.exec_module(opener)


class ErrorExperienceTests(unittest.TestCase):
    def run_failure(self, reference="", failure=None):
        with patch.object(opener.sys, "argv", ["clipboard-edit.py", "%22"]), \
             patch.object(opener, "output", side_effect=["/tmp", "$1"]), \
             patch.object(opener, "clipboard", return_value=reference, side_effect=failure), \
             patch.object(opener.subprocess, "run") as run:
            self.assertEqual(opener.main(), 0)
        args = run.call_args.args[0]
        self.assertEqual(args[:-1], ["tmux", "display-message", "-l", "-d", "7000", "-t", "%22", "--"])
        self.assertEqual(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["stdout"], subprocess.DEVNULL)
        return args[-1]

    def test_empty_clipboard_stays_in_current_pane(self):
        self.assertIn("Copy a single file path", self.run_failure())

    def test_invalid_reference_shows_actionable_message(self):
        self.assertIn("local file path", self.run_failure("https://example.com/a.py"))

    def test_missing_file_stays_in_current_pane(self):
        with patch.object(opener, "resolve_file", side_effect=ValueError("File not found: missing.py")):
            self.assertIn("File not found: missing.py", self.run_failure("missing.py"))

    def test_clipboard_command_failure_shows_reason(self):
        failure = subprocess.CalledProcessError(1, ["pbpaste"], stderr="clipboard unavailable\n")
        self.assertIn("Couldn't read the clipboard: clipboard unavailable",
                      self.run_failure(failure=failure))

    def test_subprocess_errors_are_captured(self):
        with patch.object(opener.subprocess, "check_output", return_value="path\n") as command:
            self.assertEqual(opener.output("pbpaste"), "path")
        self.assertEqual(command.call_args.kwargs["stderr"], subprocess.PIPE)


if __name__ == "__main__":
    unittest.main()
