# Codex and Claude shadow results

Ran Claude Code 2.1.332 and Codex CLI 0.172.0 on macOS with tmux 3.7b.
Each harness had a disposable tmux server and temporary config home. A
loopback model stub supplied deterministic responses, tool requests, and
HTTP errors. The checks compared live pane output with the standalone
monitor's inventory. Desktop notifications were disabled throughout.

## Results

| Scenario | Claude Code | Codex CLI |
| --- | --- | --- |
| No active hooks | A first-seen completion stayed idle and quiet. | The trust dialog was skipped. The first-seen completion stayed idle and quiet. |
| Text-only completion | Native prompt start, followed by idle with unseen completion. | Native prompt start, followed by idle with unseen completion in embedded mode. |
| Escape during work | Returned to the editor without attention. | Interrupt returned to idle without attention. |
| Stop hook continuation | Remained working through a delayed second response. The final response generated attention. | Remained working through the continuation and generated attention at the final response. |
| Simulated API error | Returned to idle with no attention. | The error rendered and the pane was idle without attention. |
| Bash approval | The permission modal was blocked and jumpable. Escape returned to idle quietly. | The manual approval modal was blocked and jumpable. Escape returned to idle quietly. |
| Session change | `/clear` established a quiet baseline, and a new turn completed normally. | `resume` restored a prior thread in a new tracked launch with a quiet baseline. A new turn completed normally. |
| Question and plan prompts | Each displayed its own blocker reason. Declining returned to idle quietly. | No additional question or plan dialog was exercised. |
| Wrapper automatic review | Outside this harness's scope. | The wrapper routed the request to the loopback reviewer. Inventory showed working during review, then idle with unseen completion. No human blocker appeared. |

The automatic-review test sourced the existing `codex()` and
`_codex_mcp_login()` function bodies. A temporary preflight stub recorded
that the wrapper called it, without contacting the real gateway. A PATH
shim inserted the tracked launch while preserving the wrapper's
automatic review flag and explicit model override. The loopback reviewer
denied a harmless fixture command. This verified the real TUI rendering
and the status path under the shared daemon. It did not exercise a
production reviewer or live credentials.

Replaying the existing Claude sentinel check against the recorded viewport
matched the old behavior. It marked the open Bash dialog as awaiting and
the editor with a visible marker as quiet. The new path additionally
records completed turns for attention.

## Regressions from the shadow run

- Claude's rendered declines now settle quietly, and a transient `/clear`
  spinner cannot create a screen-only agent turn.
- A native turn start can carry a launch-keyed fingerprint of its first
  prompt line. A fast terminal result can be tied to that turn even when
  no baseline was captured. Prompt text stays outside the wire payload.
  When an identical prompt is repeated, a still-visible prior completion
  remains ineligible until the new work is observed.
- Codex's automatic-review progress is working evidence. The live
  progress and result viewports are recorded alongside the earlier hook
  and screen fixtures.

All 17 isolated scenarios passed after the fixes. The full local suite
passed 93 tests, including real tmux servers and private sockets.

## Coverage limits

Claude background-task UI and switching back to a previously retired
root session within one launch were not exercised live. The latter uses
screen evidence. Codex question and plan dialogs, additional themes and
viewport widths, and Linux runtime behavior still need separate coverage.
The shadow runs did not change daily configuration or exercise production
desktop delivery.
