# Brief: #198 PROD-1 reviewed bounded production model adapter

Issue: https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/198
Tier: strongest. Check mode: --full (S4 onward touches `apps/api`).

**Status: S0 reviewed; S1 implemented offline and CI-verified (2026-10-31, run 41210001295, 10/10
green including Python 3.12); S2 implemented offline and CI-verified (2026-10-31, run
41214782753, 10/10 green); S3 implemented offline and CI-verified (2026-10-31, run 41256414712,
10/10 green, 40/40 S3 tests on Python 3.12); S4 implemented offline and CI-verified (2026-10-31,
run 41260961042, 10/10 green, 49/49 S4 tests on Python 3.12); S5a implemented offline and
CI-verified (2026-11-01, run 41268269115 at `c2cddff`, 10/10 green, 22/22 S5a tests on Ubuntu and
Windows 3.12); S5b implemented offline and CI-verified (2026-11-01, run 41273557427 at
`bebcfcd`, 10/10 green, 33/33 S5b tests on Python 3.12); S5c implemented offline and CI-verified
(2026-11-01, run 41323475156 at `cd5739f`, 10/10 green, 69/69 S5c tests on Ubuntu and Windows 3.12);
S5d implemented offline and CI-verified (2026-11-02 UTC, run 41386563069 at `2790554`, 10/10 green,
51/51 S5d tests on Ubuntu and Windows 3.12); S5d hardening merged with PR #208; S6a (live smoke
tooling, offline) implemented locally 2026-11-16; the S6 live run itself has not happened.
Production still uses `FailClosedAdapters` (S4 adds a selection path that admits nothing), no
snapshot is reviewed, no live model call was made, no API key was used, and external spend is
$0.** S5 and S6 each need approval first.

**Approved decisions (2026-10-31):** D1 OpenAI Responses (direct) as a provisional implementation
target, *not* a live-validated or admissible provider. D2 one pinned dated snapshot, left
unresolved without evidence. D3 execution calls receive the ledger deadline (ADR 0024 Amendment
11, proposed). D4 keep the 30-second planning ledger. D5 no activation. D6 live validation
deferred, with no spend and no credentials.

## S1 record (what exists now)

**$0 constraint.** Every S1 path runs offline. Tests use `httpx.MockTransport` only, need no API
key, and open no socket. The test placeholder key is deliberately not key-shaped. No paid
dependency, account, or credential was added, and nothing falls back to a real endpoint: with no
injected transport and no key, a count is `not_configured` before any I/O.

**Files.** `src/llm/responses_transport.py` (the HTTP seam), `src/llm/openai_responses.py`
(canonical request, count, and parity binding), and `tests/test_openai_responses.py` (78 offline
tests). Neither module is imported by `src/llm/factory.py`, `apps/api`, or any gateway.

1. **Canonical request.** `CanonicalResponsesRequest` (frozen pydantic, `extra="forbid"`) is built
   by `build_request(profile, ...)` from a trusted `ResponsesModelProfile` (a pinned dated
   snapshot ID, the profile output cap, the allowed reasoning efforts, and temperature support),
   the trusted `instructions`, and the prompt as a single `user` message. It refuses: tools,
   unknown formats, a schema without `json_schema` (or the reverse), reasoning on a non-reasoning
   profile or a missing or disallowed effort on a reasoning profile, temperature where
   unsupported, an output cap above the profile or below 1, empty content, and `store=true`.
   Prompt, instructions, and schema are excluded from `repr`. A `model_construct` bypass is
   re-validated and fails closed (`request_invalid`).
2. **Fingerprint and parity.** `_input_fields` is the single root of both payloads. Sent to both
   and token-affecting: `model`, `instructions`, `input`, `text.format` (a strict JSON schema in
   canonical key order), `reasoning`, and `truncation="disabled"` (`auto` could silently drop
   input). Generation only, because the `input_tokens` reference does not list them:
   `max_output_tokens`, `store=false`, `background`, and `temperature`. `input_fingerprint` is an
   HMAC-SHA256 under a per-process random key over the canonical count bytes. It is compared
   in-process only and is never logged, persisted, or exported.
3. **Exact-counting interface.** `ResponsesInputTokenCounter.count(request)` makes one `POST
   /v1/responses/input_tokens` and returns an `InputTokenCount` (model, tokens, fingerprint) that
   only this module can issue. `generation_payload(request, count)` is the only way to obtain a
   create body, and it refuses any count whose fingerprint or model differs (`request_changed`).
   S1 builds that body but never sends it.
4. **Counting failure taxonomy** (fixed codes, no retry, no local tokenizer or length estimate):
   `not_configured`, `not_sent`, `timeout`, `outcome_unknown`, `redirect_rejected`,
   `provider_error` (any non-200, including an unknown model), `response_too_large`,
   `malformed_response` (non-JSON, non-object, duplicate keys, NaN), `ambiguous_response` (wrong
   `object` or unexpected fields), `invalid_count` (missing, non-int, bool, or <1),
   `input_over_bound`, `request_invalid`, and `request_changed`. Each error also carries
   `delivery`: `not_sent`, `unknown`, or `received`. S2 maps every count failure to
   `metering_unbounded` (the gateway already does this for a raising counter).
5. **Transport boundaries.** One base URL (`https://api.openai.com/v1`), a path allowlist (S1:
   `/responses/input_tokens` only), exactly one `POST`, no redirects (3xx refused), a 64 KiB
   response cap, a ≤30-second timeout plus a total deadline checked while streaming, canonical JSON
   bytes, a key held privately (not in `repr` or errors), code-only errors with the cause
   suppressed, no logging, and no I/O at import or construction.
6. **Model compatibility evidence (documentation only, no calls).**

   | Candidate | Responses API | `input_tokens` | Background + cancel | Output cap | Reasoning | Price (official) |
   |---|---|---|---|---|---|---|
   | `gpt-4.1-mini-2025-04-14` | listed on the model page | endpoint is model-generic; snapshot support unverified | **unverified** for this model | 32,768 max output | none (non-reasoning) | not confirmed from OpenAI's page (third parties: $0.40 / $1.60 per 1M) |
   | `gpt-5-mini-2025-08-07` | yes | unverified | unverified | yes | reasoning; whether `minimal` or `none` is accepted is unconfirmed | not confirmed (third parties: $0.25 / $2.00 per 1M) |

   **Result:** D2 stays unresolved, and `REVIEWED_MODEL_PROFILES` is empty. The leading candidate
   is the non-reasoning `gpt-4.1-mini-2025-04-14`, pending confirmation of background mode on that
   snapshot and the official price.
7. **Unproven provider capabilities.** Count equals billed `usage.input_tokens`; whether the count
   endpoint is billable; background mode and cancel for the chosen snapshot; whether cancelled
   responses report usage; latency within 30 seconds; and how the endpoint treats unlisted fields.
   None of these may be claimed before an approved S6.
8. **Ledger deadline amendment.** ADR 0024 Amendment 11 (proposed): execution calls get the
   remaining ledger deadline and the planning termination classification. Runtime is unchanged
   in S1.
9. **Future cancellation and unknown usage.** A client timeout is not a provider stop. S2 must
   request the provider cancel, read the provider's terminal status, set `termination_confirmed`
   only from it, and otherwise report it unconfirmed (`metering_violation`, full-reservation
   charge). Reserved, measured, and unknown usage stay distinct (the existing ledger semantics). A
   `delivery=unknown` outcome never releases budget and never permits a second create request.
10. **Consent versioning.** Activation (S4) must add the `OpenAI` recipient, publish a new consent
    notice version that discloses external processing and background retention, require
    re-consent for existing workspaces (the existing `ConsentSnapshot.satisfies` check), and keep
    activation server-side only. S1 changes no consent requirement.
11. **Background retention.** OpenAI documents that background responses are kept roughly 10
    minutes for polling, even with `store=false`. This is a documented provider practice, **not a
    guaranteed deletion time**, and it must be disclosed as such.
12. **Offline reproducibility.** `python -m scripts.run_pytest --target
    tests/test_openai_responses.py`. Deterministic, with no sleeps, keys, or network.
13. **Discrepancies with S0.** §4 below said the count call sends "exactly the payload" of
    generation, including `max_output_tokens`, `store`, and `background`. The `input_tokens`
    reference does not list those fields, so S1 sends only the token-affecting fields and records
    the difference. The adapter class and `bound` property (S0 slice S1) move to S2 together with
    the identity and envelope binding, so nothing adapter-shaped exists before the generation
    path is reviewed.

## S2 record (bounded adapter, offline)

**Files.** `src/llm/openai_responses_bounded.py` (new), `src/llm/responses_transport.py`
(extended), and `tests/test_openai_responses_bounded.py` (85 offline tests). Nothing outside the
tests imports the adapter (a test enforces this); production keeps `FailClosedAdapters`.
The production boundary guard (`tests/test_investigation_boundaries.py`) refuses any production
`DeadlineBoundedModelAdapter`. With approval (2026-10-31), it now exempts exactly
`src/llm/openai_responses_bounded.py::OpenAIResponsesBoundedAdapter`. Tests pin the exemption to
that one module and class, and assert it has no reviewed capability profile and no production
importer.

1. **Identity.** `ResponsesCapabilityProfile` = the snapshot's `ResponsesModelProfile`, an input
   limit, a `review` reference, and `Literal[True]` evidence for exact counting, background mode,
   provider cancel, and usage on completion. A before-validator requires `is True`: pydantic's
   `Literal[True]` alone accepted `1` (regression-tested). `REVIEWED_CAPABILITY_PROFILES` is
   empty. `bound` is fixed (`openai`, snapshot, `OpenAI`, 1 attempt, cap, bounded input). Planning
   admission still needs a separately reviewed `ReviewedPlanningCapability`.
2. **Create.** Needs the single-use count from `count_input_tokens` for the same token-affecting
   input (`count_required`, `request_changed`). One `POST /responses` (`background=true`,
   `store=false`), with a timeout of the remaining deadline minus the cancel reserve. `not_sent`
   is `create_not_sent` (budget `release`); `unknown` or `received` with an error **halts** the
   instance: no further count or create, ever (`halted`).
3. **Polling.** `GET /responses/{id}` for the known ID only, at most `max_polls`, sleeping through
   an injected `sleep`. Only `queued → in_progress → completed | incomplete | failed | cancelled`
   moves forward; anything else is `unknown_state`, never success. A document for another ID or
   object is `malformed_response`; another model is `identity_mismatch` (reported via
   `report_served_by` so the gateway sees it).
4. **Cancellation.** On a cancellation request, the deadline, poll exhaustion, or any fault:
   `POST /responses/{id}/cancel` for the same ID, repeated after a timeout up to
   `max_cancel_attempts` (cancel is documented idempotent). A refused cancel is resolved by
   polling. Termination is confirmed only by a provider-reported terminal status; otherwise the
   result is `termination_confirmed=False` (the gateway's `metering_violation`) and the instance
   halts.
5. **Deadline.** The caller's `PlanningDeadline` sets a hard stop that is never extended; create
   and polls end `cancel_reserve_seconds` before it, cancel and later polls before it.
   `generate_once` (no deadline) refuses `deadline_required` before any I/O. The count is outside
   the deadline (the gateways read the ledger after counting) and uses a fixed count timeout.
6. **Transport.** `create_response`, `retrieve_response`, `cancel_response` beside S1's
   `post_json`; IDs must fully match `resp_[A-Za-z0-9]{1,128}`. Requests now go straight to the
   `httpx` transport rather than through `httpx.Client`: no redirect is possible, the client's
   INFO request line (URL with the response ID) is never logged, and environment proxies are not
   read. Each phase timeout is a fifth of the request timeout, so a request ends within it (DNS
   excepted).
7. **Usage and budget.** `report_usage` once, only with both provider counts, verbatim (a count
   mismatch is left for the gateway). `last_outcome` (content-free): `release` only when the create
   provably never left; `settle_measured` for a confirmed terminal status with usage;
   `hold_reservation` otherwise. No prices.
8. **ADR 0024 Amendment 11 stays Proposed.** S2 implements the adapter half (deadline in, no
   deadline-less call). The gateway half is not done: `admitted_model_adapter` still accepts a
   plain `BoundedModelAdapter`, `_AdmittedLLMClient` still calls `generate_once`, there is no
   reviewed execution capability, and the scripted execution adapters have no deadline method. So
   this adapter, if wired into execution today, would fail closed on every call.
9. **Live-unverified.** Every provider behaviour above is proven only against scripted
   transports: response shapes, state names, cancel idempotency and its answer for an
   already-completed response, usage on cancelled responses, whether polling a `store=false`
   background response works, latency against the 30-second ledger, and DNS time.

## S3 record (real gateways, offline)

**Files.** `src/llm/bounded.py` (contract), `src/llm/openai_responses.py` (count timeout),
`src/llm/openai_responses_bounded.py`, `src/orchestration/investigation_planning.py`,
`src/orchestration/tool_gateway.py`, the two deadline fakes, and
`tests/test_prod1_gateway_integration.py` (40 offline tests through the real
`InvestigationPlanningGateway`, `InvestigationToolGateway`, and the API job runtime).

1. **Defect: the count was outside the planning deadline.** The ledger starts when the gateway is
   built, but the count used the adapter's fixed timeout (default 5 s, at most 30 s). A count
   started with 1 s left could run 4 s past the 30-second ledger (no generation followed, because
   the gateway re-reads the ledger before the create). Fixed: `DeadlineBoundedModelAdapter` gains
   the abstract `count_input_tokens_within(prompt, *, deadline)`, and both gateways count a
   deadline adapter only through it, with the ledger's remaining time. The adapter uses the
   shorter of its count timeout and the time left and sends nothing below the minimum request
   time. A count that fails once the ledger has expired is `budget_exhausted`; otherwise
   `metering_unbounded` (the gateway does not take the adapter's word for the reason). The
   published 30-second limit is unchanged. Regression:
   `test_the_planning_count_is_bounded_by_the_ledger_deadline` failed before the fix (a request
   at t=1029 with a 5 s budget against a 1030 deadline).
2. **Execution (Amendment 11, item 2).** `_AdmittedLLMClient` now receives the execution ledger's
   `remaining_wall_clock` and the run's cancellation token. A `DeadlineBoundedModelAdapter` is
   counted within the deadline and called only through `generate_once_with_deadline` with the
   remaining ledger time, sampled after the count (never extended), after a cancellation check.
   The result is classified like planning: an answer after the deadline, an unconfirmed
   termination, an unenforced bound, a malformed result, or an unrequested cancellation is
   `metering_violation`; a confirmed requested cancellation (or a late answer to a cancelled
   call) is `cancelled`; a confirmed provider deadline is `budget_exhausted`. A confirmed stop
   settles measured usage when reported and the full reservation (`unverified`) otherwise. A plain
   `BoundedModelAdapter` keeps the legacy `generate_once` call, an explicit separate branch, so
   the deterministic suites are unchanged. Regression: the execution tests failed before the
   change (the gateway called `generate_once`, which this adapter refuses).
3. **Amendment 11 stays Proposed.** Item 3 is not done: `admitted_model_adapter` still admits a
   plain `BoundedModelAdapter`, and there is no reviewed execution capability equivalent to
   `ReviewedPlanningCapability`. Requiring both would move every scripted execution adapter to
   the deadline contract; that is S5 scope (with the reviewed evidence).
4. **Duplicate generation (S3.4).** Shown by tests, with no new persistence: the runtime calls
   `InvestigationAdapters.execution()` and `planning()` once per investigation, and resume reuses
   the same run, so the adapter's halt after an uncertain create covers every later model call of
   that investigation (a task retry is refused before any I/O and its reservation released). The
   planning gateway closes after `provider_failure`, so no repair follows. A provider failure is
   not in `RETRYABLE_CATEGORIES`. A restart never rebuilds a run: reconciliation makes the record
   `interrupted` (terminal), and a retry is a new investigation, which is a new logical
   operation. **S4 prerequisite:** `ConfiguredInvestigationAdapters` must keep this: each
   `planning()` or `execution()` call returns one adapter instance that serves the whole
   investigation, and no model call may obtain a fresh instance mid-investigation.
5. **Budget.** The gateway charges the full reservation (`unverified`) for any entered call
   without complete usage, including an adapter-reported `create_not_sent`: the gateway cannot
   verify that claim, so the adapter's `release` disposition is advisory and the gateway's is
   stricter. Measured usage settles only with exactly one complete report, reported input equal to
   the count (planning) or within it (execution), and output within the cap. No new price or
   token estimate exists.
6. **Live-unverified.** As in S2, every provider behaviour is proven against scripted transports
   only.

## S4 record (configuration, ownership, and consent, offline)

**Files.** `config/settings.py` (five settings and their validation), `apps/api/consent_notices.py`
(new), `apps/api/investigation_providers.py` (new), `apps/api/investigations.py` (`_consent`),
`apps/api/feature_routes.py` (consent route), `apps/api/main.py` (selection), the two importer
guards, and `tests/test_prod1_configured_adapters.py` (49 offline tests). There are no OpenAPI,
web, schema, evaluation, or telemetry changes.

1. **Configuration contract (server environment only, all off by default).**

   | Variable | Default | Meaning |
   |---|---|---|
   | `INVESTIGATION_MODEL_PROVIDER` | `none` | `none` or `openai_responses`; anything else fails startup |
   | `INVESTIGATION_MODEL_ACTIVATION` | off | explicit activation; required in addition to the provider |
   | `OPENAI_API_KEY` | unset | held with `repr=False`; never logged, serialized, or sent to the browser |
   | `INVESTIGATION_MODEL_SNAPSHOT` | unset | a pinned dated snapshot ID; an alias fails startup |
   | `INVESTIGATION_MODEL_REVIEW` | unset | the review record ID the profile and evidence must carry |

   There is no base URL, proxy, or price setting: the endpoint is fixed in
   `src/llm/responses_transport.py`, and the generic `LLM_*_COST_PER_MILLION_USD` settings are
   never used for admission. Validation errors name the variable, never the value. None of these
   variables is added to `.env.example` or Compose (the same convention as
   `INVESTIGATION_ROUTING_ENABLED`, brief 142 I3).
2. **Admission sequence** (`admit_investigation_provider`, no I/O, first failure wins, each a
   content-free `AdmissionDecision`): provider selected → activation on → not local-only → key
   present → snapshot present → an exactly matching reviewed `ResponsesCapabilityProfile` (no
   alias or family lookup) → review ID matches the profile and the planning evidence → reviewed
   planning evidence covers the exact planning bound → a reviewed price entry for the exact
   provider and snapshot → the release gate `LIVE_ADMISSION_RELEASED`. The gate is a code
   constant, `False`, which only a reviewed change after S6 and DEP-1 may flip. The three reviewed
   registries are empty, so any of four independent blocks keeps production at
   `FailClosedAdapters`. `create_app` uses this selection only when no adapters are injected and
   records the decision on `app.state.investigation_provider_decision`. Budget, consent,
   authorization and approvals, and the operation deadline stay per-call checks in the gateways,
   unchanged.
3. **Adapter ownership.** `ConfiguredInvestigationAdapters` builds a new adapter and transport on
   each `planning()` and `execution()` call and retains neither. The runtime calls each once per
   investigation, and resume continues the same run, so one instance serves a stage's every model
   call. Proven offline: an uncertain create halts that instance, and neither a replacement
   gateway nor a task retry sends again; two investigations get distinct instances; cancellation
   reaches only `/responses/{owned id}/cancel` on the fixed host; and a restart leaves records
   terminal and builds nothing. **Boundary:** this relies on the single-process runtime. Nothing
   prevents duplicates across processes or hosts.
4. **Consent notice `2026-10-openai-1`** (`OPENAI_NOTICE`). It names OpenAI as an external
   processor and the data that may be sent (question, plan and prompts, schema details, query
   results and aggregates, document excerpts). It also discloses `store=false`, background mode, and
   the roughly ten-minute background retention as OpenAI's documented practice, not a guaranteed
   deletion deadline. It states that acceptance turns nothing on. OpenAI is the only recipient
   restricted to particular notice versions. The consent route records it only when the accepted
   version discloses it and an OpenAI provider is configured. `_consent` drops it from any stored
   record whose version does not disclose it. Existing `2026-09` consent (and the web client, which
   still sends `2026-09`) never grants OpenAI. Gemini, Anthropic, and Ollama consent are unchanged,
   and the ask route is unchanged.
5. **Migration.** No schema change. An existing row reads as "OpenAI not granted" whatever its
   recipients say. A later acceptance replaces the whole record, so re-accepting `2026-09`
   withdraws OpenAI. There is no separate revoke endpoint; a cleared record (`accepted_at=None`)
   satisfies nothing. Persisted consent survives restart under the same rule.
6. **Privacy.** The consent audit event carries the notice version only (the existing
   allowlist). Selection decisions are enum codes. The key is not in `repr` of the settings, the
   reviewed config, or the adapters. Logs and state carry no key, prompt, or response ID (tested).
   **Proxies:** S2 deliberately reads no ambient proxy settings. A deployment that needs an egress
   proxy needs an explicit, reviewed infrastructure decision (DEP-1), not an environment variable.
7. **Remaining production blockers.** Reviewed capability profile, planning evidence, and price
   entry (S5); live validation of every provider claim (S6, separate spend approval); Amendment 11
   item 3; a web flow that shows and accepts `2026-10-openai-1`; DEP-1 activation, secrets, and
   egress; and opening the release gate.
8. **Zero cost.** No key, account, network, or spend. A non-loopback connection fails every S4
   test, and CI needs no credential.

## S5a record (consent authority and resume serialization, offline)

**Files.** `apps/api/investigations.py`, `apps/api/investigation_routes.py` (one explanation
string), `src/orchestration/investigation_execution.py`, `src/orchestration/investigation_planning.py`,
`src/orchestration/tool_gateway.py`, `src/orchestration/investigation_approval.py`
(`stop_requested`), three adjusted assertions in existing tests, and
`tests/test_prod1_s5a_authority_resume.py` (22 tests). No OpenAPI, web, schema, evaluation, or
telemetry change.

1. **C1 root cause (confirmed).** Consent was a snapshot taken when the plan or execute job
   started. `AUTHORITY_EPOCH` is the constant `1`, and `_WorkspaceAuthority.current` checked only
   workspace existence, expiry, and epoch. `InvestigationApprovalService.revoke`, documented for
   "a consent or role change", was never called on a consent change. Reproduced before the fix:
   with consent withdrawn while paused, the SQL wave was accepted (202) and task 2's SQL prompt was
   sent. Further, a withdrawal while a count was in flight did not stop the create in either
   gateway.
2. **C1 fix.** The live check now also requires the workspace's *current* consent
   (`_consent(workspace)`, which already applies the S4 notice-version rule) to cover every
   recipient of the providers this investigation was given (recorded on `_Live.recipients` when
   `planning()` and `execution()` are called). An unknown investigation, another tenant's scope,
   and a withdrawn, cleared, stale, or tampered record are each `REVOKED`. It reads the same
   workspace record the check already read, so there is no extra database read. Revalidation
   boundaries: each planning stage start and again immediately before its create; each execution
   gateway action; immediately before every execution count and every create
   (`_AdmittedLLMClient(authorize=...)`); plan approval (unchanged, it already used current
   consent); and SQL-wave approval (via the service's live check). A wave refused
   `authority_revoked` now revokes and closes the paused run (`cancelled`, explanation
   `authority_revoked`), sending nothing.
3. **What revocation means in flight.** A check and a send are separate operations. Consent
   withdrawn after the last check has passed, or after a request was sent, does not recall that
   request: it completes, and the next check (the next count, create, or action) refuses. That is
   the guarantee: no new provider request starts after a check that observed the withdrawal.
4. **Concurrent resume (confirmed, with a second defect).** Cancel during an active resume
   queued a second resume. With the first resume past its pause, the second failed
   `sql_approval_not_pending` and `_resume` marked the investigation `failed` while the first was
   still running (the audit said `cancelled`). With the first resume held between its pause check
   and its graph call, the second passed the same check and resumed the wave, and the first then
   resumed it again (three graph invocations for one wave). Nothing serialized `resume()`, and the
   executor has two workers. Overlapping graph execution inside one node was not observed: once a
   resume starts, LangGraph no longer reports the run as paused. The race was in `resume()`'s own
   check-then-act.
5. **Serialization fix.** `InvestigationExecutionRun.run()` and `resume()` take a per-run lock
   without blocking: a second caller gets `ExecutionRunError("run_busy")` and never waits, so
   cancellation cannot deadlock, and the lock is released on any exception. The runtime gives
   each execute and resume job a claim from admission until it settles. `cancel` and the
   revoke-close submit a closing resume only when no claim is held. A job re-checks, under the
   runtime lock and together with releasing its claim, whether its pause was overtaken by a stop or
   a wave decision, and if so resumes it itself. So a stopped pause always has exactly one owner.
   A resume job that finds the run busy or already advanced (`run_busy`,
   `sql_approval_pending`, `sql_approval_not_pending`) ends quietly: the holder owns the outcome.
   Cancellation still signals the running operation immediately through the service's stop flag.
   The live recipients lookup is lock-free because the approval service calls the live check under
   its own lock.
6. **Single process only.** The lock, the claims, and `_live` are in-process. Two API processes
   sharing a data directory are unsupported, as before.
7. **Evidence.** The six key tests fail against `c52b44b` (unfixed) for the defect itself: the
   uncaught count-to-create revocation in execution and planning, the accepted wave and sent
   prompt, the extra create during execution, the `failed` record under a running resume, and two
   resume jobs. All 22 pass on S5a, five consecutive runs. Barriers are `threading.Event`s in the
   real call path; there are no sleeps.
8. **Remaining (S5b-S5d).** S5b: Amendment 11 item 3 (strict execution admission plus a reviewed
   execution capability). S5c: typed evidence and price registries bound by one review ID, which
   stay empty. S5d: a consent notice API, a revoke endpoint, a UI that shows the OpenAI notice,
   and recipients in the consent audit. Plan approval does not yet know execution recipients when
   the planning provider names none, so it can pass; execution then refuses before any request.

## S5b record (strict execution admission and approval consent, offline)

**Files.** `packages/investigation/gateway.py` (contract), `src/llm/bounded.py`
(`admit_execution_adapter`), `src/orchestration/tool_gateway.py` (admission and the test-only
opt-in), `src/orchestration/investigation_execution.py` (pass-through), `apps/api/investigations.py`
(`ExecutionProvider`, approval-time resolution), `apps/api/investigation_providers.py`
(execution-evidence step), test configurations that now opt in explicitly, and
`tests/test_prod1_s5b_execution_admission.py` (33 tests). No OpenAPI, web, schema, evaluation, or
telemetry change.

1. **Before.** `admitted_model_adapter` accepted any `BoundedModelAdapter` whose declared bound
   was the envelope's only member (one attempt, an output cap, bounded input). A plain adapter
   had no deadline method and no reviewed evidence, and it was admitted for production execution.
2. **Strict admission (production).** A model call is admitted only through
   `admit_execution_adapter`: a `DeadlineBoundedModelAdapter`, its bound equal to the envelope's
   only member and to a reviewed capability's bound, its reported identity equal to that bound,
   one attempt, bounded input, an output cap, and all three review flags. The capability comes
   from `ReviewedExecutionEvidence.covering(member)` by exact equality. Anything else is
   `metering_unbounded`. A plain adapter is refused even when evidence exists for its bound.
3. **Contract.** `ReviewedExecutionCapability`: `bound` (exact provider, dated snapshot,
   recipient, one attempt, bounded input, output cap), `evidence_version`, and literal-`True`
   `provider_deadline_enforced`, `termination_confirmed`, and `usage_reported` (a truthy `1` is
   refused). `ReviewedExecutionEvidence`: one version for every member, unique provider/model,
   exact `covering`. Both are frozen and reject extra fields. Admission re-checks the flags, so a
   `model_construct` bypass fails closed, and the gateway accepts only the exact evidence type.
4. **Scripted boundary.** Deterministic suites drive the real gateway with unreviewed scripted
   adapters through `SCRIPTED_EXECUTION_ADMISSION`, the only instance of
   `ScriptedExecutionAdmission` (a second instance cannot be created, and the gateway rejects any
   other object). A test fails if any module under `apps`, `src`, `packages`, `config`, or
   `scripts` other than its definition names it. `FailClosedAdapters` and
   `ConfiguredInvestigationAdapters` never set it. This replaces Amendment 11's "scripted adapters
   gain the deadline method" (a decision for review). The S3 OpenAI-adapter suite now runs on the
   strict path with a synthetic review record.
5. **Provider admission.** A new step: reviewed execution evidence must cover the exact execution
   bound with the configured review ID (`execution_evidence_unreviewed`). The production registry
   `REVIEWED_EXECUTION_EVIDENCE` is empty, beside the other empty registries and the closed release
   gate.
6. **Plan-approval consent gap (confirmed, fixed).** Approval checked consent only for the
   planning recipients, because `execution()` was first called by the execute job. With a
   recipient-free planning provider, approval after withdrawal returned 200 and was audited, and
   execution then failed generically. This broke the contract that approval grants authority to
   execute: it granted authority that could not be used. The runtime now resolves
   `InvestigationAdapters.execution()` once at plan approval, adds its recipients to the live check
   that approval runs, and stores the provider for the execute job and every resume. Withdrawn
   consent gives `409 authority_revoked`, the proposal is revoked, and the investigation ends
   `failed` (explanation `authority_revoked`) with no grant, run, or model request. An
   investigation whose execution provider names no hosted recipient still needs no consent.
7. **Ownership.** `execution()` is called at most once per investigation: a refused approval
   attempt and a later approval share it, a failed resolution is remembered (the execute job then
   ends `execution_provider_unavailable`, with no second attempt), and two investigations get two
   providers. Resolution builds the adapter without I/O (the S4 construction tests). The S5a lock,
   claims, and consent re-checks are unchanged.
8. **Evidence.** Against the pre-S5b tree, a plain adapter is admitted without review, and
   approval after withdrawal returns 200; both probes fail there and pass on S5b. 33 S5b tests and
   22 S5a tests pass on three consecutive runs.
9. **Remaining.** S5c: typed price and evidence registries bound by one review ID (still empty).
   S5d: consent notice API, revoke endpoint, UI, and recipients in the consent audit. S6 (separate
   spend approval): live evidence for every provider claim. Only a single process is supported.

## S5c record (typed evidence registry and reviewed pricing, offline)

**Files.** `apps/api/provider_evidence.py` (new), `apps/api/investigation_providers.py` (admission
reads bundles), the S4 fixtures, the two importer guards, ADR 0024, and
`tests/test_prod1_s5c_evidence_registry.py` (69 tests). No OpenAPI, web, schema, evaluation,
telemetry, or ledger change.

1. **One registry.** `REVIEWED_PROVIDER_EVIDENCE` maps an exact snapshot to one
   `ReviewedProviderEvidence`. It replaces the three separate S4/S5b registries, so there is no
   parallel price or evidence system. It is empty. The bundle holds `schema_version`, `review_id`,
   `provider`, `model`, `data_recipient`, `source`, `reviewed_on`, `expires_on`, the
   `ResponsesCapabilityProfile`, the planning and execution reviews, the `ProviderPricingTable`
   the gateways estimate with, and a `ReviewedPriceEvidence`. Everything is frozen and strict
   (a `"1"`, `True`, or `1.0` is refused where a flag, version, or price is expected).
2. **Shape is not substance.** Admission re-validates the bundle (exact types throughout, a fresh
   validation of a dump, so `model_construct` or a subclass fails `evidence_invalid`), then
   `evidence_refusal` checks it: supported schema; one provider, snapshot, and recipient everywhere
   (no alias; a bundle filed under another key is `evidence_identity_mismatch`); one review ID
   across every part and the configured `INVESTIGATION_MODEL_REVIEW`; `reviewed_on <= today <
   expires_on`; exactly one planning and one execution member equal to the fixed bounds; exactly
   one pricing entry, with rates equal to the price review and all three enforcement flags; and
   exactly the supported billable components.
3. **Prices.** `ReviewedPriceEvidence` separates input and output rates and lists the billable
   components (`input_tokens`, `output_tokens`, `input_token_count`); anything else, a duplicate,
   or a missing token component is `pricing_unbounded`. **The count request is not assumed free:**
   `count_charge` must be reviewed as `not_billed`. `billed` or `unknown` is refused, because
   `estimate_planning_cost` prices input and output tokens only, so a billed count would leave
   the bound short. Pricing a billed count is future work. No real or third-party price appears
   anywhere; the tests' rates are synthetic.
4. **Upper bound, reserved versus measured.** The estimate stays `enforced_upper_bound` only with a
   priced entry, reviewed evidence for the exact member, and every enforcement flag. Without
   review it is `indicative`, and without pricing `unavailable` with no amount (never zero). The
   ledger is unchanged. A call whose usage is unknown is charged the full reservation and flagged
   unverified (tested again here), separately from measured usage; it never authorizes another
   create.
5. **Mutation evidence.** Removing the count-charge check, the pricing review-ID check, or the
   expiry check, or accepting a subclass, is each detected by the S5c suite (3, 1, 3, and 1
   failures).
6. **Unchanged.** `FailClosedAdapters` is the default, the gate is closed, no snapshot is admitted,
   `SCRIPTED_EXECUTION_ADMISSION` stays test-only, consent is checked at approval and before every
   request, there is one adapter per stage, resumes are serialized, and only a single process is
   supported.
7. **Remaining.** S5d: consent notice API, revoke endpoint, UI, and recipients in the consent audit.
   S6 (separate spend approval): real reviewed evidence (count equals billed input, whether counting
   is billed, background mode and cancel, usage on cancellation, latency, and official prices)
   before any bundle may be added. $0 so far.

## S5d record (consent lifecycle, offline)

**Files.** `apps/api/consent_notices.py`, `feature_routes.py`, `models.py`, `repository.py`,
`metadata_store.py` (migration 5), `serializers.py`, `investigations.py`, `workspace_export.py`,
`packages/governance/audit.py`, the OpenAPI contract, `apps/web/src/components/ConsentPanel.tsx` (new),
`workspace/useConsent.ts` (new), `App.tsx`, `ConversationPanel.tsx`, `api/client.ts`,
`investigations/useInvestigation.ts`, the operations model, and the tests below.

1. **Consent API.** One workspace-scoped resource, so status and notice cannot disagree:

   | Call | Capability | Result |
   |---|---|---|
   | `GET /workspaces/{id}/consent` | `workspace:read` | status and current notice, `Cache-Control: no-store` |
   | `PUT /workspaces/{id}/consent` | `workspace:admin` | `{accepted: true, notice_version, notice_digest?}`; extra fields are 422 |
   | `DELETE /workspaces/{id}/consent` | `workspace:admin` | withdraws, idempotent |

   All three return `ConsentResponse`: `required`, `accepted`, `status` (`not_required`, `missing`,
   `current`, `stale`, `withdrawn`), `questions_enabled`, `notice_version`, `accepted_at`,
   `withdrawn_at`, `data_recipients` (what the record really authorizes), and `notice` (`version`,
   `title`, `sections`, `recipients`, `digest`; null when this server shares data with nobody). A
   foreign workspace is 404 on every call, before any version check.
2. **Versioning.** `NOTICES` holds the two recognized versions. An unknown version is
   `409 consent_notice_unknown`. `notice_digest` (SHA-256 over version, title, sections, and
   recipients) binds acceptance to what was displayed: a mismatch, including a recipient added since
   the page loaded, is `409 consent_notice_changed`. Recipients still come only from server
   configuration. `2026-09` stays acceptable and valid only for what it disclosed, so an older client
   keeps working and can never reach OpenAI. It covers no OpenAI request and reads as `stale` where
   OpenAI is configured; that workspace needs `2026-10-openai-1`. A digest is not proof that a person
   read the notice: it proves only which notice the client asked to accept. The UI's part is to render
   the whole notice before offering the button.
3. **One reading of a record.** `effective_recipients` is now the only interpretation, used by the
   investigation live check, the question route, the SQL approval route, the workspace response, and
   the consent response. An unrecognized version, or a record both accepted and withdrawn, grants
   nobody. This intentionally tightens S4: such a record used to keep Gemini
   (`test_a_stale_or_edited_record_naming_openai_is_not_trusted` now asserts the stricter result).
4. **Withdrawal scope (decision).** The whole workspace record, every recipient at once. It is the
   record every check reads, so it is the smallest design the backend can enforce correctly.
   Per-recipient withdrawal is not offered. Withdrawing clears version, acceptance time, and
   recipients and sets `consent_withdrawn_at`. Repeating it, or withdrawing with nothing on record,
   changes nothing and adds no audit event. A new acceptance clears the marker.
5. **Defect found and fixed: SQL approval ignored consent.** `POST /messages/{id}/approval` never
   read consent, so approving a pending ordinary SQL request after a withdrawal would resume
   model-backed work. Approving now needs the same consent as asking
   (`409 gemini_consent_required`, nothing sent, message still pending). Rejecting still works, since it
   sends nothing.
6. **Defect found and fixed: a closed run looked paused.** The real-browser journey showed that after
   a wave was refused `authority_revoked` the UI stayed on "Awaiting SQL approval". The server closes
   the run just after answering, so the single read-back saw the old status. The hook now keeps
   its bounded polling after that specific refusal. It fails no differently otherwise: an ambiguous
   conflict still locks the controls.
7. **Revocation limits.** Unchanged from S5a and stated in the notice and the dialog: withdrawal stops
   the next count, create, or action after a check that observes it. It does not recall a request
   already sent or delete what a recipient received, including OpenAI's documented retention of
   about ten minutes, which is not a guaranteed deadline. A new acceptance never restores a stopped
   investigation. The live check reads current consent and keeps no history, so a withdrawal followed
   by a new acceptance before any check observes it does not stop a paused run: that run continues
   under the new consent, and only after its own next approval.
8. **Frontend.** `ConsentPanel` replaces the inline banner at the top of Ask. It shows the status and,
   when action is needed, the complete notice open with every recipient. The accepted notice stays in a
   native `<details>`. There is no checkbox and nothing is preselected. `useConsent` derives its view
   from the workspace ID at render time, so another workspace's consent is never shown, and the newest
   request wins. Consent is re-read on load, on opening Ask, and when an investigation moves or is
   refused. It is never stored in the browser. Accepting and withdrawing use the existing mutation
   lane, so a second submission is refused. A failure re-reads the server, because a timed-out
   request may still have applied.
9. **Accessibility.** Native buttons, `<details>`, and the existing `ConfirmDialog` (Cancel focused,
   Escape cancels, focus returns). `aria-busy` while pending. Focus moves to the panel heading after a
   confirmed change. Outcomes go through the one shared live region, only after the server answered;
   the panel adds no live region. `operationMarker` gained a separate `consent_withdrawal` kind, so a
   reload during a withdrawal cannot report it by the acceptance rule. An acceptance interrupted by a
   reload is never reported as completed, because stale consent also reads as accepted. axe runs on
   each state in the real browser.
10. **Audit.** `consent.accepted` and the new `consent.withdrawn` carry `notice_version` and
    `consent_recipients`, a token from a fixed vocabulary (`gemini+openai`; anything else is
    `unlisted`). Withdrawal records what was really in force, not what a stale row named. No notice
    text, prompt, key, or browser-supplied value is recorded. A repeated withdrawal is not audited.
11. **Existing workspaces.** Migration 5 adds the nullable `consent_withdrawn_at`; every existing row
    reads as not withdrawn, and `2026-09` consent stays `current` wherever OpenAI is not configured.
    A rollback to older code needs the usual metadata restore, because older code refuses a newer
    schema version. `2026-10-openai-1` was never released, so its closing sentence and the served
    sections changed without a version bump; after release, any change needs a new version.
12. **Evidence.** `tests/test_prod1_s5d_consent_lifecycle.py` (real API, store, approval service, and
    gateways with scripted clients); `App.consent.test.tsx`, `ConsentPanel.test.tsx`, and one new
    `useInvestigation` test; `apps/web/e2e/real/consent-journey.spec.ts` (6 journeys, real Chromium,
    production API code, durable store, and an API restart). The OpenAI journey uses placeholder
    configuration: it proves the notice and the fail-closed result, nothing about OpenAI. Scripted
    transports and adapters only.
13. **Unchanged.** `FailClosedAdapters` is the default, `LIVE_ADMISSION_RELEASED` is `False`,
    `REVIEWED_PROVIDER_EVIDENCE` is empty, no snapshot is admitted, the browser selects no provider, and
    `SCRIPTED_EXECUTION_ADMISSION` stays test-only. No startup network call was added. S5a's per-run
    serialization and S5b's single adapter ownership are untouched. Multi-process execution stays
    unsupported.
14. **Limitations.** Consent is workspace-wide, not per person or per recipient. A check and a send are
    separate operations. The UI learns of a change elsewhere only at the next read. The audit event
    identifies the tenant and request, not the person who read the notice. Neither notice's wording has
    had legal review.
15. **Remaining before production admission.** S6 (separate spend approval): real evidence for every
    provider claim, and a real reviewed bundle. Legal review of the notice text. DEP-1: activation,
    secrets, egress, and a reviewed spend ceiling. Then, and only then, a reviewed change that opens
    the release gate. EVAL-2 depends on S6.

## S5d hardening record (consent, offline)

External spend stays $0. Every investigation test uses scripted providers, and nothing here admits a
provider or says anything about how a real one behaves.

1. **Mandatory digest.** Every notice version needs its exact `notice_digest`, except versions in
   `_DIGEST_OPTIONAL_VERSIONS`, an allowlist holding only the legacy `2026-09`. A future notice therefore
   needs a digest by default. A missing or wrong digest is `409 consent_notice_changed`; an empty or
   wrong-length one is `422 invalid_request`. The server computes the digest from the version, title,
   sections, and recipients it would serve now, so an older digest fails once the text or recipients
   change. Accepting a notice this server does not currently serve is refused the same way. A digest is
   an integrity check, not proof that a person read or understood anything.
2. **Compatibility.** Only acceptance changed. Stored consent stays valid and no digest is stored. A
   client may still accept `2026-09` without a digest, which never authorizes OpenAI. **Post-merge fix
   (2026-11-17, PR #208 review finding):** such a digest-free acceptance now records Gemini only;
   any other configured recipient (Anthropic, a remote Ollama) needs the digest of the notice that
   named it, so the workspace reads `stale` until the current notice is accepted with its digest. The digest is not
   audited.
3. **Unknown consent.** `questionGate` and `investigationGate` derive one gate from the existing consent
   view: `open`, `loading`, `error`, `needs_acceptance`, or `needs_administrator`. Loading and error never
   open it, and the workspace's `consent_accepted` flag no longer stands in for a consent read. The
   composer and **Start investigation** stay disabled with a stated reason. A workspace with no external
   recipient (local-only, or none configured) is not blocked while consent is unknown. Everything else in
   the workspace stays usable. Plan and SQL-wave decisions are not gated: rejecting must stay possible, and
   the server refuses an approval that consent no longer allows.
4. **Roles.** `ConsentResponse.can_manage` is computed by the server from `workspace:admin`, so the UI
   never infers permission from a successful read. Viewers and analysts see the status and full notice,
   with a line saying an administrator manages consent, and no accept or withdraw control. The backend
   still answers 403 regardless. If a role changes, the 403 is shown and the re-read removes the controls.
   Limitation: the real-browser journeys run as the local administrator. The read-only state is covered by
   the real API (per role), Vitest, and a mocked-API browser test with axe, not by a real-browser viewer.
5. **Withdrawal and re-acceptance (agreed design).** An investigation may continue after re-acceptance
   only if it has not already observed revocation or reached a terminal state. Current consent must cover
   every required recipient, and its next approval still applies. Accepting sends nothing by itself and
   restores no decision. A failed, cancelled, or rejected run stays that way. Both events are audited. A
   request already in flight cannot be recalled. The tests cover re-acceptance before and after the
   runtime detects a withdrawal, paused and active; no runtime change was needed.
6. **Browser coverage, as actually executed.**

   | Suite | Where it ran at `2790554` | Against |
   |---|---|---|
   | Mocked specs (`npm run test:e2e`) | `frontend` job: 46 passed, 36 skipped | mocked API |
   | Same specs plus `real-stack.spec.ts` local mode | `containers` job: 47 passed, 35 skipped | nginx image, real API |
   | `real-stack.spec.ts` fake mode, which holds the changed consent lines | `containers` job: 1 passed, 1 skipped | Compose with test-only providers |
   | `e2e/real/` scripted journeys, including `consent-journey.spec.ts` | **local only; always skipped in CI** | real browser, production API code, scripted providers |

   Docker is not available on the development machine, so the Compose specs have CI evidence only.
   The hardening adds a `frontend` job step running `consent-journey.spec.ts` with no key, Docker, or
   model call, and raises that job's timeout from 20 to 30 minutes. That step has not run in CI until
   this commit is pushed. The other `e2e/real/` journeys stay local-only.
7. **Defect found by PR CI: a late focus move could cut a question short.** PR #208's run failed two
   tests that passed on the push run of the same code. Moving focus to the consent or section heading on
   the next frame ignored where focus was by then, so a late frame took it from the composer: remaining
   keystrokes were lost, and a truncated question (`"W"`) was submitted. It reproduces whenever frames
   are slow, so it could reach a person on a loaded device. `focusOnNextFrame` now binds each delayed move
   to the user-intent revision that requested it. Usable pointer, keyboard, editing, paste, or unmarked
   focus on a keyboard-interactive destination invalidates the move; events on disabled controls and
   render focus on script-only landmarks or headings cannot claim a working destination and do not. A
   newer scheduled move overtakes an older one. Focus performed by a
   rendering transition is explicitly marked application-controlled, so closing the phone drawer can
   restore the toggle transiently and still deliver focus to the destination heading. This preserves
   typing, paste, Tab and assistive-technology focus without treating every focusable element as proof of
   user intent. New application-managed focus that must not cancel a pending destination has to use the
   helper's explicit marker. Submitting a question still moves focus to the section heading, as it did;
   the composer is locked and the question already captured by then. No consent or approval rule changed.
8. **Remaining.** Legal review of the notice text. S6 under a separate spend approval: real evidence for
   every provider claim and a real reviewed bundle. DEP-1. The UI still learns of a change made elsewhere
   only at its next read.

## S6a record (live smoke tooling, offline)

External spend stays $0. The tool exists; it has never been run against the provider, no key was
used, and nothing here is evidence about how OpenAI behaves.

1. **Tool.** `python -m scripts.prod1_live_smoke` (section 9). `--plan` prints the probe set, its
   SHA-256, the request count, and the worst case at operator-entered prices, with no key and no
   network. A live run drives the real `OpenAIResponsesBoundedAdapter` and `ResponsesTransport` (the
   default per-request, retry-free `httpx.HTTPTransport`), never a reimplementation.
2. **Probe set (fixed, synthetic, no tenant data).** 22 count probes (ASCII, accents, Greek,
   Cyrillic, Chinese, Japanese, Korean, Arabic, Hebrew, Devanagari, combining marks, emoji and ZWJ
   sequences, NFKC-expanding ligatures, units, full-width and circled forms, and injection-shaped
   text), one forced-long cap probe (cap 64), one cancellation mid-generation (after 1.5 s), and one
   short deadline (6 s). 25 probes, 50 model requests. Each maps to a section 5 evidence row.
3. **Candidate profile.** The adapter needs a `ResponsesCapabilityProfile` whose four evidence fields
   are `True`; those are exactly what S6 measures. The tool builds one in memory, labelled
   `s6-smoke-candidate-unreviewed`, for that run only. It never touches
   `REVIEWED_CAPABILITY_PROFILES`, `REVIEWED_MODEL_PROFILES`, the evidence registry, or
   `LIVE_ADMISSION_RELEASED` (pinned by `tests/test_prod1_live_smoke.py`).
4. **Spend bounds, all checked before a key is read or a transport exists.** `--confirm-spend`;
   refusal when `CI` or `GITHUB_ACTIONS` is set; a dated snapshot ID; complete pricing with an https
   source and access date; `--max-usd` within the hard cap of $5.00 and `--max-requests` within 80;
   a worst-case plan that fits both; a new output file. The key comes only from `OPENAI_API_KEY` in
   the process environment, never from `.env`. During the run every count and create reserves its
   worst case first (a count at the input rate as if billable; a create at its exact count plus the
   full cap) and is refused if it would cross the ceiling. A reservation is reduced only to
   provider-reported usage after a provider-confirmed terminal status. An uncertain create or an
   unconfirmed termination keeps the full reservation and ends the run. At illustrative rates of
   $0.15/$0.60 and $2.50/$10.00 per million tokens, the whole plan's worst case is about $0.009 and
   $0.14 (`--plan`); these are not reviewed prices.
5. **Artifact.** A new JSON file, `evidence_kind: measured`, `reviewed: false`: commit, dirty flag,
   probe-set digest, model requested and served, entered prices, limits, and per-probe token counts,
   statuses, terminations, fixed failure codes, and timings. It never holds a prompt, an answer, a
   response ID, the instructions, or the key. A probe with any failure (for example
   `identity_mismatch`) never counts as meeting its expectation.
6. **Tests.** `tests/test_prod1_live_smoke.py`, 24 offline tests against a scripted Responses API
   and a fake clock, with real network transports patched to fail: a full run meeting every
   expectation and a content-free artifact; count mismatches reported, not hidden; cancellation and
   deadline requiring provider confirmation; identity mismatch; the ceiling and request cap; an
   uncertain create never resent; every pre-flight refusal; no overwrite; and import boundaries.
7. **Remaining (S6, separate approval).** The user approved building this offline with no spend
   (2026-11-16). A live run needs a separate approval of the snapshot (D2), the key, the USD
   ceiling, and the request cap, plus a check of the count endpoint's billing on the usage dashboard.
   Its artifact is then reviewed before any evidence bundle, price entry, or ADR amendment is written.

## Provider-fault matrix and acceptance map (2026-12-17, offline)

**Files.** `tests/test_prod1_fault_matrix.py` (42 tests, of which 3 are negative controls). No production code changed. It
drives the real adapter through the real planning and tool gateways with scripted faults. Every
scenario must satisfy six invariants:
- **I1 accounted:** each create `POST` is exactly one ledger model call, and there is at most one per operation.
- **I2 settled once:** each call settles once, nothing stays outstanding.
- **I3 fail closed:** no proposal and no evidence come out of a fault.
- **I4 bounded:** no request crosses the ledger deadline.
- **I5 halted:** after an uncertain create, the same adapter sends nothing.
- **I6 content-free:** no key, prompt, response ID or provider text appears in results or logs.

Faults covered:
- **Count:** 429 and 503 with `Retry-After`, 500, non-JSON, missing count, an unexpected exception, timeout.
- **Create:** the same set plus a JSON array, a missing ID and a protocol error.
- **Background:** poll 429/503/non-JSON/exception; completion without usage, with partial usage, with
  string usage, or with malformed output; incomplete at the cap; a rate-limited cancel; create and
  completion answers delayed past the deadline.
- **Execution:** count 429, create 429/503/exception/non-JSON, poll 429, missing usage,
  over-cap output, input above the count, and a task retry after a 429.

Two findings, both recorded rather than changed:
- An output overrun reported by the provider is charged as reported, above the reservation
  (1,001 > 1,000). That is the ledger's "never below reported usage" rule.
- A duplicate usage report is refused (`metering_violation`). The ledger books it as a second call:
  over-accounted, never under-accounted.

**Rate-limit semantics (exact).** The adapter **never retries and never waits on `Retry-After`**. Every
throttle signal ends the operation with a bounded refusal:
- **A 429/503 on the count** means no create; the result is `metering_unbounded`, charged nothing.
- **A 429/503 on the create** means one create in total. The adapter halts for good; the result is
  `provider_failure`, charged at the full reservation.
- **A 429/503 on a status poll or a cancel:** the adapter sends at most one cancel for that response
  and **never polls it again**. Termination is unconfirmed, so the result is charged in full and the
  adapter halts. The count and create are never repeated.

Before 2026-12-17 a throttled cancel or poll was followed by status polling at the poll interval,
until `max_polls` (60) or the ledger deadline. That was bounded and token-free, but not
throttle-aware. It was fixed, and a negative control detects the old behaviour.

Negative controls: a mutant that honours `Retry-After` (sends a second create) fails I1; a mutant that
reports usage twice is refused by the gateway; a mutant that forgets its halt fails I5.

Reproduce: `python -m scripts.run_pytest --target tests/test_prod1_fault_matrix.py`.

| Requirement | Implementation | Verification | Status |
|---|---|---|---|
| Reviewed pricing registry enforcement; unsupported model or pricing refused | `apps/api/provider_evidence.py`, `admit_investigation_provider` (exact snapshot, no alias) | `test_prod1_s5c_evidence_registry.py`: `test_no_bundle_for_the_exact_snapshot_refuses`, `test_a_bundle_cannot_omit_pricing`, `test_unsupported_or_missing_billing_components_are_refused`, `test_unknown_negative_or_malformed_prices_are_rejected` | Offline met; registries empty |
| Maximum possible cost | `packages/investigation/budget.py` cost estimate (`token_limits_x_highest_eligible_price`) | `test_with_the_gate_opened_the_admitted_estimate_is_an_enforced_upper_bound`, `test_an_unenforced_pricing_flag_cannot_support_an_upper_bound` | Offline met |
| Atomic budget reservation | `BudgetLedger` (one lock around authorize/settle/release) | `test_concurrent_authorization_never_exceeds_a_limit`, `test_the_ledger_never_over_reserves_with_latency_between_authorize_and_settle`, `tests/test_eval3_dispatch_admission.py` | Offline met |
| Fail closed when metering cannot be bounded | Gateways map every count failure to `metering_unbounded` | Fault matrix (count faults) and S3 suite | Offline met |
| Request-level and run-level limits | Input count ≤ 6,000 before send; `max_output_tokens` sent; `PLANNING_LIMITS`/`EXECUTION_LIMITS` | S3 adversarial suite (over-cap, count mismatch); `test_investigation_budget.py` | Offline met |
| Deterministic timeout, delayed and late responses | Hard stop from the ledger, never extended; transport read cut-off | S3 deadline tests; fault matrix (delayed create and completion) | Offline met; live latency unmeasured |
| Cancellation | Provider cancel, termination only on a provider-reported status | S2/S3 cancel tests; fault matrix (rate-limited cancel) | Offline met; live cancel unverified |
| Bounded retries and rate-limit handling | **No retry** (one attempt); 429/5xx on create halts the adapter | Fault matrix (429/503 with `Retry-After` on count, create, poll and cancel; retry mutant) | Offline met |
| Malformed responses, missing usage, provider exceptions | Strict JSON and transport normalisation; unknown usage charged in full | Fault matrix; S1/S2 taxonomy tests | Offline met |
| Correct settlement, no duplicate settlement, no unaccounted calls | Gateway settles once; ledger refuses a second settlement | Fault matrix I1/I2 and the duplicate-report mutant | Offline met |
| Content-free telemetry, no credentials in logs | No adapter telemetry; allowlisted meter only | Fault matrix I6; `test_logs_and_errors_carry_no_key_prompt_or_response_id`; `test_admission_refusals_log_no_key_prompt_or_evidence` | Offline met |
| Explicit capability checks | `ResponsesCapabilityProfile` (`Literal[True]`), `ReviewedExecutionCapability` | `test_capability_profile_flags_must_be_exactly_true`, `test_incomplete_or_unreviewed_capability_evidence_is_rejected` | Offline met |
| Disabled by default, no unbounded fallback | `FailClosedAdapters`; `LIVE_ADMISSION_RELEASED=False`; admission refuses retrying and fallback clients | `test_the_default_is_fail_closed_and_names_no_recipient`, `test_production_defaults_admit_nothing`, `test_investigation_routing_stays_off_by_default` | Met |
| Exact input counts against provider usage | `scripts/prod1_live_smoke.py` (S6a) | 24 offline tests; **live S6 not run** | **Externally blocked:** spend approval, key, reviewed snapshot and price |
| Evidence, pricing and limitations in an ADR 0024 amendment | Evidence registry (empty) | — | **Externally blocked:** S6 measured evidence and review |

**Live-smoke procedure (prepared, not run).** These are owner actions, in order:
1. Choose the dated snapshot (D2) and record the official price with its source URL and access date.
2. Approve a USD ceiling (≤ 5.00) and a request cap (≤ 80).
3. Provide `OPENAI_API_KEY` in the process environment only.

Then run `python -m scripts.prod1_live_smoke --plan`, which needs no key. After that, run
`python -m scripts.prod1_live_smoke --confirm-spend --max-usd <ceiling> --max-requests <cap>` outside
CI. The artefact is labelled `measured` with `reviewed: false`. A reviewer must then sign the evidence and the
price entry under one review ID before any registry entry exists. PROD-1 is **not** formally
accepted until then.

## Outcome

Investigation planning, specialist, critique, and narrative calls can run against one reviewed
hosted model. Every existing admission and settlement check stays unchanged and every contract
breach still fails closed. Without a reviewed adapter, production stays exactly as it is today:
`FailClosedAdapters`, every model call `metering_unbounded`, and investigation routing off by
default.

## Facts (verified against `527fcdd` on 2026-10-31)

### The contract (`src/llm/bounded.py`)

- `BoundedModelAdapter`: `bound: ProviderAttemptBound`, `count_input_tokens(prompt) -> int` (exact
  billed input for the complete request, and must not be billable), and
  `generate_once(prompt, *, max_output_tokens)` (one request, with a cap the provider enforces).
  After each call the adapter must emit exactly one `report_usage(prompt_tokens, output_tokens,
  retries=0)` and one `report_served_by(provider, model)`.
- `DeadlineBoundedModelAdapter` adds `generate_once_with_deadline(prompt, *, max_output_tokens,
  deadline: PlanningDeadline, cancellation) -> DeadlineModelResult`, with `termination` set to
  `completed`, `provider_cancelled`, or `provider_deadline_enforced`, plus
  `termination_confirmed` and `provider_execution_bound_enforced` observations.
- `admit_planning_adapter` admits only if the adapter is a `DeadlineBoundedModelAdapter`, the
  envelope has exactly one member, `bound == envelope.members[0] == capability.bound`,
  `max_attempts == 1`, `input_bounded is True`, `max_output_tokens == 2000`, and the
  **separately reviewed** `ReviewedPlanningCapability` has `provider_deadline_enforced=True` and
  `termination_confirmed=True` (both `Literal[True]`). Anything else is `metering_unbounded`.

### Planning (`src/orchestration/investigation_planning.py`)

- `_admit` (L487) needs `ReviewedPlanningEvidence.covering(member)`. `_invoke` (L509) counts the
  input inside the provider-call meter. A count that is non-integer or below 1, or a counter that
  raises, is `metering_unbounded`; a count above 6,000 is `budget_exhausted`; a counter that emits
  any provider report is `metering_violation`. It then re-checks cancellation and the deadline and
  makes one `generate_once_with_deadline(max_output_tokens=2000)` call.
- `_classify` (L546): an answer after the ledger deadline, an unconfirmed termination, an identity
  mismatch, or an unrequested provider cancellation are each `metering_violation`.
  `provider_deadline_enforced` with an enforced bound is `budget_exhausted`.
- `_settle` (L591) requires `reported input == counted`, `output <= 2000`, `retries == 0`, no
  fallbacks, exactly one `served_by`, and no meter fault. Otherwise it charges at least the full
  reservation, flagged as unverified, and a breach discards the candidate.
- Limits: two stages of 6,000 input and 2,000 output each; ledger 2 calls, 12,000 input, 4,000
  output, and a **30-second** wall clock that is never extended.
- Doc drift: the module docstring (L44) says `max_output_tokens=1000` and
  `reserve_planning_stage` says "6k/1k", but the code sends `PLANNING_STAGE_OUTPUT_TOKENS = 2000`
  (INV-6 D2). S1 corrects both docstrings; behaviour does not change.

### Execution (`src/orchestration/tool_gateway.py`)

- `admitted_model_adapter` (L621) requires a `BoundedModelAdapter` whose bound is the envelope's
  only member, with one attempt, an output cap, and bounded input. Execution does **not** require
  the deadline subclass.
- `_AdmittedLLMClient.generate` (L686): one call per reservation, the count checked against
  `max_input_tokens` (`MAX_EXECUTION_INPUT_TOKENS = 6000`), then `generate_once` with the
  envelope's output cap. A response from another provider or model is `metering_violation`.
- `EXECUTION_LIMITS`: 30 calls, 150,000 input, 25,000 output, and a 240-second wall clock. The
  wall clock is checked between operations. **No deadline is passed into a model call**, so today
  a hung execution call is bounded only by the adapter's own transport timeout.

### Pricing, evidence, and wiring

- `estimate_planning_cost` (`packages/investigation/planning_cost.py`) returns
  `enforced_upper_bound` only when a `ProviderPricingTable` entry exists **and**
  `ReviewedPlanningEvidence` covers the exact member. A priced but unreviewed member is
  `indicative`, and an unpriced one is `unavailable`.
- `apps/api/investigations.py`: the `InvestigationAdapters` protocol provides `planning()` (adapter,
  evidence, pricing, envelope) and `execution()` (llm_client, envelope). Production uses
  `FailClosedAdapters` (L166). `create_app(investigation_adapters=...)` is the only injection point
  (`apps/api/main.py:176`), and nothing in production passes it.
- `required_recipients` comes from `envelope.data_recipients`, and `ConsentSnapshot.satisfies`
  must cover it. `Settings.hosted_recipients()` knows only Gemini, Anthropic, and remote Ollama.

### Existing clients: why each one is refused today

| Client | Purpose-tier routing | Internal retries | Output cap | Exact pre-call count | Fixed identity |
|---|---|---|---|---|---|
| `GeminiClient` | yes (`select_model`) | `max_retries=2`, by error-string match | only if configured | no (no local tokenizer; `system_instruction` is added) | no |
| `AnthropicClient` | yes | 2, through `_JsonHttpClient` | 2,048 fixed | no | no |
| `OllamaClient` | yes | 1 | none (`num_predict` not sent) | no (the server-side template is hidden) | no |
| `FallbackLLMClient` | n/a | n/a | n/a | n/a | no (any member may serve) |

The adapter must be a **new class**. Changing these clients would alter the bounded-workflow paths,
which #198 rules out.

## 1. Current production-admission blockers

1. **No exact, non-billable pre-call count** for the complete request on the current default
   provider (Gemini) or on Anthropic. Ollama cannot count at all.
2. **No provider-confirmed termination** for deadline or cancellation outcomes. Every current client
   is synchronous, so a local timeout is a local stop. Planning admission needs a reviewed
   `provider_deadline_enforced=True` and `termination_confirmed=True`, which no current client can
   honestly claim.
3. **Hidden retries and tier routing** in every client.
4. **No reviewed evidence or price entry.** `ReviewedPlanningEvidence` and `ProviderPricingTable`
   are never constructed in production.
5. **No production `InvestigationAdapters`.** Production always uses `FailClosedAdapters`.
6. **Consent vocabulary.** Any new hosted recipient must be added to `hosted_recipients()` and the
   consent notice, with a version bump, before a workspace can consent to it.

## 2. Provider compatibility matrix

Sources: provider documentation read on 2026-10-31, no API calls. "Unverified" items need the
opt-in live smoke (S6) before review evidence can be signed.

| Requirement | OpenAI Responses API (direct) | Azure OpenAI (Responses, v1) | Gemini API | Anthropic Messages | Ollama (local) |
|---|---|---|---|---|---|
| Exact pre-call input count, not billable | **Yes**: `POST /v1/responses/input_tokens` takes the create payload; the docs call it "the exact count the model will receive", including formatting tokens. Equality with billed `usage.input_tokens` and the endpoint's price are **unverified**. | **No (today)**: community Q&A reports a 404 for `/openai/v1/responses/input_tokens`; there is no Azure doc. A local `tiktoken` reconstruction of the chat framing is **not exact by contract**. | **Partial**: `countTokens` exists; the docs don't state exactness or system-instruction coverage. **Unverified.** | **No**: the docs say the count "should be considered an estimate … may differ by a small amount". | **No**: no tokenize endpoint; the template and prompt cache change `prompt_eval_count`. |
| Enforced output cap (including reasoning) | Yes: `max_output_tokens` covers reasoning tokens. | Yes (same API). | Yes (`maxOutputTokens`); interaction with the thinking budget is **unverified** (set the budget to 0 where the model allows it). | Yes (`max_tokens`). | Yes (`num_predict`), not sent today. |
| One attempt, no hidden retry | Yes, with a raw `httpx` client and no SDK. | Yes (same). | Yes, with raw REST. | Yes. | Yes. |
| Fixed identity | A pinned dated snapshot, echoed in `response.model`. | A deployment maps to a model version; auto-upgrade and retirement can change it. Needs `NoAutoUpgrade` plus an identity check. | Pinned model version. | Pinned dated ID. | Operator-controlled tag (mutable). |
| Provider-confirmed cancel or deadline | **Yes (mechanism)**: background mode plus `POST /v1/responses/{id}/cancel` (idempotent, returns the final Response with a terminal status). Usage on cancelled responses is **undocumented**, so it is charged as the full reservation. | Cancel exists for background responses; **which models support background mode is undocumented**. Azure lists a known issue with background mode plus streaming. | **No** documented cancel or server deadline. | **No** (synchronous only; the batch cancel API is far too slow for a 30-second ledger). | Local only; no confirmation API. |
| Data handling | `store=false` is allowed; background data is still kept on disk for about 10 minutes for polling. New recipient "OpenAI". | Azure data terms, managed identity, Key Vault. New recipient "Azure OpenAI". | Free tier: Google's terms allow using prompts to improve products (**verify** before any tenant data); paid tier differs. | No training on API data by default. | Stays on the machine (recipient `None`). |
| Fit for planning (`DeadlineBounded`) | **Candidate** | Blocked by count; background support unconfirmed | Blocked by deadline and termination | Blocked by count and deadline | Blocked by count |
| Fit for execution (`Bounded`) | **Candidate** | Blocked by count | Possibly, if the count is proven exact | Blocked by count | Blocked by count |

## 3. Recommended provider and rationale

**Recommendation: OpenAI Responses API (direct, raw `httpx`), one pinned dated non-reasoning or
minimal-reasoning snapshot, background mode with provider cancellation.** Pending user approval
(decision D1).

- It is the only provider in the matrix with **documented mechanisms** for both hard requirements:
  an exact, provider-computed pre-call count of the complete request, and a provider-confirmed
  terminal state after cancellation. No current provider has both.
- **Azure OpenAI is not recommended now.** It offers the same model family, but the exact-count
  route is not documented and is reported unsupported, and background-mode model coverage is
  undocumented. Choosing it would mean counting tokens by reconstruction, which the contract
  forbids. Azure becomes the preferred hosted option for HIRE-3 and DEP-1 if and when
  `/responses/input_tokens` and background mode are confirmed on a pinned deployment. The adapter
  design (S1) keeps the base URL, auth header, and identity check behind one small transport seam,
  so a later `AzureOpenAIBoundedAdapter` is a separate reviewed adapter, not a rewrite. Azure is
  not selected for portfolio value.
- Gemini stays the bounded-workflow default; nothing changes there. It cannot provide confirmed
  termination, and its free-tier data terms are unsuitable for tenant data.
- Every claim in the matrix becomes review evidence only after the opt-in S6 live smoke confirms
  it on the pinned snapshot. In particular: that the count equals billed input; that cancelled
  responses report or omit usage; and that latency fits the 30-second planning ledger. If S6
  fails, planning stays fail-closed and the decision returns to review. The design does not
  loosen any check to make S6 pass.

## 4. Exact bounded-adapter contract (proposed)

`OpenAIResponsesBoundedAdapter(DeadlineBoundedModelAdapter)`, in `src/llm/openai_responses_bounded.py`
(new, with no import of the existing clients):

- **Construction (server configuration only):** `api_key`, `model` (a pinned dated snapshot ID,
  checked against an allowlist pattern), `max_output_tokens` (equal to the envelope cap), a fixed
  system instruction (`SYSTEM_INSTRUCTION` text), an injectable `httpx.BaseTransport` (for tests),
  a clock, and a poll interval. It refuses construction in local-only mode and without a key.
- `bound`: `ProviderAttemptBound(provider="openai", model=<snapshot>, data_recipient="OpenAI",
  max_attempts=1, max_output_tokens=<cap>, input_bounded=True)`. Planning uses cap 2,000.
  Execution uses a **separate adapter instance and envelope** with the execution cap (see D3).
- `count_input_tokens(prompt)`: one `POST /v1/responses/input_tokens` with **exactly the payload**
  `generate_*` would send (the same builder function, so the two cannot diverge): `model`,
  `instructions`, `input`, `max_output_tokens`, `store=false`, `background`, and `reasoning`/`text`
  settings. It returns `input_tokens` as an `int`. It calls no meter function, so the gateway's
  "quiet counter" check holds. Any non-200, non-integer, or missing field raises, which the gateway
  maps to `metering_unbounded`.
- `generate_once_with_deadline`: `POST /v1/responses` with `background=true`, `store=false`, and
  `stream=false`. It polls `GET /v1/responses/{id}` until a terminal status or until
  `deadline.remaining_seconds − margin`, re-checking `cancellation.cancel_requested` before each
  poll. On cancellation or deadline it sends `POST /v1/responses/{id}/cancel`, then polls until the
  status is terminal:
  - `completed` → `termination=COMPLETED`, `termination_confirmed=True`, and
    `provider_execution_bound_enforced` = (`usage.output_tokens <= cap` and the status is not
    `incomplete` for any reason other than `max_output_tokens`).
  - `cancelled` confirmed by the provider → `PROVIDER_CANCELLED` (cancel requested) or
    `PROVIDER_DEADLINE_ENFORCED` (deadline), with `termination_confirmed=True`.
  - No terminal status before the hard stop (the deadline itself) → the matching termination with
    `termination_confirmed=False`. The gateway's existing rule makes this `metering_violation`,
    charged as the full reservation.
  - `failed` → raise `LLMGenerationError` (the gateway's `provider_failure`, charged in full if
    invoked).
- `generate_once` (execution): the same flow with a deadline derived from the adapter's fixed
  per-call execution timeout. See D3 for passing the ledger deadline through.
- **Reporting:** exactly one `report_usage(prompt_tokens=usage.input_tokens,
  output_tokens=usage.output_tokens, retries=0)` **only when usage is present**, and one
  `report_served_by("openai", response.model)` for a completed response. A response whose `model`
  is not the pinned snapshot is still reported as served (so the gateway sees the mismatch) and is
  never returned as the configured identity.
- **Transport:** `httpx.Client(follow_redirects=False, timeout=<per-request>)`, no retry loop, no
  SDK, a bounded response size (reusing the `MAX_RESPONSE_BYTES` posture), and error messages that
  carry only the status code and never provider text. Poll and cancel `GET`/`POST` calls are
  **not** model attempts: they cannot create tokens, and the gateway never sees them as reports.

## 5. Token, cost, deadline, and cancellation guarantees

| Guarantee | Mechanism | Evidence required before review |
|---|---|---|
| Input never exceeds the cap | The provider's exact count before the call; the gateway refuses over 6,000 before sending | S6: count equals `usage.input_tokens` on N≥20 varied prompts, including non-ASCII and NFKC-expanding text |
| Output never exceeds the cap | `max_output_tokens` sent; settlement checks `<= cap` | S6: forced long output stops at the cap with `incomplete_details.reason=max_output_tokens` |
| Exactly one billable attempt | Raw `httpx`, no retry loop; the gateway checks `retries == 0` and one report | Unit tests with a counting transport |
| Cost is an `enforced_upper_bound` | A reviewed price entry (S5) plus reviewed evidence for the exact member | A pricing source URL and access date recorded in the ADR amendment |
| The deadline is never extended | The poll loop stops at `remaining − margin`, and cancel completes before the ledger deadline; an answer after the deadline is a violation (gateway) | S6: measured p95 of create→complete and cancel→terminal latency |
| Termination is confirmed | Only a provider-reported terminal status sets `termination_confirmed=True` | S6: cancel mid-generation returns `cancelled`; record whether usage is reported |
| Unknown usage is charged conservatively | Already enforced by the gateway (full reservation, `usage_complete=False`) | Unchanged |

The input-count call is assumed not billable. S6 must confirm this from the usage dashboard before
the evidence is signed; if it is billable, it is accounted as zero model tokens but recorded as a
known limitation.

## 6. Retry and fallback restrictions

- No retry anywhere (adapter, transport, SDK): a 429, 5xx, or timeout is one failed attempt.
- No fallback: one adapter, one envelope member. `FallbackLLMClient` is never wrapped.
- No purpose-tier routing: one snapshot per adapter instance. Planning and execution may use the
  same snapshot with different caps (D3), but never pick a model per call.
- A provider failure ends the stage under existing rules. The gateway's single repair stage is
  model-quality repair, not a retry, and it stays as it is.

## 7. Tenant, consent, and authority boundaries

- The adapter is built only by a new `ConfiguredInvestigationAdapters` in `apps/api`, from
  `Settings`. It is never request-selectable, and `create_app` still defaults to
  `FailClosedAdapters` unless `INVESTIGATION_MODEL_PROVIDER=openai_responses` **and** the reviewed
  evidence version is configured **and** routing is enabled. Routing stays off by default (D5).
- `data_recipient="OpenAI"` is added to `hosted_recipients()` and the consent notice, with a
  notice-version bump. Existing workspaces must re-consent before the envelope's recipient is
  satisfied. This is the existing `ConsentSnapshot.satisfies` path, unchanged.
- The adapter receives only the rendered prompt. It never sees authority, scope, or tenant
  identifiers, and it never chooses a provider. Consent, scope, capability, and live authority stay
  re-checked by the gateways before every call.
- Local-only mode withholds the key at construction, as the other hosted clients do.

## 8. Security and observability requirements

- Secrets: the key comes from the environment or Key Vault (DEP-1), is held only on the adapter
  instance, and is never logged, returned, or included in exceptions. `store=false` is always sent.
  The roughly 10-minute background retention is recorded as a limitation in the consent notice.
- Prompt injection: the adapter adds nothing. Output handling stays with the existing strict JSON
  decoder and validators. Adversarial tests include injection text in the schema metadata and in
  model output.
- Telemetry: the adapter emits no telemetry of its own. Usage flows through the existing
  allowlisted `report_usage`/`report_served_by` meter. No new attributes are needed in S1–S5. Any
  later fields (for example `termination`) go through the allowlist tests and OBS-1 (#146).
- Response size is bounded, redirects are not followed, the HTTPS endpoint is fixed, and errors
  carry status codes only.

## 9. Deterministic and live-evaluation strategy

- **Deterministic (CI):** `httpx.MockTransport` fixtures of real response shapes (completed,
  incomplete at the cap, cancelled, failed, wrong model, missing usage, a usage mismatch, slow
  completion past the deadline, a cancel that never terminates). The adapter runs through the
  **real** planning and tool gateways, not a scripted adapter. Existing scripted-adapter suites and
  `evals/v1` stay unchanged and green.
- **Live (opt-in, manual, never CI):** `python -m scripts.prod1_live_smoke --confirm-spend
  --max-usd <limit>` uses a hard local spend ceiling computed from the reviewed price entry and
  refuses to run without an explicit key and flag. It runs a fixed synthetic prompt set (no tenant
  data) for count equality, the cap, cancel, and latency, and writes a content-free JSON artefact
  labelled `measured`. Its results feed the ADR amendment and EVAL-2; they are never a gate.

## 10. Implementation slices and acceptance tests

| Slice | Content | Acceptance tests |
|---|---|---|
| S1 | Request builder, `count_input_tokens`, a `bound` property, a transport seam; docstring drift fix (1000→2000) | The count payload equals the generate payload byte for byte; the counter makes no meter report; non-int, missing, or HTTP-error counts raise |
| S2 | `generate_once_with_deadline` (background + poll + cancel) and `generate_once` | Each `DeadlineModelResult` branch; a late completion, an unconfirmed cancel, and the wrong model each reach the existing violation path; exactly one create `POST` per call |
| S3 | Adversarial suite through the real `InvestigationPlanningGateway` and `InvestigationToolGateway` | A second report, `retries>0`, an over-cap output, identity mismatch, a count ≠ usage, missing usage, a late result after cancel or deadline, and an injection payload all fail closed with the expected code and charge |
| S4 | `ConfiguredInvestigationAdapters`, settings, the consent recipient and notice bump, default still `FailClosedAdapters` | The default app still refuses `metering_unbounded`; config without reviewed evidence is still refused; local-only withholds the key; consent is required |
| S5 | Reviewed evidence and price entry (version pinned), ADR 0024 Amendment 11 | The estimate is `enforced_upper_bound` only with both; a mismatched evidence version is rejected |
| S6 | Opt-in live smoke script plus the measured artefact (needs separate spend approval) | Count equality, the cap, cancel confirmation, latency within the 30-second ledger; results labelled measured |

Each slice runs `python -m scripts.check_all` (`--full` from S4 on). No measured eval case changes.

## 11. Dependencies on EVAL-2 and deployment

- EVAL-2 (#147) needs S1–S5 merged and an S6 run that passes. It also needs EVAL-1 (#145) for
  the scripted baseline it compares against.
- DEP-1 (#159) and HIRE-3 (#206): secrets in Key Vault, egress to `api.openai.com` (or the Azure
  endpoint, if D1 changes), consent notice text, and the spend ceiling as an operational control.
  Routing activation remains DEP-1's decision.

## 12. Risks, limitations, and decisions requiring approval

**Risks and limitations**
- Facts in the matrix come from documentation only; any of them may fail in S6.
- Background mode adds time to first token. Two 2,000-token stages within 30 seconds may not fit;
  if they don't, planning fails closed rather than extending the ledger (D4).
- Usage on cancelled responses is undocumented, so cancelled calls are charged as the full
  reservation (`unverified`). This is conservative but inflates reported cost.
- The roughly 10-minute provider-side retention of background responses is a privacy limitation,
  even with `store=false`.
- The pricing entry goes stale when prices change, so the evidence and price versions must be
  reviewed together.
- A new hosted recipient and re-consent for existing workspaces.

**Decisions requiring approval**
- **D1 Provider:** OpenAI Responses (direct) now, with Azure OpenAI as a later separately reviewed
  adapter once the exact count and background mode are confirmed there. Alternative: block PROD-1
  on Azure parity.
- **D2 Model:** one pinned dated snapshot of a small non-reasoning or minimal-reasoning model,
  chosen at S5 from the then-current model list and price page.
- **D3 Execution deadline:** keep `generate_once` (adapter-fixed per-call timeout, the current
  contract) **or** strengthen execution to pass the remaining ledger deadline, like planning. This
  is stricter, not weaker, but changes `_AdmittedLLMClient` and needs an ADR amendment.
  Recommendation: strengthen in a separate slice after S3.
- **D4 Planning deadline:** keep the 30-second ledger unchanged (recommended). Any increase is a
  budget change needing its own review and eval update.
- **D5 Activation:** S4 adds configuration only. Routing and real-model execution stay off until
  DEP-1.
- **D6 Live spend:** S6 needs a separate approval with an explicit USD ceiling and an API key you
  provide. No spend happens before that.
