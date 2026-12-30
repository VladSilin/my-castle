#!/usr/bin/env bash
# Usage: session-create.sh [--clean] [working-directory]
source "$(dirname "$0")/lib.sh"

resurrect="$HOME/.tmux/plugins/tmux-resurrect/scripts"

restore_attached() {
  local temporary="$1" snapshot
  if [ -n "$temporary" ]; then
    trap 'tmux kill-session -t "$temporary" 2>/dev/null || true' EXIT
  fi
  source "$resurrect/helpers.sh"
  snapshot=$(last_resurrect_file)
  if ! grep -q '^pane[[:space:]]' "$snapshot" 2>/dev/null; then
    tmux display-message 'No saved tmux layout. Save one with prefix Ctrl-S.'
  else
    "$resurrect/restore.sh"
  fi
  exit 0
}

restore_layout() {
  local dir="$1"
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
  printf -v restore_command 'env TMUX=%q %q --restore-attached %q' \
    "$context" "$SCRIPT_DIR/session-create.sh" "$temporary"
  if [ -n "$TMUX" ]; then
    tmux run-shell -b -t "$target" "$restore_command"
  else
    tmux attach-session -t "$target" \; run-shell -b -t "$target" "$restore_command"
  fi
}

if [ "${1:-}" = --restore-attached ]; then
  restore_attached "$2"
fi

mode='Clean shell'
if [ "${1:-}" = --clean ]; then
  shift
  dir="${1:-$PWD}"
else
  dir="${1:-$PWD}"
  choices=("$mode")
  if [ -x "$resurrect/restore.sh" ]; then
    choices+=('Restore saved layout')
  fi
  mode=$(printf '%s\n' "${choices[@]}" | fzf --reverse --header 'Start tmux') || exit 0

  # A restored layout keeps its saved directories and session names.
  if [ "$mode" = 'Restore saved layout' ]; then
    restore_layout "$dir"
    exit $?
  fi
  [ "$mode" = 'Clean shell' ] || exit 0
  dir=$(pick_dir "$dir") || exit 0
fi

# fzf returns 1 on Enter when there is no matching row, and 130 on Escape.
query=$(
  {
    printf '%s\n' 'Use the next available tmux name'
    while IFS= read -r taken; do
      printf 'Taken: [%s] %s\n' "${taken:0:1}" "$taken"
    done < <(tmux list-sessions -F '#{session_name}' 2>/dev/null)
  } | fzf --reverse --print-query --header 'Session name (optional)'
)
status=$?
[ "$status" -le 1 ] || exit 0
name=${query%%$'\n'*}

name_args=()
[ -z "$name" ] || name_args=(-s "$name")
session=$(tmux new-session -d -P -F '#{session_id}' -c "$dir" "${name_args[@]}") || exit 1
[ -n "$session" ] || exit 1

if [ -n "$TMUX" ]; then
  tmux switch-client -t "$session"
else
  tmux attach-session -t "$session"
fi
