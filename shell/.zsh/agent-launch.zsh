# Hand off in tmux when the status launcher is installed.
_launch_tmux_agent() {
  local harness="$1"
  shift
  local launcher="$HOME/.tmux/scripts/agent-state-cli.py"
  local binary
  if [[ -n "$TMUX" && -n "$TMUX_PANE" && -t 0 && -t 1 ]] &&
     binary=$(whence -p "$harness"); then
    if [[ -r "$launcher" ]] && (( $+commands[python3] )); then
      command python3 -B "$launcher" launch --if-interactive "$harness" -- "$binary" "$@"
      return $?
    fi
    if [[ -o interactive ]]; then
      if [[ ! -r "$launcher" ]]; then
        print -u2 -r -- "$harness: launching without tmux status. Stow the tmux package to install $launcher."
      else
        print -u2 -r -- "$harness: launching without tmux status. Put python3 on PATH to enable tracking."
      fi
    fi
  fi
  command "$harness" "$@"
}

claude() { _launch_tmux_agent claude "$@" }

# Load optional machine-specific defaults for both pane and popup launches.
typeset -ga CODEX_LAUNCH_ARGS
if [[ -r "${${(%):-%x}:A:h}/agent-launch.local.zsh" ]]; then
  source "${${(%):-%x}:A:h}/agent-launch.local.zsh"
fi

# MCP maintenance commands bypass the optional preflight so the helper
# can call Codex without recursing through the wrapper.
_codex_mcp_login() {
  local helper="$CODEX_PREFLIGHT_HELPER"
  local result
  if [[ ! -r "$helper" ]]; then
    print -u2 -r -- "Codex stopped before launch: gateway preflight helper is missing or unreadable at $helper. Install the configured helper or set CODEX_SKIP_MCP_LOGIN=1."
    return 2
  fi
  command python3 -B "$helper" launch "$(whence -p codex)"
  result=$?
  if (( result != 0 )); then
    print -u2 -r -- "Codex stopped before launch: gateway preflight failed (exit $result)."
  fi
  return "$result"
}

codex() {
  if [[ "${1:-}" != "mcp" && -n "${CODEX_PREFLIGHT_HELPER:-}" && -z "${CODEX_SKIP_MCP_LOGIN:-}" ]]; then
    _codex_mcp_login || return $?
  fi
  if [[ "${1:-}" == "mcp" ]]; then
    command codex "$@"
  else
    local -a model_args=()
    if [[ -n "${CODEX_DEFAULT_MODEL:-}" ]]; then
      model_args=(--model "$CODEX_DEFAULT_MODEL")
    fi
    local arg
    for arg in "$@"; do
      case "$arg" in
        --) break ;;
        --model|--model=*|-m|-m?*)
          model_args=()
          break
          ;;
      esac
    done
    _launch_tmux_agent codex "${CODEX_LAUNCH_ARGS[@]}" "${model_args[@]}" "$@"
  fi
}
