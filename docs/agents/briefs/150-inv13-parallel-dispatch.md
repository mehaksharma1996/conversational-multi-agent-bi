# Brief: #150 INV-13 bounded parallel specialist dispatch

Issue: https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/150
Tier: strongest. Check mode: `--full` (touches `src/orchestration` and the API runtime).

**Status (2026-12-17): preparation only. Runtime implementation is gated, and nothing here
activates parallel execution.** ADR 0025 (approved 2026-12-16) binds INV-13.1–13.3. This brief
orders the slices and fixes the acceptance tests. The tests are strict xfails in
`tests/test_investigation_parallel_dispatch_spec.py`, bound to the EVAL-3 S1b reference model
(`packages/evaluation/dispatch_admission.py`).

## Gate (all required before S1 starts)

| Prerequisite | State on 2026-12-17 |
|---|---|
| Green main with INV-12 merged (guarded writers, D3/D6) | INV-12 at `ad9818d`+ (Codex), no PR yet |
| EVAL-2 (#147): S2b calibration and the S4 measured comparison | S2/S3 offline done. S2b is waiting for human reviewers; S4 needs a spend approval |
| EVAL-3 (#148): scripted evidence | S1 merged (#223); S1b in #263. **The S2 live probe needs approval** |
| A reviewed provider concurrency decision | Not made. The PROD-1 adapter has no reviewed evidence for 2 concurrent background responses |
| Owner decision on the admission rule (S0) | Open. S1b evidence recommends *serialized* |

Offline evidence does not satisfy the live-provider prerequisites. Specifically, the EVAL-3 S1b model
shows the contract is coherent and testable, but it does not show the runtime or a provider behaves
that way.

## Slices

| Slice | Content | Acceptance (spec test IDs) |
|---|---|---|
| S0 | Decision record: admission rule (serialized, or naive with documented budget-edge divergence); a flag `INVESTIGATION_PARALLEL_DISPATCH`, off by default and server-side only; the failure policy (the sequential terminal and dependency policy, unchanged); a provider concurrency policy for each admitted adapter | Owner approval |
| S1 | **Task-scoped execution ports.** One port per admitted task. It owns a task-local call meter and attempt state. It shares only the thread-safe `BudgetLedger` and the read-only authority snapshot. It never writes graph or investigation state. The shared gateway keeps its `concurrent_call` refusal for every non-port path | `ports_share_only_the_ledger`, `shared_gateway_still_refuses_overlap` |
| S2 | **Single guarded fan-in writer.** Workers return typed outcomes (`succeeded`/`failed`/`cancelled`/`unknown_usage`). One owner applies them in plan order, rechecks scope and authorization at publication, and never merges across workspaces | `publication_in_plan_order`, `cross_workspace_never_merged` |
| S3 | **Atomic admission.** One lock covers check and reserve. At most 2 in flight (a constant, not a setting). The tighter of the provider and task caps applies. Admission is deferred in plan order while in-flight reservations block headroom, and never issues a speculative refusal that closes the ledger. Each adapter keeps its own retry contract | `catalogue_parity[*]`, `budget_edge_matches_sequential`, `no_third_worker` |
| S4 | **Cancellation and revocation.** No admission after cancellation or revocation. Admitted work settles exactly once. Late evidence is discarded from publication. Provider cancel happens only where the adapter proves termination. No duplicate audit event | `stop_between_admission_and_fan_in`, `late_result_discarded`, `no_duplicate_audit` |
| S5 | **Wiring.** LangGraph `Send` for eligible independent tasks behind the flag. **Fallback to sequential** when the flag is off, when an adapter has no reviewed concurrency evidence, when headroom fits only one call, when an SQL wave is pending approval, or when any port error happens before admission | `flag_off_is_sequential`, `unreviewed_adapter_is_sequential`, `pending_sql_wave_parks` |
| S6 | Conformance: the full S1b catalogue against the runtime, scripted-suite parity, `check_all --full`, evals unchanged. A default-on change needs separate approval | All spec tests pass, no xfail left |

## Invariants (each with a negative control in the spec or in S1b)

1. Never a third concurrent specialist, and never a join before every prerequisite settles.
2. Results, status and charged operations equal the sequential reference away from budget edges,
   and also at them under serialized admission.
3. Each admission is settled exactly once, nothing stays outstanding, and unknown usage is charged at
   the full reservation.
4. No publication after cancellation or revocation, no late claim and no lost charge.
5. Telemetry is deterministic for a given completion order, with fixed vocabulary and no content.
6. A single-attempt adapter never inherits another adapter's retries.

## Do not

- Start S1 before the gate is met, or describe S1b evidence as live provider evidence.
- Make the flag request-selectable, or turn it on by default without separate approval.
- Change any budget limit, the 2-worker cap, or any adapter retry contract.
