"""EVAL-3 S1b: bounded parallel dispatch admission, against the real ``BudgetLedger`` (scripted).

These tests are the deterministic prerequisite evidence for INV-13 (#150) named by ADR 0025
INV-13.1-13.3. They exercise ``packages/evaluation/dispatch_admission.py``, a reference model that
is never imported by runtime code: investigations still run specialists sequentially, and nothing
here measures a real provider's concurrency, latency, or rate limits.
"""

from __future__ import annotations

import ast
import dataclasses
import json
import threading
from itertools import permutations
from pathlib import Path

import pytest

from packages.evaluation import dispatch_admission as model
from packages.evaluation.dispatch_admission import (
    Admission,
    Behaviour,
    Interrupt,
    Scenario,
    ScriptedTask,
    TaskResult,
    catalogue,
    limits,
    run,
    violations,
)
from packages.investigation.budget import BudgetLedger, BudgetRequest, InvalidChargeError

ROOT = Path(__file__).resolve().parents[1]
SCENARIOS = {scenario.name: scenario for scenario in catalogue()}
P, F, S, D, N = (
    TaskResult.PUBLISHED,
    TaskResult.FAILED,
    TaskResult.SKIPPED,
    TaskResult.DISCARDED,
    TaskResult.NOT_ADMITTED,
)


def t(task_id: str, *depends_on: str, **values: object) -> ScriptedTask:
    return ScriptedTask(task_id, tuple(depends_on), **values)  # type: ignore[arg-type]


def outcomes(report: model.RunReport) -> dict[str, TaskResult]:
    return dict(report.outcomes)


@pytest.mark.parametrize("name", SCENARIOS)
def test_every_catalogue_scenario_satisfies_every_invariant(name: str) -> None:
    scenario = SCENARIOS[name]
    report = run(scenario)
    assert violations(scenario, report) == []


def test_the_sequential_baseline_never_overlaps_and_publishes_in_plan_order() -> None:
    report = run(SCENARIOS["sequential-baseline"])
    assert report.peak_in_flight == 1
    assert report.outcomes == (("a", P), ("b", P), ("c", P))
    assert [e for e in report.events if e[0] == "admitted"] == [
        ("admitted", "a"),
        ("admitted", "b"),
        ("admitted", "c"),
    ]


def test_two_independent_calls_overlap_but_never_a_third() -> None:
    report = run(SCENARIOS["bounded-two-of-three"])
    assert report.peak_in_flight == 2  # the cap is reached...
    events = report.events
    # ...and the third task is admitted only after one of the first two settled.
    assert events.index(("admitted", "c")) > events.index(("settled_reported", "a"))
    assert report.outcomes == (("a", P), ("b", P), ("c", P))


@pytest.mark.parametrize("order", list(permutations("abc")))
def test_every_completion_order_equals_the_sequential_reference(order: tuple[str, ...]) -> None:
    scenario = Scenario("orders", (t("a"), t("b"), t("c")), limits(), release_order=order)
    parallel = run(scenario)
    sequential = run(scenario.sequential())
    assert violations(scenario, parallel) == []
    assert parallel.comparable() == sequential.comparable()
    assert [e for e in parallel.events if e[0] == "published"] == [
        ("published", "a"),
        ("published", "b"),
        ("published", "c"),
    ]


@pytest.mark.parametrize("name", ["fork-join-a-first", "fork-join-b-first"])
def test_a_join_waits_for_both_prerequisites_in_either_order(name: str) -> None:
    scenario = SCENARIOS[name]
    report = run(scenario)
    events = report.events
    joined = events.index(("admitted", "c"))
    assert joined > events.index(("settled_reported", "a"))
    assert joined > events.index(("settled_reported", "b"))
    assert report.comparable() == run(scenario.sequential()).comparable()


def test_naive_admission_diverges_from_sequential_at_the_budget_edge() -> None:
    """The measured ADR 0025 constraint: 100 + 100 reserved under a 150 cap, 40 used each."""
    naive = run(SCENARIOS["budget-edge-naive"])
    reference = run(SCENARIOS["budget-edge-naive"].sequential())
    assert reference.status == "completed" and outcomes(reference) == {"a": P, "b": P}
    assert naive.status == "budget_exhausted"
    assert outcomes(naive) == {"a": P, "b": N}
    assert naive.usage.closed_reason == "exhausted"
    assert ("refused", "b") in naive.events


def test_serialized_admission_defers_instead_of_closing_the_ledger() -> None:
    scenario = SCENARIOS["budget-edge-serialized"]
    report = run(scenario)
    assert report.comparable() == run(scenario.sequential()).comparable()
    assert ("deferred", "b") in report.events and ("refused", "b") not in report.events
    assert report.peak_in_flight == 1  # headroom for one call only: never oversubscribed
    assert report.usage.input_tokens == 80 and report.usage.closed_reason is None


def test_simultaneous_near_cap_admission_admits_exactly_one() -> None:
    tight = limits(model_calls=1)
    report = run(Scenario("near-cap", (t("a"), t("b")), tight))
    assert report.admissions == 1 and report.peak_in_flight == 1
    assert report.status == "budget_exhausted"  # the sequential outcome as well
    assert (
        report.comparable()
        == run(Scenario("near-cap", (t("a"), t("b")), tight).sequential()).comparable()
    )
    assert dict(report.requests) == {"a": 1, "b": 0}


def test_a_rate_limited_single_attempt_call_fails_alone_and_is_charged_in_full() -> None:
    report = run(SCENARIOS["rate-limit-isolated"])
    assert outcomes(report) == {"a": F, "b": P, "c": S, "d": P}
    assert dict(report.requests) == {"a": 1, "b": 1, "c": 0, "d": 1}  # no retry, no join
    usage = report.usage
    assert usage.unmetered_model_calls == 1 and usage.verified_model_settlements == 2
    assert usage.input_tokens == 100 + 40 + 40  # the failed call at its full reservation


def test_each_adapter_keeps_its_own_retry_contract() -> None:
    report = run(SCENARIOS["retry-contracts-preserved"])
    assert dict(report.requests) == {"a": 3, "b": 1}  # b never inherits a's retries
    assert dict(report.backoff) == {"a": (0.25, 0.5), "b": ()}
    assert outcomes(report) == {"a": P, "b": F}
    assert report.usage.model_calls == 3 + 1


def test_an_exhausted_budget_stops_admission_without_a_request() -> None:
    report = run(SCENARIOS["budget-exhausted"])
    assert report.status == "budget_exhausted"
    assert outcomes(report) == {"a": P, "b": P, "c": N}
    assert dict(report.requests)["c"] == 0
    assert report.comparable() == run(SCENARIOS["budget-exhausted"].sequential()).comparable()


@pytest.mark.parametrize(
    "name, kind, close",
    [
        ("cancel-between-admission-and-fan-in", "cancelled", "cancelled"),
        ("revoke-between-admission-and-fan-in", "revoked", "policy_refused"),
    ],
)
def test_a_stop_between_admission_and_fan_in_settles_once_and_publishes_nothing(
    name: str, kind: str, close: str
) -> None:
    report = run(SCENARIOS[name])
    assert report.status == kind
    assert outcomes(report) == {"a": D, "b": D, "c": N}
    assert report.settlements == report.admissions == 2
    assert report.usage.outstanding_reservations == 0
    assert report.usage.closed_reason == close  # no later authorization is possible
    assert not [e for e in report.events if e[0] == "published"]
    assert dict(report.requests)["c"] == 0


def test_unknown_usage_is_charged_at_the_full_reservation_and_never_published() -> None:
    report = run(SCENARIOS["unknown-usage"])
    assert outcomes(report) == {"a": F, "b": F, "c": F}
    usage = report.usage
    assert usage.unmetered_model_calls == 3 and usage.verified_model_settlements == 0
    assert (usage.input_tokens, usage.output_tokens) == (300, 150)


def test_delayed_answers_do_not_change_what_is_published_or_charged() -> None:
    delayed = run(SCENARIOS["delayed-reverse-completion"])
    assert delayed.comparable() == run(SCENARIOS["sequential-baseline"]).comparable()


def test_the_ledger_refuses_a_second_settlement_of_one_reservation() -> None:
    ledger = BudgetLedger(limits(), clock=lambda: 0.0)
    reservation = ledger.authorize(BudgetRequest.model_call(input_tokens=10, output_tokens=5))
    ledger.settle(reservation, input_tokens=4, output_tokens=2)
    with pytest.raises(InvalidChargeError):
        ledger.settle(reservation, input_tokens=4, output_tokens=2)
    assert ledger.usage().verified_model_settlements == 1


def test_telemetry_is_identical_across_repeated_runs_and_content_free() -> None:
    for scenario in catalogue():
        first = run(scenario)
        for _ in range(5):
            assert run(scenario).events == first.events, scenario.name
        assert {event for event, _ in first.events} <= model.EVENTS
        assert {task for _, task in first.events} <= {task.task_id for task in scenario.tasks}


def test_two_workspaces_interleaved_on_threads_stay_independent() -> None:
    first, second = SCENARIOS["rate-limit-isolated"], SCENARIOS["budget-edge-serialized"]
    solo = (run(first).comparable(), run(second).comparable())
    together: dict[str, dict[str, object]] = {}

    def go(scenario: Scenario) -> None:
        together[scenario.name] = run(scenario).comparable()

    threads = [threading.Thread(target=go, args=(s,)) for s in (first, second)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert (together[first.name], together[second.name]) == solo


# --- negative controls -------------------------------------------------------------------------


def test_negative_control_a_third_overlapping_call_is_detected() -> None:
    three = Scenario("three", (t("a"), t("b"), t("c")), limits(), max_in_flight=3)
    report = run(three)
    assert report.peak_in_flight == 3
    assert "in_flight_above_cap" in violations(dataclasses.replace(three, max_in_flight=2), report)


def test_negative_control_an_early_join_is_detected() -> None:
    scenario = SCENARIOS["fork-join-a-first"]
    report = run(scenario)
    events = [e for e in report.events if e != ("admitted", "c")]
    events.insert(0, ("admitted", "c"))
    tampered = dataclasses.replace(report, events=tuple(events))
    assert "early_join:c" in violations(scenario, tampered)


def test_negative_control_completion_order_publication_is_detected() -> None:
    scenario = SCENARIOS["delayed-reverse-completion"]
    report = run(scenario)
    events = [e for e in report.events if e[0] != "published"]
    events += [("published", "b"), ("published", "a"), ("published", "c")]
    tampered = dataclasses.replace(report, events=tuple(events))
    assert "publication_not_in_plan_order" in violations(scenario, tampered)


def test_negative_control_a_lost_or_duplicate_settlement_is_detected() -> None:
    scenario = SCENARIOS["bounded-two-of-three"]
    report = run(scenario)
    for settlements in (report.settlements - 1, report.settlements + 1):
        tampered = dataclasses.replace(report, settlements=settlements)
        assert "settlement_not_exactly_once" in violations(scenario, tampered)


def test_negative_control_an_inherited_retry_is_detected() -> None:
    scenario = SCENARIOS["retry-contracts-preserved"]
    report = run(scenario)
    tampered = dataclasses.replace(report, requests=(("a", 3), ("b", 2)))
    assert "retry_beyond_contract:b" in violations(scenario, tampered)


def test_negative_control_a_late_result_published_after_a_stop_is_detected() -> None:
    scenario = SCENARIOS["cancel-between-admission-and-fan-in"]
    report = run(scenario)
    tampered = dataclasses.replace(report, events=(*report.events, ("published", "a")))
    found = violations(scenario, tampered)
    assert "late_result_published" in found


def test_negative_control_naive_admission_is_not_equivalent_to_sequential() -> None:
    scenario = dataclasses.replace(SCENARIOS["budget-edge-serialized"], admission=Admission.NAIVE)
    assert run(scenario).comparable() != run(scenario.sequential()).comparable()


# --- boundaries ---------------------------------------------------------------------------------


def test_no_runtime_module_imports_the_reference_model() -> None:
    offenders = []
    for folder in ("src", "apps", "packages/investigation", "packages/analytics"):
        for path in (ROOT / folder).rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = (
                    [node.module or ""]
                    if isinstance(node, ast.ImportFrom)
                    else [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else []
                )
                if any("dispatch_admission" in name for name in names):
                    offenders.append(str(path.relative_to(ROOT)))
    assert offenders == []


def test_the_evidence_is_labelled_scripted_and_serializable() -> None:
    assert model.EVIDENCE_KIND == "scripted"
    payload = json.dumps([run(s).summary() for s in catalogue()])
    assert "measured" not in payload


def test_inputs_are_validated() -> None:
    with pytest.raises(ValueError):
        run(Scenario("zero", (t("a"),), limits(), max_in_flight=0))
    with pytest.raises(ValueError):
        run(Scenario("dupe", (t("a"), t("a")), limits()))
    assert Behaviour.RATE_LIMITED.value == "rate_limited"
    assert Interrupt("cancelled", "a").kind == "cancelled"
