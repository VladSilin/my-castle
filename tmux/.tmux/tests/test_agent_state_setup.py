"""Installation and diagnostics exercised through the CLI in temporary homes."""

import json
import os
from pathlib import Path
import shlex
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

CLI = [sys.executable, "-B", str(Path(__file__).resolve().parents[1] / "scripts/agent-state-cli.py")]
MARKER = "--managed-status-hook"


class SetupTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory(prefix="agent-setup-")
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name).resolve()
        self.bin = self.home / "bin"
        self.bin.mkdir()
        self.env = dict(os.environ, HOME=str(self.home), PATH=str(self.bin))
        for key in ("TMUX", "CODEX_HOME", "CLAUDE_CONFIG_DIR", "TMUX_AGENT_TOKEN"):
            self.env.pop(key, None)
        self.claude = self.home / ".claude/settings.json"
        self.codex = self.home / ".codex/hooks.json"

    def binary(self, name, version):
        path = self.bin / name
        path.write_text(f"#!/bin/sh\nprintf '%s\\n' '{version}'\n")
        path.chmod(0o700)

    def both(self):
        self.binary("claude", "2.1.332 (Claude Code)")
        self.binary("codex", "codex-cli 0.172.0")

    def run_cli(self, *args):
        return subprocess.run(CLI + list(args), env=self.env, text=True, capture_output=True, timeout=10)

    def config(self, path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=4) + "\n")

    def test_install_repeat_uninstall_preserves_symlink_modes_and_user_hooks(self):
        self.both()
        original = {
            "permissions": {"ask": ["Bash"]},
            "statusLine": {"type": "command", "command": "personal-status"},
            "hooks": {
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "keep-sudo-gate"}]}],
                "Stop": [{"hooks": [{"type": "command", "command": "personal-stop"}]}],
            },
        }
        target = self.home / "dotfiles/claude settings.json"
        self.config(target, original)
        target.chmod(0o640)
        self.claude.parent.mkdir()
        self.claude.symlink_to(target)
        codex_original = {"description": "personal", "hooks": {"Stop": [
            {"hooks": [{"type": "command", "command": "codex-personal-stop"}]},
        ]}}
        self.config(self.codex, codex_original)
        config_toml = self.codex.with_name("config.toml")
        config_toml.write_text('[features]\nhooks = true\n')

        skipped = self.run_cli("setup", "--harness", "claude")
        self.assertEqual(skipped.returncode, 0, skipped.stderr)
        self.assertIn("linked config", skipped.stdout)
        self.assertEqual(json.loads(target.read_text()), original)

        preview = self.run_cli("setup", "--dry-run", "--allow-linked-config")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("would install", preview.stdout)
        self.assertIn(str(target), preview.stdout)
        self.assertEqual(json.loads(target.read_text()), original)
        self.assertEqual(json.loads(self.codex.read_text()), codex_original)

        installed = self.run_cli("setup", "--allow-linked-config")
        self.assertEqual(installed.returncode, 0, (installed.stdout, installed.stderr))
        self.assertTrue(self.claude.is_symlink())
        self.assertEqual(self.claude.resolve(), target)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)
        claude_after, codex_after = target.read_bytes(), self.codex.read_bytes()
        for name, contents in (("claude", claude_after), ("codex", codex_after)):
            self.assertIn(f"hook {name} {MARKER}".encode(), contents)
        claude_stop = json.loads(claude_after)["hooks"]["Stop"]
        self.assertEqual(claude_stop[0], original["hooks"]["Stop"][0])
        command = claude_stop[1]["hooks"][0]["command"]
        invoked = subprocess.run(shlex.split(command), env=self.env, input="{}", text=True,
                                 capture_output=True, timeout=5)
        self.assertEqual((invoked.returncode, invoked.stdout, invoked.stderr), (0, "", ""))
        inodes = target.stat().st_ino, self.codex.stat().st_ino
        again = self.run_cli("setup", "--allow-linked-config")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("up to date", again.stdout)
        self.assertEqual((target.read_bytes(), self.codex.read_bytes()), (claude_after, codex_after))
        self.assertEqual((target.stat().st_ino, self.codex.stat().st_ino), inodes)

        remove = self.run_cli("setup", "uninstall", "--allow-linked-config")
        self.assertEqual(remove.returncode, 0, remove.stderr)
        self.assertTrue(self.claude.is_symlink())
        self.assertEqual(json.loads(target.read_text()), original)
        self.assertEqual(json.loads(self.codex.read_text()), codex_original)
        self.assertEqual(config_toml.read_text(), '[features]\nhooks = true\n')
        self.assertEqual(self.run_cli("setup", "uninstall").returncode, 0)

    def test_default_setup_leaves_a_stowed_config_directory_untouched(self):
        self.both()
        directory = self.home / "dotfiles/claude"
        target = directory / "settings.json"
        self.config(target, {"statusLine": {"type": "command", "command": "keep-me"}})
        before = target.read_bytes()
        self.claude.parent.symlink_to(directory, target_is_directory=True)
        setup = self.run_cli("setup")
        self.assertEqual(setup.returncode, 0, setup.stderr)
        self.assertIn("claude: skipped (linked config", setup.stdout)
        self.assertEqual(target.read_bytes(), before)
        self.assertIn(MARKER, self.codex.read_text())
        doctor = self.run_cli("doctor", "--harness", "claude")
        self.assertIn("linked config", doctor.stdout)
        self.assertIn("screen", doctor.stdout.lower())

    def test_bundled_claude_hooks_are_recognized_and_neutral_without_tmux(self):
        self.binary("claude", "2.1.332 (Claude Code)")
        repo_settings = Path(__file__).resolve().parents[3] / "claude/.claude/settings.json"
        hooks = json.loads(repo_settings.read_text())["hooks"]
        self.config(self.claude, {"hooks": hooks})
        diagnosis = self.run_cli("doctor", "--harness", "claude")
        self.assertIn("hooks: 7 managed entries", diagnosis.stdout)
        commands = [hook["command"] for groups in hooks.values() for group in groups
                    for hook in group["hooks"] if f"hook claude {MARKER}" in hook.get("command", "")]
        self.assertEqual(len(commands), 7)
        for command in commands:
            result = subprocess.run(["/bin/sh", "-c", command], env=self.env,
                                    input="{}", text=True, capture_output=True, timeout=5)
            self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))

    def test_preview_does_not_create_config_homes_and_missing_binary_does_not_block_other(self):
        self.binary("codex", "codex-cli 0.172.0")
        preview = self.run_cli("setup", "--dry-run")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertIn("claude: skipped", preview.stdout)
        self.assertFalse(self.claude.parent.exists())
        self.assertFalse(self.codex.parent.exists())

        ok = self.run_cli("setup")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertFalse(self.claude.parent.exists())
        self.assertTrue(self.codex.is_file())
        self.assertEqual(stat.S_IMODE(self.codex.stat().st_mode), 0o600)

        (self.bin / "codex").unlink()
        self.assertEqual(self.run_cli("setup", "uninstall").returncode, 0)
        self.assertNotIn(MARKER, self.codex.read_text())

    def test_broken_json_is_reported_and_other_harness_still_installs(self):
        self.both()
        self.claude.parent.mkdir()
        self.claude.write_text('{"permissions":')
        result = self.run_cli("setup")
        self.assertEqual(result.returncode, 1)
        self.assertIn("Claude", result.stderr)
        self.assertEqual(self.claude.read_text(), '{"permissions":')
        self.assertIn(MARKER, self.codex.read_text())
        self.assertFalse(any(path.name.startswith(".settings.json.") for path in self.claude.parent.iterdir()))

    def test_uninstall_leaves_unmanaged_command_in_same_group_and_future_metadata(self):
        self.both()
        self.assertEqual(self.run_cli("setup", "--harness", "claude").returncode, 0)
        data = json.loads(self.claude.read_text())
        data["hooks"]["PermissionRequest"][0]["hooks"].append({
            "type": "command", "command": "something --managed-status-hook",
        })
        data["hooks"]["PermissionRequest"][0]["extra"] = "preserve me"
        self.config(self.claude, data)
        self.assertEqual(self.run_cli("setup", "uninstall", "--harness", "claude").returncode, 0)
        self.assertEqual(json.loads(self.claude.read_text())["hooks"], {"PermissionRequest": [{
            "hooks": [{"type": "command", "command": "something --managed-status-hook"}],
            "extra": "preserve me",
        }]})
        self.assertFalse(self.codex.exists())

    def test_doctor_reports_versions_config_overrides_and_coded_trust_caveat_read_only(self):
        self.both()
        self.env.update(
            CLAUDE_CONFIG_DIR=str(self.home / "claude profile"),
            CODEX_HOME=str(self.home / "codex profile"),
        )
        claude = self.home / "claude profile/settings.json"
        codex = self.home / "codex profile/hooks.json"
        self.config(claude, {"disableAllHooks": True})

        initial = self.run_cli("doctor")
        self.assertEqual(initial.returncode, 0, initial.stderr)
        self.assertIn("2.1.332", initial.stdout)
        self.assertIn("0.172.0", initial.stdout)
        self.assertIn("not configured", initial.stdout)
        self.assertIn("monitor: no tmux socket", initial.stdout)
        self.assertFalse(codex.parent.exists())

        self.assertEqual(self.run_cli("setup").returncode, 0)
        before = (claude.read_bytes(), codex.read_bytes())
        doctor = self.run_cli("doctor", "--socket", str(self.home / "absent"))
        self.assertEqual(doctor.returncode, 0, doctor.stderr)
        self.assertIn("disableAllHooks", doctor.stdout)
        self.assertIn("trust", doctor.stdout)
        self.assertIn("/hooks", doctor.stdout)
        self.assertIn("--no-daemon", doctor.stdout)
        self.assertIn("screen", doctor.stdout.lower())
        self.assertIn("Sentinel", doctor.stdout)
        self.assertIn("monitor: unavailable", doctor.stdout)
        self.assertEqual((claude.read_bytes(), codex.read_bytes()), before)
        self.assertFalse(self.claude.exists())
        self.assertFalse(self.codex.exists())
