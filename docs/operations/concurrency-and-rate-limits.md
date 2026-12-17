# Concurrency, rate limits, and backoff

EVAL-3 ([#148](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/148)).
This page states how each path behaves when a provider rate-limits it or several threads share
accounting state, and names the test that proves each claim. Every result here is **scripted**
(offline fakes and recorded sleeps). No provider was contacted, so nothing here measures a real
provider's quotas, latency, or `Retry-After` values.

## Provider rate limits and retries

| Path | On 429 or a transient 5xx | Backoff | `Retry-After` | Evidence |
|---|---|---|---|---|
| Bounded workflow, Gemini (`GeminiClient`) | Retries up to 2 times, then `LLMGenerationError` | 0.25 s, 0.5 s | Ignored | `test_gemini_backs_off_exponentially_and_reports_its_retries`, `test_gemini_gives_up_after_its_retry_budget` |
| Bounded workflow, Anthropic and Ollama (`src/llm/providers.py`) | Retries 429, 500, 502, 503, 504 up to `max_retries` (2 and 1) | 0.25 s, 0.5 s | Ignored | `test_http_clients_use_the_fixed_backoff_and_ignore_retry_after`; `tests/test_llm_providers.py` |
| Bounded workflow, fallback chain (`FallbackLLMClient`) | After a member's retries are exhausted, tries the next configured member once; reports the number of failed members | Per member | n/a | `test_fallback_follows_exhausted_retries_and_meters_only_what_providers_report` |
| Investigation, bounded OpenAI adapter | **No retry, no waiting.** A 429 or 5xx on create is one attempt (`create_rejected`); the adapter halts and never resends. After a 429/503 on a poll or cancel it sends at most one cancel and never polls again | None | Not waited on: every throttle ends the call with a bounded refusal | `tests/test_openai_responses_bounded.py` (429 case); `tests/test_prod1_fault_matrix.py` (429/503 with `Retry-After` on count, create, poll and cancel, through the real gateways) |
| Investigation, admission | Any client with internal retries or fallback is refused before a call (`metering_unbounded`) | n/a | n/a | `test_production_and_unbounded_clients_are_refused_before_rendering` (Gemini, Anthropic, Ollama, and a fallback chain) |
| API, per-tenant limiter (`InMemoryRateLimiter`) | Returns HTTP 429 with `Retry-After` to the caller | n/a | Sent | `tests/test_rate_limit.py`, `test_the_api_rate_limiter_never_admits_more_than_its_limit_under_contention` |

Usage accounting on these paths:

- A retried call reports usage once, from the attempt that answered, with `retries` set to the
  number of failed attempts. A rate-limited attempt reports no tokens: a provider that answers 429
  generated nothing, and nothing is estimated for it.
- Investigation calls reserve their worst case on the budget ledger before sending. Missing or
  partial usage settles at the full reservation (ADR 0024). Because the investigation path never
  retries, one logical call is at most one provider request.

### Defect found and fixed: retry classification (D1)

`GeminiClient` decided whether to retry by searching `str(exc)` for `"429"`, `"500"`, and similar
substrings. A `google.genai` `APIError` renders as `"{code} {status}. {details}"`, and `details` is
provider free text. A 400 whose message held a number such as a token count (`1500`, `4290`) was
retried twice as if it were a 500. That added two pointless requests, about 0.75 s of delay, and an
inflated `retries` count. It now trusts the integer `code` when one is present, and otherwise matches
the markers as whole words. `test_non_transient_errors_are_never_retried` and
`test_retry_classification_uses_the_status_code_first` fail on the previous code (six cases).

## Accounting under threads

| State | Protection | Evidence |
|---|---|---|
| Investigation budget (`BudgetLedger`) | One lock around every authorize, settle, and release | `test_concurrent_authorization_never_exceeds_a_limit`, `test_concurrent_deadline_reads_and_settlements_preserve_ledger_invariants`, `test_the_ledger_never_over_reserves_with_latency_between_authorize_and_settle` |
| Tool and planning gateways | An overlapping call from another thread fails closed | `test_an_overlapping_call_from_another_thread_fails_closed`, `test_a_concurrent_thread_cannot_start_a_repair_while_one_is_in_flight` |
| Provider meters (`meter_provider_calls`) | `ContextVar`: each thread sees only its own meter | `test_provider_meters_stay_isolated_across_interleaved_threads` |
| Per-question usage (`collect_question_usage`) | `ContextVar` | `test_per_question_usage_stays_isolated_across_concurrent_questions` |
| API rate limiter | One lock around the window update | `test_the_api_rate_limiter_never_admits_more_than_its_limit_under_contention` |
| Background jobs | Bounded admission and a worker cap | `test_admission_is_bounded_and_concurrency_never_exceeds_workers` |
| Proposal and checkpoint threads | Concurrent writers make the thread unreadable (fail closed) | `test_concurrent_proposal_writers_make_the_thread_unreadable`, `test_threads_are_isolated` |

The `ContextVar` isolation holds for threads that start their own context (each worker thread here,
and FastAPI's `anyio` workers, which copy the caller's context). A raw `threading.Thread` started
inside a metered block does **not** inherit that meter: work moved to such a thread would go unmetered.
No module in `src/`, `apps/`, or `packages/` starts one today (checked on 2026-11-16).

## Bounded parallel dispatch admission (S1b, scripted reference model)

INV-13 ([#150](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/150)) needs
evidence for ADR 0025 INV-13.1–13.3 before any parallel specialist runs. `packages/evaluation/dispatch_admission.py`
is an executable reference model of that contract. It is **not runtime code**: a boundary test
refuses any import from `src/`, `apps/`, or `packages/investigation`. Investigations still run
specialists sequentially.

The model drives the real `BudgetLedger` from worker threads that wait on gates. The driver opens
each gate, so it chooses every completion order exactly and no result depends on timing. One
driver thread is the only writer. It settles each reservation and publishes results in plan order.

Reproduce: `python -m scripts.run_pytest --target tests/test_eval3_dispatch_admission.py`
(46 tests, about 3 s). `RunReport.summary()` gives a content-free JSON record of each scenario.

| Requirement | Scenario or test in `tests/test_eval3_dispatch_admission.py` | Result |
|---|---|---|
| Sequential baseline | `sequential-baseline` | At most 1 call in flight; results published in plan order |
| Bounded concurrency, maximum in flight | `bounded-two-of-three`; negative control `..._a_third_overlapping_call_is_detected` | Exactly 2 calls overlap, never 3; the third is admitted only after a settlement |
| Independent task admission, no early join | `fork-join-a-first`, `fork-join-b-first`; negative control `..._an_early_join_is_detected` | A join waits for both prerequisites in either completion order |
| Completion order does not change results | All 6 permutations of 3 tasks; `delayed-reverse-completion`; negative control `..._completion_order_publication_is_detected` | Results, status and charged usage equal the sequential reference |
| Atomic admission at the budget edge | `budget-edge-naive`, `budget-edge-serialized`, `..._near_cap_admission_admits_exactly_one` | **Naive admission diverges:** 100 + 100 tokens reserved under a 150 cap closes the ledger, although sequential execution fits. Serialized admission defers in plan order and matches sequential |
| Exhausted budget | `budget-exhausted` | Admission stops; the refused task makes no request |
| Rate limits, retry and backoff contracts | `rate-limit-isolated`, `retry-contracts-preserved`; negative control `..._an_inherited_retry_is_detected` | A single-attempt adapter sends 1 request. A retrying adapter backs off 0.25 s then 0.5 s within its own reservation, and the other adapter does not inherit its retries |
| Failure isolation | `rate-limit-isolated` | The failed task's dependant is skipped with no reservation; independent work is published |
| Malformed answers and missing usage | `unknown-usage` | Charged at the full reservation (`unmetered`), never published |
| Cancellation, revoked consent, late results | `cancel-...`/`revoke-between-admission-and-fan-in`; negative control `..._late_result_published_after_a_stop_is_detected` | No new admission; the ledger closes (`cancelled`/`policy_refused`); admitted work is settled once; late results are discarded |
| Exactly-once settlement | Every scenario (`settlements == admissions`, none outstanding); `..._refuses_a_second_settlement...`; negative control `..._lost_or_duplicate_settlement_is_detected` | Holds; the ledger refuses a second settlement |
| Deterministic, content-free telemetry | `test_telemetry_is_identical_across_repeated_runs_and_content_free` | Identical event sequence across repeats. Fixed vocabulary; synthetic task IDs only |
| Workspace isolation | `test_two_workspaces_interleaved_on_threads_stay_independent` | Two runs interleaved on threads equal their solo runs |

**What this does not show.** It shows nothing about real provider concurrency limits, 429 rates, `Retry-After` values or latency
under parallel load, all of which still need the approved S2 live probe. It also does not show that
the runtime will behave like the model. INV-13 must pass the same catalogue against its real task
ports and guarded writer. Choosing between naive and serialized admission is an INV-13 decision. The
model only shows that naive admission breaks sequential parity at budget edges and serialized does
not.

The PROD-1 adapter's own provider faults (429/503 with `Retry-After`, malformed bodies, missing
usage, unexpected exceptions, delayed answers) are covered through the real gateways in
`tests/test_prod1_fault_matrix.py`.

## Limits of this evidence

- Scripted only: the backoff values, attempt counts, and isolation results come from fakes. Real
  provider quotas, 429 frequency, `Retry-After` values, and latency have not been measured.
- `Retry-After` from providers is ignored. Under a sustained quota the bounded workflow fails after
  about 0.75 s of backoff, rather than waiting. That is acceptable for an interactive question, but
  this is not a throughput policy.
- The API limiter is process-local: replicas do not share quotas and a restart resets them
  ([rate limits](rate-limits-and-embedding-cache.md)).
- Specialists run sequentially. Parallel dispatch (INV-13, #150) would need its own evidence that
  results equal sequential runs and that accounting stays correct with two calls in flight.
- **Not done: the live probe.** The issue's small live rate-limit probe within free-tier quotas has
  not been built or run. It needs explicit approval of the provider, the quota, and a request cap,
  and its results would be labelled measured.
