"""INV-13 (#150) preparation: invariants a capped parallel dispatcher must keep, pinned today.

Parallel specialist dispatch is **not** enabled and nothing here enables it (its hard
dependencies #147 and #148 are open). These tests run against the existing sequential policy,
ledger, and specialists, and record:

- the sequential reference a parallel run must reproduce (plan-order merge, joins only after
  every prerequisite succeeded, at most one running task);
- the ledger's admission rule under overlapping reservations, including where it makes an
  overlapping run diverge from the sequential one (MEASURED below);
- that specialists keep no shared mutable state;
- that no investigation module can fan out today.

Gateway-level overlap (``concurrent_call``) and two guarded writers in one step are already pinned
by ``tests/test_investigation_tool_gateway.py``, ``tests/test_investigation_sql_gateway.py``, and
``tests/test_investigation_checkpoint.py::test_two_guarded_writers_in_one_step_fail_closed``.
"""

from __future__ import annotations

import ast
import inspect
import itertools
import threading
from pathlib import Path
from typing import Any

import pytest

from packages.investigation.budget import (
    EXECUTION_LIMITS,
    BudgetExhaustedError,
    BudgetLedger,
    BudgetLimits,
    BudgetRequest,
)
from packages.investigation.contracts import PlanTask, TaskOutcome
from packages.investigation.dispatch import (
    ActionKind,
    DispatchSignals,
    next_action,
    ready_task,
)
from packages.investigation.state import InvestigationStateView, TaskRecord, restore_state
from src.investigation import document_researcher, sql_analyst
from src.investigation.document_researcher import DocumentResearcher
from src.investigation.sql_analyst import SQLAnalyst
from tests.investigation_fixtures import document_task, plan_of, running_state, sql_task

ROOT = Path(__file__).resolve().parents[1]
GO = DispatchSignals()


def _record(task_id: str, status: str) -> dict[str, Any]:
    outcome = None
    if status not in {"pending", "running"}:
        outcome = TaskOutcome(
            task_id=task_id,
            status=status,
            attempts=1,
            error_category=None if status == "succeeded" else "timeout",
        )
    return TaskRecord(
        task_id=task_id,
        status=status,
        attempts=0 if status == "pending" else 1,
        outcome=outcome,
    ).model_dump(mode="json")


def _view(plan: Any, tasks: dict[str, str]) -> InvestigationStateView:
    records: dict[str, Any] = {tid: _record(tid, status) for tid, status in tasks.items()}
    state = running_state(plan=plan, **records)
    state["status"] = "running"
    return restore_state(state)


def _fork_join() -> Any:
    """``a`` and ``b`` are independent, ``c`` joins them, ``d`` is independent of all three."""
    return plan_of(
        sql_task("a"),
        document_task("b"),
        sql_task("c", depends_on=("a", "b")),
        document_task("d"),
    )


def _frontier(view: InvestigationStateView, plan: Any) -> list[str]:
    """Every task a dispatcher could start now, in plan order (what a cap of two would draw on)."""
    tasks: tuple[PlanTask, ...] = tuple(plan.tasks)
    return [
        task.id
        for task in tasks
        if view.tasks[task.id].status == "pending"
        and all(view.tasks[dep].status == "succeeded" for dep in task.depends_on)
    ]


# --- the sequential reference --------------------------------------------------------------------


def test_the_sequential_reference_for_a_fork_join_plan_is_plan_order() -> None:
    plan = _fork_join()
    statuses = {task.id: "pending" for task in plan.tasks}
    started: list[str] = []
    frontiers: list[list[str]] = []
    for _ in range(10):
        view = _view(plan, statuses)
        assert sum(status == "running" for status in statuses.values()) <= 1
        action = next_action(view, GO)
        if action.kind is ActionKind.FINISH_RUN:
            break
        assert action.kind is ActionKind.START_TASK and action.task_id is not None
        frontier = _frontier(view, plan)
        frontiers.append(frontier)
        assert action.task_id == frontier[0]  # the merge order is plan order
        started.append(action.task_id)
        statuses[action.task_id] = "succeeded"
    assert started == ["a", "b", "c", "d"]
    # At the start three tasks are independent: a cap of two must draw them in plan order.
    assert frontiers[0] == ["a", "b", "d"]
    assert frontiers[2] == ["c", "d"]  # the join is ready only after both prerequisites


# Two running prerequisites are not a sequential state at all (``concurrent_running``).
_PREREQUISITES = [
    pair
    for pair in itertools.product(["pending", "running", "succeeded", "failed"], repeat=2)
    if pair != ("running", "running")
]


@pytest.mark.parametrize(("first", "second"), _PREREQUISITES)
def test_a_join_is_never_ready_before_every_prerequisite_succeeded(first: str, second: str) -> None:
    plan = _fork_join()
    view = _view(plan, {"a": first, "b": second, "c": "pending", "d": "succeeded"})
    ready = ready_task(view)
    joined = ready is not None and ready.id == "c"
    assert joined == (first == "succeeded" and second == "succeeded")
    if "failed" in (first, second) and "running" not in (first, second):
        action = next_action(view, GO)
        assert (action.kind, action.task_id, action.skip_reason) == (
            ActionKind.SKIP_TASK,
            "c",
            "dependency_failed",
        )


# --- ledger admission under overlap ---------------------------------------------------------------


def _tight(input_tokens: int) -> BudgetLimits:
    return EXECUTION_LIMITS.model_copy(update={"input_tokens": input_tokens})


def test_overlapping_reservations_can_exhaust_a_budget_the_sequential_order_fits() -> None:
    """MEASURED divergence: admission counts outstanding reservations at their full size.

    Two calls each reserve 100 input tokens and really use 40, under a 150-token limit.
    Sequentially the first settles at 40 before the second reserves (40 + 100 <= 150), so both
    run. Overlapped, the second sees 100 reserved and is refused (100 + 100 > 150), which also
    closes the ledger as ``exhausted`` for the whole investigation. INV-13's acceptance ("results
    equal sequential runs") therefore cannot hold at budget edges without a design decision.
    """
    request = BudgetRequest.model_call(input_tokens=100, output_tokens=10)

    sequential = BudgetLedger(_tight(150))
    first = sequential.authorize(request)
    sequential.settle(first, input_tokens=40, output_tokens=5)
    second = sequential.authorize(request)
    sequential.settle(second, input_tokens=40, output_tokens=5)
    assert sequential.usage().closed_reason is None and sequential.usage().input_tokens == 80

    overlapped = BudgetLedger(_tight(150))
    held = overlapped.authorize(request)
    with pytest.raises(BudgetExhaustedError):
        overlapped.authorize(request)
    usage = overlapped.usage()
    assert usage.closed_reason == "exhausted" and usage.outstanding_reservations == 1
    # The call already in flight still settles after the closure: nothing is lost or double-charged.
    settled = overlapped.settle(held, input_tokens=40, output_tokens=5)
    assert settled.input_tokens == 40 and settled.outstanding_reservations == 0


def test_two_workers_paused_at_admission_with_room_for_one_admit_exactly_one() -> None:
    ledger = BudgetLedger(_tight(150))
    request = BudgetRequest.model_call(input_tokens=100, output_tokens=10)
    barrier = threading.Barrier(2)
    outcomes: list[str] = []
    guard = threading.Lock()

    def worker() -> None:
        barrier.wait()
        try:
            reservation = ledger.authorize(request)
        except BudgetExhaustedError:
            with guard:
                outcomes.append("refused")
            return
        with guard:
            outcomes.append("admitted")
        ledger.settle(reservation, input_tokens=100, output_tokens=10)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert sorted(outcomes) == ["admitted", "refused"]
    usage = ledger.usage()
    assert usage.model_calls == 1 and usage.input_tokens == 100
    assert usage.outstanding_reservations == 0 and usage.closed_reason == "exhausted"


# --- specialists keep no shared mutable state -----------------------------------------------------


@pytest.mark.parametrize("specialist", [SQLAnalyst, DocumentResearcher])
def test_specialist_classes_hold_no_shared_mutable_state(specialist: type) -> None:
    shared = {
        name: value
        for name, value in vars(specialist).items()
        if not name.startswith("__")
        and not inspect.isfunction(value)
        and not isinstance(value, property | staticmethod | classmethod)
    }
    assert set(shared) == {"role"}  # an enum member: immutable
    one, two = specialist("a"), specialist("b")
    assert vars(one) is not vars(two)
    assert one.task_id == "a" and two.task_id == "b"


@pytest.mark.parametrize("module", [sql_analyst, document_researcher])
def test_specialist_modules_define_no_mutable_globals(module: Any) -> None:
    tree = ast.parse(Path(module.__file__).read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign | ast.AnnAssign) and node.value is not None:
            assert not isinstance(
                node.value, ast.List | ast.Dict | ast.Set | ast.ListComp | ast.DictComp
            ), ast.unparse(node)
            if isinstance(node.value, ast.Call):
                assert ast.unparse(node.value.func) not in {"list", "dict", "set", "defaultdict"}


# --- nothing fans out today -----------------------------------------------------------------------


def _investigation_modules() -> list[Path]:
    return sorted(
        [
            *(ROOT / "packages" / "investigation").glob("*.py"),
            *(ROOT / "src" / "investigation").glob("*.py"),
            *(ROOT / "src" / "orchestration").glob("investigation_*.py"),
            ROOT / "src" / "orchestration" / "tool_gateway.py",
        ]
    )


def test_no_investigation_module_can_fan_out_work() -> None:
    """With no flag, concurrency stays one: no ``Send``, thread pool, or task group is reachable.

    INV-13 changes this test deliberately, behind an off-by-default setting, with approval.
    """
    banned_names = {"Send", "ThreadPoolExecutor", "ProcessPoolExecutor", "TaskGroup", "gather"}
    found: list[str] = []
    for path in _investigation_modules():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                names = {alias.name for alias in node.names}
                if names & banned_names:
                    found.append(f"{path.name}: from {node.module} import {sorted(names)}")
            elif isinstance(node, ast.Attribute) and node.attr in banned_names:
                found.append(f"{path.name}: .{node.attr}")
    assert found == []
