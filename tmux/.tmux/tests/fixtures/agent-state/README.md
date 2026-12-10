# Codex and Claude interactive fixtures

[Claude Code 2.1.332](claude.json) and [Codex CLI 0.172.0](codex.json) were
run in separate panes on a disposable tmux 3.7b server on macOS. Both CLIs
used temporary configuration and a loopback stub that supplied deterministic
text, a delayed response, a harmless shell command, and an HTTP 400. Claude
used an explicit Bash ask rule. Codex used its on-request approval mode
with a mock command requesting approval. The recorded modals were dismissed
with Escape. The recorded Codex approval uses the vanilla CLI's manual
approval path. The everyday launcher's auto-review path was captured separately in
the shadow run.

Each scenario contains hook payloads in delivery order and named plain-text
viewports from `tmux capture-pane -p`. Each viewport preserves the 28
display rows, including blank rows. Hook payloads were allowlisted to
event, lifecycle, and identity fields. Session, turn, and tool IDs were
replaced with stable values within each file. Temporary working directory
and clock time were replaced in screen captures. Unrelated teardown events
from earlier sessions were removed. Prompts and model replies visible in
the viewports came from the fixture run.

| Scenario | Observed behavior |
| --- | --- |
| `completion` | Both emitted SessionStart, UserPromptSubmit, and Stop. Both rendered a completion line. |
| `cancelled` | Codex emitted Interrupt with the submitted turn ID. Claude emitted UserPromptSubmit only and restored the editable prompt after Escape. |
| `approval` | Both emitted PreToolUse and PermissionRequest and rendered an approval modal. The Claude modal was dismissed before its delayed notification. In Codex, dismissal emitted Interrupt. |
| `continuation` | A fixture-only Stop hook requested another response once. Both emitted two Stop events. Codex used the same turn ID and displayed its usual input placeholder during the seven-second continuation. Claude displayed its working indicator. |
| `error` | Claude emitted StopFailure for the mock HTTP 400. Codex emitted UserPromptSubmit and displayed the error, with no Stop captured. An earlier successful completion remained visible in the viewport. |
| `no-active-hooks` | Claude completed without any configured fixture hooks. Codex completed with installed but untrusted hooks and emitted no fixture events. |

The [Claude dialog viewports](claude-dialogs.json) were captured separately
using Claude Code 2.1.332 with the same loopback setup. They show a real
`AskUserQuestion` chooser and an `ExitPlanMode` confirmation with a stub
response. The fixtures preserve the rendered rows and replace the
temporary working directory.

The [Claude sentinel viewports](claude-sentinel.json) show the existing
`👾` marker in its live status-line position and its absence during a Bash
permission dialog. The test status command used the same glyph with a
fixed synthetic label.

The [Claude shadow viewports](claude-shadow.json) record declined question
and plan dialogs and the editor after `/clear`. The
[Codex automatic-review viewports](codex-auto-review.json) show the real
progress indicator and terminal response after the loopback reviewer
denied a harmless command.

A classifier must examine the current turn and live UI region. The input
placeholder and old completion lines can both remain visible while work is
in progress or after a later failure. See [acceptance cases](acceptance.md)
for the required status and attention behavior. These are recordings of
the stock CLIs under fixture configuration. Later recordings exercise Claude question and plan dialogs, Codex
resume, and the Codex wrapper's automatic approval review. Network
approval and terminal or theme variation remain separate integration cases.
