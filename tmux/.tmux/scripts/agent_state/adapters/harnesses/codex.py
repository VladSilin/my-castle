"""Translate Codex CLI hooks and terminal evidence into status observations."""

import json
import re
import subprocess
from typing import Callable, Mapping, Optional, Tuple

from ...ports import LaunchKey, ObservationEnvelope, ProbeProfile, Viewport
from ...reducer import Observation, ObservationKind as Kind
from ..screen_probe import ScreenProbe
from ..screen_turns import ScreenReading, ScreenTurnClassifier, fingerprint, prompt_key
from . import launch_args
from .codex_rollout import CodexRolloutRecovery


TURN_EVENTS = {
    "UserPromptSubmit": Kind.TURN_STARTED,
    "PermissionRequest": Kind.BLOCKER_CANDIDATE,
    "Stop": Kind.COMPLETION_CANDIDATE,
    "Interrupt": Kind.TURN_CANCELLED,
}
HOOK_EVENTS = ("SessionStart", *TURN_EVENTS)
ROOT_STARTS = {"startup", "resume", "clear", "fork"}

EDITOR = "› Ask Codex to do anything"
PERMISSION_TITLES = {
    "Would you like to run the following command?",
    "Would you like to grant these permissions?",
}
PERMISSION_KEYS = "Press enter to confirm or esc to cancel"
MCP_APPROVAL_KEYS = "enter to submit | esc to cancel"
MCP_ALLOW_OPTION = re.compile(r"^1\. Allow(?:\s{2,}|$)")
MCP_CANCEL_OPTION = re.compile(r"^\d+\. Cancel(?:\s{2,}|$)")
WORKING = re.compile(r"^[◦•] (?:Working|Reviewing approval request) \(.*esc to interrupt\)$")
WORKED = re.compile(r"^(?:  |[▸▾] )(Worked for <?\d[\da-z ]* • \S.*)$")
EMBEDDED_ENV = "TMUX_AGENT_CODEX_EMBEDDED"


def interactive_launch(arguments):
    return launch_args.interactive(
        arguments,
        excluded_options={"-h", "--help", "-V", "--version"},
        excluded_commands={"a", "app", "app-server", "apply", "archive", "cloud",
                           "completion", "debug", "delete", "doctor", "e", "exec",
                           "exec-server", "features", "help", "login", "logout", "mcp",
                           "mcp-server", "migrate-nfs-db", "migrate-rollouts", "plugin",
                           "queue", "remote-control", "review", "sandbox", "unarchive",
                           "update"},
        value_options={"-a", "--ask-for-approval", "-c", "--config", "-C", "--cd",
                       "--enable", "--disable", "--remote", "--remote-auth-token-env",
                       "-m", "--model", "--local-provider", "-p", "--profile",
                       "-s", "--sandbox", "--add-dir"},
        list_options={"-i", "--image"},
    )


def _local_options(arguments: Tuple[str, ...]) -> Optional[Tuple[str, ...]]:
    options = arguments[:arguments.index("--")] if "--" in arguments else arguments
    if any(arg == "--remote" or arg.startswith("--remote=") for arg in options):
        return None
    return options


def tracked_command(command: Tuple[str, ...]) -> Tuple[str, ...]:
    """Use a pane-local server when this installed Codex supports it."""
    options = _local_options(command[1:])
    if options is None or "--no-daemon" in options:
        return command
    try:
        help_text = subprocess.run(
            (command[0], "--help"), capture_output=True, text=True, errors="replace", timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return command
    if help_text.returncode == 0 and re.search(r"^\s+--no-daemon(?:\s|$)", help_text.stdout, re.MULTILINE):
        return (command[0], "--no-daemon", *command[1:])
    return command


def hook_environment(arguments: Tuple[str, ...]) -> Mapping[str, str]:
    """Opt in only when Codex starts a server that belongs to this TUI."""
    options = _local_options(arguments)
    if options is not None and "--no-daemon" in options:
        return {EMBEDDED_ENV: "1"}
    return {}


def hook_context_is_local(environment: Mapping[str, str]) -> bool:
    return environment.get(EMBEDDED_ENV) == "1"


def _identifier(value: object) -> Optional[str]:
    return value if isinstance(value, str) and 0 < len(value) <= 1024 and "\x00" not in value else None


def translate_hook(launch: LaunchKey, payload: Mapping[str, object]) -> Optional[ObservationEnvelope]:
    if payload.get("agent_id") or payload.get("agent_type") or payload.get("is_subagent"):
        return None
    event = _identifier(payload.get("hook_event_name"))
    session = _identifier(payload.get("session_id"))
    if session is None:
        return None

    if event == "SessionStart":
        # Automatic compaction can run in the middle of the same turn.
        if _identifier(payload.get("source")) in ROOT_STARTS:
            return ObservationEnvelope(launch, session_id=session, bind_session=True)
        return None

    turn = _identifier(payload.get("turn_id"))
    kind = TURN_EVENTS.get(event)
    if turn is None or kind is None:
        return None
    evidence = prompt_key(launch, payload.get("prompt")) if kind == Kind.TURN_STARTED else None
    return ObservationEnvelope(launch, Observation(kind, turn, turn_evidence_key=evidence), session_id=session)


def hook_config(command: str) -> dict:
    return {"hooks": {
        event: [{"hooks": [{"type": "command", "command": command, "timeout": 1}]}]
        for event in HOOK_EVENTS
    }}


def _prompt_region(rows: Tuple[str, ...], launch: LaunchKey) -> Tuple[Optional[str], Tuple[str, ...]]:
    for index in range(len(rows) - 1, -1, -1):
        if rows[index].startswith("› ") and rows[index] != EDITOR:
            return prompt_key(launch, rows[index][2:]), rows[index + 1:]
    return None, ()


def _completion_markers(rows: Tuple[str, ...]) -> Tuple[str, ...]:
    """Fingerprint completed transcript blocks in viewport order."""
    start = None
    markers = []
    for index, row in enumerate(rows):
        if row.startswith("› ") and row != EDITOR:
            start = index
        elif start is not None and (worked := WORKED.fullmatch(row)):
            markers.append(fingerprint((*rows[start:index], worked[1])))
            start = None
    return tuple(markers)


def _permission_start(rows: Tuple[str, ...]) -> Optional[int]:
    footer = rows[-1].strip()
    for index in range(len(rows) - 2, max(-1, len(rows) - 16), -1):
        header = rows[index].strip()
        if footer == PERMISSION_KEYS and header in PERMISSION_TITLES:
            return index
        if footer == MCP_APPROVAL_KEYS and header == "Field 1/1":
            options = tuple(row.lstrip(" ›") for row in rows[index + 1:-1])
            if (any(MCP_ALLOW_OPTION.match(row) for row in options)
                    and any(MCP_CANCEL_OPTION.match(row) for row in options)):
                return index
            break
    return None


def _read(view: Viewport, launch: LaunchKey) -> Optional[ScreenReading]:
    rows = tuple(row.rstrip() for row in view.rows if row.strip())
    if not rows:
        return None
    permission = _permission_start(rows)
    if permission is not None:
        prompt, _ = _prompt_region(rows[:permission], launch)
        # The highlight moves when the user navigates within the same modal.
        dialog = tuple(row.lstrip(" ›") for row in rows[permission:])
        return ScreenReading("permission", prompt, fingerprint(dialog), reason="permission")

    editor = next((index for index in range(len(rows) - 1, max(-1, len(rows) - 6), -1)
                   if rows[index] == EDITOR), None)
    if editor is None or not any("? for shortcuts" in row or "← for agents" in row
                                 for row in rows[editor + 1:]):
        return None
    transcript = rows[:editor]
    prompt, region = _prompt_region(transcript, launch)
    for row in reversed(region):
        if WORKING.fullmatch(row) or row.startswith(("◦ Running ", "• Running ")):
            return ScreenReading("working", prompt)
        if row.startswith("■ Conversation interrupted"):
            return ScreenReading("cancelled", prompt)
        if row.startswith("■ ") and _is_error(row[2:]):
            return ScreenReading("failed", prompt)
        if WORKED.fullmatch(row):
            return ScreenReading("complete", prompt, completions=_completion_markers(transcript))
        if row == "• Blocked by hook":
            return ScreenReading("continued", prompt)
    return ScreenReading("ready", prompt)


def _is_error(payload: str) -> bool:
    if not payload.startswith("{"):
        return False
    try:
        event = json.loads(payload)
    except (ValueError, RecursionError):
        return False
    return isinstance(event, dict) and event.get("type") == "error"


class CodexScreenClassifier(ScreenTurnClassifier):
    def __init__(self):
        super().__init__(_read)


def profile(capture: Callable[[LaunchKey], Optional[Viewport]]) -> ProbeProfile:
    return ProbeProfile(
        ScreenProbe(capture, CodexScreenClassifier(), fallback=CodexRolloutRecovery(EDITOR)),
        interval_seconds=1,
    )
