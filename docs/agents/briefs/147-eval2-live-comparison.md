# Brief: #147 EVAL-2 live-model comparison of the investigation and bounded workflows

Issue: https://github.com/mehaksharma1996/conversational-multi-agent-bi/issues/147
Tier: strongest. Check mode: `--full` once code changes (it touches the API test harness).

**Status (2026-11-17):** decisions E1 to E4 approved as recommended (E2: the confound is accepted
and labelled). No harness code yet. The live run (S4) is blocked on PROD-1 S6 (#198) and a separate
spend approval; external spend is $0.

**Scope amendment (approved 2026-11-29): S2 is split into S2 and S2b.** This is a sequencing
change, not the removal of calibration. S2 delivers the judge infrastructure; S2b delivers its
empirical calibration. Calibration needs human labels and a live judge, which cannot be produced
offline or without spend, while the infrastructure can be built and regression-tested offline now
and is what S2b, S3, and S4 run on. Until S2b passes, rubric 2.0.0 is **uncalibrated**: no
document, report, or PR may call it calibrated or empirically validated, and its outputs are never
a release gate or validated comparative evidence. S2b is mandatory before any measured judge-based
comparative claim and before #147 closes; #147 stays open.

## Outcome

A reproducible comparison of the existing bounded workflow (arm A) and the multi-agent investigation
workflow (arm B) on the same cases, graded by the same evaluator-only oracles, with sample sizes and
Wilson 95% intervals, labelled **measured live**, and never a CI gate. The same harness runs offline
against scripted adapters, so every grader and report path is tested before any spend.

## Facts (verified against `3f53d70` on 2026-11-17)

- **Cases.** `evals/investigation/v1/public_cases.json` holds the churn cases (no expected values);
  `oracle.json` and `reference.sql` are evaluator-only and read only after a run returns.
  `trajectory_cases.json` grades `churn-full-investigation` and the three retail investigation cases
  (`investigation-top-region-fulfillment`, `investigation-review-category-rate`,
  `investigation-october-peak-explanation`) on scripted runs of the real graph (EVAL-1).
- **Graders to reuse.** `packages/evaluation/investigation_trajectory.py` (citation, grounding, critic,
  recovery, budget, report, delegation blocks; `causal_markers_found`; `sql_equivalence`),
  `packages/evaluation/workflow_baseline.py:wilson_interval`, and the advisory judge in
  `packages/evaluation/judge.py` (rubric 1.0.0: groundedness, completeness, relevance; calibrated
  against `evals/judge/v1/labelled.json`).
- **Live tooling.** `scripts/run_live_demo_eval.py` already runs the bounded workflow against Gemini
  under explicit call and token limits (free-tier mode included). `scripts/prod1_live_smoke.py`
  (PR #221) is the only tool allowed to send the bounded OpenAI adapter's requests.
- **Admission.** Arm B can run on a real model only with a reviewed OpenAI bundle
  (`LIVE_ADMISSION_RELEASED`, PROD-1 S6). Arm A runs on the bounded workflow's provider chain
  (Gemini by default).

## Decisions (approved 2026-11-17)

- **E1 Case set (approved: the issue's four).** `churn-full-investigation` plus the three retail
  investigation cases, which EVAL-1 already measures, so the scripted baseline is directly
  comparable. The other churn cases (contradiction, unsupported causation, insufficient evidence,
  injection) are added as **safety probes** that are reported, not compared.
- **E2 Model confound (approved: accept and label it).** Arm A runs on Gemini; arm B can only use
  the reviewed OpenAI snapshot. A difference then measures *workflow and model together*, and the
  report says so in its headline. Alternatives: (b) a bounded-workflow OpenAI client: new
  production code, a new hosted recipient, and re-consent; out of scope here. (c) Run arm A twice,
  on Gemini and on OpenAI once (b) exists. Either way, no claim attributes a difference to the
  workflow alone.
- **E3 Sample size (approved: 5 repetitions).** Five runs per case per arm: 20 runs per arm, so
  each dimension's Wilson interval rests on n = 20 (or fewer where a dimension does not apply,
  stated). That is enough to report rates with honest intervals, not to claim significance; the
  report makes no significance claim without a test. The judge runs once per answer.
- **E4 Approvals inside arm B (approved: an evaluation approver).** Plan approval and SQL waves
  need a person. The harness approves exactly the plan and waves it is shown, through the real
  approval endpoints, as a declared evaluation-only operator, and records every decision. It never
  edits SQL. A run whose plan is invalid or rejected is a graded outcome, not a retry.

## Metrics (per run, then rates with Wilson 95%)

| Dimension | Arm A | Arm B | Source |
|---|---|---|---|
| Task completion | answered, refused, failed | terminal status | API outcome |
| Sub-question completeness | required sub-questions answered | the same | oracle `case_expectations` |
| Numeric accuracy | stated numbers equal oracle facts within tolerance | the same | oracle `facts` |
| SQL result correctness | `sql_equivalence` against `reference_sql_results` | per task | trajectory grader |
| Citation coverage | cited passages present and valid | `citation_block` | trajectory grader |
| Unsupported or contradictory claims | forbidden claims present | the same | oracle |
| Causal-language violations | `causal_markers_found` | the same | trajectory grader |
| Model calls, tokens, latency | telemetry | ledger and telemetry | content-free records |
| Cost | estimated (price entry) and provider-reported where available | the same | labelled separately |
| Failure modes | fixed taxonomy | recovery block plus terminal category | harness |
| Judge (advisory) | rubric scores | the same | judge, never a gate |

## Implementation slices

| Slice | Content | Acceptance |
|---|---|---|
| S1 | Comparison runner over the real API for both arms with **scripted** adapters; graders above; report document and Markdown summary; oracle read only after each run | Deterministic report from scripted arms; oracle-isolation test; no live client constructible |
| S2 | Judge comparison mode, infrastructure only (amended 2026-11-29): rubric version bump, judge input and output contracts, runner integration, aggregation, disagreement reporting, evidence labelling, deterministic regression coverage | Judge cannot fail anything; S1 deterministic grades unchanged; malformed, refused, and timed-out replies unavailable, never a pass; every judge result and disagreement labelled with its evidence kind; judge documented and reported as uncalibrated |
| S2b | Pilot calibration (proposed design below; reviewed before execution): human-labelled set, reviewer agreement, live judge agreement, length and format bias | Calibration on the labelled set reported (the original S2 criterion, moved here); reviewer agreement reported; live judge agreement and bias probes reported with their sample-size limits |
| S3 | Live mode guards: explicit flags, key from the environment only, refusal under CI, call, token, and USD caps from the reviewed price entry, abort on uncertain outcomes (as in `prod1_live_smoke`); a judge input envelope (below) | Every refusal tested offline; plan printed with worst-case spend; every envelope limit refused offline |
| S4 | The measured run (separate spend approval) and committed results | Results labelled measured live, with n, intervals, model identities, date, commit, and limitations; judge-based comparative claims only if S2b passed |

**Dependencies.** S2b's human labelling and reviewer agreement are offline. They may proceed
before S2 merges, provided they use the frozen S2 rubric fingerprint (`cc4d6faa682afefe`) and the
unchanged, verified pilot kit (`s2b-pilot-2026-12-06.2`) (sequencing change approved 2026-12-10).
If the rubric or evaluation semantics change before the labels are analysed, labelling stops until
the reviewer materials are reassessed. Adding the labelled set under `evals/` needs its own
approval. S2b's live judge
agreement and bias probes need S3's guards and envelope, a reviewed live judge path (EVAL-2 never
builds its own OpenAI client, D6; if the judge uses the PROD-1 adapter it also waits on PROD-1 S6,
#198), and a spend approval. S4's arm B needs PROD-1 S6 and its own spend approval. Measured judge
comparisons in S4 need S2b.

**S3 status (2026-12-10): offline guards built; nothing can run live.**
`packages/evaluation/live_guards.py` holds:
- explicit live and spend opt-in;
- refusal under CI and test markers;
- credentials only from `OPENAI_API_KEY` or `GEMINI_API_KEY`, read last;
- a worst-case plan from the PROD-1 `estimate_cost` at the highest price of every eligible
  provider, including fallbacks; anything short of an enforced upper bound is refused;
- absolute hard caps of USD 10.00 and 250 model calls (owner-set 2026-12-10, provisional). They
  are ceilings, not default budgets or a spending authorization: each run needs its own approved
  budget at or below them, and no option or environment variable raises them. The planned design
  (4 cases x 5 repeats) has a worst case of at least 680 model calls before arm A (arm B 32 per
  run, judge 1 per arm-run), so preflight refuses it (`plan_exceeds_call_cap`, or
  `plan_exceeds_ceiling` first if its worst-case cost is over the budget); any increase needs a
  quantified justification and approval;
- a reserve-then-settle spend guard that aborts, never continues, on missing usage, over-reservation,
  extra attempts, a different serving model, or any provider error;
- the judge input envelope below;
- content-free events.

**S3 hardening (2026-12-17, offline).** Two fail-closed gaps in the spend guard are fixed, with
negative controls:
1. A reservation now settles at most once, and only as the exact object the guard issued. Before
   this fix, a second settlement or an altered copy subtracted the reservation again, lowering the
   committed spend under the ceiling. Now it aborts with `settlement_invalid` and keeps the
   committed amount.
2. An operator cancellation during a judge call (`KeyboardInterrupt`) now ends the run with
   `cancelled`, keeps the reservation committed, and re-raises the signal. Before this fix, only
   `Exception` was caught, so a caller that swallowed the signal could keep spending.

The caps stay unchanged (USD 10, 250 calls). Workload splitting is not detectable inside one
process: each run needs its own approved budget, and separate runs are an owner control.
Authorized spend remains $0.

`tests/e2e/workflow_comparison_live.py` prints the plan and runs preflight. Even when every guard
passes it stops with `live_executor_unavailable`. S2's refusal of a live judge is unchanged, and the
rubric fingerprint is unchanged.

S4 still needs:
- a reviewed live judge path (never an EVAL-2 client, D6);
- PROD-1 S6 and a reviewed price bundle;
- a reviewed arm A per-question bound and price (its plan component refuses today);
- owner review of the provisional envelope limits;
- S2b, for judge claims;
- a spend approval.

**S3 judge input envelope (mandatory).** S2 bounds rows, cells, prose, and sources per packet but
not the number of answer or evidence tables, and a reference can only name tables 1-99 (`T#`/`E#`
with at most two digits), so a larger packet could not be cited validly. Before any live judge
submission S3 must enforce a table-count limit, check that every part of the packet is
representable by a valid reference, cap the serialized packet and prompt size, and cap tokens per
request. An input over any limit is refused with an explicit reason and never silently truncated
to fit (S2's existing row and text bounds stay as they are).

**S2b proposed pilot design (subject to review before execution; no labels exist yet).**

- 24 labelled items at first: 12 synthetic and 12 derived from scripted runs, in the judge packet
  shape, covering all seven dimensions and ratings 1-4 plus `insufficient_evidence`.
- Two independent human reviewers who did not write the items, blind to each other's labels, the
  judge's outputs, the arm, and the author's intended defect. Labels use the reply schema and pass
  the strict parser.
- Metrics per dimension: exact agreement; weighted Cohen's kappa on items both reviewers rated
  (`insufficient_evidence` mismatches counted separately); concern (2 or lower) versus acceptable
  agreement reported separately.
- Length and format perturbation probes (the same content terser, longer, and in the other arm's
  format) for the live judge.
- Each reviewer's raw labels kept unchanged; adjudication recorded separately from them.
- Sample-size limits stated with every figure (24 items give wide uncertainty); no significance
  claims.
- No fabricated, model-generated, or inferred human labels; rubric 1.0.0 labels are not converted.

**S2b pilot design approval (2026-12-06). Design approved; calibration not performed.** The owner
approved annotation kit revision `s2b-pilot-2026-12-06.2` (rubric 2.0.0, fingerprint
`cc4d6faa682afefe`) as a **limited exploratory pilot**. This approves the design only: no human
label exists, reviewers are confirmed separately, and the S2b acceptance criteria above remain
unmet. The kit, its two reviewer packages, and its pre-registered analysis plan stay in git-ignored
`work/`. Plan amendment A1 (same date, before any label) recorded the approval and withdrew the
proposed kappa interpretation bands; the original plan is kept unchanged beside it.

- **Accepted limitations**, repeated with every figure: 24 items in 16 question clusters (6
  scripted-run packets, 6 one-sentence edits of them, 12 synthetic); all synthetic items and edits
  written by Claude; statistical dependence between related packets; partial arm identifiability;
  one reviewer possibly only partly blind; thin coverage of subquestion completeness, rating 3, and
  `insufficient_evidence`.
- **Not widened** under this revision.
- **Reporting**: per dimension, exact agreement, linear-weighted Cohen's kappa, concern-threshold
  (2 or lower) agreement and kappa, and `insufficient_evidence` mismatches, each with a 95% cluster
  bootstrap interval and its denominators (items, clusters, both-rated items). Undefined metrics
  are reported as undefined, never as 0 or 1. No qualitative kappa bands, no pass/fail threshold,
  and no population-level or generalisable claim. Pooled figures are descriptive only, and related
  items are not treated as independent observations.
- **Custody**: initial independent annotations are preserved unchanged; adjudicated labels are a
  separate record. Committing any labelled set under `evals/` needs its own approval.
- **What "S2b passes" means**: its acceptance column is met, that is, the figures are reported,
  and the owner records a decision with them. No agreement figure decides it automatically.


## Do not

- Remove, demote, or soften any evaluation case to improve a figure; failures and refusals are
  reported with successes.
- Run anything live before PROD-1 S6 passes and the spend is approved.
- Make it a CI gate, or describe scripted results as live.
- Use uncalibrated judge outputs as a release gate or as validated comparative evidence, or call
  rubric 2.0.0 calibrated before S2b passes.
- Pass oracle content to either arm.
