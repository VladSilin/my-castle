"""Inventory-backed view and picker policy for tmux navigation."""

from collections import defaultdict
from dataclasses import dataclass
import os
from pathlib import Path
import re
import subprocess
from typing import Optional

from ..reducer import Phase


SCRIPTS = Path(__file__).resolve().parents[2]
BLOCKER_MARK = "⧑"
COMPLETION_MARK = "✓"
READY_MARK = "○"
WORKING_MARK = "…"
UNKNOWN_MARK = "?"
BLOCKER_REASONS = {"permission": "approval", "question": "question", "plan": "plan"}


@dataclass(frozen=True)
class AgentDisplay:
    phase: Phase
    harness: Optional[str] = None
    unseen_completion: bool = False
    reason: Optional[str] = None

    def badge(self) -> str:
        if self.phase == Phase.BLOCKED:
            reason = BLOCKER_REASONS.get(self.reason)
            return f"{BLOCKER_MARK} {reason}" if reason else BLOCKER_MARK
        if self.phase == Phase.IDLE:
            return COMPLETION_MARK if self.unseen_completion else READY_MARK
        return WORKING_MARK if self.phase == Phase.WORKING else UNKNOWN_MARK


def read_agents(tmux):
    inventory = tmux.navigation_inventory()
    if inventory is None:
        return None, False
    return {(row.launch.key.server, row.launch.key.pane_id): AgentDisplay(
        row.status.phase, row.launch.harness,
        row.status.phase == Phase.IDLE and row.status.needs_attention, row.status.reason,
    ) for row in inventory.rows}, inventory.monitor_active


def pill(agents, status_available) -> str:
    if not agents and status_available:
        return ""
    statuses = (agents or {}).values()
    blocked = sum(agent.phase == Phase.BLOCKED for agent in statuses)
    completed = sum(agent.unseen_completion for agent in statuses)
    text = "#[bg=default,fg=#4F4946]#[bg=#4F4946,fg=#a782f7] 👾"
    if agents is not None:
        text += f" {len(agents)}"
    if not status_available:
        text += f" #[fg=#ee9b40]{UNKNOWN_MARK}"
    if blocked:
        text += f" #[fg=#ee9b40]{BLOCKER_MARK} {blocked}"
    if completed:
        text += f" #[fg=#b2e052]{COMPLETION_MARK} {completed}"
    return text + " #[bg=default,fg=#4F4946] "


def preferred_panes(panes, session):
    preferred = {}
    for pane in panes:
        key = (pane.server, pane.target.pane_id)
        if key not in preferred or pane.target.session_id == session:
            preferred[key] = pane
    return tuple(preferred.values())


def attention_cycle(panes, agents, session, current):
    blocked, idle = [], []
    for pane in preferred_panes(panes, session):
        agent = agents.get((pane.server, pane.target.pane_id))
        if agent and agent.phase == Phase.BLOCKED:
            blocked.append((pane, True))
        elif agent and agent.phase == Phase.IDLE:
            # A visit can clear completion before the next keypress. Keep
            # idle panes as positions in the cycle even when they go quiet.
            idle.append((pane, agent.unseen_completion))
    ordered = blocked + idle
    start = next((index + 1 for index, (pane, _) in enumerate(ordered)
                  if pane.target.pane_id == current), 0)
    return tuple(pane for pane, eligible in ordered[start:] + ordered[:start] if eligible)


class Navigation:
    def __init__(self, tmux, agents, status_available, *, client="", session=""):
        self.tmux = tmux
        self.agents = agents or {}
        self.status_available = status_available
        self.client = client
        self.session = session
        self.panes = tmux.navigation_panes()

    def _agent(self, pane):
        return self.agents.get((pane.server, pane.target.pane_id))

    def _show(self, message):
        self.tmux.show_navigation_message(message, self.client)

    def _switch(self, pane):
        if not self.tmux.select_navigation_pane(pane, self.client):
            self._show("Pane is no longer available")

    def jump(self, current):
        if not self.status_available or (self.agents and not self.panes):
            self._show("Agent status unavailable")
            return
        candidates = attention_cycle(self.panes, self.agents, self.session, current)
        for pane in candidates:
            if self.tmux.select_navigation_pane(pane, self.client):
                return
        unknown = sum(agent.phase == Phase.UNKNOWN for agent in self.agents.values())
        if candidates:
            self._show("Pane is no longer available")
        elif not self.agents:
            self._show("No tracked agents")
        elif unknown:
            panes = "pane has" if unknown == 1 else "panes have"
            self._show(f"No known attention · {unknown} {panes} unknown status")
        else:
            self._show("No agents need attention")

    def _header(self, title):
        return title if self.status_available else f"{title}  ·  Agent status unavailable"

    def pick_command_pane(self):
        groups = defaultdict(list)
        for pane in preferred_panes(self.panes, self.session):
            agent = self._agent(pane)
            group = agent.harness if agent and agent.harness else pane.command
            groups[group].append(pane)
        options = {self._group_label(name, len(panes), panes): (name, panes)
                   for name, panes in sorted(groups.items())}
        choice = _pick_command(self._header("Pick command:"), options)
        if choice in options:
            name, panes = options[choice]
            self._pick_pane(panes, f"{name} panes:")

    def pick_session_window(self):
        sessions = defaultdict(list)
        for pane in self.panes:
            sessions[pane.session_name].append(pane)
        session = _pick_command(self._header("Pick session:"), sessions)
        if session not in sessions:
            return

        groups = defaultdict(list)
        for pane in sessions[session]:
            groups[pane.window_name].append(pane)
        windows = {}
        for name, panes in sorted(groups.items()):
            count = len({pane.target.window_index for pane in panes})
            windows[self._group_label(name, count, panes)] = (name, panes)

        choice = next(iter(windows)) if len(windows) == 1 else _pick_command(
            self._header(f"{session} — pick window (⌥⏎=all):"), windows, allow_all=True,
        )
        all_panes = choice.startswith("GLOBAL:")
        if all_panes:
            choice = re.sub(r"^\[.\] ", "", choice.removeprefix("GLOBAL:"))
        if choice in windows:
            name, panes = windows[choice]
            if all_panes:
                self._pick_pane(panes, f"{name} panes ({session}):")
            else:
                self._switch(panes[0])

    def _group_label(self, name, count, panes):
        agents = [agent for pane in panes if (agent := self._agent(pane))]
        blockers = [agent for agent in agents if agent.phase == Phase.BLOCKED]
        badges = []
        if blockers:
            badges.append(blockers[0].badge() if len(blockers) == 1 else BLOCKER_MARK)
        if any(agent.unseen_completion for agent in agents):
            badges.append(COMPLETION_MARK)
        for phase, mark in ((Phase.IDLE, READY_MARK), (Phase.WORKING, WORKING_MARK),
                            (Phase.UNKNOWN, UNKNOWN_MARK)):
            if any(agent.phase == phase and not agent.unseen_completion for agent in agents):
                badges.append(mark)
        return "  ".join([f"{name} ({count})", *badges])

    def _pick_pane(self, panes, header):
        if len(panes) == 1:
            self._switch(panes[0])
            return
        options = {}
        for pane in panes:
            agent = self._agent(pane)
            target = pane.target
            label = f"{pane.session_name}:{target.window_index}.{pane.pane_index} {pane.window_name}"
            badge = agent.badge() if agent else ""
            options[target.address] = (pane, f"{label}  {badge}" if badge else label)

        # The first field is the stable selection and preview target. fzf
        # shows the friendly session/window name and badge in the second.
        rows = [f"{target}\t{label}" for target, (_, label) in options.items()]
        choice = _pick(
            ["fzf", "--reverse", "--header", self._header(header), "--delimiter", "\t", "--with-nth", "2..",
             "--preview", 'tmux -S "$TMUX_NAV_SOCKET" capture-pane -e -t {1} -p | grep -v "^$"',
             "--preview-window=right,70%,follow"],
            rows, env=dict(os.environ, TMUX_NAV_SOCKET=self.tmux.socket_path),
        )
        target, _, _ = choice.partition("\t")
        if target in options:
            self._switch(options[target][0])


def _pick_command(header, rows, *, allow_all=False):
    return _pick(["bash", "-c", 'source "$1"; enable_global="$3" pick_command "$2" "$(cat)"',
                  "tmux-picker", str(SCRIPTS / "lib.sh"), header, "1" if allow_all else "0"], rows)


def _pick(command, rows, *, env=None):
    if not rows:
        return ""
    try:
        result = subprocess.run(command, input="\n".join(rows) + "\n", stdout=subprocess.PIPE,
                                text=True, errors="replace", env=env, check=False)
    except OSError:
        return ""
    return result.stdout.removesuffix("\n") if result.returncode == 0 else ""
