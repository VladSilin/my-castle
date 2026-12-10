#!/usr/bin/env python3
"""tmux-resurrect post-save-layout hook for interactive agent conversations."""

import argparse
from collections import defaultdict
from pathlib import Path
import subprocess

from agent_resume.adapters.claude import ClaudeResume, process_sessions
from agent_resume.adapters.codex import CodexResume
from agent_resume.core import Conversation, rewrite_layout
from agent_state.adapters.tmux_adapter import TmuxAdapter


PANE_FORMAT = "#{pane_id}\t#{pane_pid}\t#{session_name}\t#{window_index}\t#{pane_index}"


def tmux(*args):
    return subprocess.check_output(("tmux", *args), text=True, timeout=2)


def live_evidence(socket):
    try:
        if not socket:
            socket = tmux("display-message", "-p", "#{socket_path}").rstrip("\n")
        if not socket:
            return {}, {}
        output = tmux("-S", socket, "list-panes", "-a", "-F", PANE_FORMAT)
    except (OSError, subprocess.SubprocessError):
        return {}, {}
    locations, pane_pids = defaultdict(list), defaultdict(list)
    for line in output.splitlines():
        fields = line.split("\t")
        if len(fields) == 5 and fields[1].isdigit():
            pane, pid, *location = fields
            locations[pane].append(tuple(location))
            pane_pids[int(pid)].append(tuple(location))

    conversations = {
        location: Conversation(view.launch.harness, view.status.conversation_id)
        for view in TmuxAdapter(socket).read_all()
        for location in locations.get(view.launch.key.pane_id, ())
    }
    return pane_pids, conversations


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--socket")
    parser.add_argument("save_file", type=Path)
    args = parser.parse_args()
    pane_pids, conversations = live_evidence(args.socket)
    adapters = {"claude": ClaudeResume(process_sessions(pane_pids)), "codex": CodexResume()}
    before = args.save_file.read_text()
    after = rewrite_layout(before, adapters, conversations)
    if after != before:
        args.save_file.write_text(after)


if __name__ == "__main__":
    main()
