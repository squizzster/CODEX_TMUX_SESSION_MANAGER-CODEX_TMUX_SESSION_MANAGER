# Analytics and rollout provenance

Rodex derives projections from Codex-owned rollouts; it does not own a second
conversation store. Analytics failures are fail-open for the TUI. They preserve
last-good projections rather than inventing successful results.

## Work ownership

[`SharedAnalyticsCoordinator`](../src/rodex/analytics.py) runs every runtime's
`AnalyticsRolloutWorker.poll_once` on one daemon thread. Each worker retains separate
source cursors, analyzer/trace state, event buffers, health, and retry deadlines.
Each queued wake carries the method, thread identity and optional thread creation
time. Tool-result bodies stay on the native stream.
The [scheduler](../src/rodex/analytics_scheduler.py) fairly coalesces protocol activity
until 0.5 seconds of quiet or five seconds of continuous work; overflow requests
reconciliation, not an unbounded event queue.

[`StatefulCodexProtocolAnalyticsAdapter`](../src/rodex/analytics_analyzer.py) owns
resident calculation. The full-replay `CodexProtocolAnalyticsAdapter` remains the
independent parity oracle. [pyproject.toml](../pyproject.toml) pins the analyzer
dependency; concrete loading stays behind the guarded worker factory so help/native
delegation do not import its private implementation.

## Source admission and append work

[`AnalyticsSourceCatalog`](../src/rodex/analytics_source_catalog.py) and the
[source reader](../src/rodex/analytics_source_reader.py) authenticate current-user
regular files under the configured [sessions root](OPERATIONS.md#local-state), using
no-follow, nonblocking opens, exact thread metadata, and complete-record boundaries.

Cold recovery follows exact thread UUIDs from lifecycle/activity or durable lineage
first. Only when historical activity lacks a child UUID does a startup-only fallback
inspect JSONL metadata in the root UUIDv7 three-day window. It reads first metadata
lines and authenticates parent closure; resident wakes never repeat that scan.
Parent topology is staged before a child. Clean children may omit inheritance markers;
their cutoff is zero. Inherited parent records are excluded while original physical
coordinates remain beside the filtered bytes, so trace/body references do not shift.

Resident reads consume newline-complete suffixes and extend the accepted-prefix
digest from new bytes. Cold startup, clean replay, and explicit body expansion re-hash
the accepted prefix. This assumes trusted append-only Codex rollouts; it is not
continuous authentication against hostile same-uid rewrites. Clean replay invalidates
cached lineage metadata with reader state, not just the byte cursor.

[`agent_trace`](../src/rodex/agent_trace.py) normalizes response metadata and typed
facts. Trace and both statistics adapters share the
[source-ordered lifecycle reducer](../src/rodex/rollout_turn_lifecycle.py). Explicit
event identity does not select active context. Starts select it; context can
initialize an empty binding; only an accepted terminal clears its matching turn.
The first explicit terminal after an observed start wins, including its absent
timestamp. Missing-ID/missing-start and later contradictory terminals remain trace
evidence without changing lifecycle state. Statistics owns outcome and terminal
timestamp together in the atomic publication; trace insertion cannot overwrite them.
Exact source-coordinate replays are admitted before lifecycle effects and do not
increase event or duplicate-terminal counts. A repeated terminal at a new coordinate
does increase the ignored-terminal counter. Changed content at an admitted coordinate
fails closed. Checkpoint warmup uses the same reducer and physical source coordinates.

Canonical lifecycle turn IDs stay strict UUIDs. Synthetic labels such as
`auto-compact-1` remain thread-scoped with gapped coverage rather than replacing an
active canonical turn. Exact spawn facts bind child to parent turn; durable lineage
is the restart fallback. First-linked timestamps apply only to legacy histories with
neither fact; contradictory exact evidence fails closed instead of guessing.
Message roles preserve Codex's `assistant`, `developer`, `user`, and `system`
identities; `unknown` remains the explicit fallback for absent or unsupported roles.

## Token accounting

Statistics projection v11 retains the response-token accounting introduced in v10,
adapting Codex's top-level `token_usage_record` into the
pinned analyzer's cumulative token input. In
[`_adapt_token_accounting_record`](../src/rodex/analytics_analyzer.py), `response_id`
is the deduplication identity, `usage` is that response's increment, and
`thread_token_usage` is the authoritative cumulative total. An identical repeated
response is idempotent. For one source thread, response identity must agree on its
turn, normalized `usage` vector, and normalized `thread_token_usage` vector; a
conflict in any consumed field fails calculation instead of guessing. Missing optional
zero counters and explicit zeros are equivalent. Repeating an earlier response after
a later one retains the latest canonical total rather than replaying the old total.

After a canonical response-usage record appears, later `event_msg/token_count` or
`event_msg/token_usage` snapshots reconcile to its cumulative total and do not add
the same usage again. Older rollouts with no canonical records retain cumulative
positive-delta accounting, including reset epochs. Full replay and resident append
processing share this adapter and are checked for parity in
[analyzer tests](../tests/test_rodex_analytics_analyzer.py).

Cumulative-conflict validation does not change valid-input totals or the projection
generation. It does not rewrite existing publications. A previously accepted conflicting
baseline is detected when a worker replays it and reports degraded source processing;
statistics, trace facts, and accepted checkpoints remain intact. Preserving that old
publication does not attest its correctness. [Conflict tests](../tests/test_analytics_token_conflicts.py)
cover this boundary and recovery from a corrected, never-accepted suffix. Broader
canonical ordering/reset rules and historical reconstruction remain separate work.

Statistics recognition and typed trace recognition are separate contracts. A
top-level response-usage record can contribute correctly to `_stats` while remaining
an `unrecognized_record` in `_trace`; that trace count makes the normalization gap
visible and does not mean token usage was omitted from statistics. Neither path stores
Codex conversation or hidden-reasoning plaintext in SQLite. See
[content and privacy](SECURITY.md#content-and-privacy).

## Publication and recovery

The [registry analytics boundary](../src/rodex_registry/analytics_registry.py)
prepares a publication once, then commits accepted checkpoints, lineage, changed
statistics, trace suffix, and health in one identity-fenced transaction. SQL retries
reuse that immutable publication without rerunning analysis or source I/O under a
writer lock. [SQL publication rules](SQL_SCHEMA.md#publication-and-durability) define
independent statistics/trace compare-and-set heads and cumulative coverage.

Trace v6 and statistics v11 introduce a verified rebuild for existing trace-v5
publications. On activation/restart, the worker authenticates every accepted source
prefix, including historical roots, then reconstructs scopes, lifecycle state and
metrics before advancing either head. Missing sources, changed prefixes, unsupported
generations or contradictory canonical item/call ownership preserve the old
publication and report unresolved/degraded health. A version mismatch alone is not
a rebuild. Only the supported v5-to-v6 transition is automatic; other generations
remain explicit errors. A failure parked under an older normalizer is eligible for
recalculation without requiring source growth.

The [normalization rebuild](../src/rodex_registry/normalization_rebuild.py) preserves
canonical public/SQL identities and immutable event coordinates, timestamps, typed
detail hashes and original publication sequence. Its optional catalog extension
records authenticated old/new prefixes and repaired ownership, lifecycle, request
and checkpoint values; metrics are recomputed atomically rather than individually
audited. Scope repair includes item/call aliases, spawn ownership and request ancestry. Requests
that no longer have a verified parent message are withdrawn from active attribution;
their complete original identity, provenance and target association remain in the
immutable repair audit. Historical sources are repaired without entering current-tree
aggregates or pending source discovery.

Repair evidence, derived projections, checkpoints and both heads commit together.
The narrow projection guards are attested and restored inside that transaction, with
foreign-key verification before commit. Rollback leaves the old catalog intact;
lost acknowledgement recovers from the committed heads. Database guards prevent a
retained older writer from downgrading or deleting a v6 head. Base database generation
22 and its filename are unchanged. The extension is installed lazily for an existing
catalog and checked by the normal read-only catalog audit.

A publication-sequence race discards the in-memory cursor and reloads SQL before
accepting more bytes. Deterministic failures park by authenticated source fingerprint;
I/O and SQLite operational errors remain eligible for delayed retry. Health-only
publication retries use the same coordinator without replaying rollouts. Failure
logging records the attempt phase, acknowledged publication sequence when known,
and exception type/code locations, not bodies or frame locals.

Database publication and resident acceptance are separate phases. An exception while
accepting analyzer, trace or source-cursor state reports `analytics_acceptance_failed`;
it does not declare the unchanged source invalid. The worker discards partial resident
state and retries from the latest durable checkpoint within the failure budget below.
This also applies when restoring an existing checkpoint without a new publication.
After a publication error, recovery also rebuilds source cursors from SQL: a lost
acknowledgement may leave an older cursor behind a committed prefix. Cold recovery
authenticates that full durable prefix before analysis; later appends cannot hide a
rewrite of the newly committed suffix. Pre-commit lock retries still reuse the
prepared publication, and deterministic source/calculation conflicts still park.
Source changes during capture remain subject to the existing failed-work backoff;
bounded capture-instability retries are separate, unimplemented work.

[`AnalyticsRecoveryBudget`](../src/rodex/analytics_recovery.py) owns a separate
failed-work deadline. Events, source growth, or retirement cannot reset it. Delay is
the larger of an exponential 30-second floor capped at 900 seconds and 99 times the
failed attempt's measured duration. The latter is uncapped and targets at most 1%
repeated failed-work duty per runtime, not a total daemon CPU ceiling. Successful
acceptance clears the budget; normal suffix processing has no such failure delay.

## Health and coverage

`rodex _stats-status SESSION` already emits JSON. Its fields are defined by
[`execute_statistics_command`](../src/rodex/statistics_commands.py):

- `worker_state` describes worker progress, not statistical completeness.
  `up_to_date` can coexist with `coverage_state=gapped`.
- `catching_up` with `rollout_not_found` means expected source coverage is unresolved.
  Zero `consecutive_failures` does not turn missing sources into healthy/complete data;
  good partial projections can still publish.
- `next_retry_at_utc` describes scheduled recovery. A null value does not mean no
  source/protocol wakes or no remaining work.
- Publication sequences and `calculated_at_utc` describe accepted snapshots, not the
  live turn or current CPU use. A health-only failure does not replace those snapshots.

`_stats`, `_stats-status`, `_agents`, and `_trace` require owned durable identity,
not live Codex/tmux/analyzer processes. `_trace --include-bodies` is an explicit
snapshot re-authentication path; follow is metadata-only. Body privacy and observer
plaintext limits are in [security](SECURITY.md#content-and-privacy).

`_trace SESSION --summaries` is a separate current-root snapshot. It reuses
the verified source checkpoint and [turn lifecycle](../src/rodex/rollout_turn_lifecycle.py).
[`summary_turns`](../src/rodex/reasoning_summaries.py) uses `thread_settings_applied`
because Codex 0.177.3 sets `turn_context.summary` to a constant `none`. It groups
the completed item and response record by turn and item ID, retaining a nonempty
public summary once. Empty items count toward the total. The snapshot requires
the Codex log and reads its full verified prefix even with a small output limit.

## Retirement limits

Orderly retirement preserves accepted events on the same worker, allowing five
seconds of cooperative effort with a 0.5-second append-settle interval. Shared-worker
backlog counts against that budget. Only quiesced producers plus a final generation
can establish completion; otherwise the result is inactive or explicitly incomplete.
Health stores diagnostics when available; daemon logs cover storage failure.

Daemon shutdown waits up to ten seconds for runtime workers, then five seconds for
analytics. These caller budgets cannot preempt executing analyzer/SQL work. Later
activation requests reconciliation, but this is not a crash-durable repair queue or
a final-projection durability guarantee.

Evidence: [coordinator](../tests/test_rodex_analytics.py),
[scheduler](../tests/test_rodex_analytics_scheduler.py),
[source catalog](../tests/test_rodex_analytics_source_catalog.py),
[source reader](../tests/test_rodex_analytics_source_reader.py),
[analyzer parity](../tests/test_rodex_analytics_analyzer.py),
[recovery](../tests/test_rodex_analytics_recovery.py),
[publication acceptance](../tests/test_analytics_publication_acceptance.py), and
[retirement](../tests/test_analytics_retirement.py). Lifecycle consistency and repair
acceptance are covered by [lifecycle tests](../tests/test_analytics_lifecycle_consistency.py)
and [normalization rebuild tests](../tests/test_analytics_normalization_rebuild.py).
