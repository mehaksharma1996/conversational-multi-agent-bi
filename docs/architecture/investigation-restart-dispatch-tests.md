# Investigation restart and dispatch test specifications

Design review against `3a44269`. These are proposed offline acceptance tests. No durable
checkpoint or parallel specialist implementation was exercised. [#149](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/149)
is design only. [ADR 0025](../adr/0025-durable-encrypted-investigation-checkpoints.md)
records the owner-approved INV-12 design on this branch. The implementation is tracked separately.

## Owner decisions and implementation gates

ADR 0024 already sets the encryption requirement with no plaintext fallback, interaction between
approval expiry and workspace retention, and sequential execution pending parallel evaluation.
The owner approved INV-12 D1–D7 and INV-13.1–13.3 on 2026-12-16. The ADR records the
binding INV-12 conditions. INV-13 requires EVAL-2, EVAL-3 and reviewed provider concurrency
before implementation or activation, with parallel dispatch disabled by default. The baseline
restarts unfinished runs as interrupted and preserves terminal records and reports.

| Decision identifier | Existing proposal | Recommended owner decision | Alternatives | Engineering consequences | Security implications | Implementation dependencies | Acceptance tests |
| --- | --- | --- | --- | --- | --- | --- | --- |
| INV-12 D1 · ADR 0025 and first scope | ADR 0025 decisions 1, 2 and 9 restore only `awaiting_plan_approval`. At restart, `awaiting_sql_approval` becomes `interrupted`. | Implement the approved plan-only scope using D2–D7. Any future SQL-wave recovery needs a separate design and owner decision. | Keep Proposed and interrupt all live work. Reopen scope only after designing durable grants and waves. | Add a default-off, versioned, JSON-only checkpoint and a compatible metadata migration. Keep legacy and ineligible states interruptible. | SQL-wave grants and in-flight calls cannot inherit authority from disk. Require a keyed SQLCipher store with no fallback, and bind records to the workspace. | Owner acceptance, separate implementation issue, green main and exact-head review of the keyed store. | Default off, legacy metadata, missing or wrong key, plaintext/corrupt store, fresh-process restart and SQL-pause interruption. |
| INV-12 D2 · Review reconstruction | Rebuild the pending review from state. The live review currently also needs missing information, pending approval and planning recipients. | Persist validated missing information, pending approval and recipient facts in the encrypted envelope. Derive requirements from the checked plan. | Show a reduced review, restore only empty omissions, or serialize the whole live wrapper. | Reconstruct the original display and deadline from a versioned envelope. Invalid or incomplete reviews interrupt. | Treat model text as untrusted and display-only. Keep it outside audit, telemetry and exports. | D1 schema, existing review contract and D3 validation. | Compare the interrupted and uninterrupted review text, costs and deadline. Tamper with each omitted or recipient field independently. |
| INV-12 D3 · Trusted rehydration seam | Existing approval and execution require the exact live proposal wrapper and guarded graph state. | Allow a narrowly minted, frozen proposal source from the live graph or trusted restorer. Revalidate state and bind schema fields, scope and plan digest before a fresh decision. | Replay guarded writers into a restored graph, or retain restart interruption. Direct graph seeding would bypass existing writers. | Change approval and execution handoffs together; retain one live slot and replay protection. | Never trust an instance reconstructed from caller JSON. Require a fresh authorized decision and one claim. | D1/D2, shared runtime coordination, existing guarded loader and approval/claim paths. | Reject foreign scope, forged source, altered schema, invalid state with recomputed digest, and concurrent or repeated decisions. Execute zero calls on restore. |
| INV-12 D4 · Publication, retirement and cancellation | Content and metadata live in separate stores. ADR requires checkpoint deletion on exit and no reads when disabled. | Publish encrypted row before metadata sequence/digest. On exit commit retirement first, then remove the row. On keyed open delete orphan rows without parsing, including with the feature off. With a lost key, invalidate logically and rely on workspace deletion for removal. | Move payload into metadata or retire content first. | Add nullable metadata fields and a versioned encrypted table. Separate publication and retiring commits make crashes testable. | No partial pair or acknowledged cancellation can authorize a run. Keep metadata content-free. | D1 store, retention and existing cancellation/approval status transitions. | Crash after each write, missing/mismatched halves, cancellation and duplicate decisions, disabled toggle, expiry and delete, wrong-key cleanup. |
| INV-12 D5 · Paired backup replay | An old archive can restore a matching metadata and encrypted content pair. ADR documents replay risk. | Require a restore marker that invalidates pending pauses before startup serves them. Clear it only after durable reconciliation. Keep restore verification and consistency under DEP-1. | Accept fresh reapproval of resurrected requests, or consult the audit archive for later decisions. | A restore loses checkpointed pauses. Review paired restore, marker handling and intentional rollback as one operation. | Prevent stale paired backups from resurrecting cancelled or rejected work or reverting authority. | D4 plus coordinated DEP-1 backup path and consistent snapshot or quiescence. | Restore an old matched pair after cancellation or decision, crash during marker processing, restart again, and verify no resume and no lost terminal report. |
| INV-12 D6 · Authority epoch | The epoch in the current API is fixed per investigation. | Treat the epoch as a binding field. Use live checks for consent, capability, ownership and expiry at approval and dispatch. | Add a durable, revocable authority counter in a separate design. | Reuse existing admission decisions and preserve the original deadline. | A valid encrypted checkpoint cannot confer authority revoked while offline. | D3 and SEC-2 consent reconciliation. | Withdraw consent or capability during downtime, swap tenant or workspace, and test immediately before, at and after expiry. Observe zero admissions when refused. |
| INV-12 D7 · Startup, budget and reporting | Startup reconciles live runs as interrupted. Current planning closes its ledger at the pause and execution starts a fresh ledger after approval. | Restore after recovery and expiry, reoccupy the conversation slot without a duplicate proposal event, and record an allowlisted count. Preserve the observed pause budget behavior and original deadline. | Keep interruption, or introduce a charged pause and revisit the budget contract explicitly. | Split interruption and restoration counters. Hold zero reservations during the human pause. | Keep startup diagnostics content-free and fail closed if the store or authority is unavailable. | D1–D6, startup reconciliation, observability review, pause-budget skeleton. | Restart twice, compare reporting and slot occupancy, move the monotonic clock forward, preserve usage, and require fresh approval to start a ledger. |
| INV-13.1 · Dispatch and ordering | #150 proposes opt-in LangGraph `Send`, cap two. Shared gateways and guarded graph writers refuse concurrent use. | After #147 and #148, fan out only independent eligible tasks in plan order. Use task-scoped work ports and one guarded fan-in writer that publishes in the original plan order. | Retain sequential mode, or use a shared writer/reducer design with separately proved ownership. | Distinguish running from SQL-wave parked tasks. Commit owner/state changes through one sink. | Recheck scope and authorization at each call and at publication. Never merge results across workspaces. | Green main, #147/#148, reviewed task ports and state ownership. | Fork/join with both completion orders, no third worker or early dependency, failed prerequisite skipped, cross-tenant interleave, default off and deterministic parity. |
| INV-13.2 · Budget and provider concurrency | The ledger reserves worst-case usage. A second reservation can close the ledger even when sequential execution would fit. Adapter retry and limit semantics differ. | Serialize admission where concurrent headroom is insufficient, without issuing a speculative refusal that closes the ledger. Apply the tighter of provider and task caps. Preserve each adapter's retry contract. | Document divergence at budget edges and obtain explicit acceptance, or keep sequential mode. | Requires atomic admission with deterministic plan-order deferral and shared accounting. | Never oversubscribe limits, waive reservation, or retry for an adapter that promises one request. Charge unknown outcomes conservatively. | INV-13.1, #148 evidence, ledger/limiter review and provider policy. | 100 + 100 reservations under a 150-token cap with 40 settled usage, simultaneous near-cap admission, 429/backoff, unknown use, provider isolation and exact settlement. |
| INV-13.3 · Failure and cancellation | Current cancellation stops further work while already-started calls can finish. Parallel failure and fan-in format remain open. | Preserve the sequential terminal and dependency policy. Stop new admissions after cancellation or revocation, settle admitted work once, and discard late evidence from publication. Keep opt-in default off. | Cancel provider work only where the reviewed adapter proves termination, or remain sequential. Any default change is separately approved. | Workers report typed outcomes, and one owner settles graph state and publication. | No late claim, duplicate audit or lost charge after revocation or cancel. | INV-13.1/2, approved failure policy and provider evidence. | Cancel or revoke between admission and fan-in, mixed success/failure, late completions, duplicate settlement, pending SQL wave and default-off control. |

Implementation order after green main and owner approval: D1 and the keyed store, D2/D3 review and
fresh approval path, D4/D5 persistence and backup boundaries, then D6/D7 restart integration.
For INV-13, complete EVAL-2 and EVAL-3 first, then implement deterministic fan-in, atomic admission
and provider limits, followed by cancellation and parity controls. The existing keyed-store,
pause-budget, durable-checkpoint and parallel-readiness skeletons are in the local
`sprint/d-inv12-impl` worktree. They remain independent preparation.

## INV-12 offline test matrix

Use a disposable workspace, synthetic plans with nonempty missing information, a controlled
UTC clock, a separate monotonic clock and scripted gateways with call counters. Restart in a
fresh process using the same temporary store. Stop the first process before starting the next.
Only the crash tests should stop it without orderly teardown. No real provider or tenant data.

| Case | Stimulus and expected observation |
|---|---|
| Default and legacy | With the setting off, repeat `tests/test_api_investigation_reconciliation.py`. All nonterminal records become `interrupted`, terminal records and verified reports survive unchanged. With the setting on, pre-migration records lacking sequence or digest cannot restore. A second restart cannot revive them. |
| Key enforcement | Enable without a key and expect startup refusal before creating a checkpoint. With a disposable key, verify keyed reading succeeds and unkeyed reading fails. Repeat with an old plaintext file, wrong key, missing driver and corrupted page. No conversion, fallback or replacement file. Fail startup if a safe store cannot open. An unreadable individual checkpoint cannot restore. |
| Eligible pause | Persist a valid plan awaiting approval. Restart twice. Expect one occupied conversation slot, original review and deadline, no second proposal event and zero executions. A new authorized decision can execute once. Reject duplicate decisions. Compare schema-dependent checks against an uninterrupted run. |
| Ineligible pauses | Repeat for planning, queued, running and SQL approval. Each becomes `interrupted` with no usable handle, grant, reservation or resumed job. Terminal states remain terminal. |
| Binding and validation | Independently swap tenant, workspace, investigation, conversation, state version, plan digest, epoch, sequence, expiry or recipient data. Also inject malformed JSON, unsupported versions, invalid state with a recomputed digest and an unguarded graph. Interrupt each case without executing a node. |
| Budget | Require a proposed outcome, matching planning usage, `closed_reason=completed` and zero outstanding reservations. Accounting can complete for an invalid plan. Reject that case. Advance time past both ledger limits while still inside the approval window. No planning charge changes. Only a fresh approval starts the execution ledger. |
| Expiry and authority | Exercise just before, exactly at and after the earlier of the original deadline and current workspace expiry. An expired approval becomes `expired` if the workspace still exists. An expired workspace remains inaccessible. Extending retention never extends the approval. Change authority, capabilities or consent during downtime and require refusal before execution. |
| Crash boundaries | Stop after each content and metadata commit during publish and retirement. Reject missing or mismatched halves. Acknowledged rejection, approval, cancellation or expiry cannot restore a pending pause on ordinary restart. Confirm orphan cleanup under the selected retention rule. Test a paired backup separately. |
| Retention and disclosure | Check keyed row removal on every exit from the pause. Delete or expire the workspace and verify the directory, index and approval slot are gone. Inspect export members and decoded contents for a checkpoint-only marker. Inspect audit and telemetry for fixed codes only. Keep restored counts out of `investigations_interrupted`. |

Current anchors are `apps/api/main.py` (recovery before reconciliation and workspace lifecycle),
`apps/api/investigation_store.py` (terminal preservation and content connections),
`src/storage/encrypted_sqlite.py` (no key selects plain SQLite) and
`src/orchestration/investigation_checkpoint.py` (guarded graph and strict saver checks).
The existing `load_investigation_state` reads a graph snapshot. Validating JSON alone does
not rebuild that snapshot.

## INV-13 offline test design

[#150](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/150)
depends on #147 and #148. [ADR 0024](../adr/0024-multi-agent-investigation.md) requires
sequential guarded writes and treats overlapping calls on one gateway as terminal
(`concurrent_call`). A dispatch design must address both constraints before enabling
LangGraph `Send`. Leave dispatch off by default. A default change requires separate approval.

- Run identical scripted fixtures sequentially and, after the dependencies clear, with
  opt-in dispatch. Include two independent tasks, a third ready task and a dependent join.
  Use events to park the first pair and release them in both orders. Count active specialists
  under a lock. Observe overlap of two, never three, and no join before both prerequisites.
  With the flag absent or off, maximum concurrency stays one.
- Compare final status, evidence bindings, findings, approval waves, report and charged
  operations to the sequential reference. Keep actual timing separate. Require deterministic
  merge order and retain the existing guarded-write and shared-gateway refusal tests.
- Pause both workers at reservation with room for one call. Only one may proceed. Exercise
  unknown usage, duplicate settlement, cancellation and late completion. Assert no extra
  admission, no lost charge, no outstanding reservation and no publication after revocation.
- Reuse the scripted contention, meter isolation and limiter cases in
  `tests/test_eval3_concurrency_rate_limits.py`. Interleave two tenants and verify attribution
  and limits independently. Preserve each adapter's existing retry policy. A bounded
  single-attempt adapter must never inherit a retry from a different provider.

**Measured constraint for INV-13's "results equal sequential runs".** `BudgetLedger.authorize`
counts outstanding reservations at their full size, and a refused reservation closes the ledger
as `exhausted`. With two calls that each reserve 100 input tokens and use 40, under a 150-token
limit, the sequential order runs both. Overlapped, the second is refused and the investigation
ends `budget_exhausted`. Equality with the sequential reference therefore holds only away from
budget edges, unless the design changes admission. Choosing that admission rule is an INV-13
decision. The scripted suite must include an edge case either way. Its offline pin is
`tests/test_investigation_parallel_readiness.py`, together with the sequential fork-join
reference, a guard that specialists keep no shared mutable state, and a guard that no
investigation module can fan out work today.
