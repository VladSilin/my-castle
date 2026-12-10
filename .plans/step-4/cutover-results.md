# Claude and Codex daily cutover

Verified on December 9, 2026, with macOS, tmux 3.7b, Claude Code
2.1.332, and Codex CLI 0.172.0.

- Ran the real Claude and Codex CLIs in disposable tmux panes with local
  model responses and temporary homes. Both reported an unseen
  completion before hook setup. Claude's Bash approval and Codex's
  manual approval reported a blocker. The regular Codex wrapper's
  automatic review reported working and returned to idle on Escape.
  The existing model flags went through the launch wrappers.
- Found and fixed a screen-only Codex regression. The live TUI rendered
  `• Working` where the earlier fixtures showed `◦ Working`. A regression
  test verifies completion from the filled-bullet display.
- Verified rollback before removal on two disposable tmux servers.
  Switching back restored one legacy notification without replaying the
  monitor's prior alert or restarting the other server. The tmux
  fallback displayed a real status message in an attached test client.
  macOS Notification Center accepted one labeled check using the
  production AppleScript.
- Switched the daily server, reloaded its config, and restarted the
  monitor after removing the rollout switch. A detached test pane
  appeared in the daily inventory and pill. Verified the configured
  picker and attention bindings and removed the test session. The
  attached client's session selection stayed in place.
- Retired the legacy watcher, PID file handling, and status-only
  Cursor tags. Both Cursor aliases retained their window naming and
  restored automatic rename on normal exit in a disposable shell.
  The shared Claude sentinel probe remains available.
- The final suite passed 115 tests, including isolated tmux servers,
  hook setup, notifications, and the daily config bindings.

The real CLI smoke used synthetic model responses. Codex's gateway
preflight was stubbed. The checks covered the approval UI, status
projection, and dismissal, with production reviewer decisions outside
the test. The final daily server uses screen status with the user's
existing hook files. Linux desktop delivery and Ghostty foreground
suppression were tested with stubs. The macOS notification check
verified the delivery call. System settings govern banner presentation.

See the [shadow results](../step-3/shadow-results.md) for continuation,
error, resume, and additional Claude dialog coverage.
