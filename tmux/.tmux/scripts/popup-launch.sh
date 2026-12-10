#!/usr/bin/env bash
# Popup launcher: pick dir → pick command → run in popup
# Usage: popup-launch.sh <pane_current_path>
source "$(dirname "$0")/lib.sh"

# Step 1 — Pick working directory
dir=$(pick_dir "$PWD") || exit 0
cd "$dir" || exit 1

# Step 2 — Pick command
cmds=$({ available_agents; printf '%s\n' "$EDITOR_CMD" "$SHELL_CMD"; })
cmd=$(pick_command "Pick command" "$cmds") || exit 0

# Step 3 — Launch using the same Claude/Codex wrappers as an interactive shell.
# The popup's own TTY cannot be registered as the pane behind it.
export PATH="$HOME/.local/bin:$PATH"
case "$cmd" in
  claude|codex)
    exec zsh -fc '
      rc=${ZDOTDIR:-$HOME}/.zshrc
      wrappers=${rc:A:h}/.zsh/agent-launch.zsh
      [[ -r "$wrappers" ]] && source "$wrappers"
      "$@"
    ' popup-agent "$cmd"
    ;;
  *) exec "$cmd" ;;
esac
