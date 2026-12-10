"""Test-only foreground harness that submits normalized observations."""

import json
import os
import subprocess
import sys


cli, runtime_dir = sys.argv[1:]
launch = {
    "server": {
        "socket_path": os.environ["TMUX_AGENT_SOCKET"],
        "pid": int(os.environ["TMUX_AGENT_SERVER_PID"]),
        "started_at": int(os.environ["TMUX_AGENT_SERVER_STARTED_AT"]),
    },
    "pane_id": os.environ["TMUX_AGENT_PANE"],
    "token": os.environ["TMUX_AGENT_TOKEN"],
}
for line in sys.stdin:
    observation = json.loads(line)
    message = {"version": 1, "launch": launch, "observation": observation}
    subprocess.run([sys.executable, "-B", cli, "submit", "--runtime-dir", runtime_dir],
                   input=json.dumps(message), text=True, check=True, timeout=5)
