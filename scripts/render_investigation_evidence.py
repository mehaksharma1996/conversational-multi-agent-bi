"""Render the HIRE-2 scripted evidence from committed JSON, with no evaluation or network calls."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "evals" / "investigation" / "v1"
REPORT = ROOT / "docs" / "evaluation-scripted-results.md"


def _rows(items: list[dict[str, Any]], source: str) -> dict[str, dict[str, Any]]:
    by_id = {item["id"]: item for item in items}
    if len(by_id) != len(items):
        raise ValueError(f"Duplicate case ID in {source}")
    return by_id


def _cell(value: object) -> str:
    return str(value).replace("|", r"\|").replace("\n", " ")


def render() -> str:
    baseline = json.loads((FIXTURES / "trajectory-baseline.json").read_text(encoding="utf-8"))
    cases = json.loads((FIXTURES / "trajectory_cases.json").read_text(encoding="utf-8"))["cases"]
    public = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))["cases"]
    results = _rows(baseline["cases"], "trajectory baseline")
    specs = _rows(cases, "trajectory specification")
    public_cases = _rows(public, "public fixture manifest")
    if results.keys() != specs.keys():
        raise ValueError("Trajectory specifications and baseline cover different case IDs")
    if baseline["evidence"]["model_is_live"] is not False:
        raise ValueError("The scripted report requires a scripted baseline")
    measured_public = {key for key, row in public_cases.items() if row["coverage"] == "measured"}
    if measured_public - results.keys():
        raise ValueError("A measured public case is missing from the trajectory baseline")

    metrics = baseline["metrics"]
    source_ids = [case["source_case"] for case in specs.values() if case.get("source_case")]
    distinct_sources = set(source_ids)
    sourced_public = distinct_sources & public_cases.keys()
    uncovered_public = public_cases.keys() - results.keys()
    lines = [
        "# Scripted investigation evaluation evidence",
        "",
        "Regenerate with `python -m scripts.render_investigation_evidence --write`.",
        "Verify with `python -m scripts.render_investigation_evidence --check`.",
        "The command reads JSON.",
        "",
        "The baseline artifact was last changed by commit",
        "[`d0cd6c19628f7d270ee85789d165a27594fbe077`]"
        "(https://github.com/mehaksharma1996/conversational-multi-agent-bi/commit/"
        "d0cd6c19628f7d270ee85789d165a27594fbe077)",
        "on November 4, 2026. That is the artifact's commit date. The baseline does not record",
        "a run timestamp. Scripted adapters provided model outputs. This evidence has no live",
        "model identity, token-price basis or provider cost measurement.",
        "",
        "## Ground truth and scoring",
        "",
        "The churn fixture uses a synthetic subscription CSV and four policy documents. Public",
        "questions and the evaluator-only churn oracle are documented in the",
        "[fixture README](../evals/investigation/v1/README.md). The trajectory also includes cases",
        "from the synthetic retail workflow fixture and injected fault, authorization and",
        "lifecycle scenarios. Expected behaviors are stored per case in",
        "[trajectory_cases.json](../evals/investigation/v1/trajectory_cases.json). Numeric SQL",
        "results are checked against deterministic expectations and independent oracles where",
        "applicable. Citation, approval, budget and report assertions apply to cases with those",
        "expectations. An expected refusal or partial answer can pass. A measured case fails if",
        "an applicable deterministic assertion fails. There is no live grading or judge rubric",
        "in the scripted baseline. The regression checks and baseline policy are described in",
        "[evaluation governance]"
        "(governance/evaluation.md#scripted-investigation-trajectory-suite).",
        "",
        "## Recorded outcome",
        "",
        f"The baseline stores one record for each of {len(results)} distinct trajectory case IDs.",
        f"{len(source_ids)} trajectory specifications name {len(distinct_sources)} underlying",
        f"source-case IDs, including {len(sourced_public)} from the public churn fixture.",
        f"The other {len(specs) - len(source_ids)} specifications have no source-case ID and cover",
        "scripted scenarios such as approval refusal, cancellation, and fault recovery.",
        f"The public manifest lists {len(uncovered_public)} additional prompts outside scripted",
        "trajectory coverage. The artifact gives no repeat-run count or variance estimate.",
        "Distinct scenario IDs do not establish statistical independence.",
        "",
        "| Trajectory cases | Attempted | Passed | Failed | Not measured |",
        "| ---: | ---: | ---: | ---: | ---: |",
        f"| {metrics['cases']} | {metrics['attempted']} | {metrics['passed']} | "
        f"{metrics['failed']} | {metrics['not_measured']} |",
        "",
        "| Scoring dimension | Passed | Applicable |",
        "| --- | ---: | ---: |",
    ]
    for name, counts in sorted(metrics["dimensions"].items()):
        lines.append(f"| {name} | {counts['passed']} | {counts['applicable']} |")
    lines.extend(
        [
            "",
            "| Case | Outcome | Runtime status | Mismatches | Expected behavior or coverage note |",
            "| --- | --- | --- | ---: | --- |",
        ]
    )
    for case_id, row in results.items():
        fields: tuple[object, ...] = (
            case_id,
            row["outcome"],
            (row.get("trajectory") or {}).get("status") or "No run status recorded",
            len(row["mismatches"]),
            specs[case_id]["rationale"],
        )
        lines.append("| " + " | ".join(map(_cell, fields)) + " |")
    for case_id, row in public_cases.items():
        if case_id not in results:
            fields = (case_id, row["coverage"], "Not attempted", "N/A", row["rationale"])
            lines.append("| " + " | ".join(map(_cell, fields)) + " |")

    lines.extend(
        [
            "",
            "## Evidence awaiting publication",
            "",
            "EVAL-2 measured comparison is pending. A comparison table needs committed records",
            "for both workflows, along with date, revision, model identity, sample size,",
            "failures and refusals, scoring method, and provider-reported or estimated cost.",
            "This report supplies no values or superiority claim for either live workflow.",
            "",
            "Indicative timings are documented separately in the",
            "[benchmark runbook](operations/benchmarks.md). Benchmark results are not",
            "correctness or release gates. No new benchmark was run for this report.",
        ]
    )
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Compare with the committed Markdown")
    mode.add_argument("--write", action="store_true", help="Regenerate the Markdown report")
    args = parser.parse_args()
    rendered = render()
    if args.check:
        if rendered != REPORT.read_text(encoding="utf-8"):
            print(f"Report differs: {REPORT.relative_to(ROOT)}")
            return 1
        print(f"Report matches: {REPORT.relative_to(ROOT)}")
    elif args.write:
        REPORT.write_text(rendered, encoding="utf-8", newline="\n")
    else:
        print(rendered, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
