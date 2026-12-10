# Agent status acceptance cases

Run reducer cases with a fake clock and notifier. Run CLI and tmux cases in
an isolated tmux server, with temporary harness configuration and a loopback
model stub. Hook and screen recordings are independent inputs. Deliver the
same logical transition through both inputs to exercise deduplication.

In the expected results, an alert means a desktop notification or tmux
notification request when the pane is off screen. Confirm focus suppression
separately. A fixture with no matching recording below is a required replay
or integration case whose live behavior still needs verification.

| Case | Given | When | Expected |
| --- | --- | --- | --- |
| Startup | New tracked launch | A start event and a ready editor are observed | Idle, zero alerts, no jump target. |
| Completion | Idle with a fresh submitted prompt | Render working, then emit Stop and render the ready editor | One unseen completion, one alert, and one jump target. Duplicate inputs leave those counts unchanged. |
| Fast Claude completion without hooks | A steady viewport has a known editor or completed transcript | A new prompt and verified completion appear between samples | Record one unseen completion when the pane is off screen. First sightings, history replay, and geometry changes stay quiet. |
| Visited completion | Working pane followed by a confirmed completion | Select its pane in an attached client | Clear unseen completion and the jump target. Keep the idle phase. |
| Cancellation | A turn is working | Press Escape. Codex may emit Interrupt, Claude can return to the editor without Stop | Idle, zero completion alerts, no unseen completion. A late Stop for the canceled turn cannot generate attention. |
| Continued turn | A regular Stop arrives while an independent hook or queued action keeps the turn active | The TUI still shows work, or a matching continuation starts before the candidate settles | Keep working and suppress the premature alert. The Codex input placeholder can appear during the continuation, so require stronger completion evidence. Alert once when the final completion settles. |
| Permission request | An off-screen turn is working | A request event arrives, then a real approval dialog renders | Keep working on request alone. Mark blocked on the confirmed dialog. Dispatch one alert and prioritize it for jumping. |
| Permission skipped | An approval candidate has no visible dialog | Another hook or authorization path resolves it automatically | Keep working, zero blocker alerts. |
| Permission resolution | A real blocker has been reported | Allow, deny, or dismiss. The modal goes away and the TUI resumes or returns to the editor | Clear the blocker promptly. Emit a completion alert only if the turn subsequently completes normally. Visiting an open modal leaves it jumpable. |
| Modal without hook | A live pane has no native callback for a question or plan prompt | A validated interactive screen signature confirms the modal | Blocked with the corresponding reason and one alert. |
| Claude hook missing | A tracked Claude session has no status hook | Screen confirms the editor or modal | Validated screen evidence supplies phase. A missing sentinel alone leaves unknown and zero alerts. |
| Codex hooks untrusted | User hook entries are present but inactive | A turn completes before trust, then another completes after trust | Screen reconciliation works before trust. Capture the end of the current turn as well as the editor, since the placeholder can appear during work. Matching hook and screen evidence after trust generate one alert. |
| Capture unavailable | A tracked pane cannot be captured during a screen-dependent transition | Capture fails, is empty, or lands while the pane is in copy mode or resizing | Remain explicitly inconclusive. No fabricated blocker, completion, or jump target. |
| Error | An active turn terminates with an API error | StopFailure or a validated error screen arrives | Clear working without a successful-completion alert. Derive readiness from the editor or leave unknown. |
| Stale event | An old launch or session has ended | A delayed hook arrives after pane reuse or session switch | Discard the event and preserve the replacement pane state and attention. |
| Quiet turn | A turn is known working and a hook-based adapter is quiet | Advance past several poll intervals without contradictory evidence | Keep working and send zero alerts. |
| Completion in a selected pane | An attached client already has the working pane selected | A completion settles | Publish idle with no unseen completion or jump target. Send zero alerts. |
| Desktop focus suppression | The terminal is frontmost and no attached client has the target pane selected | A completion settles | Suppress the desktop alert. Keep the completion unseen and jumpable until the pane is visited. |
| Blocker in a selected pane | An attached client already has the working pane selected | A blocker settles | Suppress the desktop alert. The open blocker stays visible and jumpable. |
