# Build the tmux agent-status core

Parent: ../plan.md

## Context

Step 1 recorded real Claude and Codex hooks and terminal captures. Codex
showed its usual input placeholder between two Stop events for the same
turn during a seven-second continuation. Claude restored the editor on
Escape without emitting Stop. The core must distinguish an observed editor,
a possible end to a turn, and a confirmed outcome. PermissionRequest can
also precede a visible modal. The core consumes these distinctions as
normalized observations. Step 3 translates each harness's hooks and
screen evidence into them.

The [acceptance cases](../../tmux/.tmux/tests/fixtures/agent-state/acceptance.md)
define attention and notification behavior. The existing [notification
watcher](../../tmux/.tmux/scripts/agent-notify.sh) uses a shared PID file and
scrapes panes. The current [tmux bindings](../../tmux/.tmux.conf) and
[shell launchers](../../shell/.zshrc) are used daily. Build a standalone
monitor and an explicit tracked-launch entry point for isolated testing.
Step 3 adds the first native adapters and screen probes. Step 4 connects the live
tmux bindings, pickers, and notification delivery.

Use Python 3.9-compatible standard library code under
`tmux/.tmux/scripts/agent_state/` and unittest under `tmux/.tmux/tests/`.
Build one vertical slice early so each piece can be tested through a real
pane. Use a fake harness, clock, and notification sink in tests.

## Component diagram and port interfaces

The domain core owns `Snapshot`, `Observation`, `AttentionEvent`, and
`reduce(snapshot, observation)`. The reducer returns an updated snapshot
and any attention events. The monitor owns the ports and calls the reducer.
Harness payloads, tmux addresses, screen captures, and notification delivery
stay in the adapters and monitor.

```text
 ADAPTERS / CONSUMERS           APPLICATION PORTS AND MONITOR       DOMAIN CORE
 ====================           =============================       ===========

 Claude / Codex / Cursor --+
 Pi extension -------------+--> UnixSocketIngress
 OpenCode plugin ----------+            |
                                        v
                                ObservationInput.submit
                                        |
                                        v
                               +---------------------+      +---------------------+
                               | Per-server monitor  |----->| reduce(snapshot,    |
                               |                     |      |        observation) |
                               | Validate launches   |      |                     |
                               | Serialize updates   |<-----| snapshot +          |
                               | Apply results       |      | attention events    |
                               +-----------+---------+      +---------------------+
                                           |
  Screen / sentinel <--- ReconciliationProbe
                                           |
        TmuxAdapter <--- LaunchRegistry ---+
                    <--- PaneVisibility ---+
                    <--- StatusProjection -+
                                           |
  Desktop notifier <---- AttentionDelivery-+
  or tmux notifier

  TrackedLauncher --> TmuxAdapter --> pane launch registration
  Pill / pickers / jump <------------ published tmux snapshots
```

Arrows into the application show observations being pushed. Arrows to
adapters show operations the monitor calls. A probe returns observations
through the same monitor and reducer path as a hook. The Unix socket
carries submissions from outside the monitor process.

The [CLI entry point](../../tmux/.tmux/scripts/agent-state-cli.py) exposes `launch` and
`inventory` for shell callers. The [tmux adapter](../../tmux/.tmux/scripts/agent_state/adapters/tmux_adapter.py)
implements registration, snapshot, and visibility operations. The CLI wires
it into the monitor through the port contracts. Run `agent-state-cli.py monitor`
inside tmux to start the standalone monitor, or supply `--socket` for an
isolated server. The `submit` command accepts a normalized v1 JSON observation
on standard input and sends it to the monitor.

```python
# The application implements this inbound port.
class ObservationInput(Protocol):
    def submit(self, message: ObservationEnvelope) -> None: ...


class LaunchRegistry(Protocol):
    def register(self, launch: LaunchRegistration) -> bool: ...
    def list_live(self) -> Sequence[LaunchRegistration]: ...
    def retire(self, launch: LaunchKey) -> bool: ...


class ReconciliationProbe(Protocol):
    def sample(self, request: ProbeRequest) -> Sequence[Observation]: ...


class StatusProjection(Protocol):
    def publish(self, snapshot: PublishedStatus) -> bool: ...
    def renew_lease(self, server: ServerInstance, generation: str) -> bool: ...
    def read_all(self) -> Sequence[PaneStatus]: ...


class PaneVisibility(Protocol):
    def selected_launches(self) -> Set[LaunchKey]: ...


class AttentionDelivery(Protocol):
    def notify(self, launch: LaunchKey, event: AttentionEvent) -> None: ...
```

- The tracked launcher uses `LaunchRegistry` to register a fresh token for
  its server and pane. `retire()` clears only the matching launch so a late
  exit cannot erase its replacement.
- A harness integration can submit observations through `ObservationInput`
  and use a probe only where it needs one. Codex can submit
  `CompletionCandidate` on Stop and rely on a screen probe for confirmation.
  Pi can submit `CompletionConfirmed` from `agent_settled`. Each
  `ProbeRequest` carries the state revision so the monitor can discard
  results from captures that began before a newer observation.
- One `TmuxAdapter` implements the registry, projection, and visibility
  ports. The projection attaches the launch token and monitor generation
  to each published snapshot. Reads check the registration and lease so
  old status cannot put a pane in the attention queue. A pane inventory row
  includes its launch, current status, and targets for any linked sessions.
- The monitor uses `PaneVisibility` to acknowledge viewed completions and
  suppress alerts under the focus policy. `AttentionDelivery` handles
  eligible alerts after the reducer returns an attention event.

### Target file layout

Step 2.3 establishes these boundaries in code.

```text
scripts/
  agent-state-cli.py             CLI and dependency wiring
  agent_state/
    reducer.py                   Pure state transitions and domain types
    ports.py                     Six Protocols and shared boundary records
    monitor.py                   Implements ObservationInput and calls outbound ports
    adapters/
      tmux_adapter.py            Registry, projection, and pane visibility
      unix_ingress.py            Socket transport for ObservationInput
```

The CLI wires concrete adapters into the monitor. The monitor imports
`ports.py` and `reducer.py`. The adapter modules depend on the port
contracts. Move shared records such as `LaunchKey` and `PublishedStatus`
out of the tmux adapter so the monitor and test doubles can share them
through `ports.py`.

Step 2.3 declares all six interfaces. It implements the observation input
in the monitor, adds its Unix socket adapter, and moves the existing tmux
adapter into `adapters/`. Tests use a fake probe and a recording attention
sink. Harness-specific probes and desktop notification delivery plug in
during the later adapter and cutover steps.

### Harness adapters

Steps 3 and 5 add harness integrations under `agent_state/adapters/`.

```text
adapters/
  sentinel_probe.py           Shared sentinel fallback
  harnesses/
    claude.py                 Claude Code hook and screen translation
    codex.py                  Codex hook and screen translation
    cursor.py                 Cursor Agent hook and screen translation
    pi/
      extension.ts            Pi native lifecycle and dialog reporting
    opencode/
      plugin.ts               OpenCode native lifecycle and dialog reporting
      screen_probe.py         OpenCode terminal fallback
```

Keep harness-specific hook names, payload parsing, and screen signatures
in the corresponding adapter. Native hooks and extensions submit
normalized observations through the observation input. Screen probes
implement the reconciliation port. The sentinel probe can be enabled
by any harness profile that supports it. Setup puts Pi and OpenCode
entry points where those tools can load them. Their source stays beside
the other harness adapters.

A snapshot answers what the pill and jump command should show now. An
attention event records a newly confirmed completion or blocker. Repeated
evidence can leave a pane in the attention queue without emitting another
event. A completion that settles in a pane already selected by an attached
client is acknowledged before publication. Desktop focus suppression alone
leaves off-pane completions unseen and jumpable. Visiting an open blocker
leaves it in the queue until the prompt is resolved.

Slice 1 defines the domain types and reducer. Slice 2 implements the tmux
ports and tracked launcher. Slice 3 adds observation ingress and the
monitor. Slice 4 exercises the full wiring with a fake probe and recording
notification sink. The harness-specific probes and the production
notification adapter are connected in later plan steps.

## Steps

1. **Define and test the reducer contract.** Introduce the normalized observation and snapshot types alongside the pure reducer. Cover startup, prompt, working, an observed editor, completion candidate, confirmed completion, cancel, failure, blocker candidate, confirmed blocker, blocker dismissal, and visit. Keep attention separate from phase, with one edge for each confirmed completion or newly opened blocker. A still-open blocker survives a visit. Replay fixture-derived *normalized* sequences, including a Codex candidate and editor placeholder followed by more work, Claude cancellation without Stop, and duplicate hook and screen evidence. Test quiet healthy turns, inconclusive captures, and a probe tagged with an older state revision. Inject time at the orchestration boundary and keep the reducer deterministic.

2. **Register instances and publish pane snapshots.** Add the explicit tracked-launch entry point and tmux adapter. Send all tmux commands to the explicit server socket and pane ID. Bind launch identity to server instance, pane, and new token, with owner PID and process-start identity for liveness. Verify ownership before claiming a pane and guard exit or stale cleanup against replacing a newer registration. Preserve the launched program's terminal, arguments, and exit status. Publish one encoded pane snapshot carrying the launch token and monitor generation, plus a server-level lease for freshness. Provide a minimal inventory read for verification and later consumers. Test with two splits in one window, linked windows, stale token and epoch, pane reuse, owner death or exec failure, and separate servers with coinciding pane IDs.

3. **Define the six ports and add the per-server monitor and bounded event ingress.** Create the target layout above. Wire the monitor through the port contracts and exercise it with test doubles for the outbound ports. Start the standalone watcher on demand for an explicit server. Use a private Unix stream socket and a per-server singleton lock. Define a small versioned message with a fixed size limit, read deadline, and bounded work per loop. Validate and correlate each observation against the current registration and root session or turn when present. Use one serialized writer for transitions and snapshots. On restart, invalidate projections from the old monitor generation and rebuild live registrations quietly. Reconcile owner death and server disappearance without relying on an exit hook. Test concurrent start attempts, a blocked or malformed sender, missing monitor, stale socket recovery, and delayed events after a launch or session switch. Report unavailable state through the read interface while the monitor lease is stale.

4. **Verify attention and recovery end to end.** Use a temporary tmux server, a fake interactive agent, and a recording notification sink. Send observations through the same client entry point future hook adapters will use. Verify one batch inventory can read the resulting snapshot, one attention edge follows duplicated completion evidence, and selecting the pane acknowledges that completion. Resolve visits from attached clients and their selected pane. Test no attached clients, two attached clients, open blockers during visits, and linked windows without duplicate attention. Kill and restart the watcher, replace a launch in the same pane, and repeat the run on a second named socket. Confirm that stale snapshots never create new attention and that the watcher does no terminal scraping for this slice.
