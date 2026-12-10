"""Translate interactive Claude Code hook hints and terminal cues."""

import re
from typing import Callable, Mapping, Optional, Tuple
from uuid import uuid4

from ...ports import LaunchKey, ObservationEnvelope, ProbeProfile, Viewport
from ...reducer import Observation, ObservationKind as Kind
from ..screen_probe import ScreenProbe
from ..screen_turns import ScreenReading, ScreenTurnClassifier, fingerprint, prompt_key
from ..sentinel_probe import SentinelFallback
from . import launch_args


ROOT_STARTS = {"startup", "resume", "clear", "fork"}
PROBE_HINTS = {"PermissionRequest", "Stop", "StopFailure", "SessionEnd"}
MODAL_TOOLS = {"AskUserQuestion", "ExitPlanMode"}
SESSION_COMMANDS = {"/clear", "/resume"}
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "PermissionRequest", "Stop",
               "StopFailure", "SessionEnd", "PreToolUse")
DIVIDER = re.compile(r"^\s*─{12,}\s*$")
DONE = re.compile(r"^[✻✽✶✢✳] .+ for \d+[hms](?: \d+[ms])* · done \S.*$")
STATUS_MARKER = "👾"


def interactive_launch(arguments):
    return launch_args.interactive(
        arguments,
        excluded_options={"-p", "--print", "-h", "--help", "-v", "--version",
                          "--bg", "--background", "--desktop", "--cloud"},
        excluded_commands={"help", "agents", "auth", "auto-mode", "doctor", "gateway",
                           "import", "install", "logs", "mcp", "plugin", "plugins",
                           "purge", "respawn", "rm", "setup-token", "stop", "kill",
                           "ultrareview", "update", "upgrade"},
        value_options={"--agent", "--agents", "--append-system-prompt", "--autocompact",
                       "-d", "--debug", "--debug-file", "--effort", "--fallback-model",
                       "--from-pr", "--model", "-n", "--name", "--permission-mode",
                       "--plugin-dir", "--plugin-url", "--prompt-suggestions",
                       "--remote-control", "--remote-control-session-name-prefix",
                       "-r", "--resume", "--session-id", "--setting-sources", "--settings",
                       "--system-prompt", "--system-prompt-snapshot", "--teleport",
                       "-w", "--worktree"},
        list_options={"--add-dir", "--allowedTools", "--allowed-tools", "--betas",
                      "--disallowedTools", "--disallowed-tools", "--file", "--mcp-config",
                      "--tools"},
    )


def _identifier(value: object) -> Optional[str]:
    return value if isinstance(value, str) and 0 < len(value) <= 1024 and "\x00" not in value else None


def hook_context_is_local(_environment: Mapping[str, str]) -> bool:
    # The tracked foreground Claude process runs its own hooks.
    return True


def translate_hook(launch: LaunchKey, payload: Mapping[str, object]) -> Optional[ObservationEnvelope]:
    if payload.get("agent_id") or payload.get("agent_transcript_path") or payload.get("is_subagent"):
        return None
    event = _identifier(payload.get("hook_event_name"))
    session = _identifier(payload.get("session_id"))
    if session is None:
        return None
    if event == "SessionStart":
        if _identifier(payload.get("source")) in ROOT_STARTS:
            return ObservationEnvelope(launch, session_id=session, bind_session=True)
        return None
    if event == "UserPromptSubmit":
        turn = _identifier(payload.get("turn_id")) or "claude-" + uuid4().hex
        return ObservationEnvelope(
            launch, Observation(Kind.TURN_STARTED, turn,
                                turn_evidence_key=prompt_key(launch, payload.get("prompt"))),
            session_id=session,
        )
    if event in PROBE_HINTS or (event == "PreToolUse" and _identifier(payload.get("tool_name")) in MODAL_TOOLS):
        # A late hint has no authority over the turn currently in the editor.
        return ObservationEnvelope(launch, session_id=session, reconcile=True)
    return None


def hook_config(command: str) -> dict:
    hooks = {}
    for event in HOOK_EVENTS:
        handler = {"hooks": [{"type": "command", "command": command, "timeout": 1}]}
        if event == "PreToolUse":
            handler["matcher"] = "AskUserQuestion|ExitPlanMode"
        hooks[event] = [handler]
    return {"hooks": hooks}


def _prompt_region(rows: Tuple[str, ...], launch: LaunchKey) -> Tuple[Optional[str], Tuple[str, ...]]:
    for index in range(len(rows) - 1, -1, -1):
        if rows[index].startswith("❯") and (text := rows[index][1:].strip()):
            if text.split(maxsplit=1)[0] in SESSION_COMMANDS:
                break
            return prompt_key(launch, text), rows[index + 1:]
    return None, ()


def _completion_markers(rows: Tuple[str, ...]) -> Tuple[str, ...]:
    """Fingerprint visible prompt-to-completion blocks in transcript order."""
    start = None
    markers = []
    for index, row in enumerate(rows):
        if row.startswith("❯") and (text := row[1:].strip()):
            start = index if text.split(maxsplit=1)[0] not in SESSION_COMMANDS else None
        elif start is not None and DONE.fullmatch(row):
            markers.append(fingerprint(rows[start:index + 1]))
            start = None
    return tuple(markers)


def _dialog(rows: Tuple[str, ...], launch: Optional[LaunchKey] = None) -> Optional[ScreenReading]:
    if not rows:
        return None
    tail = rows[-20:]
    labels = tuple(row.strip() for row in tail)
    reason = None
    if (labels[-1].startswith("Esc to cancel") and "Do you want to proceed?" in labels
            and any(label.lstrip("❯ ").startswith("1. Yes") for label in labels)
            and any(label.lstrip("❯ ").startswith("2. No") for label in labels)):
        reason = "permission"
    elif (labels[-1].startswith("Enter to select") and "Esc to cancel" in labels[-1]
          and any(label.startswith("☐ ") for label in labels)
          and any(label.endswith("Type something.") for label in labels)):
        reason = "question"
    elif ("Exit plan mode?" in labels and "Claude wants to exit plan mode" in labels
          and any(label.lstrip("❯ ").startswith("1. Yes, and switch to") for label in labels)
          and any(label.lstrip("❯ ").startswith("2. No") for label in labels)):
        reason = "plan"
    if reason is None:
        return None
    # Use the first modal divider following the echoed prompt. Dialog choices
    # start below it, and moving the selected choice does not change the ID.
    dividers = [index for index, row in enumerate(rows) if DIVIDER.fullmatch(row)]
    start = dividers[-1] if dividers else len(rows)
    if reason == "question" and len(dividers) > 1:
        start = dividers[-2]
    prompt = _prompt_region(rows[:start], launch)[0] if launch else None
    signature = fingerprint(tuple(row.strip().lstrip("❯ ").strip() for row in rows[start:]))
    return ScreenReading("dialog", prompt, signature, reason=reason)


def _editor_row(rows: Tuple[str, ...]) -> Optional[int]:
    return next((index for index in range(len(rows) - 2, max(0, len(rows) - 8), -1)
                 if rows[index].startswith("❯") and DIVIDER.fullmatch(rows[index - 1])
                 and DIVIDER.fullmatch(rows[index + 1])), None)


def status_rows(view: Viewport) -> Optional[Tuple[str, ...]]:
    rows = tuple(row.rstrip() for row in view.rows if row.strip())
    editor = _editor_row(rows)
    if editor is not None:
        # Claude puts the custom status line immediately below the editor's lower rule.
        return rows[editor + 2:editor + 3]
    if _dialog(rows) is not None:
        return ()
    if rows and "Esc to cancel" in rows[-1] and any(DIVIDER.fullmatch(row) for row in rows[-20:]):
        return ()
    return None


def _read(view: Viewport, launch: LaunchKey) -> Optional[ScreenReading]:
    rows = tuple(row.rstrip() for row in view.rows if row.strip())
    modal = _dialog(rows, launch)
    if modal is not None:
        return modal

    editor = _editor_row(rows)
    if editor is None:
        return None

    draft_text = rows[editor][1:].strip()
    draft = prompt_key(launch, draft_text)
    prompt, region = _prompt_region(rows[:editor - 1], launch)
    if prompt is not None and any("esc to interrupt" in row.lower() for row in rows[editor + 2:]):
        return ScreenReading("working", prompt, draft=draft)

    for row in reversed(region):
        if DONE.fullmatch(row):
            return ScreenReading("complete", prompt, draft=draft,
                                 completions=_completion_markers(rows[:editor - 1]))
        if row.startswith("⏺ API Error:"):
            return ScreenReading("failed", prompt, draft=draft)
        if (row.startswith("⏺ Declined to answer Claude's questions:")
                or row.lstrip(" ⎿\u00a0").startswith(("Interrupted · What should Claude do instead?",
                                                       "Rejected Claude's plan:"))):
            return ScreenReading("cancelled", prompt, draft=draft)
    return ScreenReading("ready", prompt, draft=draft)


class ClaudeScreenClassifier(ScreenTurnClassifier):
    def __init__(self):
        super().__init__(_read)


def profile(capture: Callable[[LaunchKey], Optional[Viewport]]) -> ProbeProfile:
    fallback = SentinelFallback(STATUS_MARKER, status_rows)
    return ProbeProfile(ScreenProbe(capture, ClaudeScreenClassifier(), fallback=fallback), interval_seconds=1)
