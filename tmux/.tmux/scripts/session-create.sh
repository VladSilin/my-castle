#!/usr/bin/env bash
# Usage: session-create.sh [--clean] [working-directory]
source "$(dirname "$0")/lib.sh"

resurrect="$HOME/.tmux/plugins/tmux-resurrect/scripts"

restore_attached() {
  local temporary="$1" dir="$2" name="$3" snapshot session
  if [ -n "$temporary" ]; then
    trap 'tmux kill-session -t "$temporary" 2>/dev/null || true' EXIT
  fi
  source "$resurrect/helpers.sh"
  snapshot=$(last_resurrect_file)
  if ! grep -q '^pane[[:space:]]' "$snapshot" 2>/dev/null; then
    tmux display-message 'No saved tmux layout. Save one with prefix Ctrl-S.'
    if [ -z "$temporary" ] && [ -n "$name" ]; then
      tmux rename-session "$name"
      exit $?
    fi
  else
    "$resurrect/restore.sh"
  fi
  if [ -n "$name" ]; then
    session=$(tmux display-message -p -t "=$name" '#{session_id}' 2>/dev/null)
    if [ -z "$session" ]; then
      session=$(tmux new-session -d -P -F '#{session_id}' -c "$dir" -s "$name") || exit 1
    fi
    tmux switch-client -t "$session"
  fi
  exit 0
}

restore_layout() {
  local dir="$1" name="$2"
  local target temporary='' context restore_command
  target=$(tmux display-message -p '#{session_id}' 2>/dev/null)
  if [ -n "$target" ]; then
    # Resurrect treats a one-pane server as empty and can replace its only pane.
    temporary=$(tmux new-session -d -P -F '#{session_id}' -s "restore-$$") || return 1
  else
    # Resurrect recognizes and removes session 0 on a successful cold restore.
    target=$(tmux new-session -d -P -F '#{session_id}' -c "$dir") || return 1
  fi

  context=$(tmux display-message -p -t "$target" '#{socket_path},#{pid},0')
  if [ -z "$context" ]; then
    [ -z "$temporary" ] || tmux kill-session -t "$temporary"
    return 1
  fi
  printf -v restore_command 'env TMUX=%q %q --restore-attached %q %q %q' \
    "$context" "$SCRIPT_DIR/session-create.sh" "$temporary" "$dir" "$name"
  if [ -n "$TMUX" ]; then
    tmux run-shell -b -t "$target" "$restore_command"
  else
    tmux attach-session -t "$target" \; run-shell -b -t "$target" "$restore_command"
  fi
}

if [ "${1:-}" = --restore-attached ]; then
  restore_attached "$2" "$3" "$4"
fi

mode='Clean shell'
if [ "${1:-}" = --clean ]; then
  shift
  dir="${1:-$PWD}"
else
  dir=$(pick_dir "${1:-$PWD}") || exit 0
  choices=("$mode")
  if [ -x "$resurrect/restore.sh" ]; then
    choices+=('Restore saved layout')
  fi
  mode=$(printf '%s\n' "${choices[@]}" | fzf --reverse --header 'Start tmux') || exit 0
fi

# fzf returns 1 on Enter when there is no matching row, and 130 on Escape.
query=$(printf '%s\n' 'Use the next available tmux name' |
  fzf --reverse --print-query --header 'Session name (optional)')
status=$?
[ "$status" -le 1 ] || exit 0
name=${query%%$'\n'*}
if [ "$mode" = 'Restore saved layout' ]; then
  restore_layout "$dir" "$name"
  exit $?
fi
[ "$mode" = 'Clean shell' ] || exit 0

name_args=()
[ -z "$name" ] || name_args=(-s "$name")
session=$(tmux new-session -d -P -F '#{session_id}' -c "$dir" "${name_args[@]}") || exit 1
[ -n "$session" ] || exit 1

if [ -n "$TMUX" ]; then
  tmux switch-client -t "$session"
else
  tmux attach-session -t "$session"
fi
