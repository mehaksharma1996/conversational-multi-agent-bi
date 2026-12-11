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
- Design specification and threat model: [semantic SQL candidate reuse](../architecture/semantic-sql-candidate-reuse.md)

## Terminology

This ADR covers **semantic SQL candidate reuse**. An earlier SQL statement that was generated, validated and
executed for an equivalent question is offered again as an *untrusted proposal*. It is then validated and
executed again.

It is **not** semantic answer caching:

- no result rows, analytical answers, summaries, charts or document answers are stored or replayed;
- documentation, release notes and recruiter-facing material must keep the two terms distinct;
- no material may describe this feature as an answer cache, or claim savings beyond what has been measured.

## Context

### ADR 0019 (Accepted 2026-10-06)

ADR 0019 decided not to build an application answer cache and rejected semantic caching "outright". It
requires a new ADR to supersede it before any such cache is built. Its reasons still hold:

1. Cached values reproduce user content (rows, SQL that names user columns and values, excerpts).
2. Invalidation is hard, and a mistake is unsafe because a stale or wrongly scoped answer looks authoritative.
3. Isolation and deletion are hard (tenant and workspace scope, purge, several replicas).
4. The benefit is small and speculative: no repeated-question rate or provider cost has been measured, and a
   cache could hide regressions from the evaluation harness.

ADR 0019's "Revisit when" evidence (a measured repeat rate, or provider cost that justifies caching) **still
does not exist**. This ADR therefore proposes a disabled-by-default *measured experiment*, not a default-on
feature.

### Why reconsider now

PERF-1 (Iteration 2, P2) asks whether redundant model calls in the bounded conversational workflow can be
avoided safely. Since ADR 0019 the platform gained these controls:

- per-question model-usage collection with estimated cost (`src/llm/observability.py`);
- prompt fingerprints that change when prompt-building code changes (`packages/evaluation/runner.py`);
- `cache_hits`, `cache_misses` and `cache_entries` already in the telemetry allowlist;
- a workspace lifecycle listener that purges process-local state on deletion and expiry (`apps/api/main.py`);
- dataset `mapping_version` and document-collection `document_hashes`, which can serve as revision markers;
- consent withdrawal (ADR 0022);
- a deterministic evaluation gate with pass-rate thresholds of 1.0.

Narrowing the reused object from *the answer* to *a SQL candidate that is validated and executed again* removes
most of ADR 0019's first two objections. Rows are never cached, and every hit is recomputed from current data by
the same guarded executor.

### What can be saved

The `sql` route calls the model for route classification, for SQL generation, and at most once for correction.
The evaluation budget allows up to 3 model calls (`evals/v1/thresholds.json`); the answer text itself is built
deterministically from the rows. Under this ADR, **route classification always runs**. A hit replaces only the
SQL-generation call, so it saves **at most one model call** per eligible question, and adds one local question
embedding plus a lookup. Whether that is a net gain is unknown until S1/S4 measure it.

## Decision (proposed)

1. **Opt-in, off by default.** A setting enables reuse, and it defaults to off. `LOCAL_ONLY_MODE` never turns it
   on. Turning it on by default needs a separate, evidence-backed decision.
2. **Object.** Each store entry holds:
   - one SQL candidate that passed the read-query guard and executed successfully on its first attempt;
   - its deterministic material-constraint signature;
   - the question embedding;
   - its compatibility key.

   Result rows, answers, summaries, prompts, model text and question text are never stored.
3. **Routing is untouched.** Investigation eligibility and the existing model-based route classification
   (with its deterministic fallback) run exactly as today. Reuse is consulted only after the graph has chosen
   the `sql` route, at the point where SQL generation would start. Reuse can never redirect a question routed to
   memory, `rag`, `hybrid`, `unsupported` or investigation, and it never influences routing. Skipping route
   classification is out of scope; it would need its own evaluation and approval.
4. **Scope.** Reuse is offered only in `POST /api/v1/conversations/{conversation_id}/messages` on the `sql`
   route. Each entry belongs to **one principal within one tenant and workspace**. No lookup can cross that
   scope, and there is no cross-user reuse (approved D3).
5. **A hit is an untrusted proposal, never an authorization.** A reused candidate gets no authority from having
   run before. It enters the graph exactly where a newly generated candidate would. It then passes the same:
   - read-query guard (`validate_sql`);
   - SQLite authorizer, read-only connection, row cap and deadline;
   - any approval interrupt that applies.

   If validation or execution of a reused candidate fails in any way, the hit is dropped and normal SQL
   generation runs. The correction loop is never entered from a hit.
6. **Checks hold through execution.** A lookup is not enough. Immediately before a reused candidate executes,
   these are checked again:
   - the workspace still exists and has not expired;
   - question consent still covers the configured recipients;
   - the dataset id and `mapping_version` are unchanged;
   - the workspace epoch is unchanged.

   After execution and before the response, the epoch and consent are checked once more. Any change discards the
   reused result and runs normal generation, which itself still needs valid consent. Capability and tenant
   checks are request-scoped and run before the graph, as they do for every request.
7. **Equivalence needs all of the following**, with no exceptions:
   - cosine similarity of the question embeddings at or above a threshold calibrated on labelled data;
   - **exact equality** of a deterministic material-constraint signature;
   - **exact equality** of the full compatibility key.

   Similarity alone never establishes equivalence. If a material constraint is unrecognised, missing or
   ambiguous, the result is a miss.
8. **Context independence at insertion and lookup** (approved D4). The conversation context that SQL generation
   would use (`_sql_conversation_context`) must be **empty** both when a candidate is stored and when one is
   looked up. The question must also pass a conservative standalone detector. A question that merely *looks*
   standalone is not trusted on its own. In v1, hits are therefore possible only when the conversation has no
   prior questions that SQL generation would read.
9. **Storage.** In process memory only, with LRU eviction and three bounds: entries per workspace, a
   process-wide byte ceiling, and a TTL. Nothing is persisted, serialised, exported, logged, traced, audited or
   included in workspace exports. No Redis, shared cache or new dependency; the embedder is the existing local
   `all-MiniLM-L6-v2`.
10. **Sensitivity.** SQL candidates, question embeddings, constraint signatures and compatibility keys are **C2
    Confidential** under `docs/governance/data-classification.md`. They are handled like questions and SQL:
    - memory only;
    - purged with the workspace;
    - never emitted.
11. **Invalidation.** Each workspace has a monotonic epoch. Every change listed under "Invalidation" bumps it and
    purges that workspace's entries.
    - **Insertion:** a candidate whose computation began under an older epoch is not stored.
    - **Consumption:** decision 6 covers this.
12. **Deterministic security.** Scope, consent, capability, eligibility, signature extraction, key comparison
    and revalidation are deterministic code. No model decides whether a candidate may be reused or whether a
    user is authorised.
13. **Evaluation independence.** The offline evaluation gate and EVAL-2 always run with reuse off. Reuse is
    evaluated by its own versioned capability (see "Evaluation").

### Compatibility key

All of the following must match exactly:

- tenant id, workspace id and principal subject digest;
- dataset id, `mapping_version` and stored-table identity;
- the conversation's document-collection id and sorted `document_hashes`, because these affect routing and
  context;
- the configured provider chain and model ids, and the provider and model that actually served generation
  (candidates served by a fallback tier are not stored);
- the prompt fingerprints for route classification, SQL generation and SQL correction;
- the SQL guard, redaction and sample-value settings;
- the embedding model;
- the route version and reuse schema version, including the synonym tables;
- the consent-recipient digest;
- the workspace epoch.

### Material-constraint signature

The signature is extracted deterministically from the normalised question and the dataset's profile and mapping.
It covers:

- temporal expressions, both relative ("last month", "previous quarter", "to date") and absolute;
- numbers, comparators and top/bottom-N;
- negation and exclusion;
- aggregation and ranking intent;
- metric and dimension terms resolved to mapped columns;
- categorical values found in the profiled distinct values;
- currency and units;
- ordering.

Extraction fails closed: anything unrecognised or uncertain yields no signature and therefore a miss. "Revenue
last month" and "revenue this month" differ in their temporal slot, so they never share a candidate, however
similar their embeddings are.

### Invalidation

The workspace epoch is bumped, and that workspace's entries are purged, on:

- dataset upload or replacement;
- schema-mapping confirmation or change;
- document upload, replacement or deletion;
- index rebuild;
- consent acceptance, change or withdrawal;
- workspace reset, deletion or expiry.

A settings reload clears the whole process store. Model, provider, prompt, guard and embedding changes are also
covered by the key. Roles are re-evaluated on every request.

Entries expire after the TTL, which never exceeds the workspace's retention. Entries whose signature contains a
relative time expression also expire at the next UTC day boundary.

### Provisional limits (approved D6; not validated)

| Setting | Provisional value |
|---|---|
| TTL | 15 minutes |
| Entries per workspace | 128 |
| Process-wide memory ceiling | Explicit and configurable; the value is derived from S1 measurements using the method in the specification (section 7.3) |
| Similarity threshold | None until calibrated; reuse cannot be enabled without a calibrated value |

These are conservative engineering defaults, not production-validated settings. The final values must be
justified by benchmarks.

## Evaluation (approved D5, D8)

- **Location.** Labelled cases, negative controls, the threshold record, fingerprints and the baseline live in
  the existing versioned framework under `evals/v1/` and follow `docs/governance/evaluation.md`. Any change to
  them is a reviewed baseline change.
- **Separate splits.** The calibration split (used to choose the threshold) and the held-out split (used to judge
  it) are separate files.
- **No leakage.** Every case carries a paraphrase-family id, and no family appears in both splits; a test
  enforces this. The held-out split is never used for tuning.
- **Safety gate.** Zero incorrect reuses on held-out hard negatives. Any incorrect reuse is a critical failure in
  the existing gate.
- **Utility gate.** Held-out paraphrase recall of at least **0.50**, an initial experimental threshold, so a store
  that rejects every request cannot pass.
- **Reporting.** Results are reported with Wilson intervals, sample sizes, workload limitations and the
  safety-versus-utility trade-off across thresholds.
- **Zero failures is not zero risk.** For example, 0 failures in 60 cases still has a 95% Wilson upper bound of
  about 6%.
- **Pilot sizes.** At least 60 held-out hard negatives and 40 held-out paraphrases. These are pilot minimums, not
  evidence of production reliability. The set is expanded if any material-constraint category is
  under-represented (coverage matrix in the specification).
- **Labels.** Labels are reviewed independently:
  - The second reviewer is blind to cache predictions and, where practical, to the first reviewer's labels.
  - Disagreements, adjudication, dataset provenance and reviewer limitations are recorded.
  - Model-generated drafts are marked as such and never presented as independent human review.
  - No human labels are fabricated.
- **Negative controls.** Deliberately unsafe variants (similarity only, no signature, no scope, no epoch check,
  no pre-execution revalidation) must each make the suite fail.
- **No model judgments.** Security checks are deterministic, and no LLM judgment is used for authorization,
  equivalence or isolation.

## Benchmarking

- Every comparison runs with reuse off and on over the same workload.
- Net figures include question-embedding time, lookup time and memory overhead.
- Every figure is labelled as one of: scripted/simulated, offline deterministic, estimated cost, or measured live.
- **No live-model benchmark or spend is authorised** (D7). S5 needs separate approval, and the relevant EVAL-2
  live runs must be complete first.

## Exact match vs semantic reuse; provider-side caching

Exact match on normalised text is the safe floor, and S2 ships it first. Semantic matching (S3) only adds recall,
under the signature and key rules above. Provider-side implicit prefix caching is complementary and needs no
application state. Explicit provider caching stays deferred, as ADR 0019 decided.

## Threat model

The specification holds the full design-time threat model (section 9), which must be reviewed before this ADR is
accepted. The operational threat model, `docs/security/threat-model.md`, is updated in S2, once the controls
exist.

Summary of threats and controls:

| Threat | Control |
|---|---|
| Wrong reuse (semantic collision, crafted near-duplicate) | Signature equality, calibrated threshold, principal scope, zero-incorrect-reuse gate |
| Routing manipulation | Routing runs before reuse and is never influenced by it |
| Stale data or revision | Re-execution on current data; epoch checked at insert, before execution, and after execution; TTL |
| Cross-tenant, workspace or user leak | Scope in the key and in the partition; lookup is never global |
| Authorization or consent bypass | Every existing check runs first; consent and workspace state are checked again before execution |
| Poisoning | Only first-attempt, guard-validated, successfully executed, non-fallback candidates from empty-context questions are stored, and only within one principal's scope |
| Prompt injection | A reused candidate passes the same SQL guard as a generated one |
| Resource exhaustion | Entry caps, byte ceiling, value size cap, LRU, TTL |
| Races | Epoch checks at three points; purge under the store lock |
| Sensitive retention | C2 handling; memory only; purge on workspace and consent changes |
| Regression masking | Evaluations and EVAL-2 run with reuse off |

## Reuse must stay disabled when

- the setting is off (the default);
- no calibrated threshold exists for the active embedding model and prompt fingerprints;
- the reuse evaluation capability is missing from the baseline or failing;
- more than one API replica serves traffic without session affinity (an operator rule);
- any element of the compatibility key is unknown.

## Operational implications

- Reuse state is process-local: it is lost on restart and not shared between replicas.
- New settings must be documented in `.env.example`, Compose and the operations docs.
- The data-classification table gains a C2 row for the reuse store in S2.
- New allowlisted telemetry carries closed vocabularies and counts only.
- DEP-1, its activation decision and the release gates are unchanged; PERF-1 is not a prerequisite for any of
  them.

## Supersession

ADR 0019 stays Accepted and unchanged while this ADR is Proposed. When this ADR is accepted:

- ADR 0019's status line becomes "Superseded in part by ADR 0026 (SQL candidate reuse only)", and its text stays
  as written.
- Superseded: ADR 0019's rejection of semantic matching and its "exact-match keys only" requirement, and only for
  SQL candidates under the rules above.
- Unchanged: everything else in ADR 0019 still applies, including the refusal to cache answers, rows or document
  answers.

Any later answer caching, for example optional S6 (document answers), needs its own approval and its own ADR.

## Consequences

- If accepted, S2 adds:
  - the reuse store and settings;
  - epoch and purge hooks in the dataset, document, consent and lifecycle paths;
  - a pre-execution revalidation hook;
  - a deterministic signature extractor;
  - an evaluation capability;
  - telemetry attributes;
  - the operational threat-model and data-classification entries.
- Code reviewers must check that a hit cannot reach execution without the same validation as generated SQL,
  plus the revalidation in decision 6.
- Savings are capped at one model call per hit, and hits are limited to questions with no prior context. If S4
  shows no net saving, the outcome is to keep reuse off or remove it.

## Open questions

None remain from S0 review. The six design questions were resolved on 2026-12-10 (specification, section 12).
Accepting this ADR is a separate decision.
