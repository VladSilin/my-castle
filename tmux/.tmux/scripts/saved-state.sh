#!/usr/bin/env bash

show_snapshot() {
    local helpers="$HOME/.tmux/plugins/tmux-resurrect/scripts/helpers.sh"
    if [[ ! -r "$helpers" ]]; then
        printf 'Install tmux-resurrect with ~/.tmux/scripts/install-plugins.sh.\n'
        return
    fi

    source "$helpers"
    local snapshot
    snapshot=$(last_resurrect_file)
    if [[ ! -r "$snapshot" ]]; then
        printf 'No saved snapshot found. Press Ctrl+A, then Ctrl+S to save.\n'
        return
    fi

    local target timestamp
    target=$(readlink "$snapshot")
    timestamp=${target##*/}
    if [[ "$timestamp" =~ ^tmux_resurrect_([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})\.txt$ ]]; then
        printf 'Saved %s-%s-%s %s:%s:%s\n' "${BASH_REMATCH[@]:1}"
    else
        printf 'Snapshot %s\n' "$snapshot"
    fi

    printf '\n%-30s  %-16s  %s\n' 'PANE' 'COMMAND' 'WORKING DIRECTORY'
    awk -F '\t' '$1 == "pane" {
        sub(/^:/, "", $8)
        printf "%-30s  %-16s  %s\n", $2 ":" $3 "." $6, $10, $8
    }' "$snapshot"
}

show_snapshot | LESSSECURE=1 less -S -P 'Saved tmux state  |  q closes'
