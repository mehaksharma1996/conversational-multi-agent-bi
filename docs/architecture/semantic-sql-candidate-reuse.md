# Semantic SQL candidate reuse (PERF-1 design specification)

Status: **design only (PERF-1 S0, #240)**, revised after architectural review (findings C1–C9). Nothing in this
document is implemented.

The decision record is [ADR 0026](../adr/0026-semantic-sql-candidate-reuse.md), which is **Proposed**. Until it is
accepted, [ADR 0019](../adr/0019-answer-cache-privacy.md) remains in force.

This design reuses **SQL candidates as untrusted proposals**. It is not answer caching. Three properties are kept
separate (ADR 0026, "Terminology"):

- **Security validation:** the statement passed the guard and execution limits.
- **Execution success:** the statement returned rows.
- **Semantic correctness:** the statement answers the question. No runtime mechanism establishes this.

## 1. Request path

The path runs through `apps/api/feature_routes.py::create_message` and `QuestionOrchestrator.answer`. Additions
are marked **[R]**.

**Steps 1–9 are unchanged.**

1. Capability `analysis:run`.
2. Tenant-scoped conversation lookup (404 if foreign).
3. Rate limit. A hit still spends it.
4. A pending approval in the conversation returns 409.
5. Question consent is checked.
6. Mapping confirmed.
7. Investigation eligibility.
8. Graph `route` node: model-based classification with its deterministic fallback. Reuse never influences it.
9. `prepare_sql`, which builds the prompt and the conversation context.

**Reuse steps.**

10. **[R1] Lookup.** This is a new node between `prepare_sql` and `generate_sql`. It runs only when the route is
    `sql`, never for `hybrid`.
    1. Check eligibility (section 2).
    2. Resolve the signature, the temporal resolution and the key.
    3. Look up within the partition.
    4. Record the epoch, workspace generation (creation timestamp), consent digest, dataset id and
       `mapping_version` as the *captured state*.

    On a miss, `generate_sql` runs. On a hit, the statement becomes `sql_candidate`, marked `reused`, and the
    graph goes to `validate_sql`.
11. `validate_sql` is unchanged: the read-query guard, with no exemption. Approval interrupts apply whenever the
    route requires them.
12. **[R2] Pre-execution check (reused candidates only).** The workspace, conversation and dataset records are
    re-read from the repository and compared with the captured state.
13. `execute_sql` is unchanged.
14. **[R3] Post-execution check (reused candidates only).** The same comparison as R2.
15. `finalize_sql` builds a deterministic answer from fresh rows.
16. **[R4] Pre-persistence check (reused candidates only).** The same comparison, immediately before
    `repository.add_message`.
17. **[R5] Insertion.** This happens only for a *generated* candidate that meets section 2. Insertion re-checks the
    epoch, the tombstone and the live workspace record.
18. Persistence, audit and response are unchanged. They add content-free provenance: a `reused` boolean and a
    closed outcome code.

### 1.1 What happens when a check fails

| Situation | Detected at | Behaviour |
|---|---|---|
| Guard rejects a reused candidate; state unchanged | `validate_sql` | Drop the hit. Run `generate_sql` after an R2-equivalent check confirms the captured context is current |
| Execution error on a reused candidate; state unchanged | `execute_sql` | Same as the row above. Never enter `correct_sql` from a hit |
| Workspace deleted or expired before or during execution | R2 / R3 / R4, or repository not-found | **Abort**, with the existing not-found semantics. No fallback to generation, and nothing persisted |
| Dataset replaced, mapping re-confirmed (the record is replaced in place, changing `mapping_version` and `stored_table`), or documents changed, between lookup and execution | R2 (epoch, `mapping_version`) | **Abort**, with a new, additive, retryable 409 `resource_changed_during_request`. No fallback, because the orchestrator holds the `stored_table` and memory captured at request start |
| Same change during execution | R3 | Discard the rows, then abort as in the row above |
| Consent withdrawn or changed before or during execution | R2 / R3 | Discard any rows. **Abort** with the existing consent error. Normal generation never runs |
| Authorization revoked during the request | Not observable | Identity and roles are resolved once per request, as on every existing route. Nothing beyond that is claimed |
| Invalidation after R4 but before the response is sent | Not detected | The response reflects reads made before the invalidation, which is the same window normal generation has today. **No atomic check, execute and persist guarantee is claimed** |
| Invalidation after R3 but before persistence | R4 | Abort as in the dataset-change row; nothing is persisted |
| Fallback would use stale request context | Prevented by design | Fallback to generation happens only after a successful R2-equivalent check. Any state change aborts the request instead |

The new 409 code is an additive OpenAPI change. It can only occur while reuse is enabled.

### 1.2 Compatibility with reuse off (requirement)

This is intended behaviour, not implemented or measured behaviour. With reuse off, no eligibility check,
embedding, lookup, store allocation or insertion runs. The model-call sequence, prompts and generated SQL are
unchanged, and `resource_changed_during_request` is never returned. Response bodies, persisted messages, audit
events and telemetry match the pre-PERF-1 behaviour, except for the documented additive provenance fields, which
take fixed values (`reused: false`, outcome `disabled`).

S2 must verify this with regression tests that compare reuse-off output to characterisation fixtures recorded
before the change. The offline evaluation baseline must stay unchanged. Until then, nothing is claimed to be
byte-identical.

## 2. Eligibility

### Lookup

All of these must hold:

- reuse is enabled and every activation gate for the mode is met;
- the route is `sql`;
- the mapping is confirmed;
- a principal exists (`IdentityContext.subject`, or the fixed local principal in local authentication mode);
- the SQL conversation context is **empty**;
- the standalone detector clears the question;
- the temporal resolver (section 4.3) resolves every temporal phrase, or the question has none;
- every key element is known.

### Insertion

All of these must hold:

- the route is `sql` and the status `complete`;
- the conversation context was empty during generation;
- the standalone detector cleared the question;
- the temporal phrases resolved;
- the first execution succeeded with no correction;
- the primary provider served the generation (not a fallback tier);
- the epoch was unchanged from start to end, and no tombstone exists;
- the live workspace record still exists;
- the value fits the size cap.

### Excluded

- investigations;
- the memory, `rag`, `hybrid` and `unsupported` routes;
- pending, rejected, failed, partial or corrected results;
- fallback-served results;
- any request whose conversation has context;
- unresolved temporal phrases;
- anything that cannot be revalidated;
- mutable or consequential actions.

v1 can hit only when the conversation has no prior SQL-relevant questions. That deliberately limits utility.

## 3. Store layout, exact-match digest and key

### 3.1 Partitions

The store is partitioned by `(tenant_id, workspace_id, principal_digest)`. A lookup enumerates only its own
partition, so a cross-partition lookup cannot be expressed. Within a partition, every compatibility-key field in
ADR 0026 must be equal, and so must the signature.

### 3.2 Exact-match digest (C3)

| Aspect | Rule |
|---|---|
| Value | `HMAC-SHA256(k_process, "v1" ‖ tenant_id ‖ workspace_id ‖ principal_digest ‖ normalise(question))`, with length-prefixed fields |
| Normalisation | Unicode NFKC; case folding; collapse runs of whitespace to one space; trim; strip **one** trailing `?`, `.` or `!`. Nothing else |
| Never removed or changed | Digits, decimal points, signs, `%`, currency symbols, units, negation words, stopwords, quotes, apostrophes, hyphens, temporal words, word order |
| Key lifecycle | A 256-bit key from `secrets.token_bytes` at process start. Held in memory only; never logged, persisted or exported. It is replaced on restart, which also empties the store. No rotation within a process is needed, because entries live for at most the TTL |
| Principal digest | `HMAC-SHA256(k_process, subject)`, under the same lifecycle |
| Collision handling | A digest match is necessary but not sufficient: the signature and the full key must also be equal. A 256-bit collision is not a practical concern, and a collision with a different signature or key is still a miss |
| Classification | C2: the digest is derived from the question, and anyone holding the key could test guesses against it |
| Semantic mode (S3) | The same digest is tried first. A semantic match additionally requires similarity at or above the frozen threshold. Signature and key equality are always required |

### 3.3 Entry contents

- the validated SQL;
- the digest;
- the signature, including the resolved temporal slots and the reference date;
- the embedding (384 float32 values, needed for semantic mode only);
- the write epoch;
- the expiry time;
- the accounted size in bytes.

The entry holds no question text, rows, answers, prompts or model text.

### 3.4 Bounds

The bounds are provisional:

- TTL of 15 minutes;
- 128 entries per workspace;
- a store byte ceiling (section 7.3);
- a value size cap.

Eviction is LRU within the workspace, then global LRU when the store reaches its ceiling.

## 4. Deterministic extraction (fails closed)

### 4.1 Standalone detector

The detector is necessary but not sufficient, because the empty-context rule also applies. A question fails the
detector if it contains any of:

- a pronoun or demonstrative that can refer back ("it", "that", "this", "those", "these", "them", "the same",
  "such");
- a continuation opener ("and for …", "what about …", "how about …", "also", "instead", "again", "too",
  "as well");
- a comparative with no stated base;
- an ordinal back-reference ("the second one", "above");
- a fragment with no metric or verb.

A detector error counts as a failure.

### 4.2 Constraint signature

The signature has these slots: temporal (4.3), numbers and comparators, negation and exclusion, aggregation and
ranking, metrics and dimensions resolved through the mapping, entities and values from the profile, currency and
units, and ordering and limits. A slot that cannot be resolved makes the request a miss. Synonym tables are
versioned and form part of the key.

### 4.3 Temporal resolution (C1)

Every temporal phrase resolves to this tuple:

```
(kind, granularity, anchor, offset, completeness, start, end, start_inclusive, end_inclusive,
 calendar, timezone, reference_date_utc)
```

| Phrase class | Resolution | v1 |
|---|---|---|
| Absolute calendar period: `2025`, `Q3 2025`, `March 2025` | `kind=absolute`, full period, `[start, end)` | Supported |
| Explicit dates on both ends: `from 2025-01-01 to 2025-03-31` | Bounds taken from the phrase. Inclusivity follows the marker as written (`to`, `through`, `until`, `between`). Each marker is a separate signature value | Supported; the markers are not interchangeable |
| `last month`, `previous quarter`, `last year` | `kind=relative`, `offset=-1`, `completeness=full`, reference date = UTC date at R1 | Supported |
| `month to date`, `MTD`, `year to date`, `YTD` | `offset=0`, `completeness=to_date`, `end = reference date (inclusive)` | Supported |
| `this month`, `this quarter`, `this year` | `completeness=unspecified`: it may mean the full period (including future-dated records) or the period to date | **Miss** |
| `today`, `yesterday` | Day granularity, relative | Supported |
| `last week`, `this week` | Week start not stated | **Miss** |
| `last 30 days`, `past 90 days` (rolling windows) | Whether today is included is ambiguous | **Miss** |
| `fiscal`, `FY`, `FQ`, `fiscal quarter` | No fiscal calendar is configured | **Miss** |
| Explicit timezone or time of day (`EST`, `9am`) | Not supported | **Miss** |
| `since X` with no end, `before X`, `recent`, `lately` | Unbounded or vague | **Miss** |
| Any unrecognised temporal word | — | **Miss** |

Calendar and timezone assumptions are fixed: Gregorian calendar, with stored timestamps treated as UTC wall time.
These assumptions form part of the resolver version.

Two questions share a temporal signature only if every element of the tuple is equal. "This month" and "month to
date" never match.

**Future-dated records.** Full-period and to-date resolutions differ, because future-dated rows fall inside a full
month but outside "to date".

**UTC boundaries.** Entries with a relative slot carry their `reference_date_utc`. They match only on the same UTC
date, and they expire at the next UTC midnight. The SQL itself may anchor to `date('now')` or to the data's
maximum date. Re-executing on the same UTC day with an unchanged epoch keeps either anchor consistent with the
original run.

## 5. Invalidation, epochs and tombstones (C4, C8)

### 5.1 Epochs

Each **active** workspace has one integer epoch. The epoch is bumped, and the workspace's entries are purged, under
the store lock, on:

- dataset upload or replacement;
- mapping confirmation;
- document changes;
- an index rebuild;
- consent changes.

The epoch record is removed when the workspace is deleted or expires. No workspace reset operation exists today. If
one is added, it must bump the epoch and purge, and this list must be updated.

### 5.2 Tombstones

- **Creation.** Deletion or expiry replaces the epoch record with a tombstone holding a timestamp.
- **Effect.** A tombstone refuses every insertion into that partition.
- **Lifetime.** A tombstone lives for `TOMBSTONE_TTL`. This must be at least the longest possible request
  duration: the request timeout plus the SQL deadline plus a margin. It is set from configuration and validated
  at startup.
- **Count.** Tombstones are capped by count. The oldest is dropped first.
- **After expiry.** Insertion (R5) also requires a successful live repository lookup of the workspace. A stale
  in-flight request therefore cannot recreate entries for a deleted workspace even after its tombstone ages out.

### 5.3 Workspace lifecycle assumption

- **Assumption.** Workspace ids (`ws_` plus `uuid4` hex, from `_resource_id`) are never reassigned. Deletion and
  expiry remove the record. Idempotent creation returns only a live workspace and never revives an expired or
  deleted id.
- **Not relied on alone.** Lifecycle correctness does not rest on how unlikely a UUID collision is. The captured
  state (step 10.4) and the compatibility key include the workspace generation, its creation timestamp. A request
  that started against one generation therefore cannot hit or insert into another generation with the same id.
- **Fail closed.** If the live repository lookup at R5 fails or errors, the entry is not stored.
- **Tests (S2):** deleted workspace ids; expired workspaces; replacement generations (workspace generation, and
  dataset replacement through `mapping_version` and `stored_table`); stale in-flight insertions; tombstone expiry
  and count-cap eviction; live repository lookup failure.

### 5.4 Races

| Race | Rule |
|---|---|
| Insertion after a mid-request invalidation | R5 compares the captured epoch, the tombstone and the live record. Any mismatch means the entry is not stored |
| Change between lookup and execution, during execution, or before persistence | R2, R3 and R4 abort (table 1.1). There is no stale fallback |
| Concurrent lookups | Reads happen under the lock, LRU updates are atomic, and partitions are disjoint |

## 6. Evaluation design (C2, C6, C7)

This extends `evals/v1/` and follows `docs/governance/evaluation.md`. The files below are proposed for S3, under
review.

| File | Purpose |
|---|---|
| `evals/v1/reuse/calibration.json` | Threshold selection, plus the safety-versus-utility curve |
| `evals/v1/reuse/frozen-config.json` | The threshold, embedding model, extractor, synonym and resolver versions, and the prompt fingerprints, with a digest. Frozen **before** the held-out run |
| `evals/v1/reuse/heldout.json` | Run once against the frozen configuration |
| `evals/v1/reuse/final-test.json` | Required only if held-out results influenced tuning. Untouched until the final run |
| `evals/v1/reuse/labels-provenance.json` | Authors, reviewers, blinding, disagreements, adjudication, model-drafted flags, limitations |
| `evals/v1/reuse/tuning-log.json` | Every change made after a held-out run, with its reason. An empty log means the held-out result is independent |
| `evals/v1/reuse/negative-controls.json` | The pre-registered category 3 cases, their expected errors and the exclusion rule, with a digest recorded before any evaluation run (6.4) |
| `thresholds.json` | A `sql_reuse` capability at a pass rate of 1.0, plus baseline entries |

### 6.1 Independence (C6)

- Curves and threshold selection use calibration data only.
- The frozen configuration's digest is recorded before the held-out run, and a test refuses a held-out report
  whose configuration digest differs.
- If held-out failures lead to any change, the tuning log records it, and the held-out result stops counting as
  independent. A fresh `final-test.json` that has never been viewed is then required for G5.
- Paraphrase families never cross splits, which a test enforces.
- Pairs within a family are correlated. Results are therefore reported at both pair level (Wilson) and family
  level (counts and cluster bootstrap), and pair-level intervals are stated to overstate precision.

### 6.2 Coverage matrix (pilot minimums, held out)

| Category | Hard negatives |
|---|---|
| Temporal (one case per row of 4.3, including this-month vs month-to-date and future-dated records) | 12 |
| Metric | 8 |
| Entity or filter value | 8 |
| Dimension or group-by | 6 |
| Aggregation | 6 |
| Top-N, limit or ordering | 6 |
| Negation or exclusion | 6 |
| Currency or unit | 4 |
| Comparator or threshold | 6 |
| **Total** | **≥ 60** (pilot minimum, not proof of reliability) |

There are at least 40 held-out paraphrases across at least 10 families. The set is expanded if any category is
thin.

### 6.3 Scenario suites (not counted in the pair sets)

- **Context:** a superficially standalone question asked in a conversation that has history gives a miss.
- **Isolation:** a different tenant, workspace or principal gives a miss.
- **Revision:** a changed dataset, mapping, documents, model, prompt or guard gives a miss.
- **Lifecycle:**
  - a deleted or expired workspace gives a miss, a purge and a refused insertion, including after the tombstone
    ages out;
  - each row of table 1.1 produces its specified outcome, including abort without fallback;
  - the section 5.3 cases: deleted ids, expired workspaces, replacement generations, stale in-flight insertions,
    tombstone expiry and eviction, and live lookup failure.
- **Reuse off:** the section 1.2 compatibility requirement, against pre-change characterisation fixtures.
- **Consent:** withdrawal before lookup, between lookup and execution, during execution, and before persistence.
- **Temporal:** each row of 4.3, crossing UTC midnight, and future-dated rows.
- **Injection, poisoning and semantic collision.**
- **Routing:** a request routed elsewhere triggers no lookup.

### 6.4 Error propagation (C2)

- **Slice.** Built in S2 and run in exact-match mode with scripted models; it needs no calibration or labels. S3
  reruns it in semantic mode. G3 requires it in both modes.
- **Setup.** A scripted model returns a first candidate that executes successfully but answers wrongly. Variants
  include SUM versus AVG, a dropped filter, the wrong period, the wrong grouping, and an off-by-one top-N.
  Equivalent questions follow.
- **Two kinds of scenario (ADR 0026 categories 3 and 4):**
  - **Seeded negative controls (category 3).** These are constructed so that reuse *must* propagate a known error.
    Their only purpose is to prove the measurement can see propagation. The evaluation must detect and report every
    expected error; one that goes undetected fails G3. They are excluded from the G8 workload.
  - **Realistic propagation scenarios (category 4).** These are error modes that plausibly occur in normal
    generation, recorded as such. They are evaluated and reported in full and separately, as material integrity
    evidence for the G7 decision. They are never treated as controls, and never dropped because they fail.
- **Pre-registration.** A manifest (`evals/v1/reuse/negative-controls.json`) lists the category 3 cases, the
  exclusion rule and the expected errors. It is recorded with a digest before any evaluation run, and a test refuses
  a report whose manifest digest differs. A case not listed there cannot be excluded.
- **Measures:**
  - the **propagation rate**: hits whose source candidate was incorrect, divided by all hits;
  - correctness with reuse on, with reuse off (independent generation per question), and against deterministic
    expected rows.
- **Reporting.** Results are reported per scenario. The report states that reuse cannot be more correct than the
  first generation, and that consistency is not correctness.
- **Required.** The suite must show propagation in every category 3 control. All negative-control results are
  reported, detected and undetected.

### 6.5 Gates and labels (C7)

- **Correctness degradation:** gate G8, section 6.6.

- **Safety:** zero incorrect reuses on held-out hard negatives.
- **Utility:** paraphrase recall of at least 0.50, an initial experimental threshold. A reject-everything store
  fails it. Zero observed failures is not zero risk: 0 failures in 60 cases still has a 95% Wilson upper bound of
  about 6%.
- **Negative controls:** the suite must fail against each of these variants:
  - similarity only;
  - no signature;
  - no temporal resolution;
  - no partition;
  - no epoch check on insertion;
  - no tombstone;
  - no R2, no R3, no R4;
  - stale fallback allowed;
  - a threshold of 0;
  - a store that ignores context.
- **Labelling protocol:**
  1. The author is recorded. Model-drafted cases carry `drafted_by_model: true`.
  2. Reviewer 1 labels.
  3. Reviewer 2 is a **human**, blinded to cache predictions and, where practical, to reviewer 1's labels.
  4. Disagreements and Cohen's kappa are reported with raw counts.
  5. Adjudication is a separate record.
  6. Limitations are recorded.
- **Activation gate G6.** Single-reviewer labels may support provisional experiments, and must be marked
  `provisional`. They **never** satisfy G6, the independent-review gate for activation. No human label is ever
  fabricated, and model output is never presented as independent review.

### 6.6 Correctness degradation rule (G8)

- **Workload.** The seeded, versioned section 7.1 workload: uniques, repeats, paraphrases and the hard negatives
  available in the mode. That means held-out hard negatives in semantic mode and the scenario hard negatives in
  exact-match mode. Only the pre-registered category 3 negative controls (6.4) are excluded, because reuse is
  expected to make them wrong. Ordinary or realistic cases are never excluded because they fail or lower
  correctness. Category 4 scenarios are reported separately as G7 evidence.
- **Method.** Each case runs twice on the same commit, fixtures and scripted model outputs: once with reuse off
  (independent generation per question) and once with reuse on (fixed order and a defined warm-up). Correctness
  means the result rows equal the deterministic expected rows. Rows are compared order-insensitively unless the
  question fixes an order or a top-N, with a stated numeric tolerance. Each case falls into one of four outcomes:
  correct to correct, correct to incorrect, incorrect to correct, or incorrect to incorrect. The reuse-on run
  records whether the case was served by a hit.
- **Blocking rules.** Activation is blocked if any of these holds:
  1. aggregate reuse-on correctness is below reuse-off;
  2. any case goes from correct to incorrect. If it was served by a hit, the cause is reuse. If it was not, the
     run is non-deterministic and invalid, which also blocks until it is explained;
  3. any evaluated hard negative is served by a reuse whose answer is incorrect.

  Each rule is checked separately, so aggregate gains never offset an individual regression.
- **Reporting.** Counts for each outcome, per category and per family, with Wilson and cluster-bootstrap intervals.
- **Limitations and uncertainty.** Scripted model outputs are not live model behaviour, and live non-determinism
  is not modelled. The workload is finite and synthetic, and real traffic eligibility is unknown. Zero observed
  regressions in N cases bounds the rate only statistically; for example, 0 in 60 still has a 95% Wilson upper
  bound of about 6%. Passing G8 is evidence for activation, never proof of zero production risk, and never evidence
  that error propagation is impossible.
- **G7 cannot override.** G7 is taken only after every other mandatory gate has passed. It may refuse activation on
  category 4 evidence, but it can never override a failed gate.

## 7. Benchmark protocol (C5)

### 7.1 Workload and states

- **Workload.** A seeded, versioned list of SQL-route conversations, each starting with an empty context. The mix
  of uniques, repeats, paraphrases and hard negatives is recorded.
- **Cold start.** A fresh process, embedder not loaded, empty store.
- **Warm state.** Embedder loaded, store populated by a defined warm-up.
- **Repeat-ratio sweep.** For example 0%, 10%, 25% and 50% of eligible questions being repeats or paraphrases.
- **Eligibility fraction.** The share of workload requests that pass section 2. Real traffic eligibility is
  unknown, and the report says so. No production traffic exists to measure it.

### 7.2 Quantities, each reported separately

| Quantity | How it is measured | Label |
|---|---|---|
| End-to-end latency, P50 and P95 | Measured directly per request with reuse off and on. It already includes embedding and lookup time, so nothing is subtracted or added | Scripted/simulated model latency |
| Overhead breakdown | Embedding time, lookup time, and R2/R3/R4 time, reported as components of the reuse-on latency, for explanation only | Measured offline |
| Model calls | Route classification (expected unchanged), SQL generation, correction | Exact counts |
| Embedding calls | Count | Exact counts |
| Tokens | Input and output tokens per query | Scripted counts |
| Estimated cost | Price table × tokens | **Estimated**; never presented as measured or live |
| Correctness | Against deterministic expected rows, reuse off vs on, including propagation scenarios | Deterministic |
| Memory | Section 7.3 | Measured offline |

There is no single "net saving" figure. Simulated latency and estimated cost are never presented as measured live
savings. A report states sample sizes, workload mix, hardware, commit, methodology, limitations and uncertainty
(bootstrap intervals).

### 7.3 Memory accounting (C4)

| Component | Method |
|---|---|
| Process RSS | OS counters before and after load, sampled during runs: `/proc/self/status` VmRSS on Linux, the process memory counters on Windows. No new dependency |
| Container memory | cgroup `memory.current` and `memory.peak` inside the API container, when run under Compose |
| Python heap | `tracemalloc` snapshots, to attribute allocations to the store |
| Native allocations | RSS minus the tracemalloc-attributed growth, reported as unattributed or native (numpy and torch buffers, tokenizer) |
| Embedder model | Load-time RSS delta. Reported separately, and attributed to reuse only when retrieval would not otherwise load it |
| Transient embeddings and candidates | Peak RSS during N = 1, 4 and 8 concurrent requests, minus the steady state |
| Store entries | Accounted bytes: vector, SQL, signature, key, digest, metadata |
| Indexes and partitions | Dictionary growth at 1, 10, 100 and 1,000 workspaces |
| Epochs and tombstones | Per-record size × the configured maximum counts |

**When each component is measured.**

- **S1, reuse off:** process RSS, container memory, the embedder load and transient request peaks. No store exists
  yet, so S1 is the reference baseline (G2a), not the source of the ceiling.
- **S2, exact-match mode:** store entries (SQL, digest, signature, key and metadata), partition and index growth,
  and epochs and tombstones.
- **S4, semantic mode:** the same, plus vectors, the semantic index and transient embeddings.

The **store byte ceiling** bounds accounted entry bytes. Before activation (G2b), it is set from the measurements for
the selected mode, so that the p99 entry size × 128 × the expected number of active workspaces, plus index and
tombstone overhead, fits a stated budget. The justification is recorded with the measurement inputs. **Total process memory is not bounded by the ceiling.** It is
reported separately, against the container limit, with its inputs and derivation recorded.

### 7.4 Live runs

Live runs (S5) are **not authorised**.

## 8. Observability (content-free)

| Attribute | Values |
|---|---|
| `reuse_outcome` | `hit`, `miss`, `rejected`, `ineligible`, `aborted` |
| `reuse_reason` | Closed codes: `context_present`, `not_standalone`, `temporal_unresolved`, `signature_uncertain`, `below_threshold`, `key_mismatch`, `epoch_changed`, `tombstoned`, `consent_changed`, `resource_changed`, `validation_failed`, `execution_failed` |
| `reuse_evictions`, `reuse_invalidations` | Counts, with a closed cause |
| `reuse_lookup_ms`, `reuse_entries`, `reuse_bytes` | Numbers |
| `reuse_avoided_model_calls` | Count |
| `reuse_estimated_savings_usd` | Labelled as an estimate |

Never emitted:

- questions, SQL, rows, answers, embeddings, signatures or digests;
- prompts or keys;
- similarity values;
- identifiers in the clear.

## 9. Design-time threat model (review before ADR acceptance)

Assets: SQL candidates, embeddings, signatures, digests and keys (all C2), and the integrity of answers built from
reused candidates.

| # | Threat | Controls (designed) | Residual risk | Verification |
|---|---|---|---|---|
| T1 | Cross-tenant or cross-workspace leakage | Partition by trusted identity and the stored conversation; no global lookup | Implementation bug | Isolation scenarios; "no partition" control |
| T2 | Cross-user leakage | Principal partition | Shared service accounts appear as one principal | Two-subject scenario |
| T3 | Authorization bypass | Per-request capability check before the graph; a hit carries no authority | Mid-request revocation is not observable (existing behaviour) | Role-change scenario |
| T4 | Consent bypass | Consent checked before the graph and at R2, R3 and R4; abort without fallback; purge on change | Results already returned remain | Withdrawal at each point |
| T5 | Routing manipulation | Reuse runs only after the graph chose `sql` | None from reuse | No lookup on other routes |
| T6 | Stale reuse | Re-execution; epoch at R1 to R5; tombstones; temporal reference date; TTL | Window after R4 (no atomicity) | Revision, race and temporal suites |
| T7 | Semantic collision | Exact signature, temporal tuple, frozen threshold, fail-closed extraction | Unseen constraint forms | Held-out hard negatives; coverage matrix |
| T8 | **Integrity: wrong-but-valid candidate replayed** (from an honest model error or a deliberately crafted question) | First-attempt success only; principal partition **bounds the blast radius**; TTL and caps bound duration; propagation measured; G8 blocks activation on any correctness regression | **Not eliminated.** A wrong candidate recurs for its owner until TTL, eviction or invalidation, and consistency may be mistaken for confirmation. No runtime semantic verification exists | Propagation suite (6.4); G8 comparison (6.6) |
| T9 | Prompt injection | Same guard and authorizer as generation | As for normal generation | Injection scenarios |
| T10 | Resource exhaustion | Entry cap, store ceiling, value cap, tombstone cap, LRU, TTL, rate limits | Process memory is not bounded by the store ceiling | Section 7.3 |
| T11 | Sensitive retention | C2 handling, memory only, purge, key held only in memory | Data persists until TTL or purge | Purge and export tests |
| T12 | Lifecycle races | R2, R3, R4 abort; tombstones plus live lookup on insertion (fail closed); workspace generation in the key | No atomic guarantee; window after R4 | Table 1.1 and section 5.3 scenarios |
| T13 | Telemetry leakage | Allowlisted closed attributes | None | Allowlist tests |
| T14 | Regression masking | Evaluations and EVAL-2 run with reuse off | None | Gate configuration test |
| T15 | Digest guessing | HMAC under a per-process key held only in memory | An attacker with process memory access already has the C2 data | Key-handling tests |

## 10. Data classification

SQL candidates, embeddings, signatures, digests and keys are **C2 Confidential**. They are kept in process memory
only and live for at most the TTL. They are deleted on workspace deletion or expiry and on consent or revision
change. The row is added to `docs/governance/data-classification.md` in S2.

## 11. Slices and activation

| Slice | Content | Gate |
|---|---|---|
| S0 | ADR 0026 (Proposed) and this specification | Review; ADR accepted (G1) |
| S1 | Baseline benchmark with reuse off, including process memory (7.3). No store exists yet | G1 |
| S2 | Store, digest, temporal resolver, epochs and tombstones, R1–R5, abort code, settings (off), activation-gate refusal, telemetry, scenario suites (including lifecycle 5.3), scripted propagation suite (6.4), G8 comparison (6.6), reuse-off compatibility tests (1.2), exact-match store memory (7.3), operational threat-model and classification rows | S1 |
| S3 | Signature extractor, semantic match, calibration, frozen configuration, held-out evaluation, propagation suite rerun in semantic mode, independently reviewed labels | S2 |
| S4 | Offline comparison report, including semantic-mode memory for the ceiling (7.3) | S3 |
| S5 | Live benchmark | Not authorised |
| S6 | Document-answer caching | Not authorised; needs a separate ADR |

Activation gates G1–G8 are listed in ADR 0026. Test-only use is not activation. Apart from G1, no slice waits on an
activation gate; the slices produce the evidence, and the gates are checked once, at activation.

## 12. Resolved decisions and review findings

- **2026-12-10 decisions:**
  - route classification is preserved;
  - the utility floor is 0.50;
  - context must be empty at both insertion and lookup;
  - the memory ceiling comes from S1 (corrected below, D2: S1 gives the baseline, S2 and S4 give the ceiling);
  - the pilot sizes are 60 hard negatives and 40 paraphrases;
  - labels need independent human review.
- **2026-12-10 review findings, resolved in this revision:**
  - C1 temporal semantics: 4.3;
  - C2 correctness and propagation: Terminology, 6.4, T8;
  - C3 exact-match digest: 3.2;
  - C4 memory and tombstones: 5.2, 7.3;
  - C5 benchmark: 7.1, 7.2;
  - C6 evaluation independence: 6.1;
  - C7 reviewer gate: 6.5, ADR gate G6;
  - C8 races: 1.1, 5.4;
  - C9 scope: ADR "Release policy and scope".
- **2026-12-10 consistency corrections:**
  - D1 propagation suite moved to S2, so exact-match mode can meet G3: 6.4, 11;
  - D2 S1 baseline (G2a) separated from the entry-measured ceiling (G2b, S2 or S4): 7.3, 11;
  - D3 correctness degradation gate G8: 6.6;
  - D4 workspace lifecycle assumption, generation in the key, required tests, and no reset operation: 5.1, 5.3;
  - D5 reuse-off compatibility stated as a requirement to verify, not a fact: 1.2;
  - G8 case categories: normal workload, hard negatives, seeded negative controls (pre-registered, the only
    exclusion) and realistic propagation (G7 evidence); G7 cannot override a failed gate: 6, 6.4, 6.6.
