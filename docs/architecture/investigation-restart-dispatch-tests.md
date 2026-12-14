# Investigation restart and dispatch test specifications

Design review against `3a44269`. These are proposed offline acceptance tests. No durable
checkpoint or parallel specialist implementation was exercised. [#149](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/149)
is design only. [ADR 0025](../adr/0025-durable-encrypted-investigation-checkpoints.md)
remains proposed. A separate implementation issue follows approval.

## Decisions to settle before approval

Verified against `3a44269`. Each is an owner decision; the recommendation is ours.

- **D1. Accept ADR 0025, amended by D2-D7.** It is still Proposed; #149's acceptance needs it
  approved. Recommend accepting it only together with the amendments below, because decisions
  2, 3 and 6 as written cannot be implemented against today's trust seams (D2, D3).
- **D2. What a reviewer sees after a restart.** `proposal_review` returns nothing without the
  live wrapper (`apps/api/investigations.py`), and missing information is not checkpointed
  (`src/orchestration/investigation_proposal.py`; the INV-4 brief left its persistence to later
  work). Cost is in `ProposalRecord`; requirements derive from the plan
  (`approval_requirements_for`). Recommend storing the validated missing information, pending
  approval and planning consent recipients in the same encrypted envelope, revalidated on read,
  display-only, and still treated as untrusted model output. Without them, interrupt. Restoring
  a pause without its omissions would ask a person to approve less than they saw.
- **D3. A trusted rehydration seam.** The approval service and the execution handoff accept
  only an exact `InvestigationProposalRun`. They read it through a live graph on a strict
  in-memory saver (`investigation_approval.py`, `_verify_handoff` in
  `investigation_execution.py`). A run cannot be rebuilt without its planning gateway and
  adapter, and `update_state` would bypass the guarded writers. Recommend a frozen, trusted
  "approved proposal source" value that only the proposal run and the restorer can mint, carrying
  a revalidated state view and `schema_fields`. The service and handoff would accept that value.
  This changes shared orchestration code: an integration request, not this workstream's change.
- **D4. Commit order across the two stores.** Records are in `metadata.db`, content in the
  workspace's `investigations.db`; reports write content then digest. Recommend: write the
  checkpoint row, then publish the record's sequence and digest; to leave the pause, retire
  the record first and then delete the row. A half without the other interrupts. Rows are
  deleted, never read, on any keyed open even with the setting off. ADR 0025's rollback text
  ("never read") and decision 7 ("deleted on interruption") conflict until this is said. A lost
  key leaves logical invalidation only; erasure comes with the workspace directory.
- **D5. Paired backup replay.** `scripts/workspace_backup.py` copies `metadata.db` and every
  workspace file, `investigations.db` included, so an older archive restores a matching pair.
  Its verification integrity-checks `content.db` and Chroma files, not `investigations.db`.
  The metadata copy and the file copies are not one atomic snapshot. Recommend that
  `restore_backup` leaves a marker that makes the next start interrupt every checkpointed pause
  (a fixed code), rather than accepting ADR 0025's residual risk. A torn archive then still
  fails closed through the sequence and digest checks.
- **D6. What the epoch binding proves.** `AUTHORITY_EPOCH` is the constant `1`
  (`apps/api/investigations.py`), so binding it detects no revocation. Restore relies on the
  live consent, workspace and capability checks at decision time. Recommend stating that in the
  ADR and testing withdrawal during downtime, rather than adding an epoch store now.
- **D7. Startup integration and reporting.** `_reconcile_investigations` runs before the orphan
  sweep and counts every change as `investigations_interrupted`. Recommend restoring after
  `repository.recover()` and workspace expiry, re-occupying the conversation slot without a
  second `agent.investigation_proposed`, and adding an allowlisted `investigations_restored`
  count.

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
