# ADR 0026: Opt-in semantic reuse of verified SQL candidates (successor to ADR 0019, in part)

- Status: Proposed
- Date: 2026-12-10
- Issue: [#240](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/240) (PERF-1, slice S0: design only)
- Would supersede in part: [ADR 0019](0019-answer-cache-privacy.md), only once this ADR is Accepted (see
  "Supersession")
- Related: [ADR 0007](0007-observability-privacy.md), [ADR 0008](0008-ai-evaluation-policy.md),
  [ADR 0016](0016-hybrid-retrieval.md), [ADR 0017](0017-model-providers-and-fallback.md),
  [ADR 0020](0020-in-process-execution-and-job-contract.md), [ADR 0022](0022-durable-workspace-metadata.md),
  [ADR 0024](0024-multi-agent-investigation.md)
- Design specification: [semantic SQL candidate reuse](../architecture/semantic-sql-candidate-reuse.md)

## Terminology

This ADR is about **semantic SQL candidate reuse**: reusing a SQL statement that was generated, validated
and successfully executed for an earlier, equivalent question. The statement is then validated and executed
again. It is **not** semantic answer caching: no result rows, analytical answers, summaries, or charts are
stored or replayed. Documentation, release notes and recruiter-facing material must keep these two terms
distinct, and must not describe this feature as an answer cache.

## Context

### ADR 0019 (Accepted 2026-10-06)

ADR 0019 decided not to build an application answer cache, rejected semantic caching "outright", and required
a new ADR to supersede it before any answer cache is built. Its reasons still hold:

1. Cached values reproduce user content (rows, SQL that names user columns and values, excerpts).
2. Invalidation is hard, and getting it wrong is unsafe because a stale or wrongly scoped answer looks
   authoritative.
3. Isolation and deletion are hard (tenant and workspace scoping, purge, several replicas).
4. The benefit is small and speculative: no repeated-question rate or provider cost had been measured, and a
   cache could hide regressions from the evaluation harness.

ADR 0019's "Revisit when" evidence (a measured repeat rate or a provider cost that justifies caching) **still
does not exist**. This ADR therefore allows a disabled-by-default *measured experiment*, not a default-on
feature.

### Why reconsider now

PERF-1 (Iteration 2, P2) asks whether redundant model calls in the bounded conversational workflow can be
avoided safely. Since ADR 0019 the platform gained the controls such a design needs:

- per-question model-usage collection with estimated cost (`src/llm/observability.py`);
- prompt fingerprints that change when prompt-building code changes (`packages/evaluation/runner.py`);
- `cache_hits`, `cache_misses` and `cache_entries` already in the telemetry allowlist;
- a workspace lifecycle listener that purges process-local state on deletion and expiry
  (`apps/api/main.py`);
- dataset `mapping_version` and document-collection `document_hashes` usable as revision markers;
- consent withdrawal (ADR 0022);
- a deterministic evaluation gate with pass-rate thresholds of 1.0.

Narrowing the cached object from *the answer* to *the SQL candidate* removes most of ADR 0019's first two
objections. Rows are never cached, and every hit is recomputed from current data by the same guarded executor.

### Where the saving comes from

On the `sql` route the model is called for route classification and SQL generation, plus at most one
correction. The evaluation budget allows up to 3 model calls (`evals/v1/thresholds.json`). The answer itself is
built deterministically from the result rows (`summarize_sql_result`). A reuse hit can therefore avoid up to
two model calls (classification and generation) per eligible question. It adds one local question embedding and
a lookup. No other route is in scope.

## Decision (proposed)

1. **Opt-in, off by default.** A setting enables reuse; the default is off. `LOCAL_ONLY_MODE` never turns it
   on. Turning it on by default needs a separate, evidence-backed decision.
2. **Object.** The store holds one verified SQL candidate per entry. A candidate is stored only if it passed
   the read-query guard and executed successfully on the first attempt. Each entry also holds a deterministic
   material-constraint signature, the question embedding, and its compatibility key. Result rows, answers,
   summaries, prompts and model text are never stored.
3. **Scope.** Only `POST /api/v1/conversations/{conversation_id}/messages` on the `sql` route. Each entry is
   scoped to **one principal within one tenant and workspace**, and no lookup can cross that scope
   (approved D3).
4. **A hit is a proposal, never an authorization.** A hit only replaces route classification and SQL
   generation. The reused statement then goes through the same validation and execution as a newly generated
   one:
   - the read-query guard (`validate`);
   - the SQLite authorizer, read-only connection, row cap and deadline;
   - any approval interrupt that applies.

   The request has already passed capability, tenant, rate-limit, pending-approval, consent and
   schema-confirmation checks before the lookup runs. If validation or execution of a reused statement fails
   in any way, the hit is dropped and the normal generation path runs; the correction loop is never entered
   from a hit.
5. **Equivalence needs every one of these** (with no exceptions):
   - cosine similarity of the two question embeddings at or above a threshold calibrated on labelled data;
   - **exact equality** of a deterministic material-constraint signature;
   - **exact equality** of the full compatibility key.

   Similarity alone never establishes equivalence. If a material constraint is unrecognised, missing or
   ambiguous, the result is a miss.
6. **Context independence (approved D4).** Only standalone questions are eligible. Follow-ups, pronouns,
   ellipsis, comparisons with earlier turns, and anything a deterministic detector cannot classify as
   standalone bypass reuse. A candidate is stored only if it was generated with an **empty** conversation
   context, so that no stored statement depends on another conversation's history.
7. **Storage.** In process memory only, with LRU eviction and three bounds: entries per workspace, a
   process-wide byte ceiling, and a TTL. Entries are never persisted, serialised, exported, logged, traced,
   audited, or included in workspace exports. No Redis, shared cache, or new dependency; the embedder is the
   existing local `all-MiniLM-L6-v2`.
8. **Invalidation.** Each workspace has a monotonic epoch. Every change listed under "Invalidation" bumps it
   and purges that workspace's entries.
   - **Insertion:** a candidate whose computation began under an older epoch is not stored.
   - **Consumption:** the epoch is checked again after validation and execution, before the response is
     returned. If it changed, the reused result is discarded and the request runs the normal path.
9. **Deterministic security.** Scope, consent, capability, eligibility, signature extraction and key
   comparison are deterministic code. No model decides whether a statement may be reused or whether a user is
   authorised.
10. **Evaluation independence.** The offline evaluation gate and EVAL-2 always run with reuse off. Reuse has its
    own versioned evaluation capability (see "Evaluation").

### Compatibility key

All of these must match exactly:

- tenant id, workspace id, principal subject digest;
- dataset id, `mapping_version` and stored-table identity;
- the conversation's document-collection id and sorted `document_hashes`, because document availability
  changes routing;
- the configured provider chain and model ids, and the provider and model that actually served the
  generation (candidates served by a fallback tier are not stored);
- prompt fingerprints for route classification, SQL generation and SQL correction;
- SQL guard, redaction and sample-value settings;
- the embedding model;
- route version and reuse schema version;
- the consent-recipient digest;
- the workspace epoch.

### Material-constraint signature

Extracted deterministically from the normalised question and the dataset's profile and mapping:

- temporal expressions, relative ("last month", "previous quarter", "to date") and absolute (dates, months,
  quarters, years);
- numbers, comparators and top/bottom-N limits;
- negation and exclusion cues;
- aggregation and ranking intent;
- metric and dimension terms resolved to mapped columns;
- categorical values found in the profiled distinct values (entities, regions, products);
- currency and unit tokens;
- ordering cues.

The extractor fails closed. An unknown capitalised token, a quoted literal, an unresolved metric word, a number
with no recognised role, or an unrecognised time phrase produces no signature, and the request is a miss.
"Revenue last month" and "revenue this month" differ in their temporal slot, so they never share a candidate,
however similar their embeddings.

### Invalidation

The workspace epoch is bumped and its entries purged on:

- dataset upload or replacement;
- schema-mapping confirmation or change;
- document upload, replacement or deletion;
- an index rebuild;
- consent acceptance, change or withdrawal;
- workspace reset, deletion or expiry.

All entries in the process are cleared when settings are reloaded. Model, provider, prompt, guard and embedding
changes are also covered by the key, and roles are re-evaluated on every request before the lookup.

Entries expire after the TTL, which is never longer than the workspace's retention. As an extra guard, entries
whose signature contains a relative time expression also expire at the next UTC day boundary. Reused SQL is
re-executed, so it reflects current data; the day boundary only limits how long such an entry lives.

### Provisional defaults (approved D6, not validated)

| Setting | Provisional default |
|---|---|
| TTL | 15 minutes |
| Entries per workspace | 128 |
| Process-wide memory ceiling | explicit, configurable, value set in S2 from measured entry sizes |
| Similarity threshold | none until calibrated; reuse cannot be enabled without a calibrated value |

These are conservative engineering defaults, not production-validated settings. Final values must be justified
by the S1/S4 benchmark.

## Evaluation (approved D5, D8)

- The labelled cases, negative controls, threshold record and baseline live in the existing versioned
  framework under `evals/v1/` and follow `docs/governance/evaluation.md`. Changes to fixtures, threshold or
  fingerprints are reviewed baseline changes.
- The calibration split (used to choose the threshold) and the held-out split (used to judge it) are separate
  files with disjoint question families. The held-out split is never used for tuning.
- **Safety gate:** zero incorrect reuses on the held-out hard-negative set. This is a critical failure in the
  existing gate.
- **Utility gate:** recall on held-out valid paraphrases must meet a minimum set in S0 review (proposed: at
  least 0.50, reported with a Wilson interval). Rejecting every request therefore cannot pass.
- **Negative controls:** deliberately unsafe variants (similarity only, no signature, no scope, no epoch check)
  must each make the suite fail.
- Security checks are deterministic. No LLM judgment is used for authorization, equivalence or isolation.

## Benchmarking

Every comparison runs with reuse off and on over the same workload and reports net figures, including
embedding, lookup and memory overhead. Each figure is labelled scripted/simulated, offline deterministic,
estimated cost, or measured live. **No live-model benchmark or spend is authorised** (D7). A live run (S5)
needs separate approval, and the relevant EVAL-2 live runs must be complete first.

## Exact match vs semantic reuse; provider-side caching

Exact match on normalised text is the safe floor, and S2 ships it first. Semantic matching (S3) only adds recall
under the signature and key rules above. Provider-side implicit prefix caching is complementary and needs no
application state. Explicit provider caching stays deferred, as in ADR 0019.

## Failure modes and mitigations

| Failure | Mitigation |
|---|---|
| Wrong reuse (semantic collision, crafted near-duplicate) | Signature equality, calibrated threshold, principal scope, zero-incorrect-reuse gate |
| Stale data | SQL re-executed on current data; epoch on insert and consume; TTL |
| Cross-tenant, workspace or user leak | Scope in the key and in the partition; lookup is never global; isolation tests |
| Authorization or consent bypass | Lookup runs after every existing check; a hit never skips validation or execution guards |
| Poisoning | Only first-attempt, guard-validated, successfully executed, non-fallback candidates are stored, within one principal's scope |
| Prompt injection via question text | The candidate passes the same SQL guard; nothing derived from the question is executed without validation |
| Resource exhaustion | Per-workspace entry cap, process byte ceiling, value size cap, LRU, TTL |
| Concurrent change races | Epoch checks at insert and consume; purge under the store lock |
| Sensitive retention | Memory only; purged with the workspace, on consent change and on TTL; never logged or exported |
| Regression masking | Evaluations and EVAL-2 run with reuse off |

## Reuse must stay disabled when

- the setting is off (the default);
- no calibrated threshold exists for the active embedding model and prompt fingerprints;
- the reuse evaluation capability is missing from, or failing in, the baseline;
- the deployment runs more than one API replica without session affinity (an operator rule);
- investigation routing would handle the question;
- any part of the compatibility key is unknown.

## Operational implications

- Reuse state is process-local: it is lost on restart and not shared between replicas.
- New settings must be documented in `.env.example`, Compose and the operations docs.
- New allowlisted telemetry attributes carry closed vocabularies and counts only.
- DEP-1, its activation decision and the release gates are unchanged; PERF-1 is not a prerequisite for any of
  them.

## Supersession

ADR 0019 stays Accepted and unchanged while this ADR is Proposed. When this ADR is accepted:

- ADR 0019's status line becomes "Superseded in part by ADR 0026 (SQL candidate reuse only)", and its text stays
  as written.
- What is superseded: the rejection of semantic matching and the "exact-match keys only" requirement, and only
  for SQL candidates under the rules above.
- Everything else in ADR 0019 still applies, including the refusal to cache answers, rows or document answers.

Any later answer caching (for example optional slice S6, document-question answers) needs its own approval and
ADR.

## Consequences

- If accepted, S2 adds: a reuse store and settings; epoch and purge hooks in the dataset, document, consent and
  lifecycle paths; a deterministic signature extractor; an evaluation capability; telemetry attributes; and a
  threat-model section.
- Code reviewers must check that a hit cannot reach execution without the same validation as generated SQL.
- The benefit is unproven. If S4 shows no net saving, the outcome is to keep reuse off or remove it.

## Open questions for review

See the [design specification](../architecture/semantic-sql-candidate-reuse.md#open-questions).
