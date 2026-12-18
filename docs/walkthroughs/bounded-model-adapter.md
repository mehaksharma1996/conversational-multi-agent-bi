# Walkthrough: a bounded model adapter and fail-closed metering (PROD-1)

*About 7 minutes. Code references are checked against the repository by
`tests/test_walkthrough_links.py`. Rechecked against `main` at `723d1a0`.*

## The problem

A multi-agent investigation plans, runs several analytical tasks and writes a report. Each step may
call a model, so cost and latency compound. A budget that is only *estimated* is not a budget. A
provider can bill more input tokens than the client counted, retry inside its SDK, or keep
generating after the client gave up. The question I set was: what must be true of a model client
before the system may **reserve** the worst case of a call and treat that reservation as an
enforceable bound?

## The contract

[`src/llm/bounded.py`](../../src/llm/bounded.py) states it as an abstract class,
`src/llm/bounded.py::BoundedModelAdapter`. Its module docstring lists the requirements:

- **Identity.** One fixed provider and model, with no purpose-tier routing and no fallback.
- **One attempt.** Exactly one provider request per call, with no retry in the client, the SDK or
  the transport.
- **Exact input count.** The input tokens the provider will bill for the *complete* request,
  computed before anything is sent. UTF-8 byte length is not a substitute: the module explains why,
  with a normalisation example.
- **Enforced output cap.** The cap is sent with the request, and the provider bills no more.
- **Reporting.** Usage and the serving model are reported after the call, and the gateway checks
  them.

`src/llm/bounded.py::DeadlineBoundedModelAdapter` adds a hard deadline that the ledger supplies,
never the adapter.

The same docstring explains why **none of the existing clients qualifies**: the Gemini, Anthropic,
Ollama and fallback clients route by tier, retry internally or cannot count input exactly. They are
not made to fit. Instead, investigation model calls are refused with `metering_unbounded`
(`packages/investigation/gateway.py::MeteringUnbounded`).

## The ledger reserves first

`packages/investigation/budget.py::BudgetLedger` is a cumulative, thread-safe budget for one
investigation phase that never resets. A gateway calls `authorize` to reserve a call's worst case
*before* the call and `settle` with the reported usage afterwards. A refusal for lack of budget
closes the ledger. Admission proves only that an adapter's declaration matches the authority's
envelope. A reservation counts as `held` only after a complete report that stays within it.

## One reviewed implementation, behind several locks

`src/llm/openai_responses_bounded.py::OpenAIResponsesBoundedAdapter` implements the contract over
the OpenAI Responses API in background mode:

- **Count, then one create.** A count authorizes at most one create, and a count for a different
  prompt is refused
  (`tests/test_openai_responses_bounded.py::test_a_count_authorizes_at_most_one_create`,
  `tests/test_openai_responses_bounded.py::test_a_count_for_a_different_prompt_is_refused_before_create`).
- **Uncertainty halts.** If a create's delivery is anything other than provably *not sent*, the
  adapter never resends. It halts for the rest of the investigation
  (`tests/test_openai_responses_bounded.py::test_an_uncertain_create_is_never_repeated_and_halts_the_adapter`).
- **Unknown is never success.** Malformed or backward provider states fail closed
  (`tests/test_openai_responses_bounded.py::test_unknown_or_malformed_states_are_never_success`).

Production selection happens in one place,
`apps/api/investigation_providers.py::select_investigation_adapters`. Every step of a nine-step
admission sequence must pass: provider, activation flag, not `LOCAL_ONLY_MODE`, key, pinned
snapshot, a reviewed evidence bundle for exactly that snapshot (including a price review),
a matching review ID, and finally a code constant, `LIVE_ADMISSION_RELEASED`. Today
`REVIEWED_PROVIDER_EVIDENCE` is empty and the release gate is `False`. Either one blocks admission
on its own
(`tests/test_prod1_configured_adapters.py::test_production_records_are_empty_so_valid_settings_admit_nothing`,
`tests/test_prod1_configured_adapters.py::test_the_release_gate_blocks_even_a_fully_reviewed_configuration`).

## Evidence

- **IMPLEMENTED, scripted only.** Every adapter behaviour is proven against scripted transports.
  None of it has been checked against the live provider. The module docstring says so.
- **NOT RUN.** The live smoke harness (`scripts/prod1_live_smoke.py`) exists, but no live run is
  recorded. PROD-1 (#198) stays open, and production investigation execution is unavailable by
  design.

## Trade-offs and known limitations

- **Strictness costs availability.** The investigation feature cannot use a real model until a
  provider passes a review. This is the intended outcome: an unmetered investigation is worse than
  none.
- **Single process.** One adapter instance serves a stage of one investigation, and a restart marks
  live investigations `interrupted` instead of rebuilding them. Duplicate calls across processes or
  hosts are not prevented, so this design assumes one API process.
- **Prices are reviewed data, not code.** The planning estimate prices input and output tokens only.
  Pricing a billed count is future work, recorded in the
  [PROD-1 brief](../agents/briefs/198-prod1-bounded-adapter.md).
- The contract covers what the gateway can check. Provider-side behaviour, such as billing after a
  cancel, needs live evidence that does not exist yet.

## What I would do next

- Run the approved, capped live smoke and record the evidence for one pinned snapshot.
- File the first reviewed price and capability bundle, then rerun the EVAL-2 comparison (#147)
  before making any quality or cost claim.
- Keep the release gate closed until DEP-1 activation review.
