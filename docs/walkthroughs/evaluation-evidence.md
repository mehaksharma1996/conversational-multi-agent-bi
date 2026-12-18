# Walkthrough: how we evaluate an investigation

*About 5 minutes. Runtime and test references were rechecked against `main` at `723d1a0`.*

## What a passing investigation has to prove

The investigation can produce a convincing summary even when it reads the wrong rows or makes
a causal claim without evidence. The test needs to check the path that produced the summary.
It also needs to distinguish a safe refusal from an execution failure. Our
[evaluation policy](../adr/0008-ai-evaluation-policy.md) makes deterministic regressions a
release gate and keeps live-provider evidence separate.

## Follow one scenario from fixture to verdict

1. **Set the contract.** The [investigation fixture](../../evals/investigation/v1/README.md)
   describes which inputs the application receives and which expected answers belong to the
   evaluator. In `churn-full-investigation`, the suite checks plan approval, delegated work,
   critique, and the final report. Returned SQL rows are compared with an evaluator-only oracle
   after the run. The oracle answers never enter the plan or prompt.
2. **Exercise the actual controls.** Scripted model replies make the scenario reproducible.
   The application still routes requests, checks approvals, executes guarded tools, accounts
   for budgets, and verifies evidence. A second case changes the expected outcome. In
   `traj-foreign-scope-refused`, the correct result is a refusal before an execution model call.
   A row marked passed can therefore represent a refusal or a deliberately partial report.
3. **Compare the observed trace.** The runner checks outcomes and the expected trace against a
   versioned baseline. The test suite independently checks that required oracle facts are
   compared. This matters when the final answer happens to look correct even though a data
   check was skipped.

## Evidence

- `tests/test_investigation_trajectory_suite.py::test_the_run_matches_the_committed_baseline_exactly`
  checks reproducibility. `tests/test_investigation_trajectory_suite.py::test_every_required_oracle_fact_is_compared`
  checks numeric coverage.
- `tests/test_evaluation_trajectory.py::test_tightened_budgets_make_the_check_fail_a_negative_control`
  demonstrates that a deliberately stricter route budget triggers a failure. The trace and
  budget tests cover process guarantees beyond the wording of the answer.
- The [scripted publication report](../evaluation-scripted-results.md) regenerates from
  committed artifacts. It includes 43 distinct trajectory IDs with one record per ID. Eight
  specifications identify eight underlying source-case IDs. Three public churn prompts are
  outside scripted trajectory coverage. These counts do not establish statistical independence
  or repeated-run behavior.
- The [benchmark runbook](../operations/benchmarks.md) covers indicative timing measurements.
  Those measurements answer a different question from deterministic correctness evidence.
- **Historical live evidence is separate.** [Release readiness](../operations/release-readiness.md)
  records controlled Gemini runs from 2026-10-12 of the ordinary question path. They are dated single
  runs, not a success rate, and none of them is an investigation.

## Trade-offs and known limitations

Scripted responses isolate regression causes and let us exercise interruptions and refusal
paths reliably. They cannot tell us how often a particular provider will plan well, refuse
appropriately, or produce a grounded answer. A frozen trace also needs review when intended
behavior changes. Updating expectations requires the versioned baseline process in
[evaluation governance](../governance/evaluation.md).

## What I would do next

Once reviewed provider execution and authorization are available, compare the bounded workflow
and investigation workflow on the same declared cases. Record the model, revision, sample size,
attempts, refusals, latency, and cost basis. Publish the live evidence separately and keep the
scripted gate intact. No live comparison or human calibration has been completed for this
walkthrough.
