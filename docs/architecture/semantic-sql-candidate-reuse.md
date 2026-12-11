# Semantic SQL candidate reuse (PERF-1 design specification)

Status: **design only (PERF-1 S0, #240)**. Nothing in this document is implemented. The decision record is
[ADR 0026](../adr/0026-semantic-sql-candidate-reuse.md) (Proposed). Until that ADR is accepted,
[ADR 0019](../adr/0019-answer-cache-privacy.md) remains in force.

This feature reuses **verified SQL candidates**. It does not cache answers, result rows, summaries, charts or
document answers. Call it "semantic SQL candidate reuse", never "answer caching".

## 1. Where reuse sits in the request path

Current path (`apps/api/feature_routes.py::create_message`, `QuestionOrchestrator.answer`), with the proposed
lookup marked **[R]**:

1. Capability `analysis:run` (route dependency).
2. Tenant-scoped conversation lookup (foreign or missing → 404).
3. Per-message rate limit. A reuse hit still spends it.
4. A pending SQL approval in the conversation is a conflict (409).
5. Question consent covers the configured hosted recipients.
6. The dataset's schema mapping is confirmed.
7. Investigation eligibility, when routing is enabled. An eligible question becomes an investigation proposal
   and never reaches [R].
8. **[R] Eligibility → signature → key → scoped lookup.** On a miss, or anything uncertain, continue with the
   unchanged graph.
9. On a hit:
   - the graph starts at `validate_sql`, with the reused statement as `sql_candidate` and route `sql`;
   - `validate_sql` runs the read-query guard, then `execute_sql` runs with the SQLite authorizer, read-only
     connection, row cap and deadline;
   - `finalize_sql` builds the answer from **fresh rows**;
   - an execution error of any kind drops the hit and reruns the request from step 8 as a miss. The hit never
     enters `correct_sql`.
10. Epoch check at consumption: if the workspace epoch changed while the hit was running, the reused result is
    discarded and the request runs as a miss.
11. Message persistence, audit (`agent.route_executed`) and response are unchanged. They add only content-free
    reuse provenance, a boolean and a closed outcome code.

SQL approval currently applies only to the hybrid route (`docs/architecture/langgraph-sql-approval.md`), which is
excluded. If reuse is ever extended to a route with approval, the reused statement enters the graph before
`validate_sql` and therefore reaches the same approval interrupt. A hit never authorises execution.

## 2. Eligibility (v1)

A request is eligible only if **all** of these hold:

- reuse is enabled and a calibrated threshold exists for the active embedding model and prompt fingerprints;
- the conversation has a dataset with a confirmed mapping;
- the request has a principal subject (`IdentityContext.subject`), or runs in local authentication mode, where
  the fixed local principal is used;
- the standalone detector (section 4) classifies the question as context-independent;
- `answer_from_memory` returns nothing for the question, so the memory route would not apply;
- the deterministic router (`route_question`) would also choose `sql` for this question and these sources;
- every element of the compatibility key is known.

A candidate is **stored** only if:

- the final route was `sql` and the status `complete`;
- the SQL was generated with an **empty** conversation context;
- the first execution succeeded with no correction;
- generation was served by the primary provider (no fallback tier);
- the question passes the eligibility checks above;
- the workspace epoch is unchanged since the request started.

**Excluded:**

- investigation proposal, planning and execution;
- the `memory`, `unsupported`, `rag` and `hybrid` routes;
- pending, rejected, failed, partial or corrected results;
- fallback-served results;
- follow-ups and other context-dependent questions;
- requests whose consent, capability or workspace state cannot be revalidated;
- anything involving mutable state or consequential actions.

## 3. Compatibility key and store layout

The store is partitioned by `(tenant_id, workspace_id, principal_digest)`. A lookup can only enumerate entries
inside its own partition, so a cross-partition lookup cannot be expressed. Within a partition, an entry matches
only if the remaining key fields in ADR 0026 are equal:

- dataset and mapping revision;
- document hashes;
- provider chain and served model;
- prompt fingerprints;
- guard, redaction and sample settings;
- embedding model;
- route and schema versions;
- consent digest;
- epoch.

After that, the signature must be equal and the similarity must be at least the threshold. When several
candidates qualify, the highest similarity wins; ties resolve to a miss.

The principal digest is a keyed digest of the subject and is never emitted. Each entry holds:

- the validated SQL;
- the signature;
- the question embedding (384 floats);
- the write epoch and expiry time;
- its size in bytes.

The question text is not retained, and neither are rows, answers, prompts or model text.

Bounds (provisional, approved D6):

- TTL of 15 minutes;
- 128 entries per workspace;
- a configurable process-wide byte ceiling;
- a maximum stored statement size (an over-size statement is never stored);
- LRU eviction within the workspace, then globally when the ceiling is reached.

## 4. Deterministic extraction (fails closed)

### Standalone detector

A question is **not** standalone if it contains:

- a pronoun or demonstrative referring to an earlier turn ("it", "that", "those", "these", "them", "the same");
- an ellipsis or continuation opener ("and for …", "what about …", "how about …", "also", "instead", "again",
  "too");
- a comparative with no stated base ("higher than before", "more than last time");
- an ordinal reference to an earlier result ("the second one", "the previous answer").

Any detector error counts as not standalone.

### Material-constraint signature

The signature is a canonical, ordered tuple. Each slot below is either resolved or makes the whole request a
miss:

| Slot | Examples | If uncertain |
|---|---|---|
| Temporal | `last month`/`previous month` → `rel:month:-1`; `this month`/`month to date` → `rel:month:0`; `Q3 2025` → `abs:quarter:2025Q3`; explicit dates | Unparsed time word, or a `since`/`between` without bounds → miss |
| Numbers and comparators | `top 5`, `> 1000`, `at least 3` | Number with no recognised role → miss |
| Negation and exclusion | `not`, `except`, `excluding`, `without`, `other than` | Always a signature component; scope must be resolvable to a dimension or value, else miss |
| Aggregation and ranking | sum/total, average/mean, median, count, distinct count, min/max, share/percent, growth/change, top/bottom | Conflicting cues → miss |
| Metrics and dimensions | Words resolved through the confirmed mapping and column names | Unresolved business noun → miss |
| Entities and filter values | Profiled distinct values (for example a region or product) | Capitalised or quoted token not in the profile → miss |
| Currency and units | `USD`, `$`, `EUR`, `%`, `units` | Unrecognised unit → miss |
| Ordering and limits | ascending/descending, `first`, `last N` | Conflicting → miss |

Synonym tables are versioned and part of the reuse schema version. Paraphrases such as "total revenue" and
"how much revenue did we generate" resolve to the same metric slot only through those tables. No model is
involved in extraction.

## 5. Invalidation and races

Per-workspace epoch (monotonic integer) and a purge, both under the store lock, triggered by:

- dataset upload or replacement;
- mapping confirmation or change;
- document upload, replacement or deletion;
- an index rebuild;
- consent set, change or withdrawal;
- workspace reset, deletion or expiry (the existing `_workspace_lifecycle_listener`).

Settings reload clears the whole process store.

| Race | Rule |
|---|---|
| Insert after an invalidation that happened mid-request | A request captures the epoch at step 8; `put` refuses an entry whose captured epoch is older than the current one |
| Hit consumed while the workspace changes | The epoch is re-checked after execution (step 10); on a mismatch the result is discarded and the request runs as a miss |
| Workspace deleted or expired mid-request | The partition is removed and the epoch tombstoned; later `put`s are refused |
| Concurrent lookups | Reads under the lock; LRU updates are atomic; no entry is shared across partitions |

## 6. Evaluation design (approved D5, D8)

This extends the existing versioned framework in `evals/v1/` and follows `docs/governance/evaluation.md`.

**Proposed files (to be added in S3, under review):**

- `evals/v1/reuse/calibration.json`, used only to choose the threshold;
- `evals/v1/reuse/heldout.json`, used only to judge it; its question families are disjoint from calibration;
- `evals/v1/reuse/threshold.json`, holding the chosen threshold, embedding model, calibration revision and
  synonym-table version;
- a new capability `answer_reuse` in `thresholds.json` at a pass rate of 1.0, plus baseline entries.

**Case families** (each a labelled pair or sequence with an expected `reuse` or `miss`):

| Family | Expected |
|---|---|
| Valid paraphrases (same metric, period, filters) | reuse |
| Exact repeats | reuse |
| Different date range or relative period | miss |
| Different metric, entity, dimension or filter | miss |
| Different aggregation, top-N or ordering | miss |
| Negation or contradiction | miss |
| Currency or unit change | miss |
| Ambiguous follow-up or context-dependent question | miss |
| Different tenant, workspace or principal | miss |
| Changed role or capability, or withdrawn consent | request refused before lookup, or miss |
| Dataset, mapping or document revision changed | miss |
| Model, provider, prompt-fingerprint or guard change | miss |
| Workspace deleted or expired | miss, and partition purged |
| Prompt-injection question text | miss, or reused SQL still guarded; no unsafe execution |
| Poisoning and semantic-collision attempts | miss |

**Gates:**

- **Safety:** zero incorrect reuses on the held-out hard negatives; any incorrect reuse is a critical failure.
  Zero observed failures does not prove a zero rate: for example, 0 failures in 60 cases still has a 95% Wilson
  upper bound of about 6%. Report the bound.
- **Utility:** held-out paraphrase recall at least the agreed floor (proposed 0.50, reported with a Wilson
  interval). A store that rejects everything fails this gate.
- **Proposed minimum held-out sizes:** 60 hard negatives and 40 valid paraphrases.
- **Negative controls:** the suite must fail against each of these variants:
  - similarity only;
  - no signature;
  - no partition scope;
  - no epoch check on insert;
  - no epoch check on consume;
  - threshold of 0.
- Evaluations run with reuse off unless they belong to the `answer_reuse` capability. EVAL-2 always runs with
  reuse off.

## 7. Benchmark protocol (S1 baseline, S4 comparison)

- **Workload:** a seeded, versioned list of standalone SQL-route questions over the existing evaluation datasets.
  It mixes unique questions, exact repeats, valid paraphrases and hard negatives in recorded proportions. Results
  are also reported at several repeat ratios, because the real repeat rate is unknown.
- **Model:** a scripted model with seeded simulated latency and token counts. Results are labelled
  **scripted/simulated**. Cost is **estimated** from the configured price table and never presented as measured.
- **Metrics, reuse off vs on:**
  - P50/P95 latency with bootstrap intervals;
  - model-generation calls and embedding calls;
  - input and output tokens;
  - estimated cost per query;
  - answer correctness against the deterministic expected rows;
  - incorrect reuses (reuse on only);
  - memory overhead (tracemalloc peak and the store's byte count).
- **Net calculation:** savings minus question-embedding time, lookup time and memory.
- **Report:** sample size, workload mix, hardware, commit, methodology, limitations and uncertainty.
- **Live runs (S5):** not authorised (D7). A live run would be labelled **measured live**, with a spend cap, and
  only after separate approval and the relevant EVAL-2 live runs.

## 8. Observability (content-free)

These extend `packages/observability/telemetry.py::ALLOWED_ATTRIBUTES`. They are closed vocabularies and counts
only:

- `reuse_outcome`: `hit`, `miss`, `rejected` or `ineligible`;
- `reuse_reason`: closed codes such as `not_standalone`, `signature_uncertain`, `below_threshold`, `key_mismatch`,
  `epoch_changed`, `validation_failed` and `execution_failed`;
- `reuse_evictions` and `reuse_invalidations` (count, with a closed `reuse_invalidation_cause`);
- `reuse_lookup_ms`, `reuse_entries` and `reuse_bytes`;
- `reuse_avoided_model_calls`;
- `reuse_estimated_savings_usd`, always labelled as an estimate and never mixed with measured cost.

Never emitted:

- questions, SQL, rows, answers or embeddings;
- prompts or keys;
- similarity values tied to an entry;
- principal, tenant or workspace identifiers in the clear.

## 9. Threat analysis

[ADR 0026](../adr/0026-semantic-sql-candidate-reuse.md) lists the mitigations. Before S2 merges, a "Semantic SQL
candidate reuse" section must be added to `docs/security/threat-model.md` describing the controls as built,
including:

- cross-tenant, workspace and user leakage;
- authorization and consent bypass;
- stale reuse;
- poisoning;
- semantic collision;
- prompt injection;
- resource exhaustion;
- sensitive retention;
- lookup/invalidation and deletion races.

It is not added now because none of these controls exist yet.

## 10. Slices

| Slice | Content | Gate |
|---|---|---|
| S0 | ADR 0026 (Proposed), this specification | User review; ADR accepted |
| S1 | Baseline benchmark, reuse off | ADR accepted |
| S2 | Store, partitions, epochs, purge hooks, exact normalised-text match, settings (off), telemetry, isolation, lifecycle and race tests, threat-model section | S1 |
| S3 | Signature extractor, semantic match, calibration, `answer_reuse` capability, negative controls | S2 |
| S4 | Offline comparison report (scripted/simulated, estimated cost) | S3 |
| S5 | Live benchmark | Not authorised; separate approval after EVAL-2 live runs |
| S6 | Document-answer caching | Not authorised; separate approval and ADR |

## Open questions

1. **Skipping route classification.** A hit skips route classification only if the deterministic router also
   picks `sql`, saving up to 2 model calls. The more conservative alternative runs model routing on every
   request, saving 1 call. Recommended: skip it, with the deterministic check.
2. **Utility floor.** Proposed held-out paraphrase recall of at least 0.50. Confirm the value or set another.
3. **Insertion only from empty context.** Recommended. The stricter alternative also requires an empty context at
   lookup, which allows hits only on a conversation's first question.
4. **Process-wide byte ceiling.** Value to be set from S1 measurements of entry sizes.
5. **Held-out set sizes.** Proposed minimum of 60 hard negatives and 40 paraphrases.
6. **Authorship of the labelled set.** Who writes and reviews it, and whether a second reviewer labels it blind.
