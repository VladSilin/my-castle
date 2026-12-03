#!/usr/bin/env python3
"""tmux-resurrect post-save-layout hook: make Claude Code panes resumable.

Resurrect saves a Claude pane as plain `claude`, which would restore as an empty
session. This rewrites it to `claude --resume <id>` in the save file (argv[1]).
IDs come from ~/.claude/sessions/<pid>.json, which is Claude Code's own internal
record. If none matches, save `claude --resume`, which opens the picker.
"""

import json
from pathlib import Path
import subprocess
import sys


def lines(*args):
    return subprocess.check_output(args, text=True).splitlines()


def sessions_by_pane():
    """Map (session, window, pane) to the Claude conversation running in it."""
    parents = dict(line.split() for line in lines("ps", "-A", "-o", "pid=,ppid="))
    panes = {}
    fmt = "#{pane_pid}\t#{session_name}\t#{window_index}\t#{pane_index}"
    for line in lines("tmux", "list-panes", "-a", "-F", fmt):
        pid, *location = line.split("\t")
        panes.setdefault(pid, []).append(tuple(location))

    records = []
    for path in (Path.home() / ".claude/sessions").glob("*.json"):
        try:
            record = json.loads(path.read_text())
            if record.get("entrypoint") == "cli":
                records.append((record.get("startedAt", 0), str(record["pid"]),
                                record["sessionId"]))
        except (OSError, ValueError, KeyError):
            continue

    found = {}
    for _, pid, session_id in sorted(records):  # newest wins
        # Records outlive crashes, so only trust one whose process is in a pane.
        while pid in parents and pid not in panes:
            pid = parents[pid]
        for location in panes.get(pid, []):
            found[location] = session_id
    return found


def main():
    save_file = Path(sys.argv[1])
    try:
        found = sessions_by_pane()
    except (OSError, ValueError, subprocess.CalledProcessError):
        found = {}

    output = []
    for line in save_file.read_text().split("\n"):
        fields = line.split("\t")
        # pane, session, window, active, flags, pane, title, :dir, active, command, :full command
        if fields[0] == "pane" and len(fields) == 11:
            command = fields[10][1:]
            session_id = found.get((fields[1], fields[2], fields[5]))
            if command.split(" ")[0] == "claude" and session_id:
                fields[10] = ":claude --resume " + session_id
            elif command == "claude":
                fields[10] = ":claude --resume"
        output.append("\t".join(fields))
    save_file.write_text("\n".join(output))


if __name__ == "__main__":
    main()
