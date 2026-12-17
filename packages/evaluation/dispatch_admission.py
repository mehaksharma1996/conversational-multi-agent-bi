"""EVAL-3 S1b: a deterministic reference model of bounded parallel dispatch (offline, scripted).

This is **evaluation evidence, not runtime**. Nothing in ``src/``, ``apps/``, or
``packages/investigation`` may import it (a boundary test enforces this), and investigations still
run specialists sequentially. It exists so INV-13 (#150) has an executable statement of the ADR 0025
INV-13.1-13.3 contract to be verified against, and so the measured admission constraint is pinned.

The model drives the **real** ``BudgetLedger`` from worker threads gated by events, so the driver
chooses every completion order exactly and no result depends on timing:

* at most ``max_in_flight`` specialist calls overlap (a thread pool of that size, counted under a
  lock by the scripted provider);
* only independent, eligible tasks are admitted, in plan order; a task whose prerequisite failed is
  skipped without a reservation, and a join is never admitted before all its prerequisites settle;
* one writer (the driver thread) settles each admitted reservation exactly once and publishes
  results in **plan order**, whatever the completion order;
* after cancellation or consent revocation nothing new is admitted, admitted work is still settled
  once, and its late results are disposed of, never published;
* each adapter keeps its own retry contract: a single-attempt adapter sends one request; a retrying
  one backs off on a fixed schedule within its own reservation;
* two admission rules are modelled. ``NAIVE`` reserves whenever a slot is free, which reproduces
  the ADR 0025 divergence (two 100-token reservations under a 150-token cap close the ledger even
  though sequential execution fits). ``SERIALIZED`` defers admission, in plan order, while in-flight
  reservations leave too little headroom, without issuing a refusal that would close the ledger.

Telemetry is a tuple of ``(event, task_id)`` pairs from a fixed vocabulary with synthetic task IDs:
no content can enter it. Nothing here contacts a provider or measures real concurrency behaviour.
"""

from __future__ import annotations

import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Literal

from packages.investigation.budget import (
    BudgetError,
    BudgetLedger,
    BudgetLimits,
    BudgetRequest,
    BudgetUsage,
    Reservation,
)

EVIDENCE_KIND = "scripted"  # never "measured": no provider is contacted
BACKOFF_SECONDS = (0.25, 0.5)  # the bounded workflow clients' fixed schedule (EVAL-3 S1)
GATE_TIMEOUT_SECONDS = 10.0  # a safety net against a hung test, never reached when correct

EVENTS = frozenset(
    {
        "admitted",
        "deferred",
        "skipped",
        "refused",
        "settled_reported",
        "settled_unknown",
        "published",
        "failed",
        "discarded",
        "not_admitted",
        "cancelled",
        "revoked",
    }
)


class Admission(StrEnum):
    NAIVE = "naive"
    SERIALIZED = "serialized"


class Behaviour(StrEnum):
    """What the scripted provider does for one request."""

    OK = "ok"
    RATE_LIMITED = "rate_limited"  # a 429: no tokens generated, nothing reported
    MALFORMED = "malformed"  # an answer that cannot be decoded: usage unknown
    MISSING_USAGE = "missing_usage"  # an answer without usage: usage unknown
    PROVIDER_ERROR = "provider_error"  # a 5xx or transport fault: usage unknown


class TaskResult(StrEnum):
    PUBLISHED = "published"
    FAILED = "failed"
    SKIPPED = "skipped"  # a prerequisite failed or was never run: no reservation
    DISCARDED = "discarded"  # settled after cancellation or revocation; never published
    NOT_ADMITTED = "not_admitted"  # the run stopped first: no reservation, no request


@dataclass(frozen=True)
class ScriptedTask:
    task_id: str
    depends_on: tuple[str, ...] = ()
    reserve_input: int = 100
    reserve_output: int = 50
    used_input: int = 40
    used_output: int = 10
    behaviours: tuple[Behaviour, ...] = (Behaviour.OK,)  # per attempt; the last one repeats
    max_attempts: int = 1  # the adapter's own retry contract; 1 is a single-attempt adapter

    def request(self) -> BudgetRequest:
        """One reservation covers every attempt the adapter's contract allows."""
        return BudgetRequest(
            model_calls=self.max_attempts,
            input_tokens=self.reserve_input * self.max_attempts,
            output_tokens=self.reserve_output * self.max_attempts,
        )


@dataclass(frozen=True)
class Interrupt:
    kind: Literal["cancelled", "revoked"]
    after_admission_of: str


@dataclass(frozen=True)
class Scenario:
    name: str
    tasks: tuple[ScriptedTask, ...]
    limits: BudgetLimits
    max_in_flight: int = 2
    admission: Admission = Admission.SERIALIZED
    release_order: tuple[str, ...] = ()  # completion order; unlisted work completes in plan order
    interrupt: Interrupt | None = None

    def sequential(self) -> Scenario:
        """The sequential reference: the same fixtures with one specialist at a time."""
        return Scenario(
            name=f"{self.name}/sequential",
            tasks=self.tasks,
            limits=self.limits,
            max_in_flight=1,
            admission=Admission.SERIALIZED,
            interrupt=self.interrupt,
        )


@dataclass(frozen=True)
class RunReport:
    outcomes: tuple[tuple[str, TaskResult], ...]  # plan order
    status: Literal["completed", "budget_exhausted", "cancelled", "revoked"]
    usage: BudgetUsage
    peak_in_flight: int
    requests: tuple[tuple[str, int], ...]  # provider requests per task, plan order
    admissions: int
    settlements: int
    events: tuple[tuple[str, str], ...]
    backoff: tuple[tuple[str, tuple[float, ...]], ...]  # recorded sleeps per task, plan order

    def comparable(self) -> dict[str, Any]:
        """What must equal the sequential reference: results, status, and charged operations."""
        charged = self.usage.model_dump(exclude={"elapsed_seconds"})
        return {"outcomes": self.outcomes, "status": self.status, "usage": charged}

    def summary(self) -> dict[str, Any]:
        """A content-free, JSON-ready record of the run."""
        return {
            "status": self.status,
            "outcomes": [[task, result.value] for task, result in self.outcomes],
            "peak_in_flight": self.peak_in_flight,
            "requests": dict(self.requests),
            "admissions": self.admissions,
            "settlements": self.settlements,
            "usage": self.usage.model_dump(exclude={"elapsed_seconds"}),
            "events": [list(event) for event in self.events],
        }


@dataclass
class _Outcome:
    behaviour: Behaviour
    attempts: int
    sleeps: tuple[float, ...]


@dataclass
class _Provider:
    """Scripted provider: each task's first request blocks until the driver opens its gate."""

    tasks: tuple[ScriptedTask, ...]
    lock: threading.Lock = field(default_factory=threading.Lock)
    in_flight: int = 0
    peak: int = 0
    requests: dict[str, int] = field(default_factory=dict)
    gates: dict[str, threading.Event] = field(default_factory=dict)
    started: dict[str, threading.Event] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for task in self.tasks:
            self.requests[task.task_id] = 0
            self.gates[task.task_id] = threading.Event()
            self.started[task.task_id] = threading.Event()

    def call(self, task: ScriptedTask, attempt: int) -> Behaviour:
        with self.lock:
            self.in_flight += 1
            self.peak = max(self.peak, self.in_flight)
            self.requests[task.task_id] += 1
        try:
            self.started[task.task_id].set()
            if not self.gates[task.task_id].wait(GATE_TIMEOUT_SECONDS):
                raise RuntimeError("gate_never_released")
        finally:
            with self.lock:
                self.in_flight -= 1
        return task.behaviours[min(attempt, len(task.behaviours) - 1)]


def _work(task: ScriptedTask, provider: _Provider) -> _Outcome:
    """A worker: calls the provider under the adapter's own retry contract. Writes no state."""
    sleeps: list[float] = []
    behaviour = Behaviour.PROVIDER_ERROR
    for attempt in range(task.max_attempts):
        behaviour = provider.call(task, attempt)
        if behaviour is Behaviour.RATE_LIMITED and attempt + 1 < task.max_attempts:
            sleeps.append(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])
            continue
        return _Outcome(behaviour, attempt + 1, tuple(sleeps))
    return _Outcome(behaviour, task.max_attempts, tuple(sleeps))


def run(scenario: Scenario) -> RunReport:
    """Run ``scenario`` deterministically against a real ``BudgetLedger``."""
    if scenario.max_in_flight < 1:
        raise ValueError("max_in_flight must be at least 1.")
    ids = [task.task_id for task in scenario.tasks]
    if len(set(ids)) != len(ids):
        raise ValueError("task IDs must be unique.")
    ledger = BudgetLedger(scenario.limits, clock=lambda: 0.0)
    provider = _Provider(scenario.tasks)
    pending = list(scenario.tasks)
    results: dict[str, TaskResult] = {}
    succeeded: set[str] = set()
    in_flight: dict[str, tuple[Future[_Outcome], Reservation]] = {}
    backoff: dict[str, tuple[float, ...]] = {}
    events: list[tuple[str, str]] = []
    deferred: set[str] = set()
    release = list(scenario.release_order)
    stopped: Literal["budget_exhausted", "cancelled", "revoked"] | None = None
    admissions = settlements = 0

    def emit(event: str, task_id: str) -> None:
        assert event in EVENTS
        events.append((event, task_id))

    with ThreadPoolExecutor(max_workers=scenario.max_in_flight) as pool:
        while True:
            # 1. Admission: independent, eligible tasks in plan order, never past the slot cap.
            for task in list(pending) if stopped is None else []:
                if len(in_flight) >= scenario.max_in_flight:
                    break
                if any(results.get(d) not in (None, TaskResult.PUBLISHED) for d in task.depends_on):
                    pending.remove(task)
                    results[task.task_id] = TaskResult.SKIPPED
                    emit("skipped", task.task_id)
                    continue
                if not all(d in succeeded for d in task.depends_on):
                    continue  # a join waits for every prerequisite to settle
                request = task.request()
                if (
                    scenario.admission is Admission.SERIALIZED
                    and in_flight
                    and not ledger.can_authorize(request)
                ):
                    if task.task_id not in deferred:
                        deferred.add(task.task_id)
                        emit("deferred", task.task_id)
                    break  # nothing later in the plan overtakes a deferred task
                try:
                    reservation = ledger.authorize(request)
                except BudgetError:
                    emit("refused", task.task_id)
                    stopped = "budget_exhausted"
                    break
                pending.remove(task)
                admissions += 1
                emit("admitted", task.task_id)
                future = pool.submit(_work, task, provider)
                if not provider.started[task.task_id].wait(GATE_TIMEOUT_SECONDS):
                    raise RuntimeError("worker_never_started")
                in_flight[task.task_id] = (future, reservation)
                if scenario.interrupt and scenario.interrupt.after_admission_of == task.task_id:
                    stopped = scenario.interrupt.kind
                    ledger.close("cancelled" if stopped == "cancelled" else "policy_refused")
                    emit(stopped, task.task_id)
                    break
            if not in_flight:
                break

            # 2. Completion: the driver chooses which in-flight call answers next.
            chosen = next((t for t in release if t in in_flight), None)
            if chosen is None:
                chosen = next(t for t in ids if t in in_flight)
            else:
                release.remove(chosen)
            provider.gates[chosen].set()
            future, reservation = in_flight.pop(chosen)
            outcome = future.result(timeout=GATE_TIMEOUT_SECONDS)
            backoff[chosen] = outcome.sleeps
            task = next(t for t in scenario.tasks if t.task_id == chosen)

            # 3. The single writer: settle exactly once, then publish, fail, or discard.
            try:
                if outcome.behaviour is Behaviour.OK:
                    ledger.settle(
                        reservation,
                        input_tokens=task.used_input,
                        output_tokens=task.used_output,
                        model_calls=outcome.attempts,
                    )
                    emit("settled_reported", chosen)
                else:
                    ledger.settle(reservation, usage_complete=False)
                    emit("settled_unknown", chosen)
            except BudgetError:
                emit("settled_unknown", chosen)  # charged and closed by the ledger itself
                stopped = stopped or "budget_exhausted"
            settlements += 1
            if stopped in ("cancelled", "revoked"):
                results[chosen] = TaskResult.DISCARDED
                emit("discarded", chosen)
            elif outcome.behaviour is Behaviour.OK:
                results[chosen] = TaskResult.PUBLISHED
                succeeded.add(chosen)
            else:
                results[chosen] = TaskResult.FAILED
                emit("failed", chosen)
            if stopped is None and ledger.closed_reason is not None:
                stopped = "budget_exhausted"

    for task in pending:
        results[task.task_id] = TaskResult.NOT_ADMITTED
        emit("not_admitted", task.task_id)
    # Fan-in: publication follows the plan order, never the completion order.
    for task_id in ids:
        if results[task_id] is TaskResult.PUBLISHED:
            emit("published", task_id)
    return RunReport(
        outcomes=tuple((task_id, results[task_id]) for task_id in ids),
        status=stopped or "completed",
        usage=ledger.usage(),
        peak_in_flight=provider.peak,
        requests=tuple((task_id, provider.requests[task_id]) for task_id in ids),
        admissions=admissions,
        settlements=settlements,
        events=tuple(events),
        backoff=tuple((task_id, backoff.get(task_id, ())) for task_id in ids),
    )


def violations(scenario: Scenario, report: RunReport) -> list[str]:
    """The invariants every run must satisfy; an empty list means all hold."""
    found: list[str] = []
    tasks = {task.task_id: task for task in scenario.tasks}
    requests = dict(report.requests)
    if report.peak_in_flight > scenario.max_in_flight:
        found.append("in_flight_above_cap")
    if report.settlements != report.admissions:
        found.append("settlement_not_exactly_once")
    if report.usage.outstanding_reservations:
        found.append("reservation_outstanding")
    for task_id, result in report.outcomes:
        if requests[task_id] > tasks[task_id].max_attempts:
            found.append(f"retry_beyond_contract:{task_id}")
        if result in (TaskResult.SKIPPED, TaskResult.NOT_ADMITTED) and requests[task_id]:
            found.append(f"unadmitted_request:{task_id}")
    admitted_at = {t: i for i, (e, t) in enumerate(report.events) if e == "admitted"}
    settled_at = {t: i for i, (e, t) in enumerate(report.events) if e.startswith("settled_")}
    for task_id, at in admitted_at.items():
        if any(settled_at.get(d, len(report.events)) > at for d in tasks[task_id].depends_on):
            found.append(f"early_join:{task_id}")
    published = [t for e, t in report.events if e == "published"]
    if published != [t for t, r in report.outcomes if r is TaskResult.PUBLISHED]:
        found.append("publication_not_in_plan_order")
    if report.status in ("cancelled", "revoked") and published:
        stop_at = next(i for i, (e, _) in enumerate(report.events) if e == report.status)
        late = [t for t, at in settled_at.items() if at > stop_at and t in published]
        if late:
            found.append("late_result_published")
    if any(event not in EVENTS for event, _ in report.events):
        found.append("unknown_event")
    return found


def limits(
    *, model_calls: int = 30, input_tokens: int = 150_000, output_tokens: int = 25_000
) -> BudgetLimits:
    """Execution-shaped limits with only the model dimensions varied."""
    return BudgetLimits(
        model_calls=model_calls,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        sql_executions=15,
        retrievals=8,
        task_attempts=12,
        replan_rounds=2,
        critic_rounds=2,
        wall_clock_seconds=240.0,
    )


def _t(task_id: str, *depends_on: str, **values: Any) -> ScriptedTask:
    return ScriptedTask(task_id, tuple(depends_on), **values)


def catalogue() -> tuple[Scenario, ...]:
    """The scripted scenario set behind the EVAL-3 S1b acceptance matrix."""
    fork_join = (_t("a"), _t("b"), _t("c", "a", "b"))
    three = (_t("a"), _t("b"), _t("c"))
    edge = limits(input_tokens=150)
    edge_tasks = (_t("a"), _t("b"))
    return (
        Scenario("sequential-baseline", three, limits(), max_in_flight=1),
        Scenario("bounded-two-of-three", three, limits()),
        Scenario("fork-join-a-first", fork_join, limits(), release_order=("a", "b")),
        Scenario("fork-join-b-first", fork_join, limits(), release_order=("b", "a")),
        Scenario("budget-edge-naive", edge_tasks, edge, admission=Admission.NAIVE),
        Scenario("budget-edge-serialized", edge_tasks, edge),
        Scenario(
            "rate-limit-isolated",
            (_t("a", behaviours=(Behaviour.RATE_LIMITED,)), _t("b"), _t("c", "a"), _t("d", "b")),
            limits(),
        ),
        Scenario(
            "retry-contracts-preserved",
            (
                _t(
                    "a",
                    max_attempts=3,
                    behaviours=(Behaviour.RATE_LIMITED, Behaviour.RATE_LIMITED, Behaviour.OK),
                ),
                _t("b", behaviours=(Behaviour.RATE_LIMITED,)),
            ),
            limits(),
        ),
        Scenario("budget-exhausted", three, limits(model_calls=2), admission=Admission.NAIVE),
        Scenario(
            "cancel-between-admission-and-fan-in",
            three,
            limits(),
            release_order=("b", "a"),
            interrupt=Interrupt("cancelled", "b"),
        ),
        Scenario(
            "revoke-between-admission-and-fan-in",
            three,
            limits(),
            interrupt=Interrupt("revoked", "b"),
        ),
        Scenario(
            "unknown-usage",
            (
                _t("a", behaviours=(Behaviour.MALFORMED,)),
                _t("b", behaviours=(Behaviour.MISSING_USAGE,)),
                _t("c", behaviours=(Behaviour.PROVIDER_ERROR,)),
            ),
            limits(),
        ),
        Scenario("delayed-reverse-completion", three, limits(), release_order=("b", "a", "c")),
    )
