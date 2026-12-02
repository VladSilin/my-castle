#!/usr/bin/env bash
set -eu

plugins_dir="$HOME/.tmux/plugins"
mkdir -p "$plugins_dir"

install_plugin() {
    local name="$1"
    local entrypoint="$2"
    local destination="$plugins_dir/$name"

    if [[ -f "$destination/$entrypoint" ]]; then
        return
    fi

    git clone "https://github.com/tmux-plugins/$name.git" "$destination"
}

install_plugin tmux-resurrect resurrect.tmux
install_plugin tmux-continuum continuum.tmux
