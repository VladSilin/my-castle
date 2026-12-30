# tmux config

Custom tmux configuration with agent-aware navigation and status indicators.

## Dependencies

- **tmux** (tested with 3.x)
- **fzf** — fuzzy finder for session/window/pane navigation
- **bash** — scripts use bash-specific features (`source`, arrays)
- **jq** — used by agent status line hooks in `~/.claude/settings.json`
- **python3** — agent status, navigation, and clipboard tools

## Agent integration

The launch pickers offer Claude Code, Codex, and Cursor Agent when their
binaries are available. Claude and Codex show status in the pill and pane
pickers. Cursor keeps its launch aliases, window naming, and ordinary
navigation.

The monitor uses native hooks when available and reconciles with the
agent's terminal screen. Claude's existing status line and its `👾`
marker can supply compatibility evidence. A marker disappearing on its
own leaves the status uncertain until the screen confirms a dialog.

## Shared agent status architecture

The shared monitor supports Claude Code and Codex. Cursor Agent, Pi,
and OpenCode follow after the first rollout.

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

The [CLI entry point](scripts/agent-state-cli.py) exposes `launch` and
`inventory` for shell callers. The [tmux adapter](scripts/agent_state/adapters/tmux_adapter.py)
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

### Claude and Codex launch tracking

The stowed zsh configuration uses the same wrappers for commands typed
in a pane and commands started by the agent and session pickers. The
wrappers track interactive launches, including resumes, and pass through
headless, administrative, and outside-tmux invocations. Tracked local
Codex launches automatically use a pane-local server when the installed
CLI supports it. The Codex wrapper also supports machine-specific
preflight, model, and approval options.

The launch pickers offer the agent binaries available in their command
path. Popup launches remain available and run in a separate terminal.
Pane status follows the program running in the pane behind the popup.

### Setting up agent tracking

Stow the `tmux` package and install tmux, Python 3, fzf, and the agent
CLIs you use. The tmux config starts the monitor on load and attach.
The `shell` package loads the launch wrappers in new zsh shells.

If you keep your own `.zshrc`, add this line using the path to your
checkout. The file defines the `claude` and `codex` shell functions, so
place it after any definitions you intend those wrappers to replace.

```zsh
source "$HOME/Programming/my-castle/shell/.zsh/agent-launch.zsh"
```

Codex launches with its normal settings on a fresh machine. To customize
the wrapper for one checkout, create the ignored file
`shell/.zsh/agent-launch.local.zsh`. For example:

```zsh
CODEX_PREFLIGHT_HELPER="$HOME/.local/bin/my-codex-preflight.py"
CODEX_DEFAULT_MODEL="gpt-5"
CODEX_LAUNCH_ARGS=(--no-alt-screen)
```

Each setting is optional. A preflight helper receives `launch` followed by
the Codex executable path. On a machine with a helper configured,
`CODEX_SKIP_MCP_LOGIN=1 codex` bypasses it for one launch.

From inside tmux, these checks cover the shell and the server:

```zsh
whence -w _launch_tmux_agent claude codex
python3 -B ~/.tmux/scripts/agent-state-cli.py doctor
python3 -B ~/.tmux/scripts/agent-state-cli.py inventory
```

The first command should identify the wrappers as functions. Run the
inventory command after launching an agent in another pane to confirm
registration. If the monitor is active and the agent is absent from the
inventory, check that the launch went through the wrapper in a foreground
tmux pane. If Codex exits before opening and reports a missing preflight
file, provision the helper for gateway use or use the skip setting above.
The wrapper prints a reason when preflight stops Codex before launch.
If an interactive pane launch continues without agent status, its warning
identifies the missing tmux scripts or Python, an unavailable monitor, or
a registration problem. A monitor warning does not prevent the agent from
launching.
Hook setup is optional for screen tracking. See
[Claude and Codex hook setup](#claude-and-codex-hook-setup) for native
hooks.

### Upgrading an existing machine

A machine that was stowed before the shared monitor needs a few one-time
steps after pulling. Run them from the checkout.

1. Link the new files, including `~/.zsh`.

   ```sh
   stow -R -t ~ shell tmux claude
   ```

   Name only the packages that machine uses.

2. Load the new config in each running tmux server. This also starts the
   monitor.

   ```sh
   tmux source-file ~/.tmux.conf
   ```

3. Stop the old watcher. Its script is gone from the checkout, but a
   process started before the pull keeps running and sends its own
   notifications alongside the monitor's.

   ```sh
   pkill -f agent-notify.sh
   ```

4. Open new shells, or run `exec zsh` in existing ones, to load the launch
   wrappers.

5. Relaunch running agents from those shells. An agent started before the
   upgrade stays out of the inventory until it is relaunched through the
   wrapper. `claude --resume` and `codex resume` reopen the conversation.

Then run the checks in [setting up agent tracking](#setting-up-agent-tracking).
`inventory` should list each relaunched agent.

### Claude and Codex hook setup

The Stow-managed Claude package already includes the status hooks. They
report only from a tracked launch with the tmux scripts installed. The
setup command below is available for Codex and for separate Claude
configurations.

Use the stowed CLI to preview, apply, or inspect the status hook setup.

```sh
python3 -B ~/.tmux/scripts/agent-state-cli.py setup --dry-run
python3 -B ~/.tmux/scripts/agent-state-cli.py setup
python3 -B ~/.tmux/scripts/agent-state-cli.py doctor
```

Add `--harness claude` or `--harness codex` to select one. Use
`setup uninstall` to remove this project's hook entries. The setup tool
uses `CLAUDE_CONFIG_DIR/settings.json` and `CODEX_HOME/hooks.json`, with
`~/.claude` and `~/.codex` as the respective defaults. Existing settings
and hooks stay in place. Setup skips linked settings files or linked
config directories by default, so a Stow-managed checkout stays clean.
Use `--allow-linked-config` only when you intend to update the link's
target. Before setup, or while native hooks are unavailable, tracked
panes use the screen profile when the monitor is running. Launches
still run if the monitor is unavailable.

Review Codex hooks in `/hooks` when its trust prompt appears. `doctor`
reports whether the managed entries are configured and whether the
selected server's monitor has a fresh lease. Run it from inside tmux
or pass `doctor --socket <path>`. Setup leaves the daily launchers and
bindings alone.

### Starting a tmux session

Run bare `tmux` with the stowed zsh wrapper, or press **prefix → N**
from tmux.

1. Pick a directory. **Current directory** is preselected.
2. Choose **Clean shell** or **Restore saved layout**. **Clean shell** is
   preselected and opens one shell in the chosen directory.
3. For a clean shell, enter a session name or leave it blank for tmux's
   normal automatic name. A restore skips this step.

Press **Enter** three times to start a normal, automatically named shell
session in the current directory. **Restore saved layout** appears when
tmux-resurrect is installed. It reopens the last saved workspace,
including the saved agent conversations. The restored sessions keep
their saved names and directories.

**Prefix → S** opens a clean shell in the current pane's directory and
only asks for a name. The name prompt highlights the first character of
each existing session, for example `Taken: [m] main`. Enter a new name
or leave it blank for the next automatic name. **Prefix → Ctrl-R**
restores the saved layout from inside tmux.

### Restoring agent conversations

Install tmux-resurrect with `~/.tmux/scripts/install-plugins.sh` and load
the stowed configuration with `tmux source-file ~/.tmux.conf`. On an
existing server, restart the agent monitor with **prefix → Shift-R**
after upgrading from the Claude-only save hook.

Save with **prefix → Ctrl-S** while the agents are running. Resurrect
records one resume command per recognized pane. Restore the saved layout
with **prefix → Ctrl-R**. Resurrect launches the saved process when it
recreates a pane. Panes that are already open keep running.

| Harness | Exact resume | When the conversation ID is unavailable |
|---------|--------------|------------------------------------------|
| Claude Code | `claude --resume <id>` uses an ID from the live launch or Claude's local CLI session records. The hook recognizes the executable path and can recognize a version-number executable when the foreground name and a live record agree. | A plain Claude launch becomes `claude --resume` and opens the conversation picker. |
| Codex | `codex resume <id>` uses the ID reported by hooks from a tracked local launch. | A local interactive launch becomes `codex resume` and opens the picker. This covers shared-daemon launches and sessions with hooks still awaiting trust. |

For exact Codex resume, install the hooks and start Codex from a tracked
tmux pane.

```sh
python3 -B ~/.tmux/scripts/agent-state-cli.py setup --harness codex
codex
```

Review and approve the managed hooks in Codex with `/hooks`. If
`SessionStart` ran before approval, relaunch Codex to capture its ID on
startup.

If a pane opens a picker unexpectedly, check the save hook and monitor
from inside the relevant tmux server.

```sh
tmux show-options -gv @resurrect-hook-post-save-layout
python3 -B ~/.tmux/scripts/agent-state-cli.py doctor --harness codex
python3 -B ~/.tmux/scripts/agent-state-cli.py inventory
```

The tmux option should point to `save-agent-sessions.py` and include
the server's socket. In the inventory, `status.conversation_id` shows
the ID from the active monitor when available. Claude can still resume
through its local records when that field is empty. Save again after
reloading the configuration or establishing a new conversation binding.
Exact resume requires evidence for that specific pane. For Codex, the
hook uses the picker instead of `--last`, since several panes can share
one working directory. Remote and headless Codex commands are excluded
by the default restore configuration.

#### Adding a resume adapter

[save-agent-sessions.py](scripts/save-agent-sessions.py) joins the saved
pane coordinates with the current server's live agent registrations and
conversation IDs. Agent state validates each binding against its live
launch and monitor lease. The [shared rewrite](scripts/agent_resume/core.py)
passes the saved command and optional conversation ID to a
`ResumeAdapter`. The adapter returns an argv tuple for exact resume or
a picker, or `None` to preserve the saved row. The rewriter handles
quoting and the Resurrect layout format.

1. Implement the harness's command matching and resume commands in
   [the resume adapters directory](scripts/agent_resume/adapters/).
   [Codex](scripts/agent_resume/adapters/codex.py) reuses native
   hook evidence. [Claude](scripts/agent_resume/adapters/claude.py)
   also accepts pane-local evidence from process records.
2. Register the adapter under the agent-state harness name in the save
   hook. If the harness lacks a conversation binding, add a reliable
   per-pane source or use its picker. The existing shared binding
   validator accepts UUIDs. A harness with a different ID format needs
   validation for that format.
3. Allow the generated command in [tmux.conf](../.tmux.conf). Scope
   the match to resume commands so Resurrect cannot replay headless or
   remote invocations in their place.
4. Cover exact resume, missing or invalid evidence, and unrelated
   commands in [the resume tests](tests/test_agent_resume.py). The
   [tmux integration tests](tests/test_agent_state_tmux.py) also
   exercise the Codex hook-to-save flow on a disposable server.

### Notifications

Config load and client attach ensure one monitor per tmux server.
`C-a R` restarts that server's monitor. Run `doctor` to check its lease
and the available hook integrations. From outside tmux, pass
`--socket <path>` to the status CLI.

On macOS, desktop alerts use Notification Center and stay quiet when
Ghostty is frontmost. Linux uses `notify-send`. If desktop delivery
fails, the worker shows a tmux status message. Foreground desktop
suppression still leaves attention available for panes you have yet to
visit.

### Pill and navigation

The pill shows the tracked agent total, open blockers (`⧑`), and unseen
completions (`✓`). It hides empty attention counts and counts a linked
pane once. A `?` in the pill means the monitor or inventory is unavailable.
The tracked count remains visible when the inventory can still provide it.
`C-a >` cycles through blockers and then unseen completions in
tmux order. Selecting a completed pane clears its mark, and the cycle
continues from that pane. A linked pane opens in the current session
when it has a target there. With no target, the jump reports whether
attention is clear, some statuses are unknown, no agents are tracked,
or agent status is unavailable.

`C-a m` groups tracked panes by harness and other panes by command.
`C-a g` keeps window names. Use Alt+Enter in its window picker to see
all panes across matching windows. Both pickers use `…` for working,
`○` for ready, `⧑` for blocked, `✓` for unseen completions, and `?`
for unknown status. Ordinary panes have no status glyph. Picking a pane
still works when the inventory fails to load. Previewing a pane leaves
its completion unread until you select it.

### Target file layout

Step 2.3 establishes these boundaries in code.

```text
scripts/
  agent-state-cli.py             CLI and dependency wiring
  agent-navigation.py            Status pill and navigation entry point
  agent_state/
    reducer.py                   Pure state transitions and domain types
    ports.py                     Six Protocols and shared boundary records
    monitor.py                   Implements ObservationInput and calls outbound ports
    adapters/
      tmux_adapter.py            Registry, projection, and pane visibility
      tmux_navigation.py         Inventory display and selection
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

The monitor uses the Codex screen adapter for shared-daemon sessions.
`agent-state-cli.py hook-config codex` prints hook entries for an isolated
configuration. For a tracked local launch, the launcher selects
`--no-daemon` when the installed CLI supports it. Native events also
require Codex hook trust. The shared app-server daemon can reuse the
first client's environment, so older CLI versions and explicitly remote
sessions use the screen path.
[Codex daemon documentation](https://github.com/openai/codex/blob/main/codex-rs/app-server-daemon/README.md)

When a tracked Codex pane shows `?`, the monitor can recover from its
local session log if a native hook supplied the session ID. A matching
turn completion can restore the check even when scrolling hides the
completion line. If the editor is visible and the monitor has no active
turn, a finished session record can clear `?` without raising a check.

`agent-state-cli.py hook-config claude` prints entries for a temporary
Claude settings file. A prompt starts a logical turn. Later callbacks
without a turn ID request a screen check, and the screen can confirm
permission, question, and plan dialogs.

The Claude profile can also use the existing `👾` status-line marker. It
first verifies the marker below the live editor for that launch and pane
size. After two trustworthy samples without the marker, an inconclusive
pane can show `possible_blocker` in the inventory. This hint creates no
alert or jump target. A verified dialog still reports `blocked`.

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

## Key bindings

| Binding | Action | Script |
|---------|--------|--------|
| `C-a s` | Fuzzy session switcher (ctrl-x=kill, single-char acceleration) | `scripts/session-switch.sh` |
| `C-a w` | Fuzzy cross-session window switcher | inline |
| `C-a Tab` | Switch to the previous window in the current session | inline |
| `C-a e` | Open clipboard file in a new editor window | `scripts/clipboard-edit.py` |
| `C-a S` | New clean shell in the current pane's directory | `scripts/session-create.sh --clean` |
| `C-a N` | Start a clean shell or restore the last saved layout | `scripts/session-create.sh` |
| `C-a C` | Spawn new agent window (pick agent → dir → name) | `scripts/agent-spawn.sh` |
| `C-a m` | Two-step pane finder (pick command or harness → pick pane) | `scripts/agent-navigation.py pane` |
| `C-a g` | Session-scoped pane jump by window name | `scripts/agent-navigation.py session` |
| `C-a >` | Cycle blockers and unseen completions | `scripts/agent-navigation.py jump` |
| `C-a ?` | Searchable hints popup | `scripts/hints.sh` |
| `C-a Space` | Quick agent or tool popup (pick directory → command) | `scripts/popup-launch.sh` |
| `C-a R` | Restart agent notification watcher | inline |

## Scripts

### Open a copied file

Copy a path, then press **Ctrl-a e**. The new window uses `$VISUAL`, then
`$EDITOR`, then `nvim`. Export your preferred editor before starting tmux;
editor arguments such as `EDITOR='nvim -R'` are supported.

Accepted references include plain or quoted paths (including spaces),
backtick-wrapped paths, Markdown links, local `file://` URLs, `file.py:42`,
`file.py:42:7`, `file.py:42-50`, and `file.py#L42-L50`. Vim/Neovim jump to the
starting line and column; other editors receive the file path only.

Absolute and `~/` paths open directly. Relative paths are checked against the
active pane's working directory, then each parent up to the Git checkout root
(including worktrees), with the nearest existing file winning. Outside Git,
only the pane directory is checked. Errors show a status-line message for seven
seconds and leave the current pane in place.
For references to another repository, copy an absolute path or switch to a pane
in that repository first.

Clipboard reads use `pbpaste` on macOS, `wl-paste` on Wayland, or `xclip` on X11.
On a headless/SSH host, the fallback is the latest tmux buffer: copy the reference
with tmux copy mode first. A remote tmux cannot read the local Mac clipboard
through `pbpaste`.

### Script inventory

All scripts live in `scripts/`. Shell scripts share config and picker helpers through `config.sh` and `lib.sh`.

| File | Purpose |
|------|---------|
| `config.sh` | Shell configuration for agent launchers and status refresh |
| `lib.sh` | Shared shell helpers for command and directory pickers |
| `agent-navigation.py` | Status pill, attention cycle, and pane and session pickers |
| `agent-spawn.sh` | Opens a new named agent window (pick agent → dir → name) |
| `session-switch.sh` | Session switcher with single-char acceleration and ctrl-x to kill |
| `session-create.sh` | Start a clean shell or restore the last saved layout |
| `session-list-fmt.sh` | Format session list with `[k]` unique-char prefixes for acceleration |
| `hints.sh` | Display searchable hints popup via fzf |
| `save-agent-sessions.py` | Resurrect save hook for reopening Claude and Codex conversations |

## iTerm2 notes

Enable **Use built-in Powerline glyphs** in iTerm2 profile settings for pixel-perfect rendering of the status bar pill edges (nerdfont half-round glyphs E0B6/E0B4).
