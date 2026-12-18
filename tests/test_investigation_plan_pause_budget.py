"""Waiting for plan approval is charged to no ledger (ADR 0025 decision 4, #149 groundwork).

ADR 0025 rests on a structural fact it says no test pinned: the planning ledger is closed as
``completed`` before the record reaches ``awaiting_plan_approval``, and the execution ledger is
created only after the grant is consumed. A durable checkpoint at that pause therefore carries no
open ledger, and any downtime spent waiting there is neither charged nor credited. These tests pin
today's in-process behaviour; they restore nothing.
"""

from __future__ import annotations

import json
from collections.abc import Iterator

import pytest

from packages.investigation import EXECUTION_LIMITS, InvestigationStatus
from packages.investigation.budget import PLANNING_LIMITS
from src.orchestration.investigation_proposal import InvestigationProposalRun
from tests.investigation_execution_fakes import execution, reset_replay_registry
from tests.investigation_fixtures import plan_of, sql_task
from tests.investigation_planning_fakes import Cancellation as PlanningCancellation
from tests.investigation_planning_fakes import (
    FakeClock,
    ScriptedDeadlineAdapter,
    authority,
    context,
    evidence,
    pricing,
)
from tests.investigation_planning_fakes import LiveAuthority as PlanningLive

S = InvestigationStatus
# Far beyond both wall-clock limits (30 s planning, 240 s execution), still inside the 24-hour
# approval window, which is measured on the separate wall clock.
DOWNTIME_SECONDS = 10_000.0


@pytest.fixture(autouse=True)
def _fresh_replay_registry() -> Iterator[None]:
    reset_replay_registry()
    yield
    reset_replay_registry()


def _proposal(clock: FakeClock) -> InvestigationProposalRun:
    plan = plan_of(sql_task("trend"))
    text = json.dumps({"plan": plan.model_dump(mode="json"), "missing_information": []})
    run = InvestigationProposalRun(
        authority=authority(),
        context=context(),
        adapter=ScriptedDeadlineAdapter(answers=[text]),
        evidence=evidence(),
        pricing=pricing(),
        live=PlanningLive(),
        cancellation=PlanningCancellation(),
        clock=clock,
    )
    run.run()
    return run


def test_the_planning_ledger_is_closed_before_the_plan_approval_pause() -> None:
    clock = FakeClock()
    run = _proposal(clock)
    view = run.state()
    assert view.status is S.AWAITING_PLAN_APPROVAL
    assert view.proposal_record is not None
    usage = view.proposal_record.planning_usage
    assert usage.closed_reason == "completed"
    assert usage.outstanding_reservations == 0
    assert usage.elapsed_seconds <= PLANNING_LIMITS.wall_clock_seconds
    assert view.budget_usage is None  # no execution ledger exists at this pause


def test_waiting_at_the_plan_pause_changes_no_recorded_planning_usage() -> None:
    clock = FakeClock()
    run = _proposal(clock)
    before = run.state()
    clock.advance(DOWNTIME_SECONDS)
    after = run.state()
    assert after.proposal_record == before.proposal_record
    assert after.status is S.AWAITING_PLAN_APPROVAL  # waiting alone never exhausts or expires


def test_execution_after_a_long_plan_pause_starts_a_fresh_ledger_and_is_not_charged_for_it() -> (
    None
):
    clock = FakeClock()
    run = _proposal(clock)
    clock.advance(DOWNTIME_SECONDS)
    e = execution(plan=plan_of(sql_task("trend")), proposal=run, ledger_clock=clock)
    result = e.run.run()
    assert result.status is S.COMPLETED
    usage = e.run.ledger.usage()
    assert usage.elapsed_seconds < EXECUTION_LIMITS.wall_clock_seconds
    assert usage.closed_reason == "completed"
    planning = run.state().proposal_record
    assert planning is not None
    assert planning.planning_usage.closed_reason == "completed"  # never reopened
