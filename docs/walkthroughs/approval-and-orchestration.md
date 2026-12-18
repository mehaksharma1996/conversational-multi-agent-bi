# Walkthrough: investigation orchestration and human approval

*About 7 minutes. Runtime references were rechecked against `main` at `723d1a0`.*

## Follow one question through the system

The React workbench sends workspace-scoped requests to FastAPI. For a question that needs several
pieces of evidence, the LangGraph intent router can suggest an investigation. Asynchronous
investigation jobs use the API resource for status, decisions, cancellation, and reports. The
[system overview](../architecture/system-overview.md) places those jobs alongside ordinary Ask,
document ingestion, SQLite analysis, and the browser.

1. **Plan under a budget.** The supervisor proposes typed tasks, dependencies, required evidence
   and a cost estimate. Graph nodes own defined state fields. The API persists an investigation
   record and waits for a human decision before specialist execution.
2. **Approve the reviewed plan.** The approval service binds the decision to the approver, tenant
   and workspace, exact plan digest, authority epoch and deadline. The 24-hour window is shortened
   by workspace expiry. The execution graph rechecks the handoff and tool policy at dispatch.
3. **Delegate through guarded services.** The dispatcher runs specialists sequentially. SQL paths
   go through the same read-only and workspace-scoped controls described in [guarded SQL](guarded-sql.md).
   Document research uses the workspace retrieval service and attaches source references. The business
   specialist uses the evidence to evaluate hypotheses and record uncertainty. Where policy requires
   SQL-wave approval, the wave pauses before any statements execute. A decision covers the reviewed
   wave and its statements.
4. **Critique before publishing.** The critic reviews evidence and claims. Follow-up work must stay
   within the plan's delegated authority and budget or pass a new approval boundary. Deterministic
   verification checks the report and its citations before publication. A supported description of
   an association does not establish causation.

The graph builder and approval service are in
`src/orchestration/investigation_graph.py::InvestigationGraphBuilder` and
`src/orchestration/investigation_approval.py::decide_plan`. The
[workflow contract](../architecture/investigation-workflow.md) describes state ownership, the two
approval pauses, critique, and report verification in detail.

## When a decision or create request times out

A timeout can occur after the server accepts a mutation. On an uncertain response the UI reads the
investigation back and keeps the affected action locked while the server outcome is ambiguous.
Creating a record uses one scoped idempotency key, and the server also enforces one live
investigation per conversation. An immediate read that finds no record does not prove that the
write failed. The client does not automatically send another mutation in that case. Work posted
before a workspace switch cannot apply its response to a different workspace.

The client logic is in `apps/web/src/investigations/useInvestigation.ts`, with cases for a read
after a timeout, the immediate 404, and definite validation refusals in
`apps/web/src/investigations/useInvestigation.test.tsx`. The API persists durable record and
report data. By default, startup marks unfinished investigations interrupted because the live graph
and its approval state are process-local.

## Evidence

- `tests/test_api_investigations.py::test_creation_is_idempotent_and_one_live_investigation_per_conversation`
  exercises duplicate creation and the live-record uniqueness rule.
- `tests/test_investigation_approval_service.py::test_an_approval_binds_scope_digest_epoch_approver_and_a_24_hour_window`
  exercises the plan binding, and
  `tests/test_investigation_execution_lifecycle.py::test_sql_needing_approval_pauses_before_any_execution`
  exercises the SQL boundary.
- `tests/test_investigation_architecture_conformance.py::test_feedback_and_replanning_stayed_within_their_bounds`
  exercises the scripted feedback loop. The scripted API workflow test also covers cited reports.
- `tests/test_api_investigation_reconciliation.py::test_a_restart_interrupts_live_investigations_and_keeps_completed_reports`
  documents the restart behavior on main.
- `tests/e2e/compose_investigation_smoke.py` runs in the containers CI job. It takes one approved and
  one rejected scripted investigation through nginx and the API image, and checks that no model
  provider was called (main run [50217758357](https://github.com/mehaksharma1996/conversational-multi-agent-bi/actions/runs/50217758357)).

These are merged code and regression coverage. This walkthrough makes no measured live-model,
deployed availability, or parallel throughput claims. See [ADR 0024](../adr/0024-multi-agent-investigation.md).

For an interview, the [scripted evidence report](../evaluation-scripted-results.md) shows what
the regression fixtures exercise, including expected refusals and interruptions. The
[Azure reference](../azure-deployment-reference.md) describes how I would host this workflow
and which decisions still require a real production review. The local Compose verification and
the Azure design answer different questions.

## Trade-offs and known limitations

Sequential dispatch simplifies budgets and ordering at the cost of latency. Readback and locking
protect against duplicate writes at the cost of leaving some actions unavailable while the outcome
is unknown. Restart interruption favors safe termination and can require a new run.
[ADR 0025](../adr/0025-durable-encrypted-investigation-checkpoints.md) (status still Proposed)
describes restoring encrypted approval pauses. INV-12 implements and tests it offline behind
`INVESTIGATION_DURABLE_CHECKPOINTS`, which is off by default, so the default remains interruption.
INV-13's capped parallel dispatch is designed but not implemented. Neither behavior is active.

## What I would do next

Decide the ADR 0025 status and whether to enable durable checkpoints in a real deployment with
real key custody; the offline acceptance covers partial writes, old snapshots, revoked authority and
duplicate decisions, but not a deployed environment. Before implementing parallel dispatch, collect
the required live concurrency and rate-limit evidence; the deterministic model only shows that
naive concurrent admission can end a run early at a budget edge.
