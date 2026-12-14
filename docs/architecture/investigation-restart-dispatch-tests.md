# Investigation restart and dispatch test specifications

Design review against `3a44269`. These are proposed offline acceptance tests. No durable
checkpoint or parallel specialist implementation was exercised. [#149](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/149)
is design only. [ADR 0025](../adr/0025-durable-encrypted-investigation-checkpoints.md)
remains proposed. A separate implementation issue follows approval.

## Restore contract to settle before approval

1. **What can a person review after restart?** Decision 3 requires a pending approval and
   consent recipients. Decision 6 describes only validated state and closed usage. In
   `packages/investigation/state.py`, `ProposalRecord` already carries usage and cost but
   deliberately excludes missing information. In `apps/api/investigations.py`,
   `proposal_review` needs the review wrapper and pending expiry, and `decide_plan` needs a
   registered live entry. The approval service keeps an `InvestigationProposalRun`.
   Execution reads its guarded graph and original `schema_fields`. Approve a versioned
   encrypted envelope that binds the original pending record, recipients and minimum review
   and schema context to the state, or specify a trusted source for exact reconstruction.
   Derive approval requirements from the validated plan. Preserve the original omissions
   shown to the reviewer. Interrupt if any required context cannot be proven. Never
   deserialize a live run, customer credentials or a grant.
2. **When is a transition durable?** Metadata and workspace content use separate stores.
   Define the commit order and cleanup after a crash. Proposed rule: publish pending metadata
   only after writing encrypted content, and invalidate pending metadata before acknowledging
   a decision or starting work. A partial pair cannot authorize work. Decision 7 requires
   deletion on interruption, while rollback forbids reading the table when disabled.
   Specify how inaccessible rows are purged on the next keyed opening or workspace removal.
   A lost key can prevent physical row deletion. Distinguish logical invalidation from erasure.
3. **Can a backup revive a closed pause?** A sequence rejects an old payload paired with
   newer metadata. A matching older backup rolls back both. Confirm acceptance of ADR 0025's
   residual risk of a renewed human decision before the original deadline. If unacceptable,
   require restored backups to interrupt pending records until a trustworthy freshness check
   exists outside that backup.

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
