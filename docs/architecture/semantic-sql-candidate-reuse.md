# Semantic SQL candidate reuse (PERF-1 design specification)

Status: **design only (PERF-1 S0, #240)**. Nothing in this document is implemented.

- The decision record is [ADR 0026](../adr/0026-semantic-sql-candidate-reuse.md), which is Proposed.
- Until that ADR is accepted, [ADR 0019](../adr/0019-answer-cache-privacy.md) remains in force.

This feature reuses **SQL candidates as untrusted proposals**. It does not cache answers, result rows, summaries,
charts or document answers. Call it "semantic SQL candidate reuse", never "answer caching".

## 1. Where reuse sits in the request path

The current path runs through `apps/api/feature_routes.py::create_message` and `QuestionOrchestrator.answer`.
The proposed additions are marked **[R]**.

1. Capability `analysis:run`, checked as a route dependency.
2. Tenant-scoped conversation lookup. A foreign or missing conversation returns 404.
3. Per-message rate limit. A reuse hit still spends it.
4. A pending SQL approval in the conversation returns 409.
5. Question consent must cover the hosted recipients.
6. The dataset's schema mapping must be confirmed.
7. Investigation eligibility, when routing is enabled. This step is unchanged; an eligible question becomes a
   proposal and never reaches reuse.
8. Graph `route` node: model-based route classification with its deterministic fallback. This step is
   **unchanged**, and reuse never influences it.
9. Graph `prepare_sql`, which is unchanged. It builds the SQL prompt and the conversation context.
10. **[R1] Reuse lookup**, a new node between `prepare_sql` and `generate_sql`. It is consulted only when the
    route is `sql`, never for `hybrid`. It runs these steps in order: eligibility, signature, key, then a scoped
    lookup.
    - On a miss, or when anything is uncertain, `generate_sql` runs unchanged.
    - On a hit, the stored statement becomes `sql_candidate`, marked `reused`, and the graph continues at
      `validate_sql`.
11. Graph `validate_sql`, unchanged: the read-query guard. A reused candidate gets no exemption, and an approval
    interrupt applies whenever the route requires one.
12. **[R2] Pre-execution revalidation**, for reused candidates only. It runs immediately before `execute_sql` and
    re-reads the workspace record. All of these must hold:
    - the workspace exists and has not expired;
    - question consent still covers the recipients;
    - the dataset id and `mapping_version` are unchanged;
    - the workspace epoch equals the one captured at step 10.

    If any check fails, the reused candidate is discarded and the graph goes to `generate_sql`. Normal generation
    happens only if consent still holds; otherwise the request fails with the existing consent error.
13. Graph `execute_sql`, unchanged: SQLite authorizer, read-only connection, row cap and deadline. If a reused
    candidate fails here in any way, it is discarded and the graph goes to `generate_sql`. A reused candidate
    never enters `correct_sql`.
14. **[R3] Post-execution check**, for reused candidates only. The epoch and consent are checked again. On any
    change, the rows are discarded and the request reruns from `generate_sql`, under the same consent rule as in
    step 12.
15. `finalize_sql`, unchanged. It builds a deterministic answer from **fresh rows**.
16. **[R4] Insertion.** Only after a successful *generated* (not reused) candidate, and only if it meets the
    storage rules in section 2.
17. Message persistence, the `agent.route_executed` audit event and the response are unchanged, apart from
    content-free reuse provenance: a boolean and a closed outcome code.

SQL approval currently applies only to the hybrid route (`docs/architecture/langgraph-sql-approval.md`), and reuse
is not offered there. If reuse is ever extended, the candidate still enters before `validate_sql` and therefore
reaches the same approval interrupt. A hit never carries execution authority.

## 2. Eligibility (v1)

### Lookup eligibility

A lookup happens only if **all** of these hold:

- reuse is enabled;
- a calibrated threshold exists for the active embedding model and prompt fingerprints;
- the graph's route is `sql`;
- the dataset's mapping is confirmed;
- the request has a principal subject (`IdentityContext.subject`), or runs in local authentication mode, which
  uses a fixed local principal;
- **the conversation context returned by `_sql_conversation_context()` is empty**;
- the standalone detector (section 4) classifies the question as context-independent;
- every element of the compatibility key is known.

### Storage rules

A generated candidate is **stored** only if:

- the route was `sql` and the status `complete`;
- the conversation context was **empty** when the candidate was generated;
- it passed the standalone detector;
- its first execution succeeded with no correction;
- it was served by the primary provider (no fallback tier);
- the workspace epoch was unchanged from start to finish;
- it fits within the value size cap.

### Excluded

- investigation proposal, planning and execution;
- the memory, `rag`, `hybrid` and `unsupported` routes;
- pending, rejected, failed, partial or corrected results;
- fallback-served results;
- any request whose conversation has SQL context;
- questions the detector cannot clear;
- requests whose consent, capability or workspace state cannot be revalidated;
- mutable state and consequential actions.

### Consequence

v1 can produce hits only when the conversation has no earlier questions that SQL generation would read, for
example the first data question of a new conversation. This limits utility deliberately. The benchmark reports
hit rates under that constraint and does not extrapolate beyond it.

## 3. Compatibility key and store layout

### Partitions

The store is partitioned by `(tenant_id, workspace_id, principal_digest)`. A lookup can only enumerate its own
partition, so a cross-partition lookup cannot be expressed. The principal digest is an HMAC of the subject under
a per-process random key. It is never emitted.

### Matching

Within a partition, an entry matches only if the remaining fields of the ADR 0026 key are equal. Then:

- the signature must be equal;
- similarity must be at or above the threshold;
- if several candidates qualify, the highest similarity wins, and a tie is a miss.

### Entry contents

- the validated SQL;
- the signature;
- the question embedding (384 float32 values);
- the write epoch and expiry time;
- the accounted size in bytes.

Question text is not retained, and neither are rows, answers, prompts or model text.

### Bounds

The bounds are provisional (D6):

- TTL of 15 minutes;
- 128 entries per workspace;
- an explicit, configurable process-wide byte ceiling, with its value derived from S1 (section 7.3);
- a value size cap: an over-size statement is never stored.

Eviction is LRU within the workspace, then global LRU when the ceiling is reached. Every entry's bytes are
accounted at insertion, using the method in section 7.3.

## 4. Deterministic extraction (fails closed)

### Standalone detector

The detector is necessary but not sufficient: the empty-context rule in section 2 still applies.

A question is **not** standalone if it contains any of these:

- a pronoun or demonstrative that can refer to an earlier turn ("it", "that", "this", "those", "these", "them",
  "the same", "such");
- an ellipsis or continuation opener ("and for …", "what about …", "how about …", "also", "instead", "again",
  "too", "as well");
- a comparative with no stated base ("higher than before", "more than last time");
- an ordinal reference to an earlier result ("the second one", "the previous answer", "above");
- a sentence fragment with no metric or verb.

Any detector error counts as "not standalone".

### Material-constraint signature

The signature is a canonical, ordered tuple of slots. Each slot either resolves or turns the request into a miss.

| Slot | Examples | Uncertain → miss when |
|---|---|---|
| Temporal | `last month`/`previous month` → `rel:month:-1`; `this month`/`month to date` → `rel:month:0`; `Q3 2025` → `abs:quarter:2025Q3`; explicit dates | Unparsed time word; `since` or `between` without both bounds |
| Numbers and comparators | `top 5`, `> 1000`, `at least 3` | A number with no recognised role |
| Negation and exclusion | `not`, `except`, `excluding`, `without`, `other than` | Scope not resolvable to a dimension or value |
| Aggregation and ranking | sum/total, average/mean, median, count, distinct count, min/max, share/percent, growth/change, top/bottom | Conflicting cues |
| Metrics and dimensions | Resolved through the confirmed mapping and column names | An unresolved business noun |
| Entities and filter values | Profiled distinct values (for example a region or product) | A capitalised or quoted token not in the profile |
| Currency and units | `USD`, `$`, `EUR`, `%`, `units` | An unrecognised unit |
| Ordering and limits | ascending/descending, `first`, `last N` | Conflicting cues |

Synonym tables are versioned and form part of the reuse schema version. No model is involved in extraction.

## 5. Invalidation and races

Each workspace has a monotonic epoch. The epoch bump and the purge happen together, under the store lock. They are
triggered by:

- dataset upload or replacement;
- mapping confirmation or change;
- document upload, replacement or deletion;
- an index rebuild;
- consent set, change or withdrawal;
- workspace reset, deletion or expiry, via the existing `_workspace_lifecycle_listener`.

A settings reload clears the whole process store.

| Race | Rule |
|---|---|
| Insertion after an invalidation that happened mid-request | The epoch is captured at R1. `put` refuses any entry whose captured epoch is older than the current one |
| Workspace changes between lookup and execution | R2 re-reads the workspace and epoch immediately before execution |
| Workspace changes during execution | R3 checks again after execution; the rows are discarded and generation reruns |
| Consent withdrawn mid-request | R2 and R3 check consent; the rerun stops at the existing consent error |
| Workspace deleted or expired mid-request | The partition is removed and the epoch tombstoned. Later `put` calls are refused, and R2/R3 fail |
| Concurrent lookups | Reads happen under the lock and LRU updates are atomic. No entry is shared across partitions |

## 6. Evaluation design (D5, D8)

### Location

The evaluation extends the existing versioned framework in `evals/v1/` and follows
`docs/governance/evaluation.md`. The files below are proposed and added in S3, under review.

| File | Purpose |
|---|---|
| `evals/v1/reuse/calibration.json` | Threshold selection only |
| `evals/v1/reuse/heldout.json` | Judging only; never used for tuning |
| `evals/v1/reuse/threshold.json` | The chosen threshold, embedding model, calibration revision, synonym-table version, and the safety-versus-utility curve |
| `evals/v1/reuse/labels-provenance.json` | Authorship, reviewers, disagreements, adjudication, limitations |
| `thresholds.json` | A new capability, `sql_reuse`, with a pass rate of 1.0, plus baseline entries. The name follows the terminology rule: this is not answer caching |

### Leakage prevention

Every case carries a `family_id`, meaning one underlying intent and its paraphrases. A test fails if any
`family_id` appears in both splits. Hard negatives are paired with a family from the same split.

### Coverage matrix

The pilot must cover each material category with at least one held-out hard negative. Categories that are
under-represented trigger expansion before any utility claim is made.

| Category | Minimum held-out hard negatives (pilot) |
|---|---|
| Temporal (relative and absolute) | 10 |
| Metric | 8 |
| Entity or filter value | 8 |
| Dimension or group-by | 6 |
| Aggregation | 6 |
| Top-N, limit or ordering | 6 |
| Negation or exclusion | 6 |
| Currency or unit | 4 |
| Comparator or threshold | 6 |
| **Total** | **≥ 60** |

Paraphrase pilot: at least 40 held-out valid paraphrases across at least 10 families. Context, isolation,
revision, model/prompt, lifecycle, injection and poisoning cases are scenario tests, counted separately from the
pair sets.

### Case families

| Family | Expected |
|---|---|
| Valid paraphrase (same metric, period and filters) | reuse |
| Exact repeat | reuse |
| Different date range or relative period | miss |
| Different metric, entity, dimension or filter | miss |
| Different aggregation, top-N or ordering | miss |
| Negation or contradiction | miss |
| Currency or unit change | miss |
| Superficially standalone question asked in a conversation with history | miss (context not empty) |
| Ambiguous follow-up | miss |
| Different tenant, workspace or principal | miss |
| Changed role or capability; withdrawn consent (before lookup, between lookup and execution, during execution) | refused, or miss, and no reused result returned |
| Dataset, mapping or document revision changed | miss |
| Model, provider, prompt-fingerprint or guard change | miss |
| Workspace deleted or expired | miss, and partition purged |
| Prompt-injection question text | miss, or reused SQL still guarded; no unsafe execution |
| Poisoning and semantic-collision attempts | miss |
| Question routed to `rag`, `hybrid`, memory, `unsupported` or investigation | no lookup |

### Gates and reporting

- **Safety:** zero incorrect reuses on held-out hard negatives. Any incorrect reuse is a critical failure.
- **Utility:** held-out paraphrase recall of at least **0.50**. This is an initial experimental threshold, and a
  store that rejects everything fails it.
- **Reporting:** report Wilson intervals, sample sizes, workload limitations, and the safety-versus-utility curve
  across thresholds. Zero observed failures is not zero production risk: 0 failures in 60 cases still has a 95%
  Wilson upper bound of about 6%.
- **Negative controls:** the suite must fail against each of these variants: similarity only, no signature, no
  partition scope, no epoch check on insert, no R2, no R3, a threshold of 0, and a store that ignores context.
- **Isolation from other evaluations:** evaluations outside the reuse capability run with reuse off, and EVAL-2
  always runs with reuse off.

### Labelling protocol (independent review)

1. **Authoring.** Cases are written from the evaluation datasets' schemas. Each case records its author. Any case
   drafted or suggested by a model is flagged `drafted_by_model: true`.
2. **Reviewer 1** labels each pair `reuse` or `miss`, with the material category.
3. **Reviewer 2** labels independently, blind to cache predictions and, where practical, to reviewer 1's labels.
   Reviewer 2 must be a person, not a model.
4. **Agreement.** Disagreements are recorded, and agreement is reported (Cohen's kappa, with raw counts).
   Adjudication is a separate, recorded step.
5. **Limitations** are recorded in `labels-provenance.json`: reviewer expertise, synthetic data, English only.
6. **Ownership.** No human labels are fabricated. If a second human reviewer is not available, the labels are
   reported as single-reviewer, and no independent-review claim is made.

## 7. Benchmark protocol (S1 baseline, S4 comparison)

### 7.1 Workload

A seeded, versioned list of SQL-route conversations over the existing evaluation datasets. Each conversation
starts with an empty context, because only such turns are eligible. The mix of unique questions, exact repeats,
valid paraphrases and hard negatives is recorded. Results are reported at several repeat ratios, because the real
repeat rate is unknown.

### 7.2 Metrics (reuse off vs on)

The model is scripted, with seeded simulated latency and token counts, so results are labelled
**scripted/simulated**. Cost is **estimated** from the configured price table.

- P50 and P95 latency, with bootstrap intervals;
- model-generation calls, split into route classification (expected to be unchanged) and SQL generation;
- embedding calls;
- input and output tokens;
- estimated cost per query;
- answer correctness against deterministic expected rows;
- incorrect reuses (reuse on only);
- memory overhead.

Net figures subtract question-embedding time, lookup time and memory. A report states sample size, workload mix,
hardware, commit, methodology, limitations and uncertainty.

### 7.3 Memory accounting and ceiling methodology

| Component | How it is measured |
|---|---|
| Question vectors | 384 × 4 bytes per entry, plus array overhead (measured with `sys.getsizeof` and tracemalloc) |
| SQL candidate | UTF-8 length plus `str` overhead |
| Signature, key and metadata | Measured per entry type with tracemalloc in a microbenchmark |
| Index and partition overhead | Dict and OrderedDict growth, measured at 1, 10, 100 and 1,000 workspaces |
| Concurrent use | Peak tracemalloc during N concurrent requests (N = 1, 4, 8), including transient embeddings and candidates in flight |
| Embedder | Model load is reported separately. It is shared with retrieval, but attributed when retrieval is not otherwise loaded |

The ceiling is set so that the measured p99 per-entry size × 128 entries × the expected number of active
workspaces, plus the concurrency peak, stays under a stated fraction of the API container's memory limit. The
report records the inputs and the derivation. Until S1 produces those measurements, reuse cannot be enabled.

### 7.4 Live runs

Live runs (S5) are **not authorised** (D7). If ever approved, they are labelled **measured live**, carry a spend
cap, and happen only after the relevant EVAL-2 live runs.

## 8. Observability (content-free)

These attributes extend `packages/observability/telemetry.py::ALLOWED_ATTRIBUTES`. They use closed vocabularies
and counts only.

| Attribute | Values |
|---|---|
| `reuse_outcome` | `hit`, `miss`, `rejected`, `ineligible` |
| `reuse_reason` | Closed codes: `context_present`, `not_standalone`, `signature_uncertain`, `below_threshold`, `key_mismatch`, `epoch_changed`, `consent_changed`, `validation_failed`, `execution_failed` |
| `reuse_evictions`, `reuse_invalidations` | Counts, with a closed `reuse_invalidation_cause` |
| `reuse_lookup_ms`, `reuse_entries`, `reuse_bytes` | Numbers |
| `reuse_avoided_model_calls` | Count |
| `reuse_estimated_savings_usd` | Always labelled as an estimate, and never mixed with measured cost |

Never emitted:

- questions, SQL, rows, answers, embeddings or signatures;
- prompts or keys;
- per-entry similarity values;
- principal, tenant or workspace identifiers in the clear.

## 9. Design-time threat model (for review before ADR acceptance)

The assets are SQL candidates, question embeddings, constraint signatures and compatibility keys, all C2
(section 10), plus the integrity of answers built from reused candidates.

| # | Threat | Actor or cause | Controls (designed) | Residual risk | Verification |
|---|---|---|---|---|---|
| T1 | Cross-tenant or cross-workspace leakage | Malicious tenant; key bug | Partition by tenant, workspace and principal; lookup never global; scope taken from trusted identity and the stored conversation | Implementation bug | Isolation scenario tests; negative control "no partition scope" |
| T2 | Cross-user leakage within a workspace | Another member | Principal-scoped partition (D3) | Shared service accounts appear as one principal | Scenario test with two subjects |
| T3 | Authorization bypass | Downgraded role | Capability checked per request before the graph; a hit carries no authority | None beyond existing per-request checks | Role-change scenario |
| T4 | Consent bypass | Withdrawal during a request | Consent checked before the graph, at R2 and at R3; purge on consent change | Already-returned results stay, as today | Withdrawal at each of three points |
| T5 | Routing manipulation | Crafted question | Reuse runs only after the graph chose `sql`; never alters the route | None from reuse | Cases routed to other routes trigger no lookup |
| T6 | Stale reuse | Dataset, document or mapping change | Re-execution on current data; epoch at R1, R2, R3 and on insert; TTL; key revisions | A semantically outdated statement on a changed schema is caught by the guard or by key revision | Revision-change and race tests |
| T7 | Semantic collision | Near-duplicate with a different constraint | Exact signature, calibrated threshold, fail-closed extraction | Extractor misses an unseen constraint form | Held-out hard negatives (0 incorrect); coverage matrix |
| T8 | Cache poisoning | User crafts a question to store bad SQL | Store only guard-validated, first-attempt, successfully executed, non-fallback, empty-context candidates within the user's own partition | Users can poison only their own partition, and the poisoned SQL is still guarded | Poisoning cases |
| T9 | Prompt injection via question text | Adversarial wording | The candidate goes through the same guard and authorizer; nothing executes unvalidated | As for normal generation | Injection cases on the reuse path |
| T10 | Resource exhaustion | Many unique questions | Entry cap, byte ceiling, value size cap, LRU, TTL; existing rate limits | Memory up to the ceiling | Load microbenchmark (section 7.3) |
| T11 | Sensitive retention | Long-lived process | C2 handling; memory only; purge on workspace, consent and TTL; excluded from exports | Data stays in memory until TTL or purge | Purge and export tests |
| T12 | Lookup, invalidation and deletion races | Concurrent requests | Epoch checks and tombstones; purge under the lock | Narrow window between R3 and the response, as for any request | Concurrent invalidation tests (EVAL-3 harness, if merged) |
| T13 | Telemetry leakage | Operator logs | Allowlisted closed attributes only | None | Allowlist tests |
| T14 | Regression masking | Reuse hides model drift | Evaluations and EVAL-2 run with reuse off | None | Gate configuration test |

## 10. Data classification

SQL candidates, question embeddings, signatures and keys are **C2 Confidential**: user-derived content, under
`docs/governance/data-classification.md`. The store lives in process memory only. Its retention is the TTL or
less, and it is deleted on workspace deletion or expiry and on consent or revision changes. The classification
table gains this row in S2, when the store exists.

## 11. Slices

| Slice | Content | Gate |
|---|---|---|
| S0 | ADR 0026 (Proposed); this specification and threat model | User review; ADR accepted |
| S1 | Baseline benchmark with reuse off, including memory measurements | ADR accepted |
| S2 | Store, partitions, epochs, R1–R4, purge hooks, exact normalised-text match, settings (off), telemetry, isolation, lifecycle and race tests, operational threat-model and classification rows | S1 |
| S3 | Signature extractor, semantic match, calibration, reuse capability, negative controls, labelled set with independent review | S2 |
| S4 | Offline comparison report (scripted/simulated, estimated cost) | S3 |
| S5 | Live benchmark | Not authorised; needs separate approval, after EVAL-2 live runs |
| S6 | Document-answer caching | Not authorised; needs separate approval and ADR |

## 12. Resolved design questions (2026-12-10)

1. **Route classification is preserved.** Reuse replaces SQL generation only. Skipping classification is a
   possible later optimisation that would need its own evaluation.
2. **Utility floor.** Held-out paraphrase recall of at least 0.50, as an initial experimental threshold. Zero
   incorrect reuses on held-out hard negatives stays mandatory.
3. **Context independence** is required at both insertion and lookup: the conversation context must be empty,
   and the question must pass the detector.
4. **Memory ceiling.** Derived from S1 measurements, using the method in section 7.3.
5. **Held-out pilot.** At least 60 hard negatives and 40 paraphrases. These are pilot minimums, not proof of
   reliability. Families are separated by split, and the set is expanded if coverage is short.
6. **Labelling.** Labels are reviewed independently by a blinded human second reviewer, with provenance,
   disagreements and adjudication recorded. Labels are never fabricated, and model-drafted cases are flagged.
