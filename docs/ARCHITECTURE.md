# Architecture

Rodex preserves native Codex behavior while adding durable session identity and exact
local control. It is more than a protocol relay: terminal projection, lifecycle
admission, observer state, and rollout analytics have separate owners.

```text
caller → selected bootstrap environment → retained installation → CLI
                                                              │
                                                              ├─ implementation-scoped daemon
                                                              │  ├─ runtime A: tmux A → TUI ↔ proxy ↔ App Server
                                                              │  ├─ runtime B: tmux B → TUI ↔ proxy ↔ App Server
                                                              │  └─ one analytics coordinator → SQLite
                                                              └─ registry / verified reads / native passthrough
```

[Installation](../INSTALL.md#command-and-environment-are-separate) owns bootstrap
selection and preparation. The command shim does not provision that environment;
package startup publishes or reuses the retained installation before CLI composition.

## Application and lifecycle

- [`UnifiedRodexApplicationPipeline`](../src/rodex/application_pipeline.py)
  classifies once using the [Rodex command contract](../src/rodex/command_contract.py)
  and [characterized Codex grammar](../src/codex_cli_contract/v0_151_0.py).
  [`cli.run`](../src/rodex/cli.py) composes dependencies; handlers do not duplicate
  domain policy. [CLI routing](CLI.md#invocation-routing) explains ambiguous input.
- [`ManagedSessionLifecycle`](../src/rodex/managed_session_lifecycle.py) owns create,
  open, resume, and recovery. [`RodexRuntimeLauncher`](../src/rodex/runtime.py) stages
  tmux and native children. [`DaemonRuntimeManager`](../src/rodex/daemon.py) owns
  reservations, TTY admission, runtime workers, and stop receipts.
  [`RetainedRuntimeUpgrade`](../src/rodex/runtime_upgrade.py) delegates a selected
  older idle runtime's shutdown to its owning interpreter, then returns to ordinary
  exact-thread resume and CAS registration on the current implementation.
  A recognized selector with `--force-old` instead delegates guarded attachment
  through that interpreter and leaves its runtime running unchanged.
- [`RuntimeProcessLifecycle`](../src/rodex/process_receipts.py) owns native child
  startup, replacement, group termination and receipt retirement. Its retained
  `OwnedProcessGroup` capability survives presentation closure and failed cleanup;
  only confirmed group extinction and receipt retirement complete that lifecycle.
  Runtime registration and analytics activation have independent retry deadlines.
- [`ExactTurnMutationCoordinator`](../src/rodex/exact_turn_mutation.py) owns start,
  steer, interrupt, mouse, and alias transitions. It resolves, locks, re-resolves,
  then revalidates immediately before mutation. Transport is not a public unfenced
  prompt API. The interactive active-prefix `m` fallback is instead scoped by tmux
  to its current attached session and is installed only over the stock pane-mark
  binding; a non-stock user binding wins. [Runtime isolation](RUNTIME_ISOLATION.md)
  owns identity/lifetime rules.
- Cross-system transitions do external work outside SQLite writer transactions and
  compensate only resources changed by that operation. Post-success access telemetry
  is best-effort; its failure must not make successful model work retryable.

## Interaction and presentation

- [`SessionInteractionPipeline`](../src/rodex/interaction_pipeline.py) owns typed
  intent, target validation, content hooks, delivery, and outcome records. Adapters
  return to this contract; they must not partially reimplement its policy.
- [`TerminalSessionGateway`](../src/rodex/terminal_gateway.py) is the one native PTY
  input/output owner, regardless of attached-client count. The foreground
  [terminal bridge](../src/rodex/terminal_bridge.py) transfers its TTY and resize
  notifications without consuming native input.
  The owned tmux server selects a [terminal profile](../src/rodex/terminal_cells.py)
  shared by native projection, reconstruction and composer matching. Unverified
  versions keep native display and terminal-owned replies.
- [`PromptExpansionDisplay`](../src/rodex/prompt_expansion_display.py) correlates
  changed primary input with the accepted user item, gives its native display
  copy a distinct client ID and supplies a temporary preview to the gateway.
  The [submission contract](PROMPT_SUBMISSION_FLOW.md) keeps dispatch and recall separate.
- [Interaction paths](INTERACTION_PATHS.md) maps terminal, protocol, menu, observer,
  and background effects to owners. [Prompt submission](PROMPT_SUBMISSION_FLOW.md)
  owns the single structured-input transformation boundary; Codex owns original
  draft/history and submission admission.
- [`PrimaryConnectionLifecycleCoordinator`](../src/rodex/primary_connection_lifecycle.py)
  resets every participant even if one fails. Observer epoch ownership remains in
  the reducer, not in reset callers or transport.
- [`PrimaryThreadBinding`](../src/rodex/primary_thread_binding.py) derives main model
  authority from correlated primary lifecycle replies, not thread-start notifications.
  The proxy owns its connection fences and locking; optional projections cannot
  establish authority, and input EOF revokes it before deferred cleanup.
- [`ContextThresholdSteeringController`](../src/rodex/context_threshold_steering.py)
  schedules a guarded steer from exact main-thread usage at a 70% crossing, outside
  protocol forwarding, then returns through the shared interaction
  pipeline and exact-turn mutation boundary; [interaction paths](INTERACTION_PATHS.md#context-threshold-steering)
  owns the crossing, compaction, and retry contract.
- [`TmuxStatusPipeline`](../src/rodex/tmux_status.py) is the shared Python API for
  status ownership, priority, restoration, and timed notices. The
  [effect contract](INTERACTION_PATHS.md#effect-audit) covers its shared rendering
  and expiry APIs.
  [`status_bar`](../src/rodex/status_bar.py) owns colours, segments, and text rendering.
- [`CommandPolicyBroker`](../src/rodex/command_policy.py) is composed beside App
  Server in the runtime, outside the proxy and interaction pipeline. Native
  `PreToolUse(Bash)` invokes the retained helper; its decision returns to Codex for
  approval/sandbox enforcement. The ordered customer library begins with the
  [find/rg policy](FIND_RG_COMMAND_POLICY.md), then retains the sleep rule. Only after
  responding does the broker queue
  [tmux-only status](../src/rodex/command_policy_status.py).
  [`policy_hook_admission`](../src/rodex/command_policy_configuration.py) checks
  native inventory before TUI startup; [security](SECURITY.md#native-command-policy)
  owns the policy, exact temporary trust, resume gotcha, and decision boundaries.

## Persistence and resources

- [`SharedAnalyticsCoordinator`](../src/rodex/analytics.py) serializes runtime workers
  on one daemon thread, preserving separate cursors, retries, and health. See
  [analytics](ANALYTICS.md) for bounded work and incomplete-coverage semantics.
  Trace and statistics share the [source-ordered turn reducer](../src/rodex/rollout_turn_lifecycle.py).
  The registry's [normalization rebuild](../src/rodex_registry/normalization_rebuild.py)
  owns the supported trace-v5 repair transaction after authenticated source replay;
  it preserves canonical identities and commits repair evidence with both heads.
- [`rodex_registry`](../src/rodex_registry/__init__.py) owns durable session/lineage
  transitions and publication. The [trace contract](../src/rodex_registry/agent_trace_contract.py)
  prepares facts before SQL; its [writer](../src/rodex_registry/agent_trace_writer.py)
  appends them inside the caller's transaction. [SQL methodology](SQL_SCHEMA.md)
  owns schema standards, identity domains, and atomicity.
- [`rodex_sql.transactions`](../src/rodex_sql/transactions.py) alone creates SQLite
  connections and transaction boundaries. No background database watcher exists.
- [`SyncTmuxExecutor` and `AsyncTmuxExecutor`](../src/rodex/tmux_executor.py) alone
  launch tmux. Domain owners supply arguments/capabilities, never a second subprocess
  boundary. Captured calls are deadline-bounded; attachment has its natural lifetime.

The [effect-owner audit](../tests/adversarial/test_interaction_path_ownership.py)
enforces production effect boundaries. Keep new routes classified in that test and
[the interaction inventory](INTERACTION_PATHS.md#effect-audit), not in a parallel
informal call graph. Executable/privacy assumptions live in [security](SECURITY.md).
