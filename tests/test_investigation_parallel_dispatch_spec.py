"""INV-13 (#150) acceptance skeletons: bounded parallel specialist dispatch (gated, unbuilt).

Each test binds one acceptance row in ``docs/agents/briefs/150-inv13-parallel-dispatch.md`` to the
EVAL-3 S1b reference model (``packages/evaluation/dispatch_admission.py``). The runtime entry point
below does not exist yet, so every test is a **strict** xfail: when INV-13 implements
``runtime_dispatch``, a passing test turns into an XPASS failure, and its marker must be removed
deliberately. Nothing here activates parallel execution; investigations remain sequential.
"""

from __future__ import annotations

import pytest

from packages.evaluation import dispatch_admission as model

pytestmark = pytest.mark.xfail(
    raises=NotImplementedError,
    strict=True,
    reason="INV-13 is gated on EVAL-2, EVAL-3 S2 and a reviewed provider concurrency decision",
)

SCENARIOS = {scenario.name: scenario for scenario in model.catalogue()}


def runtime_dispatch(scenario: model.Scenario) -> model.RunReport:
    """INV-13 S5 replaces this with the real port, admission, and fan-in runtime under the flag."""
    raise NotImplementedError("INV-13 runtime dispatch does not exist")


def assert_matches_reference(name: str) -> None:
    scenario = SCENARIOS[name]
    runtime = runtime_dispatch(scenario)
    reference = model.run(scenario)
    assert model.violations(scenario, runtime) == []
    assert runtime.comparable() == reference.comparable()
    assert runtime.events == reference.events


@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_catalogue_parity(name: str) -> None:
    assert_matches_reference(name)


def test_budget_edge_matches_sequential() -> None:
    scenario = SCENARIOS["budget-edge-serialized"]
    assert runtime_dispatch(scenario).comparable() == model.run(scenario.sequential()).comparable()


def test_no_third_worker() -> None:
    report = runtime_dispatch(SCENARIOS["bounded-two-of-three"])
    assert report.peak_in_flight == 2


def test_publication_in_plan_order() -> None:
    assert_matches_reference("delayed-reverse-completion")


def test_stop_between_admission_and_fan_in() -> None:
    assert_matches_reference("cancel-between-admission-and-fan-in")
    assert_matches_reference("revoke-between-admission-and-fan-in")


def test_late_result_discarded() -> None:
    report = runtime_dispatch(SCENARIOS["cancel-between-admission-and-fan-in"])
    assert not [event for event in report.events if event[0] == "published"]


def test_flag_off_is_sequential() -> None:
    report = runtime_dispatch(SCENARIOS["bounded-two-of-three"].sequential())
    assert report.peak_in_flight == 1


@pytest.mark.parametrize(
    "row",
    [
        "ports_share_only_the_ledger",
        "shared_gateway_still_refuses_overlap",
        "cross_workspace_never_merged",
        "no_duplicate_audit",
        "unreviewed_adapter_is_sequential",
        "pending_sql_wave_parks",
    ],
)
def test_runtime_only_rows(row: str) -> None:
    """Rows that need the real ports, gateway, audit sink, or SQL wave; no model counterpart."""
    runtime_dispatch(SCENARIOS["sequential-baseline"])
