# Cut over daily Claude and Codex status in tmux

Parent: ../plan.md

## Context

The [shadow run](../step-3/shadow-results.md) verified Claude and Codex on
disposable tmux servers. The daily config now uses the shared monitor
for both harnesses.
Cursor remains available in the launch and navigation flows. Its status,
plus Pi and OpenCode, lands in step 5.

The [CLI](../../tmux/.tmux/scripts/agent-state-cli.py) already provides
`launch`, `monitor`, `inventory`, and `hook-config`. The current
[Codex wrapper](../../shell/.zsh/agent-launch.zsh) does gateway preflight and applies
model and approval options. Preserve that behavior and established
daemon choice. The shared daemon uses the screen profile. Native Codex
status hooks require trust and an explicitly selected embedded backend.
For interactive Claude, preserve its current settings, existing hooks,
and the configured status-line command. Claude's sentinel now belongs
to the shared adapter.

The [tmux config](../../tmux/.tmux.conf) ensures a per-server monitor
on load and attach. `C-a R` restarts that server's monitor. See the
[cutover results](cutover-results.md) for the rollout and rollback checks.

The [navigation entry point](../../tmux/.tmux/scripts/agent-navigation.py)
reads the shared inventory for the pill, pickers, and attention cycle.
See the [acceptance cases](../../tmux/.tmux/tests/fixtures/agent-state/acceptance.md)
for attention behavior.

The agent and session pickers launch through the normal foreground
shell. The popup uses the same Claude and Codex wrappers in its own
terminal. The launcher's TTY check keeps the underlying pane's status
associated with the program actually running in it.

## Steps

1. **Add hook setup and diagnostics for Claude and Codex.** Write install, repeat-install, and uninstall tests using temporary homes with existing hooks and Stow-managed symlinks. Add a single setup entry point that registers only the project's hook commands in each harness's user configuration. Update files atomically while preserving unrelated entries and symlinks. Default to skipping linked settings and linked config directories, with an explicit opt-in to edit the target. Honor config directory overrides, support a preview, and report skipped or unavailable integrations. Add basic `doctor` output for installed versions, hook registration, fallback mode, and monitor availability. Let Codex handle hook trust in its own UI. Test with no hooks, existing user hooks, untrusted hooks, and either binary missing.

2. **Route normal interactive launches through tracking.** Test commands typed directly in zsh and started from the agent, session, and popup launchers. Add the handoff at the point the shell will run Claude or Codex. In the Codex wrapper, keep preflight, explicit model overrides, the optional default model, locally configured launch arguments, and the MCP bypass. Preserve arguments, exit status, workspace, window naming, and terminal behavior. Verify interactive resume and representative headless or administrative commands so the latter do not claim a pane. Verify outside-tmux use and repeated launches in a split or reused pane. Before setup, use the screen profile when the monitor is available. With no monitor, launches and ordinary navigation must still work. Launches do not install hooks or edit any config. Keep Cursor launch aliases and navigation available while its status is deferred.

3. **Wire monitor lifecycle and notifications per tmux server.** Use the explicit socket for startup and restart, including config reload and attach. Replace process-name-wide restarts with a server-scoped operation that validates ownership. Keep the legacy route available behind one temporary rollout switch and test that starting, switching, and rolling back can run only one notifier at a time. Implement the existing macOS notification and focus policy, Linux desktop delivery, and the tmux status-message fallback through the attention port. Test foreground suppression without acknowledging other panes, linked windows, duplicate edges, restart and reattach, and separate tmux servers. Use a recording sink for automated tests and a controlled delivery check for the live adapter.

4. **Move the pill and navigation indicators onto the shared inventory.** Test each existing status consumer before changing its read path. Fetch one inventory per invocation and use stable pane IDs plus session targets for linked windows. Follow the [pill and navigation behavior](#pill-and-navigation-behavior) below. Keep picker filters, previews, selection, and wraparound. Verify unknown or missing snapshots, a failed inventory read, a pane closing during selection, and Cursor still appearing in generic navigation. A preview may read a viewport for display. Status and jump decisions use the published snapshot.

5. **Verify rollout and remove the old status path.** Smoke-test real Claude and Codex launches with existing flags, completion, approvals, and navigation on an isolated socket. Exercise rollback and verify the old watcher can resume without duplicate delivery. Switch the daily configuration after those checks pass. Verify the new daily entry points and desktop notification behavior, then retire the rollback switch, old watcher and PID file handling, direct sentinel reads, legacy Claude discovery, status-only Cursor tagging, and stale instructions. Retain Cursor naming and navigation behavior and the shared sentinel probe. Re-run the relevant bindings and setup checks after cleanup, and record tested platforms and remaining capability gaps.

## Pill and navigation behavior

- The pill shows the tracked agent total, a blocker count marked `⧑`, and an unseen completion count marked `✓`. Hide zero-count attention groups. Count each pane once even when its window is linked into multiple sessions. For example, `👾 5  ⧑ 1  ✓ 2` means five tracked agents, one blocker, and two unseen completions.
- `C-a m` groups tracked panes by canonical harness name, so a version-named Claude process still appears under `claude`. Ordinary panes keep their command groups. `C-a g` keeps the user's window names. Both pickers use the same attention marks as the pill, can add a short blocker reason where space allows, and show `○` for ordinary idle panes.
- `C-a >` cycles through live blockers, then idle panes with unseen completions. Keep tmux order within each group. Visiting a completion clears its mark and leaves the current pane as the position from which to continue the cycle. Open blockers stay eligible until resolved. Ordinary idle panes are available through the picker. Prefer the current session's target when a pane is linked there.
- The pickers show `…` for working and `?` for unknown. The pill adds `?` only when the monitor or inventory is unavailable. With no jump target, distinguish healthy empty inventory, clear attention, partly unknown status, and unavailable status.
