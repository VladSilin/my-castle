# Add and shadow-test Codex and Claude status adapters

Parent: ../plan.md

## Context

The shared launcher, monitor, socket ingress, and snapshot inventory passed
step 2. Use them on a disposable tmux socket with the recording attention
sink. Live pickers, notifications, and launcher bindings switch over in
step 4. Temporary hook configuration is enough for this step. Step 4
adds setup and basic diagnostics for Claude and Codex.

The [Codex and Claude recordings](../../tmux/.tmux/tests/fixtures/agent-state/README.md)
cover startup, completion, continuation, cancellation, approval dismissal,
API error, and missing or untrusted hooks. Codex showed its normal input
placeholder during a seven-second continuation, between two Stop events
with the same turn ID. Claude restored a prompt after Escape without Stop,
and its recorded callbacks carry a session ID without a turn ID. Either
harness can display old completion lines after a later failure. The
[acceptance cases](../../tmux/.tmux/tests/fixtures/agent-state/acceptance.md)
define what becomes a jump target and what produces an attention event.

The [ports](../../tmux/.tmux/scripts/agent_state/ports.py) already support
native observations and revision-tagged probe requests. The
[monitor](../../tmux/.tmux/scripts/agent_state/monitor.py) samples at most
one eligible probe per tick. Adapter profiles can opt in to periodic
sampling or request checks on candidates alone. Sustained inconclusive
periodic evidence can expire quietly. Hook-only work has no screen
expiry. Time and scheduling live at the monitor boundary, and normalized
observations carry state changes.

Use the [harness adapter layout](../step-2/plan.md#harness-adapters).
Harness-specific code owns hook names, terminal signatures, and identity
translation. A hook may arrive in a separate process from the prior hook.
Codex can pass through its native turn ID. Claude needs a logical turn ID
assigned at the observed start and shared with its screen probe. Keep that
correlation in memory for the current launch and root session, serialized
with observation handling. When a callback has no reliable turn
correlation, use it to request a probe and require current-turn evidence
for any consequential transition. The socket carries bounded, allowlisted
metadata. Hook stdin may contain prompts and tool input, which remain in
the hook process. Keep diagnostics and persisted fixtures sanitized.

### Codex daemon routing

Codex CLI 0.172.0 can run hooks in a shared app-server daemon whose
environment comes from the first TUI. That environment cannot reliably
identify the pane for later clients. Native status reporting is enabled
only for tracked launches with an explicit `--no-daemon`. Shared-daemon
and remote launches use screen reconciliation. The launcher preserves the
user's backend choice. During shadow testing, cover the user's existing
auto-review settings and distinguish the daemon and embedded cases.
[Codex daemon documentation](https://github.com/openai/codex/blob/main/codex-rs/app-server-daemon/README.md)

Use `agent-state-cli.py hook-config codex` to generate standalone test hook
entries. Codex's own hook trust UI controls whether they run. Keep user
hook files and launcher configuration outside the fixture setup.

An isolated Codex 0.172.0 run against the loopback stub verified the ready
editor with untrusted hooks and a tracked completion with trusted hooks in
embedded mode. Fixture replays cover cancellation, continuations, API
errors, and the manual approval modal. Auto-review and additional dialog
shapes remain shadow-run cases.

### Claude turn correlation

A Claude `UserPromptSubmit` starts a logical turn within the registered
root session. Turnless `Stop`, `StopFailure`, and permission or dialog
callbacks request a probe. Only current screen evidence can settle work or
confirm a visible blocker. Late hints from an older binding are dropped.
A delayed idle notification cannot generate an attention event.

An isolated Claude Code 2.1.332 run against the loopback stub verified
native prompt delivery, a quiet Stop hook alongside an independent Stop
hook, `/clear` rebinding, and Escape cancellation. [Recorded dialog
viewports](../../tmux/.tmux/tests/fixtures/agent-state/claude-dialogs.json)
cover the question chooser and exit-plan confirmation. Returning to a
previously retired native session within one launch currently relies on
screen evidence. Resume variants and background-task UI remain shadow-run
cases.

[Shadow results](shadow-results.md) records the verified cases, regressions fixed during the run, and coverage limits.

## Steps

1. **Build shared capture and reconciliation support.** Write tests for a missing or dead pane, capture failure and timeout, empty capture, copy mode, size changes, and stale samples. Add a bounded tmux capture operation scoped to the registered socket and pane. Pass a verified viewport to a harness classifier, and associate the result with the launch and snapshot revision it sampled. Add candidate-triggered probes and periodic checks only for profiles with gaps, with a per-tick budget and fairness across panes. Test that a brief capture failure leaves valid state alone, sustained loss of screen-dependent evidence can downgrade to `unknown` quietly even without a pending candidate, and healthy hook-driven work survives the same passage of time. Use a fake clock for deadlines.

2. **Implement Codex hooks and screen classification.** Start with fixture tests for session and turn correlation, manual approval, Interrupt, API failure, untrusted hooks, and the seven-second continuation. Add `adapters/harnesses/codex.py` to translate the installed CLI's lifecycle hooks and classify verified working, current-turn completion, dialog, and error evidence. Use native turn IDs where available and synthesize a logical turn only when positive screen evidence establishes a start. Treat Stop and PermissionRequest as candidates. Check that editor visibility and historical completion text cannot complete a current turn, duplicates yield a single attention event, and cancellation clears work without a completion alert. Verify neutral hook output, including Stop, and normal CLI behavior when the monitor is unavailable.

3. **Implement Claude hooks and screen classification.** Write fixture tests for logical turn IDs across independent callbacks, a resumed or cleared root session, Escape without Stop, StopFailure, continuation, and old-session or subagent callbacks. Add `adapters/harnesses/claude.py` and bind the hook shim and classifier to the same per-launch correlation. Reconcile approval and question or plan dialogs against visible UI. Check dismissal, late completion after cancellation, and another hook continuing a turn. Exercise background work so a delayed idle notification alone cannot signal human attention or a completed turn. Keep hook output neutral and check coexistence with other configured hooks.

4. **Add the shared sentinel fallback.** Write tests for first samples, confirmed marker presence from the current launch, repeated disappearance, reappearance, older scrollback, unavailable captures, and pane reuse. Add `adapters/sentinel_probe.py` as an opt-in profile. Establish its baseline from the live status-line region and require trustworthy samples before recording a disappearance. A verified modal signature can confirm a blocker. A missing marker alone can report an inconclusive possible blocker, with zero alerts and no jump target. Exercise the existing Claude marker and confirm that positive native or screen evidence takes precedence over the fallback.

5. **Shadow-run both harnesses and record the results.** Start isolated Codex and Claude sessions using temporary hooks and the loopback model stub, then compare the shared inventory and recorded attention with each TUI. Cover normal and text-only completion, cancellation, continuation, modal confirmation and dismissal, errors, resume or clear, and missing or untrusted hooks. Capture and verify the existing Codex launcher's auto-review path separately from the recorded manual approval path, preserving preflight and model argument handling. Record any unverified dialog or version behavior and the resulting fallback. Keep desktop notifications disabled and verify the legacy status path can continue serving live panes until step 4.
