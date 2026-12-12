# CLI workflows

Install using [INSTALL.md](../INSTALL.md). Use `./rodex` from the checkout or `rodex`
through the installed shim.

```bash
rodex _help
rodex _version
rodex _running
```

`_help` is Rodex's command reference and does not resolve Codex, tmux, or the database.
`_version` reports the invoked Rodex CLI installation's contracts, not the retained
implementation of an already-running session. Its installation identifier is not a
Git commit. Native `--help` and `--version` belong to Codex. The authoritative grammar is
[`COMMAND_SPECS`](../src/rodex/command_contract.py), not a copied option table.

## Invocation routing

```bash
rodex
rodex 'Review this project'
rodex -- 'resume'
rodex SESSION
rodex resume SESSION
rodex SESSION --force-old
rodex --detailed
rodex SESSION --detailed
rodex _detach SESSION
```

- No arguments or characterized interactive Codex options with at most one prompt
  create a managed runtime. `-- TOKEN` forces a prompt, bypassing selector/subcommand
  interpretation. A recognized initial prompt passes through [prompt admission](PROMPT_SUBMISSION_FLOW.md).
- A matching permanent name, alias, or linked Codex UUID opens the same Rodex session.
  An unresolved ordinary bare token becomes a prompt; unmatched explicit
  `resume SELECTOR` is delegated unchanged to Codex.
  `--force-old` is consumed only for a recognized owned selector (bare or explicit
  `resume`); otherwise the original invocation passes unchanged to Codex. Native
  commands, option values, and literal prompts after `--` retain their meaning.
- An unregistered canonical Codex UUID is checked through a transient App Server.
  A persisted, non-ephemeral thread can be adopted into a new Rodex session. An exact
  missing-thread result makes the UUID text a prompt; other errors are not absence.
- Native subcommands, external remote options, multiple positionals, and uncertain or
  malformed option forms pass through with native streams, signals, and exit status.
  The characterized grammar is [Codex 0.151.0](../src/codex_cli_contract/v0_151_0.py),
  with [confirmed newer command names](../src/codex_cli_contract/__init__.py)
  reserved for native delegation, including `migrate-nfs-db`. Exact underscore commands are local.

Routing authority: [`UnifiedRodexApplicationPipeline`](../src/rodex/application_pipeline.py).

## Detailed reasoning summaries

Run `rodex --detailed` for a new session. To resume an existing session, exit
Codex with `/exit` and wait for the shell prompt. Detaching leaves the runtime
alive. From the intended workspace, run either of these forms.

```bash
rodex SESSION --detailed
rodex resume SESSION --detailed
```

Rodex supplies `model_reasoning_summary="detailed"` to that Codex launch. Model
and reasoning effort keep their normal settings. A live session refuses the
flag without stopping or changing the runtime. Use `rodex SESSION` to reattach.
The suffix is consumed only for a recognized Rodex selector. Other native
commands, unmatched selectors and option values keep their original arguments.
`rodex -- --detailed` supplies literal prompt text.

Codex controls the default terminal view. Use `/rodex light` to see labeled
public summaries alongside commentary and `/rodex dark` to return to Codex.
The provider can supply just a heading or no text. After a turn, check what
Codex saved with a main-thread snapshot.

```bash
rodex _trace SESSION --summaries --limit 3
```

The JSON includes the last applied summary setting for each turn, reasoning
item counts and any public summaries. A null setting means no applied setting
was observed. The limit selects the latest turns, defaulting to 200.
`has_unverified_tail` means newer log bytes were excluded from this snapshot.
Check `rodex _stats-status SESSION` if the checkpoint stops advancing.

## Command-policy check

Managed runtimes offer a native shell-command hook. It evaluates direct `find`/`rg`
workflows before the narrow rule denying standalone integer sleeps below 10 seconds.
Exact decisions and interception scope are defined in
[native command policy](SECURITY.md#native-command-policy).

`Rodex policy allowed: COMMAND` appears in the session's tmux status bar for five
seconds from interception. A command such as `sleep 10` can finish after the notice
disappears. "Allowed" is a policy decision, not execution/completion evidence.
Rapid updates coalesce; safety warnings and sharing notices take priority. Policy
rows preserve `CTRL-B MODE` and then restore the normal bar. They are not chat
messages or a persistent command log.

The sole enabled Rodex hook normally qualifies for
[automatic admission](SECURITY.md#hook-admission-and-resume). If it still needs
trust and another enabled native hook is present:

1. Run `rodex _policy-setup` to open the native review UI.
2. Use `/hooks`, review and trust the individual Rodex `PreToolUse` hook, then exit.
3. Start a fresh managed runtime to use the reviewed configuration.

Unsupported, disabled, unexpected, or unverifiable Rodex hooks remain inactive.
The inactive notice also lasts five seconds; metadata remains so a later attach can
repeat the reminder. Successful admission clears that stale state. For a saved
session that times out before attachment, use the
[resume diagnosis](OPERATIONS.md#startup-and-resume-failures); fresh-start success alone does
not verify native resume preflight.

## Open, detach, and resume

A live selector reattaches only after exact identity verification. An ended runtime
resumes the saved Codex thread. If the thread is missing, Rodex keeps the link
unchanged. Check that `CODEX_HOME` points at the original history before retrying.
Codex reports the same error for an empty session and a saved session in another home.

For a session you know was never used, `rodex _recover-empty NAME` retries the exact
thread and allows a fresh Codex ID only if the lookup reports it missing and Rodex
has no recorded history. Add `--detach` to leave it running without attaching.
Recovery requires an owned name. It refuses live sessions and reports replacement
IDs on stderr. An incomplete analytics record alone never authorizes replacement.
The Rodex identity and permanent name survive. A resumed runtime uses the resumer's
current working directory, not a permanently pinned original workspace.

After an implementation update, opening a supported retained live session upgrades
that session only when its thread is idle, preserving its thread, cwd, and name.
Busy turns report commands to retry once idle or reconnect without upgrading:

```bash
rodex SESSION --force-old
rodex resume SESSION --force-old
```

This attaches through the retained installation, including during a busy turn,
without stopping, restarting, or sending model input. It also skips an available
idle upgrade. When missing history prevents an idle live-runtime upgrade, the refusal
includes this reconnect command. Ended runtimes require normal resume under the
saved-thread rules above; `--force-old` cannot recreate them.
If an idle older runtime has lost an App Server or native TUI process record,
ordinary reopening reports that the upgrade was skipped and uses this same verified
attachment path automatically. `_detach SESSION` likewise keeps the existing runtime
and reports its identities without attaching. This does not restore the missing
records or update the running implementation.
[Retained-runtime handoff](RUNTIME_ISOLATION.md#retained-runtime-upgrade) defines
admission and ownership.

`_detach` follows the create/open/resume flow without attaching and reports identities
as JSON. `_running` reports unverified or unregistered sessions separately; it does
not silently adopt or delete them. [Lifecycle authority](RUNTIME_ISOLATION.md) explains
why a timeout cannot be treated as a dead runtime.

- Outside an exit countdown, `Ctrl-D` and `Ctrl-b d` detach only the invoking client
  and leave the runtime alive.
- With the default prefix, `Ctrl-b m` toggles mouse mode for the current managed
  session and briefly displays `Mouse: ON/OFF` with tmux's message styling. Rodex
  installs that fallback only when `prefix/m` is unbound or still tmux's stock
  pane-mark action; any other user binding wins.
- Shared `Ctrl-C` detaches that client. Private `Ctrl-C` shows a four-second exit
  countdown in the task bar: `d` detaches, `q` quits immediately, and any other key
  cancels without forwarding that key to Codex. With no input, the exact runtime
  exits after four seconds. Ownership/topology is checked again before exit; if
  another client has attached, only the invoking client detaches. External process
  signals do not enter this keyboard warning. `Ctrl-C` is not a normal Codex interrupt key.
- Exiting the Codex TUI ends its runtime; opening the name can resume later.

Attach/detach/exit banners use the current display name. The attached client process
title is `rodex_<display_name>` with hyphens replaced by underscores.

`_alias SESSION NAME` assigns a preferred name; `--force` replaces an existing alias.
An effective live-name change attempts one `RODEX_AUTO_INFO` prompt: start only when
idle, or steer the observed active turn. Offline/unchanged names send none. Notification
failure does not roll back the committed name. This is a model-input side effect,
not merely a display rename; see
[`ExactTurnMutationCoordinator.alias_transition`](../src/rodex/exact_turn_mutation.py).
Post-commit refresh errors identify the committed name. An uncertain announcement
retains its dispatch identity and reports an exact `_dispatch-status` command.
Repeating the same alias does not retry the announcement.

## Observe without guessing completion

- `_context --json` verifies the invoking pane's identity and attached-client snapshot.
  Inherited `TMUX`/`TMUX_PANE` are addresses, not authority; inspect the thread for cwd.
- `_cat SESSION` is a finite plain-text snapshot of the immutable primary pane.
- `_tail SESSION` prints the last 10 retained terminal lines and exits. `-5` or
  `-n 5` selects the last five lines; `-10000` prints up to 10,000 available lines.
  Add `-f` or `--follow` to print the snapshot and then follow settled text;
  `_tail -10000 -f SESSION` does both, and `_tail -n 0 -f SESSION` follows only new text.
  The snapshot is unfiltered and may include the current status/composer. During
  follow, repeated live `Working` and `Waiting for background terminal` rows are
  excluded; compaction keeps one opening notice/detail and the completion message,
  without timer repeats. Quoted status text outside the live footer remains content.
  This is sampled terminal text, not an authoritative turn event stream.
- `_events SESSION` follows selected future protocol events as JSON Lines.
- `_stats`, `_stats-status`, `_agents`, and `_trace` read durable projections without
  requiring a live runtime. Read [analytics coverage limits](ANALYTICS.md#health-and-coverage)
  before treating them as complete. Use `--follow` for metadata and
  `--include-bodies` for a one-time snapshot. The separate
  [`--summaries` snapshot](#detailed-reasoning-summaries) selects recent turns
  with `--limit` and rejects `--after`, `--follow` and `--include-bodies`.

tmux owns scrollback. `Ctrl-b [` enters copy mode and `q` exits. `_mouse SESSION
inherit` removes only that session's override. Terminal settings are in
[operations](OPERATIONS.md#terminal-settings).

## Exact-turn automation

Use the [session-control skill](../.agents/skills/rodex-session-control/SKILL.md) for
inspection, stdin prompts, dispatch reconciliation, waiting, and interruption.
`_wait SESSION` is a human idle wait; exact automation supplies `--turn TURN_ID`.
Terminal output alone never proves completion. Approval and user-input requests
remain with the subscribed primary connection, normally the managed TUI.
An unavailable primary event source or lost stream continuity ends a wait explicitly,
including a wait without a timeout. Query the exact turn result or start a new wait
after reconnecting; an observation failure is not a reason to resubmit model work.
An invalid success acknowledgement after a mutation was sent is indeterminate,
including a missing turn ID or a non-object result. The error retains the method,
dispatch ID, thread and expected turn where known. Reconcile that dispatch before
deciding whether to submit again; native rejections remain definitive errors.

Machine envelopes are defined by
[`MACHINE_ENVELOPE_SCHEMA_VERSION`](../src/rodex/machine_commands.py); App Server
version admission is defined by [`CODEX_APP_SERVER`](../src/rodex/app_server_contract.py).
There is no managed `_notice` or `_exec` command, or generic API for executing native
TUI slash commands. [Local notices](INTERACTION_PATHS.md#model-input-and-local-notices)
use an existing verified runtime's Python interaction API.
