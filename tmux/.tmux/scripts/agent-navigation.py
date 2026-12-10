#!/usr/bin/env python3
"""Show agent status and navigate panes in one tmux server."""

import argparse

from agent_state.adapters.tmux_adapter import TmuxAdapter
from agent_state.adapters.tmux_navigation import Navigation, pill, read_agents


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("pill", "pane", "session", "jump"))
    parser.add_argument("--socket", required=True)
    parser.add_argument("--client", default="")
    parser.add_argument("--session", default="")
    parser.add_argument("--pane", default="")
    args = parser.parse_args()

    tmux = TmuxAdapter(args.socket)
    agents, status_available = read_agents(tmux)
    if args.action == "pill":
        print(pill(agents, status_available))
        return

    session, current = args.session, args.pane
    if not session or (args.action == "jump" and not current):
        live_session, live_pane = tmux.navigation_context(args.client)
        session, current = session or live_session, current or live_pane
    navigation = Navigation(tmux, agents, status_available, client=args.client, session=session)
    if args.action == "jump":
        navigation.jump(current)
    elif args.action == "pane":
        navigation.pick_command_pane()
    else:
        navigation.pick_session_window()


if __name__ == "__main__":
    main()
