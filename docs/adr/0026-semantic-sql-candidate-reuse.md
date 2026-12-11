# ADR 0026: Opt-in semantic reuse of SQL candidates (successor to ADR 0019, in part)

- Status: Proposed
- Date: 2026-12-10 (revised 2026-12-10 after architectural review: findings C1–C9; consistency corrections
  D1–D5 and the G8 case-category clarification the same day)
- Issue: [#240](https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/240) (PERF-1, slice S0, design only)
- Would supersede in part: [ADR 0019](0019-answer-cache-privacy.md), only once this ADR is Accepted (see "Supersession")
- Related: [ADR 0007](0007-observability-privacy.md), [ADR 0008](0008-ai-evaluation-policy.md),
  [ADR 0016](0016-hybrid-retrieval.md), [ADR 0017](0017-model-providers-and-fallback.md),
  [ADR 0020](0020-in-process-execution-and-job-contract.md), [ADR 0022](0022-durable-workspace-metadata.md),
  [ADR 0024](0024-multi-agent-investigation.md)
- Design specification and threat model: [semantic SQL candidate reuse](../architecture/semantic-sql-candidate-reuse.md)

## Terminology

This ADR is about **semantic SQL candidate reuse**. A SQL statement generated earlier for an equivalent question
is offered again as an *untrusted proposal*, then validated and executed again. Three properties are kept
separate throughout:

| Property | What establishes it | What it does **not** establish |
|---|---|---|
| **Security validation** | The read-query guard, the SQLite authorizer, the read-only connection, the row cap and the deadline | That the statement answers the question |
| **Execution success** | The statement ran and returned rows | That the rows are the right ones |
| **Semantic correctness** | Comparison with deterministic expected results, which exist only in evaluation | — |

No runtime mechanism verifies semantic correctness. A stored candidate is therefore described as
*security-validated and successfully executed*, never as *verified* or *correct*.

This is **not** semantic answer caching. No result rows, analytical answers, summaries, charts or document answers
are stored or replayed. Documentation, release notes and recruiter-facing material must keep the two terms
distinct, must not call this feature an answer cache, and must not claim savings or correctness beyond what has
been measured.

## Context

### ADR 0019 (Accepted 2026-10-06)

ADR 0019 decided not to build an application answer cache, rejected semantic caching "outright", and requires a
new ADR to supersede it before any such cache. Its reasons still hold:

1. Cached values reproduce user content (rows, SQL that names user columns and values, excerpts).
2. Invalidation is hard, and a mistake is unsafe because a stale or wrongly scoped result looks authoritative.
3. Isolation and deletion are hard (tenant and workspace scope, purge, several replicas).
4. The benefit is small and speculative: no repeated-question rate or provider cost has been measured, and a
   cache could hide regressions from the evaluation harness.

ADR 0019's "Revisit when" evidence, a measured repeat rate or a provider cost, **still does not exist**. This ADR
therefore proposes an **optional, disabled-by-default measured experiment**, not a default-on feature.

### Why reconsider now

PERF-1 (Iteration 2, P2) asks whether redundant model calls in the bounded conversational workflow can be avoided
safely. Since ADR 0019, the platform has gained:

- per-question usage collection with estimated cost;
- prompt fingerprints;
- allowlisted cache counters;
- a workspace lifecycle listener that purges process-local state;
- dataset `mapping_version` and document `document_hashes` revision markers;
- consent withdrawal (ADR 0022);
- a deterministic evaluation gate.

Narrowing the reused object from *the answer* to a *SQL candidate that is validated and executed again* removes
the stale-row part of ADR 0019's objections.

It does **not** remove the integrity concern: a candidate that executes successfully but answers the wrong
question is replayed for every equivalent question while it lives. This ADR treats that as a first-class risk
(decision 13).

### What can be saved

The `sql` route calls the model for route classification, for SQL generation, and at most once for correction.
Route classification **always runs** under this ADR. A hit replaces only the SQL-generation call, so it saves **at
most one model call** per eligible question. It adds one local question embedding and a lookup. Whether there is
any net latency, memory or cost benefit is unknown until S1/S4 measure it.

## Decision (proposed)

1. **Optional, off by default.** A setting enables reuse; the default is off. `LOCAL_ONLY_MODE` never turns it
   on. Runtime activation is allowed only after every activation gate below is met. Making reuse the default
   needs a separate, evidence-backed decision.
2. **Stored object.** Each entry holds:
   - one SQL candidate that passed the read-query guard and executed successfully on its first attempt;
   - its exact-match digest;
   - its constraint signature;
   - its question embedding;
   - its compatibility key.

   Result rows, answers, summaries, prompts, model text and question text are never stored.
3. **Routing is untouched.** Investigation eligibility and the existing route classification run exactly as
   today. Reuse is consulted only after the graph has chosen `sql`, where SQL generation would start. It can never
   redirect memory, `rag`, `hybrid`, `unsupported` or investigation requests, and it never influences routing.
   Skipping route classification is out of scope.
4. **Scope.** Only `POST /api/v1/conversations/{conversation_id}/messages`, and only on the `sql` route. Each
   entry belongs to one principal within one tenant and workspace. There is no cross-user reuse.
5. **A hit is an untrusted proposal, never an authorization.** A reused candidate enters the graph exactly where
   a newly generated one would. It passes the same guard, authorizer, execution limits, and any applicable
   approval interrupt. It never enters the correction loop.
6. **Revalidation through execution, and no stale fallback.** The reused path checks state at three points:
   immediately before execution (R2), immediately after execution (R3), and immediately before persistence (R4).
   - **Workspace state changed** (deleted, expired, consent changed or withdrawn, dataset, mapping, documents or
     epoch changed): the request **aborts** with an error. It does not fall back to normal generation, because
     that would run on request context captured before the change. A deleted or expired workspace returns the
     existing not-found semantics. Withdrawn consent returns the existing consent error. Any other change returns
     a new, additive, retryable conflict code: `resource_changed_during_request`.
   - **Reuse-internal failure** (guard rejection, execution error) with state unchanged: the reused candidate is
     dropped and normal generation runs. It runs only after an R2-equivalent check confirms that the captured
     request context is still current.
   - **Authorization** (identity and roles) is resolved once per request, as on every route today. Revocation
     during a request is not observable in the current architecture, and this ADR claims nothing beyond the
     existing behaviour.
   - **No atomicity.** The architecture does not make "check, execute, persist" atomic. An invalidation after R4
     can still race with the response, exactly as with normal generation today. The specification documents
     each window, and the ADR claims no atomic guarantee.
7. **Equivalence needs every one of the following:**
   - an exact-match digest hit (S2) or cosine similarity at or above a threshold calibrated and frozen on
     calibration data (S3);
   - **exact equality** of a deterministic material-constraint signature;
   - **exact equality** of the full compatibility key.

   Anything unrecognised, missing or ambiguous is a miss. Similarity alone never establishes equivalence.
8. **Context independence at insertion and lookup.** The SQL conversation context (`_sql_conversation_context`)
   must be empty at both insertion and lookup, and the question must pass a conservative standalone detector.
   Hits are therefore possible only when the conversation has no prior questions that SQL generation would read.
9. **Temporal semantics.** Temporal slots are resolved to effective boundaries:
   - start and end;
   - inclusivity;
   - completeness (full period versus period-to-date);
   - granularity;
   - calendar and timezone assumptions;
   - for relative expressions, the UTC reference date.

   "This month" (completeness ambiguous) and "month to date" (explicitly to-date) **do not** share a signature.
   Fiscal periods, week-based periods with an unstated week start, rolling windows, explicit timezones, and any
   phrase whose boundaries or inclusivity cannot be resolved are a **miss** in v1. Entries with a relative slot
   match only on the same UTC reference date, and they expire at the next UTC day boundary.
10. **Exact-match representation.** Question text is never stored. The exact-match key is an HMAC-SHA256, under
    a per-process random key, of the partition scope and a conservatively normalised question text. Normalisation
    never removes digits, signs, currency or unit symbols, negation, stopwords, quotes or temporal words. The
    specification defines the rules, the key lifecycle, collision handling and classification.
11. **Storage and bounds.** Entries live in process memory only, with LRU eviction, entries per workspace, a store
    byte ceiling and a TTL. The **store byte ceiling** limits accounted entry bytes only. Total process memory
    (RSS and container memory) is measured and reported separately; the ceiling does not bound it. Workspace
    epochs and deletion tombstones have bounded lifecycles. Nothing is persisted, serialised, exported, logged,
    traced, audited, or included in workspace exports. No Redis, no distributed cache, no new dependency.
12. **Sensitivity.** SQL candidates, question embeddings, signatures, exact-match digests and compatibility keys
    are **C2 Confidential** (`docs/governance/data-classification.md`). They are kept in memory only, purged with
    the workspace, and never emitted.
13. **Integrity and error propagation.** A wrong-but-valid candidate is replayed for every matching question in
    its partition until TTL, eviction or invalidation. Reuse can make an error consistent, and consistency can be
    mistaken for confirmation. Controls:
    - candidates are stored only after first-attempt success;
    - the principal partition bounds the blast radius;
    - TTL and entry caps bound how long an error persists;
    - evaluation measures propagation directly (see "Evaluation").

    No runtime semantic verification is claimed.
14. **Deterministic security.** Scope, consent, capability, eligibility, extraction, key comparison and
    revalidation are deterministic code. No model decides whether a candidate may be reused or whether a user is
    authorised.
15. **Evaluation independence.** The offline gate and EVAL-2 always run with reuse off. Reuse is evaluated by its
    own versioned capability, `sql_reuse`.
16. **Compatibility with reuse off (a requirement, not a measured fact).** Nothing is implemented yet, so this is
    the *intended* behaviour, which S2 must demonstrate with regression tests. With reuse off:
    - no eligibility check, embedding, lookup, store allocation or insertion runs;
    - the model-call sequence, prompts and generated SQL are unchanged;
    - `resource_changed_during_request` is never returned;
    - response bodies, persisted messages, audit events and telemetry match the pre-PERF-1 behaviour, except for
      the documented additive provenance fields, which take fixed values (`reused: false`, outcome `disabled`).

    The OpenAPI schema itself changes additively whatever the setting. No claim of byte-identical behaviour is
    made until the S2 regression tests and an unchanged offline evaluation baseline show it.

### Compatibility key

All of these must match exactly:

- tenant id, workspace id, workspace generation (creation timestamp) and principal subject digest;
- dataset id, `mapping_version` and stored-table identity;
- the conversation's document-collection id and sorted `document_hashes`;
- the configured provider chain and model ids, and the provider and model that actually served generation (a
  candidate served by a fallback tier is never stored);
- prompt fingerprints for route classification, SQL generation and SQL correction;
- SQL guard, redaction and sample-value settings;
- the embedding model;
- the route version, the reuse schema version, the extractor and synonym-table version, and the
  temporal-resolver version;
- the consent-recipient digest;
- the workspace epoch;
- for relative temporal slots, the UTC reference date.

### Invalidation

The workspace epoch is bumped, and that workspace's entries are purged, on:

- dataset upload or replacement;
- mapping confirmation or change;
- document upload, replacement or deletion;
- an index rebuild;
- consent acceptance, change or withdrawal;
- workspace deletion or expiry.

No workspace reset operation exists today. If one is added, it must bump the epoch and purge, and this list must be
updated.

Deletion and expiry also leave a bounded **tombstone**. Its insertion check is backed by a live repository lookup,
so a stale in-flight request cannot recreate entries for a deleted workspace even after the tombstone ages out.

**Workspace lifecycle assumption.** Workspace ids are minted as `ws_` plus a random `uuid4` hex value and are never
reassigned. Deletion and expiry remove the record, and idempotent creation returns only a *live* workspace; it never
revives an expired or deleted id. The design treats non-reuse as an invariant that S2 tests, not as a consequence
of how unlikely a UUID collision is. Correctness does not rest on it alone: the captured state and the
compatibility key also carry the workspace's creation timestamp (its *generation*), so a request that started
against one generation can neither hit nor insert into another generation with the same id. S2 must test:

- deleted workspace ids;
- expired workspaces;
- replacement generations (workspace generation, and dataset replacement through `mapping_version` and
  `stored_table`);
- stale in-flight insertions;
- tombstone expiry and eviction under the count cap;
- live repository lookup failure, which refuses insertion (fail closed).

A settings reload clears the store. Roles are re-evaluated on every request. Entries expire after the TTL, which
never exceeds workspace retention.

### Provisional limits (not validated)

| Setting | Provisional value |
|---|---|
| TTL | 15 minutes |
| Entries per workspace | 128 |
| Store byte ceiling | Explicit and configurable. Set before activation from measured entry, index and store overhead: S2 for exact-match mode, S4 for semantic mode. The S1 reuse-off baseline is the process reference (specification section 7.3) |
| Similarity threshold | None until calibrated and frozen. Semantic mode cannot be enabled without one |

These are conservative engineering defaults, not production-validated settings.

## Activation gates

Every gate must be met, and recorded, before reuse can be enabled outside tests:

| Gate | Exact-match mode (S2) | Semantic mode (S3) |
|---|---|---|
| G1 ADR 0026 accepted | Required | Required |
| G2a S1 reuse-off process memory and latency baseline measured | Required | Required |
| G2b Store byte ceiling set and justified from measured entry, index and store overhead | Required (S2 measurements) | Required (S4 measurements, including vectors and indexes) |
| G3 `sql_reuse` capability passing in the baseline, covering scenario, isolation, lifecycle, race, temporal and propagation cases | Required (propagation suite from S2) | Required (propagation suite rerun in semantic mode) |
| G4 Threshold frozen on calibration data before the held-out run | n/a | Required |
| G5 Held-out evaluation: zero incorrect reuses on hard negatives; paraphrase recall ≥ 0.50 | n/a (scenario cases only) | Required |
| G6 **Labels reviewed independently** (a blinded human second reviewer). Single-reviewer labels support provisional experiments only, and **never** satisfy this gate | Required for any labelled set it uses | Required |
| G7 Explicit owner approval to activate, recorded with the evidence | Required | Required |
| G8 **No correctness degradation** (rule below) | Required | Required |

**G8, the correctness degradation rule.** Activation is blocked if any of these holds on the defined evaluation
workload:

1. aggregate correctness with reuse on is lower than the reuse-off baseline;
2. any case that is correct with reuse off becomes incorrect with reuse on because of reuse;
3. any evaluated hard negative results in an incorrect reuse (held-out hard negatives in semantic mode; the
   scenario hard negatives in exact-match mode, where no held-out set exists).

Each rule is checked on its own, so an aggregate improvement can never offset an individual regression. The
comparison method, workload, limitations and uncertainty are in specification section 6.6.

**Four case categories.** Evaluation cases fall into exactly one of these:

| Category | Requirement | Role |
|---|---|---|
| 1. Normal correctness workload | No aggregate degradation, and no individual correct-to-incorrect regression caused by reuse (rules 1 and 2) | G8 |
| 2. Hard negatives | Zero incorrect reuses (rule 3; held-out in semantic mode) | G8, and G5 in semantic mode |
| 3. Deliberately seeded propagation negative controls | The evaluation must **detect and report** every expected seeded error. A control that goes undetected fails G3, because the measurement is then not sensitive enough | Measurement sensitivity; excluded from the G8 workload |
| 4. Realistic error-propagation scenarios | Evaluated and reported separately, in full | Material integrity evidence for the G7 decision |

Only category 3 may be excluded from the G8 workload, because its purpose is to prove that the measurement can see
propagation. The category 3 cases and the exclusion rule are fixed in a manifest, recorded with a digest, before the
evaluation runs. No other case is ever excluded because it fails or lowers correctness. Every negative-control
result is reported.

G7 is a decision taken *after* every other mandatory gate has passed. It can refuse activation on the category 4
evidence, but it can never override a failed mandatory gate. Passing G8 on finite cases is evidence, never proof
of zero production risk, and it is never evidence that error propagation cannot happen.

Gates govern **activation only**. Apart from G1, which S1 needs before it starts, no slice waits on an activation
gate, so implementation and gates cannot depend on each other in a cycle. The slices produce the measurements; the
gates are checked once, at activation.

**Test-only use** (constructing the store directly in tests, or test settings) is allowed from S2 onwards and is
not activation. The runtime setting refuses to start when a required gate's evidence is missing. S2 can test,
without calibration:

- isolation;
- lifecycle, purge and tombstones;
- R2/R3/R4 races and abort behaviour;
- the workspace lifecycle cases listed under "Invalidation";
- temporal rules;
- digest normalisation and collisions;
- the fact that exact-match misses on any key or signature difference;
- the scripted error-propagation suite and the G8 comparison, which need scripted models but no calibration;
- the compatibility requirement with reuse off (decision 16).

## Evaluation

- **Data.** Labelled cases, negative controls, the threshold record, fingerprints and the baseline live in
  `evals/v1/` and follow `docs/governance/evaluation.md`.
- **Calibration split.** It produces the threshold-selection and safety-versus-utility curves. The threshold and
  every configuration element that affects matching are **frozen** (recorded with a digest) before the held-out
  split is run.
- **Held-out split.** It is run once. If held-out failures influence later tuning, that fact is recorded, and a
  **fresh, untouched test set** is required for the final independent evaluation.
- **No family leakage.** Paraphrase families never cross splits, and a test enforces this.
- **Dependence.** Pair-level intervals overstate precision when cases share a family. Family-level counts and
  cluster-bootstrap intervals are reported, and the dependence is stated as a limitation.
- **Safety gate.** Zero incorrect reuses on held-out hard negatives.
- **Utility gate.** Held-out paraphrase recall of at least 0.50, an initial experimental threshold.
- **Zero is not zero risk.** For example, 0 failures in 60 cases still has a 95% Wilson upper bound of about 6%.
  Pilot sizes (60 hard negatives, 40 paraphrases) are minimums, not proof of reliability.
- **Error propagation (C2).** Scripted scenarios make a first-generated candidate run successfully but answer
  wrongly (for example AVG instead of SUM, a dropped filter, the wrong period). They are split into seeded negative
  controls (category 3) and realistic propagation scenarios (category 4). The suite is built in S2 and runs in
  exact-match mode; S3 reruns it in semantic mode. Reported measures:
  - the propagation rate;
  - correctness with reuse on, with reuse off, and against deterministic expected results.
- **Correctness degradation (G8).** A paired, per-case comparison of reuse off and reuse on, on the same seeded
  workload, with the three blocking rules above (specification section 6.6).
- **Labels.** Labels are reviewed independently. Provenance, disagreements, adjudication and model-drafted-case
  disclosures are kept. No human label is fabricated.
- **Negative controls** must each make the suite fail.
- **Deterministic checks.** No LLM judgment is used for authorization, equivalence or isolation.

## Benchmarking

Latency, memory, token usage and estimated monetary cost are reported **as separate quantities**, never folded into
one "net saving". End-to-end latency is measured directly, so it already includes embedding and lookup overhead.
Those components are broken out for explanation only, never subtracted or counted twice.

Each benchmark run covers:

- cold-start and warm-state results;
- a repeat-ratio sensitivity sweep;
- the fraction of workload requests eligible for reuse.

Simulated latency and estimated cost are labelled as such and never presented as measured live savings. **No
live-model benchmark or spend is authorised.**

## Threat model

The design-time threat model is in the specification (section 9) and must be reviewed before acceptance. The
operational threat model (`docs/security/threat-model.md`) is updated in S2, when the controls exist.

## Reuse stays disabled when

- the setting is off (the default);
- any activation gate for the selected mode is unmet;
- more than one API replica serves traffic without session affinity (an operator rule);
- any part of the compatibility key is unknown.

## Release policy and scope

PERF-1 is an optional, disabled-by-default experiment.

- DEP-1, its activation decision and every release gate are unchanged. PERF-1 is a prerequisite for none of them.
- Out of scope:
  - Redis, distributed caching, or any shared store;
  - document-answer caching;
  - skipping route classification;
  - result or answer caching;
  - unrelated features.

## Supersession

ADR 0019 stays Accepted and unchanged while this ADR is Proposed. On acceptance:

- ADR 0019's status line becomes "Superseded in part by ADR 0026 (SQL candidate reuse only)". Its text is
  unchanged.
- Only two parts are superseded, and only for SQL candidates under these rules:
  - the rejection of semantic matching;
  - the "exact-match keys only" requirement.
- Everything else in ADR 0019 still applies, including the refusal to cache answers, rows or document answers.

## Consequences

- If accepted, S2 adds:
  - the reuse store, settings and activation-gate checks;
  - epochs, tombstones and purge hooks;
  - the R2/R3/R4 checks and the abort code;
  - the exact-match digest and the temporal resolver;
  - the scripted error-propagation suite, the G8 comparison and the reuse-off compatibility tests;
  - store-entry memory measurements for the exact-match ceiling;
  - telemetry;
  - operational threat-model and classification rows;
  - an additive OpenAPI error code.
- S3 adds semantic matching and calibration, and reruns the propagation suite in semantic mode. S4 measures
  semantic-mode memory for its ceiling.
- The benefit is capped at one model call per hit, and only for questions without prior context. Correctness can
  be no better than the first generation, and an error can propagate. If S4 shows no net benefit, or measurable
  propagation harm, the outcome is to keep reuse off or remove it.
