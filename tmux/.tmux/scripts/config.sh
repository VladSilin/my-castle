# Shared config for tmux scripts

# Agent launch choices for the launch pickers.
AGENTS=("claude" "codex" "cursor-agent")

# Tools
EDITOR_CMD="nvim"
SHELL_CMD="zsh"

# Project search
PROJECT_DIR="$HOME"
PROJECT_DEPTH=5

# Polling intervals (seconds)
STATUS_INTERVAL=1      # how often tmux re-evaluates the status bar
