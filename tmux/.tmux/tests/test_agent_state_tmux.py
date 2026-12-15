"""Set AGENT_STATE_TEST_TMUX=1 to run tests using disposable tmux servers."""

from dataclasses import asdict, replace
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import pty
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
try:
    from agent_state.adapters.desktop_attention import DesktopAttention
    from agent_state.adapters.harnesses import claude, codex
    from agent_state.adapters.local_runtime import acquire_lock
    from agent_state.adapters.tmux_adapter import TmuxAdapter
    from agent_state.adapters.unix_ingress import endpoint_for
    from agent_state.ports import ObservationEnvelope, PublishedStatus
    from agent_state.reducer import AttentionEvent, AttentionKind, Observation, ObservationKind, Phase
finally:
    sys.path.pop(0)


CLI = [sys.executable, "-B", str(SCRIPTS / "agent-state-cli.py")]
NAV = [sys.executable, "-B", str(SCRIPTS / "agent-navigation.py")]
FIXTURES = Path(__file__).with_name("fixtures") / "agent-state"
SHELL_RC = SCRIPTS.parents[2] / "shell" / ".zshrc"


class LaunchTests(unittest.TestCase):
    def test_harness_arguments_distinguish_modes_from_option_values_and_prompts(self):
        cases = (
            (claude, ["--resume", "auth"], True),
            (claude, ["--model", "mcp", "explain this"], True),
            (claude, ["--", "mcp"], True),
            (claude, ["--system-prompt=--print"], True),
            (claude, ["--settings", "options.json", "mcp", "list"], False),
            (claude, ["hello", "--print"], False),
            (claude, ["-cp", "hello"], False),
            (claude, ["-rprevious"], True),
            (claude, ["--resume", "--help"], False),
            (codex, ["--model", "review", "resume", "--last"], True),
            (codex, ["--", "review"], True),
            (codex, ["write a report", "review"], True),
            (codex, ["--profile", "personal", "exec", "resume"], False),
            (codex, ["-c", "model=example", "review"], False),
            (codex, ["fork", "--help"], False),
        )
        for adapter, argv, expected in cases:
            with self.subTest(harness=adapter.__name__, argv=argv):
                self.assertEqual(adapter.interactive_launch(argv), expected)

    def test_outside_tmux_preserves_arguments_and_exit_status(self):
        env = dict(os.environ)
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        result = subprocess.run(
            CLI + ["launch", "codex", "--", sys.executable, "-c",
                   "import sys; print(sys.argv[1]); sys.exit(37)", "two words; # no shell"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual(result.stdout.strip(), "two words; # no shell")


@unittest.skipUnless(os.environ.get("AGENT_STATE_TEST_TMUX") == "1" and shutil.which("tmux"),
                     "set AGENT_STATE_TEST_TMUX=1 to start disposable servers")
class TmuxAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="as-", dir="/tmp")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.time = 1000.0
        self.socket, self.tmux, self.pane = self.start_server("test,socket")

    def command(self, socket, *args, check=True):
        return subprocess.run(["tmux", "-S", str(socket), *args],
                              capture_output=True, text=True, timeout=5, check=check)

    def start_server(self, name):
        socket = self.root / name
        result = self.command(socket, "-f", "/dev/null", "new-session", "-d", "-P",
                              "-F", "#{pane_id}", "-s", "main", "/bin/sh")
        self.addCleanup(self.command, socket, "kill-server", check=False)
        return socket, TmuxAdapter(str(socket), clock=lambda: self.time, lease_seconds=5), result.stdout.strip()

    def clean_notification_service(self, socket, server):
        self.command(socket, "kill-server", check=False)
        endpoint = endpoint_for(server)
        worker = endpoint.with_suffix(".worker.lock")
        if worker.exists():
            with worker.open("rb") as lock:
                self.assertTrue(acquire_lock(lock.fileno(), timeout=5))
        for suffix in (".worker.lock", ".control.lock"):
            endpoint.with_suffix(suffix).unlink(missing_ok=True)

    def send(self, socket, pane, argv):
        self.command(socket, "send-keys", "-t", pane, "-l", shlex.join(argv))
        self.command(socket, "send-keys", "-t", pane, "Enter")

    def wait_for(self, callback, *, pane=None):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            value = callback()
            if value:
                return value
            time.sleep(0.025)
        if pane:
            self.fail(self.command(self.socket, "capture-pane", "-p", "-S", "-40", "-t", pane).stdout)
        self.fail("timed out waiting for the test pane")

    def launch(self, socket, tmux, pane, harness):
        self.send(socket, pane, CLI + ["launch", harness, "--", "sleep", "30"])
        return self.wait_for(lambda: next(
            (launch for launch in tmux.list_live() if launch.key.pane_id == pane
             and launch.harness == harness), None,
        ))

    def fake_agent(self, socket, tmux, pane, harness):
        argv = CLI + ["launch", harness, "--", sys.executable, "-B", str(FIXTURES / "fake_agent.py"),
                      CLI[-1], self.temp.name]
        self.send(socket, pane, argv)
        return self.wait_for(lambda: next(
            (launch for launch in tmux.list_live() if launch.key.pane_id == pane
             and launch.harness == harness), None,
        ))

    def start_recording_monitor(self, socket, log):
        args = [sys.executable, "-B", str(FIXTURES / "recording_monitor.py"), CLI[-1],
                str(socket), self.temp.name, str(log)]
        return self.start_process(args)

    def start_process(self, args, **stdio):
        proc = subprocess.Popen(args, **stdio)

        def reap():
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)

        self.addCleanup(reap)
        return proc

    def attach(self, socket, session, *, capture_terminal=False):
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        env = dict(os.environ, TERM="xterm-256color")
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        try:
            process = self.start_process(
                ["tmux", "-S", str(socket), "attach-session", "-t", session],
                stdin=slave, stdout=slave, stderr=slave, env=env,
            )
            if capture_terminal:
                os.set_blocking(master, False)
                return process, master
            return process
        finally:
            os.close(slave)

    def inventory(self, socket):
        result = subprocess.run(CLI + ["inventory", "--socket", str(socket)],
                                capture_output=True, text=True, check=True, timeout=5)
        return json.loads(result.stdout)

    def recorded(self, log, kind):
        if not log.exists():
            return []
        return [record for line in log.read_text().splitlines()
                if (record := json.loads(line))["kind"] == kind]

    def report(self, socket, pane, log, kind, turn, **extra):
        before = len(self.recorded(log, "submitted"))
        observation = json.dumps({"kind": kind, "turn_id": turn, **extra})
        self.command(socket, "send-keys", "-t", pane, "-l", observation)
        self.command(socket, "send-keys", "-t", pane, "Enter")
        self.wait_for(lambda: len(self.recorded(log, "submitted")) > before)

    def wait_for_generation(self, socket, previous=None):
        def generation_changed():
            rows = self.inventory(socket)
            if rows:
                generation = rows[0]["status"]["generation"]
                if generation and generation != previous:
                    return generation
            return None

        return self.wait_for(generation_changed)

    def test_resurrect_save_uses_the_current_codex_conversation_on_its_socket(self):
        launch = self.launch(self.socket, self.tmux, self.pane, "codex")
        self.start_recording_monitor(self.socket, self.root / "monitor.jsonl")
        self.wait_for_generation(self.socket)
        key = launch.key
        env = dict(
            os.environ, TMUX_AGENT_CODEX_EMBEDDED="1", TMUX_AGENT_TOKEN=key.token,
            TMUX_AGENT_PANE=key.pane_id, TMUX_AGENT_SOCKET=key.server.socket_path,
            TMUX_AGENT_SERVER_PID=str(key.server.pid),
            TMUX_AGENT_SERVER_STARTED_AT=str(key.server.started_at),
        )
        session = "f84c67cb-dd20-4006-ba83-6598439d7dcc"
        subprocess.run(CLI + ["hook", "codex", "--runtime-dir", self.temp.name],
                       input=json.dumps({"hook_event_name": "SessionStart",
                                         "source": "startup", "session_id": session}),
                       env=env, text=True, check=True, timeout=5)
        self.wait_for(lambda: self.inventory(self.socket)[0]["status"]["conversation_id"] == session)
        snapshot = self.root / "resurrect"
        snapshot.write_text("pane\tmain\t0\t1\t:*\t0\ttest\t:/tmp\t1\tcodex\t:/opt/bin/codex\n")
        option = "@resurrect-hook-post-save-layout"
        launcher = shlex.join((sys.executable, "-B", str(SCRIPTS / "save-agent-sessions.py")))
        self.command(self.socket, "set-option", "-gF", option, launcher + " --socket #{q:socket_path}")
        hook = self.command(self.socket, "show-options", "-gv", option).stdout.strip()
        self.command(self.socket, "run-shell", hook + " " + shlex.quote(str(snapshot)))
        self.assertEqual(snapshot.read_text().split("\t")[-1], f":codex resume {session}\n")

    def install_shell_launch_fixture(self, *, configure_codex=True):
        if not shutil.which("zsh") or not Path("/usr/bin/python3").exists():
            self.skipTest("the launch wrappers require zsh and /usr/bin/python3")
        bin_dir = self.root / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        (self.root / ".tmux").symlink_to(SCRIPTS.parent, target_is_directory=True)
        # Load the exact production .zshrc source line without workstation startup.
        source = next(line for line in SHELL_RC.read_text().splitlines()
                      if line.startswith("source ") and "agent-launch.zsh" in line)
        dotfiles = self.root / "dotfiles"
        dotfiles.mkdir()
        wrapper_dir = dotfiles / ".zsh"
        wrapper_dir.mkdir()
        shutil.copyfile(SHELL_RC.parent / ".zsh/agent-launch.zsh", wrapper_dir / "agent-launch.zsh")
        if configure_codex:
            (wrapper_dir / "agent-launch.local.zsh").write_text(
                'CODEX_PREFLIGHT_HELPER="$HOME/.local/bin/fixture-preflight.py"\n'
                'CODEX_DEFAULT_MODEL=fixture-default\n'
                'CODEX_LAUNCH_ARGS=(--no-alt-screen)\n'
            )
        (dotfiles / ".zshrc").write_text(
            'unset HISTFILE; SAVEHIST=0\n'
            'export PATH="$HOME/.local/bin:$PATH"\n'
            '[[ $(whence -p claude) == "$HOME/.local/bin/claude" && '
            '$(whence -p codex) == "$HOME/.local/bin/codex" ]] || exit 99\n'
            + source + "\n"
        )
        (self.root / ".zshrc").symlink_to(dotfiles / ".zshrc")
        preflight = bin_dir / "fixture-preflight.py"
        preflight.write_text(
            "import os, pathlib, sys\n"
            "with (pathlib.Path.home() / 'preflight').open('a') as log:\n"
            "    print(*sys.argv[1:], file=log)\n"
            "sys.exit(int(os.environ.get('TEST_PREFLIGHT_EXIT', 0)))\n"
        )
        for harness in ("claude", "codex", "cursor-agent"):
            binary = bin_dir / harness
            binary.write_text(
                f"#!{sys.executable}\n"
                "import json, os, pathlib, sys, time\n"
                "if sys.argv[1:] == ['--help']:\n"
                "    if not os.environ.get('TEST_OLD_CODEX'):\n"
                "        print('      --no-daemon')\n"
                "    sys.exit(0)\n"
                "with (pathlib.Path.home() / 'calls').open('a') as log:\n"
                "    print(json.dumps({'name': pathlib.Path(sys.argv[0]).name, "
                "'args': sys.argv[1:], 'cwd': os.getcwd(), "
                "'token': os.environ.get('TMUX_AGENT_TOKEN')}), file=log)\n"
                "if os.environ.get('TEST_HOLD') == '1':\n"
                "    print('› Ask Codex to do anything\\n? for shortcuts', flush=True)\n"
                "    time.sleep(30)\n"
                "sys.exit(37)\n"
            )
            binary.chmod(0o755)
        fzf = bin_dir / "fzf"
        fzf.write_text(
            "#!/bin/sh\n"
            "options=$(cat)\n"
            'case "$*" in\n'
            '  *"Pick working directory"*) echo "· current dir" ;;\n'
            '  *"Pick agent:"*) printf "%s\\n" "$options" | grep -E "^(\\[.\\] )?codex$" ;;\n'
            '  *"Pick command"*) printf "%s\\n" "$options" | grep -E "^(\\[.\\] )?claude$" ;;\n'
            '  *"Window name"*) echo tracked-window ;;\n'
            '  *"Start tmux"*) printf "%s\\n" "$options" | grep -x "${TEST_SESSION_MODE:-Clean shell}" ;;\n'
            '  *"Session name"*) printf "%s\\n" "$options" > "$HOME/session-name-options"; '
            'printf "%s\\n" "${TEST_SESSION_NAME-tracked-session}" ;;\n'
            '  *) exit 1 ;;\n'
            "esac\n"
        )
        fzf.chmod(0o755)
        env = {"HOME": str(self.root), "ZDOTDIR": str(self.root),
               "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
               "CODEX_SKIP_MCP_LOGIN": "", "TEST_HOLD": "1",
               "TEST_PREFLIGHT_EXIT": "0"}
        for key, value in env.items():
            self.command(self.socket, "set-environment", "-g", key, value)
        # Spawn the same interactive zsh for direct launches and the pickers.
        self.command(self.socket, "set-option", "-g", "default-command", "zsh -i")
        self.command(self.socket, "set-option", "-g", "default-shell", shutil.which("zsh"))
        return env

    def shell_calls(self):
        log = self.root / "calls"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def test_zsh_wrappers_track_resume_and_reuse_with_no_hook_setup(self):
        self.install_shell_launch_fixture()
        pane = self.command(self.socket, "split-window", "-d", "-P", "-F", "#{pane_id}",
                            "-c", str(self.root), "-t", self.pane).stdout.strip()
        self.send(self.socket, pane, ["codex", "resume", "--last", "--model", "review"])
        first = self.wait_for(lambda: next(iter(self.tmux.list_live()), None))
        self.assertEqual(first.key.pane_id, pane)
        self.assertIsNone(self.inventory(self.socket)[0]["status"]["generation"])
        self.wait_for(self.shell_calls, pane=pane)
        self.assertEqual(self.shell_calls(), [
            {"name": "codex", "args": ["--no-daemon", "--no-alt-screen", "resume", "--last", "--model", "review"],
             "cwd": str(self.root.resolve()), "token": first.key.token},
        ])
        output = self.command(self.socket, "capture-pane", "-p", "-t", pane).stdout
        self.assertIn("tmux agent monitor unavailable", output)
        preflight = self.root / "preflight"
        self.assertEqual(preflight.read_text().strip(), f"launch {self.root}/.local/bin/codex")
        self.start_process(CLI + ["monitor", "--socket", str(self.socket),
                                  "--runtime-dir", str(self.root)])
        self.wait_for(lambda: self.inventory(self.socket)[0]["status"]["phase"] == "idle")

        self.command(self.socket, "send-keys", "-t", pane, "C-c")
        self.wait_for(lambda: not self.tmux.list_live())
        self.send(self.socket, pane, ["claude", "--resume", "auth"])
        second = self.wait_for(lambda: next(iter(self.tmux.list_live()), None))
        self.wait_for(lambda: len(self.shell_calls()) == 2)
        self.assertEqual(second.harness, "claude")
        self.assertNotEqual(second.key.token, first.key.token)
        self.assertEqual(self.shell_calls()[-1]["token"], second.key.token)
        self.assertFalse((self.root / ".claude").exists())
        self.assertFalse((self.root / ".codex").exists())

    def test_zsh_headless_admin_and_preflight_follow_the_normal_exit_path(self):
        fixture_env = self.install_shell_launch_fixture()
        pane = self.command(self.socket, "split-window", "-d", "-P", "-F", "#{pane_id}",
                            "-t", self.pane).stdout.strip()
        status = self.root / "status"
        record_status = f" >> {shlex.quote(str(status))}"
        script = "; ".join([
            "export TEST_HOLD=0",
            *[f"{call}; echo $?" + record_status for call in (
                "claude --print 'two words'", "codex mcp list", "codex exec something",
                "CODEX_SKIP_MCP_LOGIN=1 codex --version", "TEST_PREFLIGHT_EXIT=28 codex",
            )],
            "claude | cat; echo ${pipestatus[1]}" + record_status,
        ])
        self.command(self.socket, "send-keys", "-t", pane, "-l", script)
        self.command(self.socket, "send-keys", "-t", pane, "Enter")
        self.wait_for(lambda: status.exists() and len(status.read_text().splitlines()) == 6,
                      pane=pane)
        self.assertEqual(status.read_text().splitlines(), ["37", "37", "37", "37", "28", "37"])
        calls = self.shell_calls()
        self.assertEqual([call["args"] for call in calls], [
            ["--print", "two words"], ["mcp", "list"],
            ["--no-alt-screen", "--model", "fixture-default", "exec", "something"],
            ["--no-alt-screen", "--model", "fixture-default", "--version"], [],
        ])
        self.assertTrue(all(call["token"] is None for call in calls))
        self.assertEqual(len((self.root / "preflight").read_text().splitlines()), 2)
        self.assertEqual(self.tmux.list_live(), ())
        output = self.command(self.socket, "capture-pane", "-p", "-t", pane).stdout
        self.assertIn("gateway preflight failed (exit 28)", output)
        self.assertNotIn("tmux agent monitor unavailable", output)

        outside = dict(os.environ, **fixture_env)
        for key in ("TMUX", "TMUX_PANE", "TMUX_AGENT_TOKEN"):
            outside.pop(key, None)
        result = subprocess.run(
            ["zsh", "-fc", 'source "$HOME/.zshrc"; claude "$@"', "fixture", "one argument"],
            env=dict(outside, TEST_HOLD="0"), capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(result.returncode, 37, result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.shell_calls()[-1]["args"], ["one argument"])
        self.assertIsNone(self.shell_calls()[-1]["token"])

        (self.root / ".local/bin/fixture-preflight.py").unlink()
        missing = subprocess.run(
            ["zsh", "-fc", 'source "$HOME/.zshrc"; codex'],
            env=dict(outside, TEST_HOLD="0"), capture_output=True, text=True, timeout=5,
        )
        self.assertEqual(missing.returncode, 2)
        self.assertIn("Codex stopped before launch", missing.stderr)
        self.assertIn("gateway preflight helper is missing", missing.stderr)
        self.assertIn("CODEX_SKIP_MCP_LOGIN=1", missing.stderr)
        self.assertEqual(len(self.shell_calls()), 6)

    def test_zsh_codex_launch_works_without_machine_specific_setup(self):
        self.install_shell_launch_fixture(configure_codex=False)
        pane = self.command(self.socket, "split-window", "-d", "-P", "-F", "#{pane_id}",
                            "-t", self.pane).stdout.strip()
        self.send(self.socket, pane, ["codex"])
        self.wait_for(self.shell_calls, pane=pane)
        call, = self.shell_calls()
        self.assertEqual(call["args"], ["--no-daemon"])
        self.assertTrue(call["token"])
        self.assertFalse((self.root / "preflight").exists())

    def test_zsh_codex_keeps_explicit_backends_and_supports_older_versions(self):
        self.install_shell_launch_fixture(configure_codex=False)
        pane = self.command(self.socket, "split-window", "-d", "-P", "-F", "#{pane_id}",
                            "-t", self.pane).stdout.strip()
        self.command(self.socket, "send-keys", "-t", pane, "-l",
                     "export TEST_HOLD=0; codex --remote=unix:///tmp/example; "
                     "codex --no-daemon; TEST_OLD_CODEX=1 codex")
        self.command(self.socket, "send-keys", "-t", pane, "Enter")
        self.wait_for(lambda: len(self.shell_calls()) == 3, pane=pane)
        self.assertEqual([call["args"] for call in self.shell_calls()],
                         [["--remote=unix:///tmp/example"], ["--no-daemon"], []])

    def test_zsh_launch_warns_and_runs_when_tmux_scripts_are_missing(self):
        self.install_shell_launch_fixture()
        (self.root / ".tmux").unlink()
        pane = self.command(self.socket, "split-window", "-d", "-P", "-F", "#{pane_id}",
                            "-t", self.pane).stdout.strip()
        self.send(self.socket, pane, ["claude", "one argument"])
        self.wait_for(self.shell_calls, pane=pane)
        output = self.command(self.socket, "capture-pane", "-p", "-t", pane).stdout
        self.assertIn("launching without tmux status", output)
        self.assertIn("Stow the tmux package", output)
        call, = self.shell_calls()
        self.assertEqual(call["args"], ["one argument"])
        self.assertIsNone(call["token"])

    def test_pickers_launch_in_the_selected_workspace_and_popup_does_not_claim_a_pane(self):
        # The stock tmux client parses its implicit socket at the first comma.
        self.socket, self.tmux, self.pane = self.start_server("picker-socket")
        env = self.install_shell_launch_fixture()
        project = self.root / "project's dir"
        project.mkdir()
        driver = self.command(self.socket, "split-window", "-P", "-F", "#{pane_id}",
                              "-c", str(project), "-t", self.pane).stdout.strip()
        self.attach(self.socket, "main")
        client = self.wait_for(lambda: self.command(
            self.socket, "list-clients", "-F", "#{client_name}",
        ).stdout.strip())
        binding = self.root / "launch.conf"
        daily = (SCRIPTS.parents[1] / ".tmux.conf").read_text()
        binding.write_text(next(line for line in daily.splitlines() if line.startswith("bind C ")) + "\n")
        self.command(self.socket, "source-file", str(binding))
        self.command(self.socket, "send-keys", "-c", client, "-K", "C-b", "C")
        self.wait_for(self.shell_calls, pane=driver)
        spawned, = self.tmux.list_live()
        self.assertEqual(spawned.harness, "codex")
        self.assertEqual(self.command(self.socket, "display-message", "-p",
                                     "-t", spawned.key.pane_id, "#{window_name}").stdout.strip(),
                         "tracked-window")
        self.assertEqual(self.shell_calls()[0]["cwd"], str(project.resolve()))
        self.command(self.socket, "kill-window", "-t", spawned.key.pane_id)

        self.command(self.socket, "select-pane", "-t", driver)

        self.start_process([
            "tmux", "-S", str(self.socket), "display-popup", "-c", client, "-d", str(self.root), "-E",
            shlex.join(["env", f"PATH={env['PATH']}", str(SCRIPTS / "popup-launch.sh")]),
        ])
        self.wait_for(lambda: len(self.shell_calls()) == 2)
        self.assertEqual(self.shell_calls()[1], {
            "name": "claude", "args": [], "cwd": str(self.root.resolve()), "token": None,
        })
        self.assertEqual(self.tmux.list_live(), ())

    def test_session_startup_can_open_one_clean_shell_with_or_without_a_name(self):
        self.socket, self.tmux, self.pane = self.start_server("startup-socket")
        self.install_shell_launch_fixture()
        project = self.root / "project's dir"
        project.mkdir()
        driver = self.command(self.socket, "new-window", "-P", "-F", "#{pane_id}",
                              "-c", str(project), "-t", "main").stdout.strip()
        script = str(SCRIPTS / "session-create.sh")
        for name, arguments in (("quick clean", ["--clean"]), ("picked clean", [])):
            self.send(self.socket, driver, ["env", f"TEST_SESSION_NAME={name}", script,
                                           *arguments, str(project)])
            target = f"={name}"
            windows = self.wait_for(lambda: self.command(
                self.socket, "list-windows", "-t", target, "-F", "#{window_id}", check=False,
            ).stdout.splitlines())
            self.assertEqual(len(windows), 1)
            pane_path = self.command(self.socket, "display-message", "-p", "-t", windows[0],
                                     "#{pane_current_path}").stdout.strip()
            self.assertEqual(Path(pane_path), project.resolve())
            options = (self.root / "session-name-options").read_text().splitlines()
            self.assertEqual(options[0], "Use the next available tmux name")
            self.assertIn("Taken: [m] main", options)
            if not arguments:
                self.assertIn("Taken: [q] quick clean", options)
        self.assertEqual(self.shell_calls(), [])
        self.assertEqual(self.tmux.list_live(), ())
        self.send(self.socket, driver, ["env", "TEST_SESSION_NAME=", script, str(project)])
        automatic = self.wait_for(lambda: [
            name for name in self.command(self.socket, "list-sessions", "-F", "#{session_name}").stdout.splitlines()
            if name.isdigit()
        ])
        self.assertEqual(len(automatic), 1)
        windows = self.command(self.socket, "list-windows", "-t", f"={automatic[0]}",
                               "-F", "#{window_id}").stdout.splitlines()
        self.assertEqual(len(windows), 1)
        self.assertEqual(self.shell_calls(), [])

    def test_session_startup_can_restore_a_whole_layout_on_a_cold_server(self):
        plugin = Path.home() / ".tmux/plugins/tmux-resurrect"
        if not (plugin / "scripts/restore.sh").is_file():
            self.skipTest("tmux-resurrect is required for the real restore test")
        home, bin_dir, project = (self.root / name for name in ("home", "bin", "project"))
        for path in (home / ".tmux/plugins", home / ".tmux/resurrect", bin_dir, project):
            path.mkdir(parents=True)
        (home / ".tmux/plugins/tmux-resurrect").symlink_to(plugin)
        daily = (SCRIPTS.parents[1] / ".tmux.conf").read_text()
        allowlist = next(line for line in daily.splitlines() if line.startswith("set -g @resurrect-processes"))
        (home / ".tmux.conf").write_text(
            "set -g default-shell /bin/sh\nset -g default-command 'exec /bin/sh'\n" + allowlist + "\n"
        )
        picker = bin_dir / "fzf"
        picker.write_text(
            '#!/bin/sh\ncat >/dev/null\ncase "$*" in\n'
            '  *"Pick working directory"*) echo "· current dir" ;;\n'
            '  *"Start tmux"*) echo "Restore saved layout" ;;\n'
            f'  *"Session name"*) echo asked > {shlex.quote(str(self.root / "name-prompt"))} ;;\nesac\n'
        )
        picker.chmod(0o755)
        calls = self.root / "restore-calls"
        for harness in ("claude", "codex"):
            executable = bin_dir / harness
            executable.write_text(
                f'#!/bin/sh\nprintf "%s %s\\n" "{harness}" "$*" >> {shlex.quote(str(calls))}\n'
            )
            executable.chmod(0o755)
        session_id = "f84c67cb-dd20-4006-ba83-6598439d7dcc"
        (home / ".tmux/resurrect/last").write_text(
            f"pane\twork\t0\t1\t:*\t0\tclaude\t:{project}\t1\tclaude\t:claude --resume {session_id}\n"
            f"pane\twork\t1\t0\t:-\t0\tcodex\t:{project}\t1\tcodex\t:codex resume {session_id}\n"
            "state\twork\twork\n"
        )
        env = dict(os.environ, HOME=str(home), SHELL="/bin/sh", TERM="xterm-256color",
                   TMUX_TMPDIR=str(self.root), PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
        env.pop("TMUX", None)
        env.pop("TMUX_PANE", None)
        master, slave = pty.openpty()
        self.addCleanup(os.close, master)
        try:
            self.start_process([str(SCRIPTS / "session-create.sh"), str(project)],
                               env=env, stdin=slave, stdout=slave, stderr=slave)
        finally:
            os.close(slave)
        socket = self.root / f"tmux-{os.getuid()}" / "default"
        self.addCleanup(self.command, socket, "kill-server", check=False)
        def saved_calls():
            return calls.read_text().splitlines() if calls.exists() else []

        self.wait_for(lambda: len(saved_calls()) == 2)
        self.assertCountEqual(saved_calls(), [f"claude --resume {session_id}", f"codex resume {session_id}"])
        self.assertEqual(self.command(socket, "list-sessions", "-F", "#{session_name}").stdout.splitlines(), ["work"])
        self.assertEqual(self.command(socket, "list-clients", "-F", "#{client_session}").stdout.splitlines(), ["work"])
        self.assertEqual(len(self.command(socket, "list-windows", "-t", "work").stdout.splitlines()), 2)
        self.assertFalse((self.root / "name-prompt").exists())

    def test_attention_and_visits_across_linked_windows_and_two_attached_clients(self):
        launch = self.fake_agent(self.socket, self.tmux, self.pane, "codex")
        self.command(self.socket, "new-session", "-d", "-s", "linked", "/bin/sh")
        self.command(self.socket, "link-window", "-s", "main:0", "-t", "linked:3")
        self.assertEqual(self.command(self.socket, "list-clients").stdout, "")
        log = self.root / "attention.jsonl"
        self.start_recording_monitor(self.socket, log)
        self.wait_for_generation(self.socket)

        self.report(self.socket, self.pane, log, "turn_started", "turn-1")
        self.report(self.socket, self.pane, log, "completion_confirmed", "turn-1")
        self.report(self.socket, self.pane, log, "completion_confirmed", "turn-1")
        row, = self.inventory(self.socket)
        self.assertEqual(row["launch"]["key"]["token"], launch.key.token)
        self.assertEqual(len(row["targets"]), 2)
        self.assertEqual(row["status"]["phase"], "idle")
        self.assertTrue(row["status"]["needs_attention"])
        self.assertEqual([r["event"]["kind"] for r in self.recorded(log, "attention")], ["completion"])

        self.attach(self.socket, "linked")
        self.wait_for(lambda: self.command(self.socket, "list-clients").stdout)
        self.assertTrue(self.inventory(self.socket)[0]["status"]["needs_attention"])
        self.attach(self.socket, "main")
        self.wait_for(lambda: len(self.command(self.socket, "list-clients").stdout.splitlines()) == 2)
        self.wait_for(lambda: not self.inventory(self.socket)[0]["status"]["needs_attention"])

        self.report(self.socket, self.pane, log, "turn_started", "turn-2")
        self.report(self.socket, self.pane, log, "completion_confirmed", "turn-2")
        self.assertFalse(self.inventory(self.socket)[0]["status"]["needs_attention"])
        self.assertEqual(len(self.recorded(log, "attention")), 1)

        self.report(self.socket, self.pane, log, "turn_started", "turn-3")
        blocker = {"key": "dialog-1", "reason": "permission"}
        self.report(self.socket, self.pane, log, "blocker_confirmed", "turn-3", blocker=blocker)
        self.report(self.socket, self.pane, log, "blocker_confirmed", "turn-3", blocker=blocker)
        status = self.inventory(self.socket)[0]["status"]
        self.assertEqual(status["phase"], "blocked")
        self.assertTrue(status["needs_attention"])
        self.assertEqual(len(self.recorded(log, "attention")), 1)
        self.command(self.socket, "select-window", "-t", "linked:3")
        self.wait_for(lambda: self.command(self.socket, "list-clients", "-F", "#{pane_id}")
                      .stdout.splitlines().count(self.pane) == 2)
        self.assertTrue(self.inventory(self.socket)[0]["status"]["needs_attention"])
        self.assertEqual(len(self.recorded(log, "attention")), 1)
        self.report(self.socket, self.pane, log, "blocker_dismissed", "turn-3", blocker=blocker)
        self.assertEqual(self.inventory(self.socket)[0]["status"]["phase"], "working")
        self.assertNotIn("capture-pane", [r["command"] for r in self.recorded(log, "tmux")])

    def test_recovery_and_reused_pane_do_not_replay_attention_or_cross_server_sockets(self):
        old_launch = self.fake_agent(self.socket, self.tmux, self.pane, "codex")
        other_socket, other_tmux, other_pane = self.start_server("other")
        self.fake_agent(other_socket, other_tmux, other_pane, "claude")
        self.assertEqual(self.pane, other_pane)
        log, other_log = self.root / "a.jsonl", self.root / "b.jsonl"
        monitor = self.start_recording_monitor(self.socket, log)
        self.start_recording_monitor(other_socket, other_log)
        old_generation = self.wait_for_generation(self.socket)
        self.wait_for_generation(other_socket)
        self.report(self.socket, self.pane, log, "turn_started", "same-turn")
        self.report(other_socket, other_pane, other_log, "turn_started", "same-turn")
        self.report(self.socket, self.pane, log, "completion_confirmed", "same-turn")
        self.assertEqual(len(self.recorded(log, "attention")), 1)
        self.assertEqual(self.inventory(other_socket)[0]["status"]["phase"], "working")

        monitor.kill()
        monitor.wait(timeout=5)
        self.start_recording_monitor(self.socket, log)
        self.wait_for_generation(self.socket, old_generation)
        status = self.inventory(self.socket)[0]["status"]
        self.assertEqual(status["phase"], "unknown")
        self.assertFalse(status["needs_attention"])
        self.report(self.socket, self.pane, log, "completion_confirmed", "same-turn")
        self.assertEqual(len(self.recorded(log, "attention")), 1)

        os.kill(old_launch.owner_pid, signal.SIGKILL)
        self.wait_for(lambda: not self.tmux.list_live())
        new_launch = self.fake_agent(self.socket, self.tmux, self.pane, "claude")
        self.assertNotEqual(new_launch.key.token, old_launch.key.token)
        self.report(self.socket, self.pane, log, "turn_started", "same-turn")
        before = len(self.recorded(log, "submitted"))
        late = ObservationEnvelope(old_launch.key, Observation(ObservationKind.COMPLETION_CONFIRMED, "same-turn"))
        subprocess.run(CLI + ["submit", "--runtime-dir", self.temp.name],
                       input=json.dumps({"version": 1, **asdict(late)}), text=True, check=True, timeout=5)
        self.wait_for(lambda: len(self.recorded(log, "submitted")) > before)
        self.assertEqual(self.inventory(self.socket)[0]["status"]["phase"], "working")
        self.assertEqual(len(self.recorded(log, "attention")), 1)

        self.report(self.socket, self.pane, log, "completion_confirmed", "same-turn")
        self.report(other_socket, other_pane, other_log, "completion_confirmed", "same-turn")
        self.assertEqual(len(self.recorded(log, "attention")), 2)
        self.assertEqual(len(self.recorded(other_log, "attention")), 1)
        for trace in (log, other_log):
            self.assertNotIn("capture-pane", [r["command"] for r in self.recorded(trace, "tmux")])

    def test_monitor_cli_recovers_after_kill_and_stops_when_server_exits(self):
        launch = self.launch(self.socket, self.tmux, self.pane, "codex")
        inventory = TmuxAdapter(str(self.socket))
        monitor_args = CLI + ["monitor", "--socket", str(self.socket), "--runtime-dir", self.temp.name]
        path = endpoint_for(launch.key.server, self.temp.name)

        def current_status():
            views = inventory.read_all()
            return views[0].status if views else None

        def start_monitor():
            proc = subprocess.Popen(monitor_args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            def reap():
                if proc.poll() is None:
                    proc.kill()
                proc.wait(timeout=5)

            self.addCleanup(reap)
            return proc

        first = start_monitor()
        generation = self.wait_for(lambda: current_status().generation)
        diagnosis = subprocess.run(CLI + ["doctor", "--socket", str(self.socket)], text=True,
                                   capture_output=True, check=True, timeout=10)
        self.assertIn("monitor: active", diagnosis.stdout)
        duplicate = subprocess.run(monitor_args, capture_output=True, timeout=5)
        self.assertEqual(duplicate.returncode, 0, duplicate.stderr)
        self.assertEqual(current_status().generation, generation)

        message = ObservationEnvelope(launch.key, Observation(ObservationKind.TURN_STARTED, "turn"))
        result = subprocess.run(CLI + ["submit", "--runtime-dir", self.temp.name],
                                input=json.dumps({"version": 1, **asdict(message)}), text=True,
                                capture_output=True, check=True, timeout=5)
        self.assertEqual(result.stdout, "")
        self.wait_for(lambda: current_status().phase == Phase.WORKING)

        first.kill()
        first.wait(timeout=5)
        self.assertTrue(path.is_socket())
        second = start_monitor()
        self.wait_for(lambda: current_status().generation not in (None, generation))
        self.assertEqual(current_status().phase, Phase.UNKNOWN)
        self.assertFalse(current_status().needs_attention)
        self.command(self.socket, "kill-server")
        self.assertEqual(second.wait(timeout=5), 0)
        self.assertFalse(path.exists())

    def test_notification_service_starts_once_and_restarts_one_server(self):
        other_socket, other_tmux, _ = self.start_server("notify-other")
        server, other_server = self.tmux.server_instance(), other_tmux.server_instance()
        self.addCleanup(self.clean_notification_service, self.socket, server)
        self.addCleanup(self.clean_notification_service, other_socket, other_server)
        endpoint = endpoint_for(server, self.temp.name)
        other_endpoint = endpoint_for(other_server, self.temp.name)
        desktop = self.root / "desktop"
        desktop.mkdir()
        log = self.root / "desktop.log"
        frontmost = self.root / "frontmost"
        frontmost.write_text("Finder\n")
        desktop_tool = f'''#!/bin/sh
case "$*" in
  *frontmost*) cat {shlex.quote(str(frontmost))} ;;
  *) printf '%s\\n' "$*" >> {shlex.quote(str(log))} ;;
esac
'''
        for name in ("osascript", "notify-send"):
            command = desktop / name
            command.write_text(desktop_tool)
            command.chmod(0o755)
        env = dict(os.environ, PATH=str(desktop) + os.pathsep + os.environ["PATH"])

        def service(action="ensure", socket=self.socket, runtime_dir=self.temp.name, expected=0):
            result = subprocess.run(CLI + ["service", action, "--socket", str(socket),
                                           "--runtime-dir", str(runtime_dir)],
                                    env=env, text=True, capture_output=True, timeout=12)
            self.assertEqual(result.returncode, expected, result.stderr)
            return result.stdout if expected == 0 else result.stderr

        shadow = self.start_process(CLI + ["monitor", "--socket", str(self.socket),
                                           "--runtime-dir", self.temp.name])
        self.wait_for(endpoint.is_socket)
        self.assertIn("standalone monitor", service(expected=1))
        shadow.terminate()
        self.assertEqual(shadow.wait(timeout=5), 0)
        self.assertFalse(endpoint.exists())

        with ThreadPoolExecutor(max_workers=3) as pool:
            results = list(pool.map(lambda _: service(), range(3)))
        self.assertEqual(sum("started" in result for result in results), 1)
        self.assertTrue(endpoint.is_socket())

        service(socket=other_socket)
        other_worker = other_tmux.notification_worker(other_server)
        self.assertTrue(other_endpoint.is_socket())
        self.assertIn("already active", service())
        self.assertTrue(endpoint.is_socket())
        self.assertTrue(self.tmux.notification_worker(server).startswith("monitor:"))
        alternate = self.root / "alternate"
        self.assertIn("already active", service(runtime_dir=alternate))
        self.assertFalse(endpoint_for(server, str(alternate)).exists())

        launch = self.fake_agent(self.socket, self.tmux, self.pane, "codex")
        for kind in (ObservationKind.TURN_STARTED, ObservationKind.COMPLETION_CONFIRMED,
                     ObservationKind.COMPLETION_CONFIRMED):
            message = ObservationEnvelope(launch.key, Observation(kind, "first-turn"))
            subprocess.run(CLI + ["submit", "--runtime-dir", self.temp.name],
                           input=json.dumps({"version": 1, **asdict(message)}),
                           text=True, check=True, timeout=5)
        self.wait_for(log.exists)
        self.assertEqual(log.read_text().count("is waiting"), 1)

        if sys.platform == "darwin":
            frontmost.write_text("Ghostty\n")
            for kind, phase in ((ObservationKind.TURN_STARTED, "working"),
                                (ObservationKind.COMPLETION_CONFIRMED, "idle")):
                message = ObservationEnvelope(launch.key, Observation(kind, "second-turn"))
                subprocess.run(CLI + ["submit", "--runtime-dir", self.temp.name],
                               input=json.dumps({"version": 1, **asdict(message)}),
                               text=True, check=True, timeout=5)
                self.wait_for(lambda: self.inventory(self.socket)[0]["status"]["phase"] == phase)
            self.assertTrue(self.inventory(self.socket)[0]["status"]["needs_attention"])

        worker = self.tmux.notification_worker(server)
        generation = self.wait_for_generation(self.socket)
        self.assertIn("restarted", service("restart"))
        self.assertNotEqual(self.tmux.notification_worker(server), worker)
        self.wait_for_generation(self.socket, generation)
        self.assertEqual(log.read_text().count("is waiting"), 1)
        frontmost.write_text("Finder\n")
        self.assertEqual(other_tmux.notification_worker(other_server), other_worker)
        self.assertTrue(other_endpoint.is_socket())

    def test_daily_config_runs_lifecycle_and_navigation_bindings(self):
        (self.root / ".tmux").mkdir()
        (self.root / ".tmux/scripts").symlink_to(SCRIPTS, target_is_directory=True)
        runtime = self.root / "runtime"
        config = self.root / "tmux.conf"
        daily = (SCRIPTS.parents[1] / ".tmux.conf").read_text()
        daily = daily.replace("--socket #{q:socket_path}", f"--socket #{{q:socket_path}} --runtime-dir {runtime}")
        config.write_text(daily)
        socket = self.root / "configured,socket with space"
        # Avoid reading the host's Stow packages and plugins.
        bin_dir = self.root / "config-bin"
        bin_dir.mkdir()
        fzf = bin_dir / "fzf"
        picker_log = self.root / "popup-menus"
        fzf.write_text(f'''#!/bin/sh
printf '%s\\n' "$*" >> {shlex.quote(str(picker_log))}
case "$*" in
  *"Pick command:"*) grep -F 'claude (1)' ;;
  *"Pick session:"*) head -1 ;;
  *"pick window"*) grep -F 'Review work (1)' ;;
  *) exit 1 ;;
esac
''')
        fzf.chmod(0o755)
        env = dict(os.environ, HOME=str(self.root), PATH=str(bin_dir) + os.pathsep + os.environ["PATH"])
        subprocess.run(["tmux", "-S", str(socket), "-f", str(config), "new-session",
                        "-d", "-s", "configured", "/bin/sh"], env=env, check=True, timeout=10)
        self.addCleanup(self.command, socket, "kill-server", check=False)
        tmux = TmuxAdapter(str(socket))
        server = tmux.server_instance()
        self.addCleanup(self.clean_notification_service, socket, server)
        path = endpoint_for(server, str(runtime))
        self.wait_for(path.is_socket)
        initial = tmux.notification_worker(server)
        self.assertTrue(initial.startswith("monitor:"))
        reload = self.command(socket, "source-file", str(config), check=False)
        self.assertEqual(reload.returncode, 0, reload.stdout + reload.stderr)
        self.assertEqual(tmux.notification_worker(server), initial)

        self.assertTrue(tmux.set_notification_worker(server, ""))
        self.wait_for(lambda: not path.exists())
        _, terminal = self.attach(socket, "configured", capture_terminal=True)
        client = self.wait_for(lambda: self.command(socket, "list-clients", "-F",
                                                    "#{client_name}").stdout.strip())
        self.wait_for(path.is_socket)
        attached = tmux.notification_worker(server)
        self.assertTrue(attached.startswith("monitor:"))
        self.assertNotEqual(attached, initial)
        generation = self.wait_for(tmux.monitor_generation)
        self.command(socket, "send-keys", "-c", client, "-K", "C-a", "R")
        self.wait_for(lambda: tmux.monitor_generation() not in (None, generation))
        self.assertTrue(tmux.notification_worker(server).startswith("monitor:"))
        pane = self.command(socket, "display-message", "-p", "-c", client,
                            "#{pane_id}").stdout.strip()
        self.assertEqual(self.command(socket, "display-message", "-p", "-t", pane,
                                     "#{pane_in_mode}").stdout.strip(), "0")
        self.launch(socket, tmux, pane, "claude")
        output = bytearray()

        def read_terminal():
            try:
                output.extend(os.read(terminal, 8192))
            except BlockingIOError:
                pass
            return output

        self.wait_for(lambda: "👾 1".encode() in read_terminal())
        self.command(socket, "rename-window", "-t", pane, "Review work")
        other = self.command(socket, "new-window", "-d", "-P", "-F", "#{pane_id}",
                             "-t", "configured", "-n", "Notes", "/bin/sh").stdout.strip()

        def review_selected():
            read_terminal()
            return self.command(socket, "display-message", "-p", "-c", client,
                                "#{pane_id}").stdout.strip() == pane

        for key in ("m", "g"):
            self.command(socket, "select-window", "-t", other)
            self.command(socket, "send-keys", "-c", client, "-K", "C-a", key)
            try:
                self.wait_for(review_selected)
            except AssertionError:
                menu = picker_log.read_text() if picker_log.exists() else ""
                self.fail(f"{key}: {menu}\n{output[-1600:].decode(errors='replace')!r}")
        self.command(socket, "send-keys", "-c", client, "-K", "C-a", ">")
        self.wait_for(lambda: "No known attention · 1 pane has unknown status" in self.command(
            socket, "show-messages",
        ).stdout)

    def test_delivery_fallback_displays_the_pane_on_the_explicit_server(self):
        launch = self.launch(self.socket, self.tmux, self.pane, "codex")
        self.attach(self.socket, "main")
        self.wait_for(lambda: self.command(self.socket, "list-clients").stdout)
        desktop = DesktopAttention(self.tmux, system="Linux", output=lambda *_: None)
        desktop.notify(launch.key, AttentionEvent(AttentionKind.BLOCKER))
        messages = self.command(self.socket, "show-messages").stdout
        self.assertIn("👾 main:0.0 needs input", messages)

    def test_navigation_cycles_blockers_and_completions_with_stable_linked_targets(self):
        socket = self.socket
        self.command(socket, "new-session", "-d", "-s", "linked", "/bin/sh")
        blocker = self.command(socket, "new-window", "-d", "-P", "-F", "#{pane_id}",
                               "-t", "main:2", "-n", "Approval", "/bin/sh").stdout.strip()
        self.command(socket, "link-window", "-d", "-s", "main:2", "-t", "linked:3")
        first, second, quiet = [
            self.command(socket, "new-window", "-d", "-P", "-F", "#{pane_id}",
                         "-t", "linked", "-n", name, "/bin/sh").stdout.strip()
            for name in ("First result", "Second result", "Fresh")
        ]
        for pane, harness in ((blocker, "claude"), (first, "codex"), (second, "codex"), (quiet, "claude")):
            self.launch(socket, self.tmux, pane, harness)
        real = TmuxAdapter(str(socket))
        server = real.server_instance()
        keys = {launch.key.pane_id: launch.key for launch in real.list_live()}

        def status(pane, phase, attention=False, reason=None):
            self.assertTrue(real.renew_lease(server, "navigation"))
            self.assertTrue(real.publish(PublishedStatus(
                keys[pane], phase, "navigation", reason=reason, needs_attention=attention,
            )))

        status(blocker, Phase.BLOCKED, True, "permission")
        status(first, Phase.IDLE, True)
        status(second, Phase.IDLE, True)
        status(quiet, Phase.IDLE)
        self.attach(socket, "linked")
        client = self.wait_for(lambda: self.command(socket, "list-clients", "-F",
                                                    "#{client_name}").stdout.strip())

        def navigate(action):
            self.assertTrue(real.renew_lease(server, "navigation"))
            return subprocess.run(NAV + [action, "--socket", str(socket), "--client", client],
                                  capture_output=True, text=True, timeout=8, check=True).stdout

        self.assertIn("👾 4", navigate("pill"))
        self.assertIn("⧑ 1", navigate("pill"))
        self.assertIn("✓ 2", navigate("pill"))
        for pane in (blocker, first, second, blocker):
            navigate("jump")
            selected = self.command(socket, "display-message", "-c", client, "-p",
                                    "#{session_name} #{pane_id}").stdout.strip()
            self.assertEqual(selected, f"linked {pane}")
            if pane in (first, second):
                # The monitor acknowledges a completion when it sees this visit.
                status(pane, Phase.IDLE)
        status(blocker, Phase.WORKING)
        quiet_pill = navigate("pill")
        self.assertIn("👾 4", quiet_pill)
        self.assertNotIn("✓", quiet_pill)
        self.assertNotIn("⧑", quiet_pill)
        navigate("jump")
        self.assertIn("No agents need attention", self.command(socket, "show-messages").stdout)
        status(quiet, Phase.UNKNOWN)
        status(first, Phase.UNKNOWN)
        navigate("jump")
        self.assertIn("No known attention · 2 panes have unknown status",
                      self.command(socket, "show-messages").stdout)
        self.assertNotIn("?", navigate("pill"))
        real.release_lease(server, "navigation")
        args = ["--socket", str(socket), "--client", client]
        unknown_pill = subprocess.run(NAV + ["pill"] + args, capture_output=True,
                                      text=True, timeout=8, check=True).stdout
        self.assertIn("👾 4", unknown_pill)
        self.assertIn("?", unknown_pill)
        self.assertNotIn("⧑", unknown_pill)
        subprocess.run(NAV + ["jump"] + args, timeout=8, check=True)
        self.assertIn("Agent status unavailable", self.command(socket, "show-messages").stdout)

    def test_navigation_distinguishes_a_healthy_empty_inventory_from_an_unavailable_monitor(self):
        self.attach(self.socket, "main")
        client = self.wait_for(lambda: self.command(self.socket, "list-clients", "-F",
                                                    "#{client_name}").stdout.strip())
        args = ["--socket", str(self.socket), "--client", client]
        unavailable = subprocess.check_output(NAV + ["pill"] + args, text=True, timeout=8)
        self.assertIn("👾 0", unavailable)
        self.assertIn("?", unavailable)
        real = TmuxAdapter(str(self.socket))
        self.assertTrue(real.renew_lease(real.server_instance(), "navigation"))
        self.assertEqual(subprocess.check_output(NAV + ["pill"] + args,
                                                text=True, timeout=8).strip(), "")
        subprocess.run(NAV + ["jump"] + args, timeout=8, check=True)
        self.assertIn("No tracked agents", self.command(self.socket, "show-messages").stdout)

    def test_navigation_pickers_preserve_names_preview_filters_and_closed_panes(self):
        socket = self.socket
        self.command(socket, "rename-window", "-t", self.pane, "Personal notes")
        first = self.command(socket, "new-window", "-d", "-P", "-F", "#{pane_id}",
                             "-t", "main", "-n", "Review work", "/bin/sh").stdout.strip()
        second = self.command(socket, "new-window", "-d", "-P", "-F", "#{pane_id}",
                              "-t", "main", "-n", "Review work", "/bin/sh").stdout.strip()
        self.launch(socket, self.tmux, first, "claude")
        self.launch(socket, self.tmux, second, "claude")
        self.attach(socket, "main")
        client = self.wait_for(lambda: self.command(socket, "list-clients", "-F",
                                                    "#{client_name}").stdout.strip())
        real = TmuxAdapter(str(socket))
        server = real.server_instance()
        keys = {launch.key.pane_id: launch.key for launch in real.list_live()}
        self.assertTrue(real.renew_lease(server, "navigation"))
        self.assertTrue(real.publish(PublishedStatus(keys[first], Phase.BLOCKED, "navigation",
                                                    reason="question", needs_attention=True)))
        self.assertTrue(real.publish(PublishedStatus(keys[second], Phase.IDLE, "navigation")))
        log = self.root / "picker.jsonl"
        trace = self.root / "tmux-trace.jsonl"
        bin_dir = self.root / "picker-bin"
        bin_dir.mkdir()
        fzf = bin_dir / "fzf"
        fzf.write_text(f"""#!{sys.executable}
import json, os, subprocess, sys
args = sys.argv[1:]
header = args[args.index("--header") + 1]
rows = sys.stdin.read().splitlines()
with open(os.environ["PICK_LOG"], "a") as log:
    print(json.dumps({{"header": header, "rows": rows, "args": args}}), file=log)
if "--preview" in args:
    row = rows[-1]
    if os.getenv("PICK_CLOSE"):
        target = row.split("\\t")[0]
        subprocess.run(["tmux", "-S", os.environ["TMUX_NAV_SOCKET"], "kill-pane", "-t", target],
                       check=True)
    print(row)
elif header.startswith("Pick command:"):
    choice = next((row for row in rows if "claude (2)" in row), None)
    if choice is None:
        sys.exit(130)
    print(choice)
elif header == "Pick session:":
    print(rows[0])
else:
    print("GLOBAL:" + next(row for row in rows if "Review work (2)" in row))
""")
        fzf.chmod(0o755)
        tmux_command = bin_dir / "tmux"
        tmux_command.write_text(f"""#!{sys.executable}
import json, os, sys
argv = sys.argv[1:]
with open({str(trace)!r}, "a") as log:
    print(json.dumps(argv), file=log)
if os.getenv("FAIL_INVENTORY") and "@agent_launch" in argv[-1]:
    sys.exit(1)
os.execv({shutil.which("tmux")!r}, ["tmux", *argv])
""")
        tmux_command.chmod(0o755)
        env = dict(os.environ, PATH=str(bin_dir) + os.pathsep + os.environ["PATH"], PICK_LOG=str(log))

        def pick(action, **settings):
            self.assertTrue(real.renew_lease(server, "navigation"))
            subprocess.run(NAV + [action, "--socket", str(socket), "--client", client],
                           env=dict(env, **settings), capture_output=True, text=True, timeout=8, check=True)
            return [json.loads(line) for line in log.read_text().splitlines()]

        records = pick("pane")
        self.assertIn("claude (2)", "\n".join(records[0]["rows"]))
        ordinary_command = self.command(socket, "display-message", "-p", "-t", self.pane,
                                        "#{pane_current_command}").stdout.strip()
        self.assertIn(f"{ordinary_command} (1)", "\n".join(records[0]["rows"]))
        self.assertIn("⧑ question", "\n".join(records[1]["rows"]))
        self.assertIn("○", "\n".join(records[1]["rows"]))
        self.assertIn("capture-pane", " ".join(records[1]["args"]))
        self.assertEqual(self.command(socket, "display-message", "-p", "-c", client,
                                     "#{pane_id}").stdout.strip(), second)
        self.assertTrue(real.publish(PublishedStatus(keys[first], Phase.UNKNOWN, "navigation")))
        self.assertTrue(real.publish(PublishedStatus(keys[second], Phase.WORKING, "navigation")))
        records = pick("pane")
        self.assertIn("…  ?", "\n".join(records[-2]["rows"]))
        self.assertTrue(any(row.endswith("  ?") for row in records[-1]["rows"]))
        self.assertTrue(any(row.endswith("  …") for row in records[-1]["rows"]))
        self.assertTrue(real.publish(PublishedStatus(keys[first], Phase.BLOCKED, "navigation",
                                                    reason="question", needs_attention=True)))
        records = pick("session", PICK_CLOSE="1")
        self.assertIn("Personal notes", "\n".join(records[-2]["rows"]))
        self.assertIn("Review work (2)  ⧑ question", "\n".join(records[-2]["rows"]))
        self.assertEqual(len(records[-1]["rows"]), 2)
        self.assertIn("Pane is no longer available", self.command(socket, "show-messages").stdout)
        records = pick("pane", FAIL_INVENTORY="1")
        self.assertIn(f"{ordinary_command} (1)", "\n".join(records[-1]["rows"]))
        self.assertNotIn("claude", "\n".join(records[-1]["rows"]))
        self.assertIn("Agent status unavailable", records[-1]["header"])
        options = ["--socket", str(socket), "--client", client]
        failed_env = dict(env, FAIL_INVENTORY="1")
        pill = subprocess.check_output(NAV + ["pill"] + options, text=True, env=failed_env, timeout=8)
        self.assertIn("?", pill)
        self.assertNotIn("👾 0", pill)
        subprocess.run(NAV + ["jump"] + options, env=failed_env, timeout=8, check=True)
        self.assertIn("Agent status unavailable", self.command(socket, "show-messages").stdout)
        commands = [json.loads(line) for line in trace.read_text().splitlines()]
        self.assertEqual(sum("@agent_launch" in argv[-1] for argv in commands), 6)
        self.assertTrue(all("capture-pane" not in argv for argv in commands))

    def test_doctor_can_find_a_monitor_with_no_tracked_launches(self):
        self.assertEqual(self.tmux.list_live(), ())
        self.assertIsNone(self.tmux.monitor_generation())
        self.assertTrue(self.tmux.renew_lease(self.tmux.server_instance(), "test-generation"))
        self.assertEqual(self.tmux.monitor_generation(), "test-generation")
        self.time += 5
        self.assertIsNone(self.tmux.monitor_generation())

    def test_capture_reads_a_real_viewport_and_rejects_copy_mode(self):
        self.send(self.socket, self.pane, CLI + [
            "launch", "codex", "--", sys.executable, "-u", "-c",
            "import time; print('observed fixture'); time.sleep(30)",
        ])
        launch = self.wait_for(lambda: next(iter(self.tmux.list_live()), None))

        def printed_viewport():
            view = self.tmux.capture_viewport(launch.key)
            return view if view and "observed fixture" in view.rows else None

        self.wait_for(printed_viewport)
        self.command(self.socket, "copy-mode", "-t", self.pane)
        self.assertIsNone(self.tmux.capture_viewport(launch.key))

    def test_launches_are_pane_local_and_linked_targets_share_one_snapshot(self):
        second = self.command(self.socket, "split-window", "-d", "-P", "-F", "#{pane_id}",
                              "-t", self.pane, "/bin/sh").stdout.strip()
        first_launch = self.launch(self.socket, self.tmux, self.pane, "codex")
        second_launch = self.launch(self.socket, self.tmux, second, "claude")
        self.command(self.socket, "new-session", "-d", "-s", "linked", "/bin/sh")
        self.command(self.socket, "link-window", "-s", "main:0", "-t", "linked:3")

        # The external inventory command reads the real wall clock.
        self.time = time.time()
        self.assertTrue(self.tmux.renew_lease(first_launch.key.server, "monitor-a"))
        self.assertTrue(self.tmux.publish(PublishedStatus(
            first_launch.key, Phase.BLOCKED, "monitor-a", "permission", needs_attention=True, source="probe",
        )))
        views = {view.launch.key: view for view in self.tmux.read_all()}
        self.assertEqual(set(views), {first_launch.key, second_launch.key})
        first_view = views[first_launch.key]
        self.assertIs(first_view.status.phase, Phase.BLOCKED)
        self.assertTrue(first_view.status.needs_attention)
        self.assertEqual(first_view.status.reason, "permission")
        self.assertEqual(first_view.status.source, "probe")
        self.assertEqual(len(first_view.targets), 2)
        for target in first_view.targets:
            selected = self.command(self.socket, "display-message", "-p", "-t", target.address,
                                    "#{session_id}:#{pane_id}").stdout.strip()
            self.assertEqual(selected, f"{target.session_id}:{self.pane}")
        self.assertIs(views[second_launch.key].status.phase, Phase.UNKNOWN)
        result = subprocess.run(CLI + ["inventory", "--socket", str(self.socket)],
                                capture_output=True, text=True, check=True)
        output = {row["launch"]["harness"]: row["status"] for row in json.loads(result.stdout)}
        self.assertTrue(output["codex"]["needs_attention"])
        self.assertFalse(output["claude"]["needs_attention"])

    def test_expired_lease_and_old_monitor_generation_hide_attention(self):
        launch = self.launch(self.socket, self.tmux, self.pane, "codex")
        snapshot = PublishedStatus(launch.key, Phase.IDLE, "monitor-a", needs_attention=True)
        self.assertTrue(self.tmux.renew_lease(launch.key.server, "monitor-a"))
        self.assertTrue(self.tmux.publish(snapshot))
        self.assertTrue(self.tmux.read_all()[0].status.needs_attention)

        self.time += 5
        self.assertIs(self.tmux.read_all()[0].status.phase, Phase.UNKNOWN)
        self.assertFalse(self.tmux.publish(snapshot))
        self.assertTrue(self.tmux.renew_lease(launch.key.server, "monitor-b"))
        self.assertFalse(self.tmux.publish(snapshot))
        self.assertFalse(self.tmux.read_all()[0].status.needs_attention)
        self.assertTrue(self.tmux.publish(replace(snapshot, generation="monitor-b")))
        self.assertTrue(self.tmux.read_all()[0].status.needs_attention)

    def test_pane_reuse_ignores_dead_owner_and_old_launcher_cleanup(self):
        first = self.launch(self.socket, self.tmux, self.pane, "codex")
        self.assertTrue(self.tmux.renew_lease(first.key.server, "monitor-a"))
        status = PublishedStatus(first.key, Phase.BLOCKED, "monitor-a", needs_attention=True)
        self.assertTrue(self.tmux.publish(status))

        os.kill(first.owner_pid, signal.SIGKILL)
        self.wait_for(lambda: not self.tmux.list_live())
        second = self.launch(self.socket, self.tmux, self.pane, "claude")
        self.assertNotEqual(first.key, second.key)
        self.assertFalse(self.tmux.publish(status))
        self.assertFalse(self.tmux.retire(first.key))
        view, = self.tmux.read_all()
        self.assertEqual(view.launch, second)
        self.assertFalse(view.status.needs_attention)
        self.assertTrue(self.tmux.retire(second.key))
        self.assertEqual(self.tmux.read_all(), ())

    def test_retirement_compares_the_claim_inside_the_tmux_command_queue(self):
        first = self.launch(self.socket, self.tmux, self.pane, "codex")
        original_write = self.tmux._conditional_write

        def interleave_replacement(guard, command, pane_id):
            os.kill(first.owner_pid, signal.SIGKILL)
            self.wait_for(lambda: not self.tmux.list_live())
            self.launch(self.socket, self.tmux, self.pane, "claude")
            return original_write(guard, command, pane_id)

        self.tmux._conditional_write = interleave_replacement
        self.assertFalse(self.tmux.retire(first.key))
        replacement, = self.tmux.list_live()
        self.assertEqual(replacement.harness, "claude")

    def test_pid_start_mismatch_counts_as_dead_and_allows_conditional_reap(self):
        launch = self.launch(self.socket, self.tmux, self.pane, "codex")
        identity_mismatch = TmuxAdapter(str(self.socket), process_starts=lambda pids: {
            launch.owner_pid: "different-start",
        })
        self.assertEqual(identity_mismatch.list_live(), ())
        self.assertEqual(identity_mismatch.read_all(), ())
        self.assertTrue(identity_mismatch.retire(launch.key))

    def test_same_pane_id_on_another_socket_and_replaced_epoch_are_isolated(self):
        socket, other, pane = self.start_server("another")
        first = self.launch(self.socket, self.tmux, self.pane, "codex")
        second = self.launch(socket, other, pane, "claude")
        self.assertEqual(first.key.pane_id, second.key.pane_id)
        self.assertNotEqual(first.key.server, second.key.server)

        stale_server = replace(first.key.server, started_at=first.key.server.started_at - 1)
        stale_key = replace(first.key, server=stale_server)
        self.assertFalse(self.tmux.renew_lease(stale_server, "stale"))
        self.assertFalse(self.tmux.retire(stale_key))
        self.assertFalse(other.retire(first.key))
        self.assertFalse(other.renew_lease(first.key.server, "other"))
        self.assertEqual(other.list_live(), (second,))

    def test_launch_inherits_token_and_failed_exec_clears_registration(self):
        inherit_path = self.root / "inherit.txt"
        payload = ("import os, pathlib, sys; pathlib.Path(sys.argv[1]).write_text("
                   "'\\n'.join(os.environ[k] for k in "
                   "('TMUX_AGENT_TOKEN', 'TMUX_AGENT_SOCKET', 'TMUX_AGENT_PANE', "
                   "'TMUX_AGENT_SERVER_PID', 'TMUX_AGENT_SERVER_STARTED_AT'))); "
                   "import time; time.sleep(30)")
        self.send(self.socket, self.pane, CLI + ["launch", "codex", "--", sys.executable,
                                                "-c", payload, str(inherit_path)])
        self.wait_for(inherit_path.exists)
        launch, = self.tmux.list_live()
        self.assertEqual(inherit_path.read_text().splitlines(),
                         [launch.key.token, str(self.socket.resolve()), self.pane,
                          str(launch.key.server.pid), str(launch.key.server.started_at)])
        os.kill(launch.owner_pid, signal.SIGKILL)
        self.wait_for(lambda: not self.tmux.list_live())

        result = self.root / "result.txt"
        command = shlex.join(CLI + ["launch", "codex", "--", str(self.root / "missing")])
        command += " ; printf '%s' $? > " + shlex.quote(str(result))
        self.command(self.socket, "send-keys", "-t", self.pane, "-l", command)
        self.command(self.socket, "send-keys", "-t", self.pane, "Enter")
        self.wait_for(lambda: result.exists() and result.read_text())
        self.assertEqual(result.read_text(), "127")
        raw = self.command(self.socket, "show-options", "-p", "-t", self.pane,
                           "-qv", "@agent_launch").stdout.strip()
        self.assertFalse(raw)

    def test_outside_the_pane_tty_cannot_claim_it(self):
        env = dict(os.environ, TMUX=f"{self.socket},0,0", TMUX_PANE=self.pane)
        result = subprocess.run(CLI + ["launch", "codex", "--", "true"], env=env, check=False)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(self.tmux.list_live(), ())
