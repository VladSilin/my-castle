"""Manage only this project's native hook entries in local user settings."""

from contextlib import contextmanager
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import shlex
import shutil
import stat
import subprocess
import tempfile
from typing import Callable, Iterator, List, Mapping, Optional, Tuple


MANAGED_FLAG = "--managed-status-hook"
STOW_CLAUDE_HOOK_COMMAND = (
    'if [ -n "${TMUX_AGENT_TOKEN:-}" ] && [ -r "$HOME/.tmux/scripts/agent-state-cli.py" ]; then '
    f'exec python3 -B "$HOME/.tmux/scripts/agent-state-cli.py" hook claude {MANAGED_FLAG}; fi'
)

_LOCATIONS = {
    "claude": ("Claude", "CLAUDE_CONFIG_DIR", ".claude", "settings.json"),
    "codex": ("Codex", "CODEX_HOME", ".codex", "hooks.json"),
}


@dataclass(frozen=True)
class HookTarget:
    harness: str
    label: str
    config: Path
    generate: Callable[[str], dict]

    @property
    def linked(self) -> bool:
        return self.config.is_symlink() or self.config.parent.is_symlink()


def hook_targets(adapters: Mapping, harness: Optional[str] = None) -> Iterator[HookTarget]:
    for name, adapter in adapters.items():
        if harness is None or name == harness:
            label, env, directory, filename = _LOCATIONS[name]
            config_home = Path(os.environ[env]).expanduser() if os.environ.get(env) else Path.home() / directory
            yield HookTarget(name, label, config_home / filename, adapter.hook_config)


def _read(path: Path) -> dict:
    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(content)
    except json.JSONDecodeError as error:
        raise ValueError(f"invalid JSON at line {error.lineno}, column {error.colno}") from error
    if not isinstance(data, dict):
        raise ValueError("expected a JSON object")
    return data


def _owned(handler: dict, harness: str) -> bool:
    command = handler.get("command")
    if handler.get("type") != "command" or not isinstance(command, str):
        return False
    if harness == "claude" and command == STOW_CLAUDE_HOOK_COMMAND:
        return True
    try:
        args = shlex.split(command)
    except ValueError:
        return False
    return (len(args) == 6 and args[1] == "-B" and Path(args[2]).is_absolute()
            and Path(args[2]).name == "agent-state-cli.py"
            and args[3:] == ["hook", harness, MANAGED_FLAG])


def _hook_groups(data: dict) -> Iterator[Tuple[str, list]]:
    hooks = data.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("expected an object in 'hooks'")
    for event, groups in hooks.items():
        if not isinstance(groups, list):
            raise ValueError(f"expected a list of groups for hook {event!r}")
        for group in groups:
            if (not isinstance(group, dict) or not isinstance(group.get("hooks"), list)
                    or not all(isinstance(handler, dict) for handler in group["hooks"])):
                raise ValueError(f"invalid handler group for hook {event!r}")
        yield event, groups


def _merge(data: dict, harness: str, additions: dict) -> dict:
    result = dict(data)
    hooks: dict = {}
    for event, groups in _hook_groups(data):
        remaining = []
        for group in groups:
            handlers = [handler for handler in group["hooks"] if not _owned(handler, harness)]
            if handlers == group["hooks"]:
                remaining.append(group)
            elif handlers or group.keys() - {"hooks", "matcher"}:
                remaining.append({**group, "hooks": handlers})
        if remaining or not groups:
            hooks[event] = remaining

    for event, groups in additions.items():
        hooks.setdefault(event, []).extend(groups)
    if hooks:
        result["hooks"] = hooks
    elif data.get("hooks"):
        result.pop("hooks")
    return result


@contextmanager
def _lock_parent(path: Path) -> Iterator[None]:
    # Lock the resolved containing directory so Stow aliases share a lock.
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise RuntimeError("another hook setup is using this directory") from error
        yield
    finally:
        os.close(fd)


def _atomic_write(path: Path, data: dict) -> None:
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o600
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=path.parent,
                                     prefix=f".{path.name}.", delete=False) as stream:
        staged = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), mode)
            os.fsync(stream.fileno())
            os.replace(staged, path)
        finally:
            staged.unlink(missing_ok=True)


def update_hooks(target: HookTarget, command: str, *, install: bool, dry_run: bool,
                 allow_linked_config: bool = False) -> str:
    if install and shutil.which(target.harness) is None:
        return f"skipped ({target.harness} executable missing)"
    if target.linked and not allow_linked_config:
        return "skipped (linked config; use --allow-linked-config to update its target)"
    resolved = target.config.resolve()
    additions = target.generate(command)["hooks"] if install else {}
    if install and not dry_run:
        resolved.parent.mkdir(parents=True, exist_ok=True)

    def change() -> bool:
        current = _read(resolved)
        updated = _merge(current, target.harness, additions)
        if updated == current:
            return False
        if not dry_run:
            _atomic_write(resolved, updated)
        return True

    if dry_run:
        changed = change()
    elif resolved.parent.exists():
        with _lock_parent(resolved):
            changed = change()
    else:
        changed = False

    if not changed:
        return "up to date" if install else "no managed hooks"
    if dry_run:
        return "would install" if install else "would remove"
    return "installed" if install else "removed"


def _version(executable: str) -> str:
    try:
        result = subprocess.run([executable, "--version"], capture_output=True, text=True,
                                errors="replace", timeout=3, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "version unavailable"
    lines = result.stdout.strip().splitlines()
    return lines[0] if result.returncode == 0 and lines else "version unavailable"


def hook_diagnostics(target: HookTarget) -> List[str]:
    executable = shutil.which(target.harness)
    lines = [f"{target.harness}: {_version(executable) if executable else 'executable missing'}"]
    try:
        config = _read(target.config)
        count = sum(_owned(handler, target.harness) for _, groups in _hook_groups(config)
                    for group in groups for handler in group["hooks"])
    except (OSError, ValueError) as error:
        lines.append(f"  hooks: unreadable ({error})")
    else:
        registration = f"{count} managed entries" if count else "not configured"
        lines.append(f"  hooks: {registration} in {target.config}")
        if target.harness == "claude" and config.get("disableAllHooks") is True:
            lines.append("  Claude settings have disableAllHooks enabled.")
    if target.linked:
        lines.append("  Setup skips this linked config unless --allow-linked-config is supplied.")
    if target.harness == "codex":
        lines.append("  Tracked local launches select --no-daemon when supported. Native hooks require trust in /hooks.")
    else:
        lines.append("  Native hooks run after workspace trust. Screen status can use the Sentinel fallback.")
    return lines
