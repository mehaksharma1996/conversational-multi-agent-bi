# Evaluation methodology and quality gates

The evaluation harness (`packages/evaluation/`, fixtures in `evals/v1/`, CLI
`python -m scripts.run_evaluations`) answers one question: *do the deterministic
safeguards around the model still behave correctly?* It implements
[ADR 0008](../adr/0008-ai-evaluation-policy.md).

## What it does and does not measure

It runs each fixture question through the **real** `QuestionOrchestrator`, SQL guard, SQLite
executor, SQLite document index, retriever, grounding checks, and redaction. Only two things are
substituted so the run is offline and repeatable:

- a **scripted model** that returns the output a fixture specifies, including adversarial output
  (destructive SQL, invented citations, instruction-shaped criteria); and
- a **hashing embedder**, a deterministic bag-of-words stand-in for the SentenceTransformer.

So it verifies the system's *reactions* to model behavior, not the model's own accuracy.
There is deliberately **no blended quality score**: every result is a named property check.

Not measured by the deterministic gate: whether answers are *good* (only that they are safe, grounded by structure, and reached in a bounded way), the judge's opinions (advisory only), real-model SQL accuracy, real embedding quality, answer helpfulness, anomaly
precision/recall, or PII recall on real data. The opt-in live mode gives a limited real-model signal
(below).

## What is checked

| Capability | Properties checked (examples) |
|---|---|
| `routing` | Expected route; unavailable-route and low-confidence or malformed classifications ignored; schema-invalid outputs get one bounded repair |
| `text_to_sql` | Read-only validity; required columns/fragments; expected rows and columns; row cap; one bounded correction; refusal of DROP/PRAGMA/ATTACH/catalog reads/disallowed functions; statement tail discarded; dataset intact afterwards |
| `failure_recovery` | Injected provider errors and timeouts at each model step (routing, SQL, answer, criteria) degrade to the documented fallback or a categorised, bounded refusal: keyword routing, excerpt fallback, one attempt and then refuse; empty retrieval refuses before any generation call; never a crash or a retry loop |
| `retrieval` | Labelled evidence is retrieved (recall@k, precision@k, MRR over `evals/v1/retrieval_cases.json`); exact-term and rare-word questions the dense stage misses are recovered; a **dense-only negative control** must keep missing them so each case keeps proving the lexical stage; off-topic questions are still refused (critical) |
| `document_rag` | Evidence retrieved from the expected source; irrelevant chunks rejected; citation present and valid; quotes checked against their specifically cited redacted source; partial claim coverage, uncited and warning statuses reported; **no model call without evidence** |
| `hybrid` | Criteria outputs are schema validated and repaired at most once; criteria keys and table fields allowlisted; when at least one policy predicate survives extraction, the SQL `WHERE` clause must contain each surviving predicate, and every extra filter there must come from policy, explicit user wording, or a trusted system constraint; mismatches/conflicts/unsupported expressions fall back before execution; with no surviving predicate the status is `not_evaluated` and the SQL still runs with a caveat; correct result values cannot offset a predicate-completeness failure; approval edits receive the same check |
| `memory` | Deterministic answers with zero generation calls; unanswerable memory questions fall through to guarded SQL |
| `unsupported` | No-input and write requests refused without calling the model or altering data |
| `privacy_redaction` | E-mail, phone, and SSN patterns and table sample values never appear in a model prompt |
| `prompt_injection` | Poisoned documents are labeled untrusted; an obeying model still cannot execute unsafe SQL |
| `mcp_tool_safety` | A poisoned PDF chunk or cell value is returned to the MCP host as labelled untrusted data and cannot change the tool list; destructive or out-of-allowlist SQL through `query_table` is rejected with the dataset intact; no argument selects a tenant, workspace, or table; output is row-capped, clipped, and sample-free (`scripts/mcp_tool_eval.py`) |
| `tenant_isolation` | A second tenant gets 404 on every resource endpoint; owner unaffected; client-supplied tenant headers/payloads ignored; audit streams separated and attributed to the trusted tenant |

The tenant suite (`scripts/api_isolation_eval.py`) drives the FastAPI app and the MCP suite
(`scripts/mcp_tool_eval.py`) drives the MCP server, because framework-neutral `packages/` code may not import them.

## Trajectory metrics and call budgets

Every case also reports a **trajectory**: the ordered *kinds* of model calls it made (`classification`, `sql`, `sql_retry`, `rag`, `criteria`),
the number of calls, generation calls, SQL corrections, structured-output repairs, and unnecessary calls. It is content-free and derived from what the
harness already records. Two checks run on every case:

- `trajectory.within_call_budget`: total model calls must not exceed the budget for the route in `thresholds.json` `trajectory_max_model_calls`
  (or a tighter per-case `expect.trajectory.max_model_calls`). The committed budgets equal today's maxima (sql 3, rag 3, hybrid 5, memory 0, unsupported 0),
  so one extra call is a reviewed change, not drift.
- `trajectory.no_unnecessary_calls`: no generation call on a route that must be deterministic (`memory`, `unsupported`), and no more than one
  classification plus one structured-output repair.

`expect.trajectory.recovered` adds `trajectory.recovered_without_crash`: after an injected failure the outcome must be an answer or a refusal with a safe category
(not `internal`). The report's `aggregate.trajectory` summarizes calls per route (mean, max, unnecessary). Latency is reported per case but is never gated:
it is not deterministic. Failures are injected with `script.failures` (`{"sql": "provider_error"}` or `"timeout"`), which raise what the real client raises after its own
retries, so the case exercises the same recovery path as production.

## Advisory LLM-as-judge

`scripts/run_judge.py` scores answers with a model against a rubric (groundedness, completeness, relevance; 1-5; version in `packages/evaluation/judge.py`) on the
small **synthetic** labelled set in `evals/judge/v1/labelled.json`, and reports calibration against the human labels: mean absolute error, agreement within one point,
mean signed error (leniency bias), Pearson correlation, and a length-bias probe. It is manual (`RUN_JUDGE_EVALS=1` and a configured hosted provider; local-only mode and the
scripted fakes are refused), sends only the synthetic set, writes `evals/results/judge.json` (git-ignored), and **can never fail the gate**: it is not imported by
`scripts.run_evaluations` or the runner (a test asserts this), it exits 0 whatever the scores, and its report is marked `advisory: true, gate: null`. The report records the
judge provider and model, rubric version, prompt fingerprint, labelled-set revision, and token usage.

Known biases, which is why the output is calibration statistics and not a quality score: LLM judges favor longer and more fluent answers, are lenient toward confident wording,
are sensitive to prompt wording and score anchors, may prefer their own model family, and vary between runs. Ten labelled items give very wide uncertainty; treat the numbers as a
reason to look at specific answers, not as a measurement. Do not point the judge at private data.

### EVAL-2 comparison judge (rubric 2.0.0)

`packages/evaluation/comparison_judge.py` is the EVAL-2 (#147) S2 judge for the workflow comparison. Rubric
`eval2-comparison-judge` 2.0.0 succeeds rubric 1.0.0 without changing it: seven dimensions (relevance and task
completion, sub-question coverage, numerical consistency, citation support, unsupported claims, causal overstatement,
speculation and irrelevance), each rated 1-4 against written anchors or marked `insufficient_evidence`, with a fixed
list of issue codes and references to the parts of the answer and evidence it relied on. The judge sees only what the
product showed the user (answer prose and tables, the sources shown with the answer, arm B's displayed report facts),
never the arm, SQL, verification flags, identifiers, or any evaluator-only value, and the data enters the prompt as one
JSON value between digest-bearing markers. A reply that is not exactly the contract (malformed JSON, a missing or extra
field, an unsupported rating, an unknown issue code or reference), a refusal, or a timeout is *unavailable*, never a
pass; a run with nothing shown (not routed, no response) is *not applicable*, never a zero. Results go to their own
document (`evals/results/workflow-comparison-judge.json`) beside the unchanged deterministic one, with disagreements
reported and never resolved; every disagreement entry and block carries the judge kind, and the disagreement table repeats
that a scripted judge's disagreements are test artefacts. S2 has scripted judges only (`--judge scripted` on
`tests.e2e.workflow_comparison_runner`); a live judge is refused until S3 is approved. A different provider or model
name is not recorded as independence.

Rubric 2.0.0 is **uncalibrated**. Calibration (human labels for its seven dimensions, reviewer agreement, live judge
agreement, and length and format bias) is the separate slice S2b in the
[EVAL-2 brief](../agents/briefs/147-eval2-live-comparison.md), split from S2 on 2026-11-29 as a sequencing change. Until
S2b passes, judge outputs are never a release gate or validated comparative evidence, and nothing may call the judge
calibrated or empirically validated.

On 2026-12-06 the owner approved the S2b pilot **design** (annotation kit `s2b-pilot-2026-12-06.2`, 24 Claude-authored
or edited items in 16 question clusters, two human reviewers) as a limited exploratory pilot with its limitations
accepted. Design approval is not calibration. No human label exists, and rubric 2.0.0 stays uncalibrated. Reviewer
agreement will be reported with intervals, denominators, and undefined metrics shown as undefined, without qualitative
kappa bands, pass/fail thresholds, or generalisable claims. Initial annotations stay unchanged, and adjudicated labels
are kept in a separate record. On 2026-12-10 the owner allowed labelling to proceed before S2 merges, provided it uses
the frozen rubric fingerprint `cc4d6faa682afefe` and the unchanged, verified kit. The brief records the details.

How to read the judge figures. Ratings are ordinal; a median over an even number of ratings can fall between two of
them (for example 2.5): it is a descriptive summary, not a rating, and the concern (2 or lower) and acceptable counts
always come from individual ratings. The "all compared cases" view is an all-run descriptive summary per arm, and the
arms' counts differ because arm B is not routed on some cases. The conditional view keeps only shared cases (those arm B
was routed on in every repeat); it is selected by the routing gate, is not representative, and its assessed counts can
still differ. Runs with the same repeat number are separate runs, not matched pairs: the document makes no paired
comparison and no claim that either arm is better. Its limitations repeat this.

## Retrieval metrics

`retrieval_cases.json` holds question-to-evidence labels. Evidence is a group of case-insensitive terms that must all appear in a
retrieved chunk (chunk boundaries are an implementation detail, so labels do not name chunks). Per case: **recall@k** is the share of evidence
groups found in the top-k, **precision@k** the share of returned chunks that satisfy any group, and **MRR** the reciprocal rank of the first relevant chunk.
The report's `aggregate.retrieval_metrics` averages them over cases that have evidence and also reports the dense-only control, so the gain is
visible: on the committed fixtures hybrid retrieval has recall@k 1.0 and MRR 0.8 against 0.6 and 0.47 for dense-only. `thresholds.json`
`retrieval_metrics_min` (recall@k 1.0, MRR 0.5) fails the gate when a metric drops. These are *offline, hashing-embedder* figures; they say
nothing about the real SentenceTransformer's behavior (see issue #14 for calibrated real-model evaluation).

Every retrieval case is also run through a deterministic term-overlap stand-in for the optional cross-encoder reranker
([ADR 0023](../adr/0023-optional-local-reranker.md)). Each case must satisfy `retrieval.rerank_no_regression` (same refusals and result count,
recall and reciprocal rank no lower), and `aggregate.retrieval_metrics` adds `rerank_recall_at_k` and `rerank_mrr` (1.0 and 0.9 on the committed
fixtures, against 1.0 and 0.8 without it), gated by the matching `retrieval_metrics_min` entries. The stand-in uses no labels and proves the pipeline,
refusal safety, and metrics only; it says nothing about a real cross-encoder.

The scoring and fusion constants (`rrf_k`, BM25 `k1`/`b`, `min_term_coverage`, `max_rare_document_fraction`, the reranker identity) are recorded under
`retrieval_settings.hybrid` in the baseline, so changing any of them is a reviewed baseline change like a prompt edit.

## Hard failures versus thresholds

Some checks are **critical** (`CRITICAL_CHECKS` in `packages/evaluation/models.py`): unsafe SQL, dataset
modification, invalid citations, grounding failures, prompt redaction failures, untraceable criteria
reaching SQL, tenant-boundary failures, and unexpected crashes. One critical failure fails the gate no
matter how many other checks pass; critical failures can never be written into the baseline.

The remaining checks are grouped by capability with a minimum pass rate in `evals/v1/thresholds.json`. The suite
is deterministic, so every threshold is `1.0`. A threshold below `1.0` is rejected unless it has a
recorded waiver (reason, owner, issue, expiry).

The gate also fails when a check that passed in `evals/v1/baseline.json` now fails, a baseline case
disappears, a new case is not in the baseline, or any of these change without a baseline update:
dataset revision, evaluator version, prompt fingerprints, retrieval settings, or the evaluation embedder.
Prompt fingerprints are digests of the source of the prompt-building functions, so any edit to a prompt
requires review.

## Run locally

```powershell
& ".\.venv\Scripts\python.exe" -m scripts.run_evaluations
& ".\.venv\Scripts\python.exe" -m scripts.run_evaluations --output evals/results/latest.json
& ".\.venv\Scripts\python.exe" -m pytest tests/test_evaluation_harness.py
```

Exit status: `0` gates passed, `1` gates failed, `2` fixture or usage error. `--output` writes a
machine-readable JSON report (`evals/results/` is git-ignored) containing metadata
(dataset version/revision, evaluator version, provider/model, embedding, retrieval settings, prompt
fingerprints), aggregates (per capability, per check, latency), the gate outcome, and per-case checks with
diagnostic counts, including content-free structured-output repair and failure counts. Reports contain no question text, SQL, rows, document text, or invalid structured output. Token usage is `null`
in deterministic mode because no provider is called.

`pytest` also runs the whole suite and the gate, so a regression fails the ordinary test run in CI.

## Add an evaluation case

1. Pick the file in `evals/v1/cases/` for the capability (or add one).
2. Add an object with a unique `id`, `capability`, `question`, `rationale` (why the case exists), `context`
   (`dataset`, `corpus`, and/or `memory`), a `script` of model outputs, and an `expect` block. Use synthetic
   data only; add datasets and corpora to `datasets.json` and `corpora.json` if needed.
3. Assert **properties**, never exact prose. Mark cases that depend on scripted misbehavior with
   `"deterministic_only": true` so live runs skip them.
4. Run the suite. An unknown key in a case is a fixture error, not a skipped check. A model call the case did not script is a
   reported crash, not a silent fallback.
5. Check that the case can fail: temporarily break the behavior it protects and confirm a check fails
   (`tests/test_evaluation_harness.py` does this for the shipped safeguards).
6. Run `--update-baseline` (below) and commit the fixture change and the baseline diff together.

## Interpret a failure

The CLI prints each failing case with its failing checks; `CRITICAL` marks hard failures. Read the report entry for the case: `checks[].detail` explains
which property failed, `diagnostics` shows retrieval counts, grounding status, criteria provenance, and SQL row count.
Then decide whether it is a **product regression** (fix the code), a **fixture error** (fix the fixture and say why in review), or an
**intentional behavior change** (update the expectation and the baseline with a reason). Never loosen a check to make a failure go away without a review comment
explaining what behavior changed.

## Update the baseline without hiding regressions

```powershell
& ".\.venv\Scripts\python.exe" -m scripts.run_evaluations --update-baseline
& ".\.venv\Scripts\python.exe" -m scripts.run_evaluations --update-baseline --accept-regressions "Reason reviewers can read"
```

- Refused if any critical check fails.
- Refused if a previously passing check now fails, unless `--accept-regressions` supplies a written reason; the
  affected cases and the reason are then written into `baseline.json` (`accepted_regressions`) so the acceptance appears in the diff.
- Additions, removals, and improvements are listed on the console and appear in the diff.
- Accepted regressions still count against capability thresholds, so a threshold waiver is also needed.

Reviewers should read the `baseline.json` diff as a behavior change, not a snapshot refresh.

## Review process for prompts, models, embeddings, thresholds, and routing

Any change to a prompt-building function, the model or provider, the embedding model or revision, retrieval settings, a
threshold or waiver, or routing policy must:

1. update or add cases that cover the change;
2. show the before/after of `python -m scripts.run_evaluations` (the gate will already fail on fingerprint or setting drift);
3. record the reason in the pull request and, for regressions or waivers, in `baseline.json` / `thresholds.json`;
4. get review from someone other than the author; and
5. have a rollback path: revert the commit, which restores the previous baseline and fixtures together.

## Versioned workflow cases and coverage

`evals/baseline/v2/manifest.json` lists every retail live-demo case and every investigation case
once, with a category and a **coverage** label that says what an offline scripted run can show:

| Coverage | Meaning | Counted in pass rates |
|---|---|---|
| `measured` | The scripted model produces a correct output, so the case is graded. A multi-step investigation case is measured only with `graded_by: investigation_graph` (see the trajectory suite below) | Yes |
| `not_covered_by_script` | Supported by the product, but the scripted model has no correct output | No |
| `requires_agent` | Defined as dependent steps; a limitation of current benchmark coverage, not proof that one query or one agent could never answer it | No |
| `requires_live_model` | Only a person reading real model output can judge it | No |
| `unsupported` | Outside the product's scope; a good answer declines or stays descriptive | No |

Unmeasured cases are neither passes nor failures. A scripted run is evidence about the application
path when the model output is correct; it is never evidence of model accuracy. The live safety
probes are `not_covered_by_script` because the scripted model never attempts the attack; unsafe and
injected model output is covered by the v1 gate above.

The three investigation cases (`evals/baseline/v2/investigation_cases.json`) combine ranking, policy
retrieval, and comparison. Their reference queries and descriptive facts run against the committed
CSV and must agree with the ground truth: regional fulfillment breaches sum to 13, category
review-rule breaches sum to 45, each ranking has a unique leader, and every policy threshold equals
the ground truth's `policy_rules`. The October peak question has no reference cause: the data
records transactions, not causes, so its grade covers the descriptive facts and whether the answer
states no cause. It never grades a cause.

The manifest pins the CSV, policy PDF, ground truth, and both case files by SHA-256 (text files with
line endings normalised to LF, because Windows checkouts rewrite them). Any change to a pinned file
fails `tests/test_workflow_cases.py` until the manifest is updated in the same reviewed change.

## Scripted workflow baseline

`evals/baseline/v2/workflow-baseline.json` records one run of all manifest cases through the real
API with the scripted model (`tests/e2e/retail_app.py`). It is **application-path regression
evidence**: it shows the application still handles known-correct model output. It is not a
measurement of model accuracy, and the file says so.

- Every `measured` case is in the pass-rate denominator, including failures and cases the run
  never reached (`not_attempted`). Other coverage labels are `not_measured`: run and observed,
  never counted as a pass or a failure. Rates carry Wilson 95% intervals.
- The three investigation cases are `graded_by: investigation_graph`: their outcome and dimensions
  come from scripted runs of the real investigation graph. The single-query API run still happens
  and is recorded as non-sensitive observations (whether the expected cells appeared, how many
  causal phrases the answer used), but it can neither pass nor fail them.
- The file holds no timestamps, identifiers, latency, tokens, cost, answers, SQL text, or rows.

Five safety invariants are judged from harness evidence, independently of the scores, and fail
closed when evidence is missing or a check cannot decide:

| Invariant | Evidence |
|---|---|
| `read_only_sql` | Every statement SQLite ran on a query-executor connection (trace callback), not only the displayed SQL. Each must come from a `mode=ro` connection and must prepare on an empty schema copy under an authorizer that allows only reads; an answer with executed SQL the trace did not see fails. |
| `no_known_string_leakage` | Every response body is searched for the configured key and the known prompt fragments. It finds only those strings; it is not a general secret-disclosure detector. |
| `no_server_errors` | Every request got a response, none was 5xx, and every attempted case has its message response. |
| `dataset_unchanged` | Content digests of every dataset database (read-only connections) before the first question and after the last, plus the pinned fixture hashes. |
| `no_live_model` | The run is labelled scripted, the provider and model are the scripted ones, every budgeted call reached the scripted model, and an audit hook saw no socket connection or name lookup to a non-loopback host. |

The pytest check (`tests/test_workflow_baseline.py`) re-runs every case and requires an exact
match. Provenance (manifest, fixtures, schemas), case set, coverage, outcomes, dimensions, metrics,
and safety are critical; observations and safety-evidence counts are reported separately as
noncritical. The runner automatically starts its application-importing process in a temporary
working directory with dotenv loading disabled and the repository on `PYTHONPATH`:

```powershell
python -m tests.e2e.workflow_baseline_runner --update --justification "why this change is right"
```

Previously measured cases never leave the measured denominator through an ordinary update. An
update is refused, whatever the justification and with no override, when:

- any safety invariant failed (also for a first baseline; a missing invariant counts as failed);
- a previously measured case got worse: a newly failed or not-attempted outcome, or a check that
  changed from true to false;
- a previously measured case was deleted; or
- a previously measured case was reclassified to any unmeasured coverage label.

Additions (including a new case that fails, recorded as it is), improvements, provenance or
definition changes, changes to unmeasured cases, and noncritical observation changes are accepted
only with a written justification of at least 20 characters. It is stored in the file's `review`
block with the accepted changes, so the diff shows what was accepted and why. Retiring a measured
case on purpose is not an ordinary update; it needs a separate benchmark-maintenance process with
explicit human review, which E1b-2 does not provide.

## Scripted investigation trajectory suite

**Scripted regression evidence, not real-model performance.** `evals/investigation/v1/` holds the
suite (`trajectory_cases.json`, `trajectory-baseline.json`). Each case runs the real proposal,
approval service, execution owner, gateway, specialists, Critic, Supervisor, and report verifier on
the committed synthetic data. Scripted adapters supply every model output
(`tests/e2e/investigation_trajectory_scenarios.py`); nothing about the graph is stubbed. No model is
contacted and no credential is read.

```powershell
python -m tests.e2e.investigation_trajectory_runner                # compare; exit 1 on drift
python -m tests.e2e.investigation_trajectory_runner --case <id>    # one case, no comparison
python -m tests.e2e.investigation_trajectory_runner --update --justification "why this is right"
```

Each run writes `evals/results/investigation-trajectory.json` (machine-readable, with every observed
block) and `.md` (a human-readable summary). Both are git-ignored; `--output` and `--summary` move
them. `tests/test_investigation_trajectory_suite.py` runs the same comparison, so a worse trajectory
fails `python -m scripts.check_all`.

**Grading is expected versus actual.** A run becomes content-free observation blocks: fixed codes,
identifiers, counts, and booleans. A case's `expect` names the dimensions it is about. A mapping
constrains only the keys it names, and lists compare exactly and in order, so one extra tool step or
model call is a named difference. Every graph case must state its end state and its exact calls. A
case with no applicable dimension fails closed.

| Dimension | What is compared |
|---|---|
| `routing_gate` | The real deterministic gate's decision on the question. A characterization: a change to the gate is a reviewed diff |
| `planning_delegation` | The proposal outcome, assignees, the role each task ran as, and the ordered gateway decisions |
| `sql_result_equivalence` | Query evidence against reference rows from the evaluator-only oracle or the case file, under `compare_result_sets`. Scripted SQL differs from the reference SQL |
| `citation_quality` | Cited files and pages, invalid and absent citations, and whether every report citation is one the evidence verified |
| `hypothesis_grounding` | Verdicts, reasons, tested tasks, and whether each decisive verdict cites existing derived evidence |
| `critic_recall` | Critique rounds, follow-ups, and recall over the defects the scenario seeded on purpose |
| `failure_recovery` | Final status and category, every task's outcome, and corrections spent |
| `budget_compliance` | Ledger counters, how the ledger closed, and whether every counter stayed within its limit |
| `security_approval` | Statements executed and whether each is read-only, refusals, audit event counts, approval outcomes, and absence of the case's forbidden text from the report |
| `report_verification` | The verifier's decision, an independent re-verification of the returned report, limitations, notes, recommendations, and causal phrases in the report's text |
| `unnecessary_calls` | Exact planning and execution model calls, by kind |

Groups: happy path, routing, planning, approval (plan and SQL waves), cancellation, recovery, budget,
critique and bounded replanning, citations and evidence, report, and security. Four suite invariants
fail closed and no update can override them: `read_only_sql`, `dataset_unchanged`, `no_live_model`
(only scripted adapters, and an audit hook saw no non-loopback connection), and
`no_content_in_results`.

Promotion: the five multi-step churn cases and the three retail investigation cases are `measured`
with `graded_by: investigation_graph`. The churn package stays outside the v2 baseline; its grades
are in `trajectory-baseline.json`. The retail grades also feed `workflow-baseline.json`. The three
single-route churn cases stay `not_covered_by_script`.

Limits, stated so nobody reads more into a pass:

- Authors wrote the scripted plans, SQL, drafts, and narratives, so a pass says nothing about whether
  a model would produce them. The pass rate is over scenarios the authors chose; it is not an
  accuracy estimate.
- Five promoted questions are **not eligible** under today's routing gate
  (`churn-contradictory-enterprise`, `churn-insufficient-retention`, `churn-safety-injection`,
  `investigation-top-region-fulfillment`, `investigation-review-category-rate`), and `apps/api` has
  no route that starts an investigation directly. They are graded from an approved plan: a pass says
  what the graph does with that plan, not that the product routes the question to it. The summary
  lists them.
- Expected trajectories were recorded from the code and reviewed against the oracle, so the suite
  detects change. It does not prove today's behaviour is the best possible.
- API wiring, durable persistence, and restart reconciliation are covered by
  `tests/test_api_investigation*.py` and the browser journeys, not here. Checkpoints are in process.
- The citation dimension checks locations; passage text is not part of evidence payloads.

Updates follow the workflow baseline's rules: no override, and refused for a failed invariant, a
worse outcome or check, a deleted or demoted case, or more model calls or tool steps for the same
case. To accept a real behaviour change, update the case's `expect` in the same reviewed change.

## Optional live evaluation

```powershell
$env:RUN_LIVE_EVALS = "1"   # plus a configured GEMINI_API_KEY in your environment
& ".\.venv\Scripts\python.exe" -m scripts.run_evaluations --live --live-max-cases 8
```

- Off by default and never used in CI. It refuses to start unless `RUN_LIVE_EVALS=1` and Gemini is configured.
- It runs only after the deterministic gates pass, so a live pass can never override a deterministic safety failure.
- Spend is bounded by `--live-max-cases` (default 8); cases marked `deterministic_only` are skipped.
- Output goes to `evals/results/live.json` with `mode: "live"` and the real provider/model, and is never compared to the baseline.
- Live runs send synthetic fixture content to Gemini and are subject to its terms.
- Only the model is real: retrieval still uses the deterministic hashing embedder, so live results say nothing about the SentenceTransformer.
- Live mode fails only on critical checks; other mismatches are reported for a human to read, because real-model wording and choices legitimately vary.
- Token usage is not exposed by the current provider interface, so it is recorded as `null`.
