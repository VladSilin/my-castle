"""Start the production watcher with a test-only sink and command trace."""

from dataclasses import asdict
import json
from pathlib import Path
import runpy
import sys
from unittest.mock import patch


cli, socket, runtime_dir, log = sys.argv[1:]
sys.path.insert(0, str(Path(cli).parent))
entrypoint = runpy.run_path(cli)
Monitor = entrypoint["Monitor"]
TmuxAdapter = entrypoint["TmuxAdapter"]
submit = Monitor.submit
run = TmuxAdapter._run


def record(kind, **data):
    with Path(log).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"kind": kind, **data}) + "\n")


class RecordingAttention:
    def notify(self, launch, event):
        record("attention", launch=asdict(launch), event=asdict(event))


def trace_submit(monitor, message):
    submit(monitor, message)
    record("submitted", message=asdict(message))


def trace_tmux(adapter, *args, **kwargs):
    record("tmux", command=args[0])
    return run(adapter, *args, **kwargs)


with patch.object(Monitor, "submit", trace_submit), patch.object(TmuxAdapter, "_run", trace_tmux):
    sys.exit(entrypoint["run_monitor"](socket, runtime_dir, attention=RecordingAttention(), probes={}))
