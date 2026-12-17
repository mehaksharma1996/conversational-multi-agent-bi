"""PROD-1: provider-fault matrix with cross-scenario accounting invariants (offline).

Every scenario drives the real ``OpenAIResponsesBoundedAdapter`` through the real
``InvestigationPlanningGateway`` or ``InvestigationToolGateway`` over a scripted
``httpx.MockTransport`` (the S3 harness in ``tests/test_prod1_gateway_integration.py``). For each
provider fault (rate limits that carry ``Retry-After``, server errors, malformed and partial
bodies, missing usage, unexpected exceptions, delayed answers), the same invariants must hold:

* **I1 accounted:** every create ``POST`` the provider saw is one ledger model call, and there is
  never more than one per logical operation (no hidden retry, even when ``Retry-After`` invites
  one).
* **I2 settled once:** each model call is settled exactly once, as measured usage or as the full
  unverified reservation, and no reservation is left outstanding.
* **I3 fail closed:** a fault never yields a proposal or successful evidence.
* **I4 bounded:** no request starts after, or could run past, the ledger deadline.
* **I5 halted:** once a create may exist at the provider, the same adapter sends nothing again.
* **I6 content-free:** results and logs carry no key, prompt, response ID, or provider text.

The negative controls at the end prove the invariant checks detect a retrying, a double-reporting,
and an un-halting adapter. Nothing here proves live provider behaviour: every answer is scripted.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx
import pytest

from packages.investigation.budget import PLANNING_LIMITS, BudgetUsage
from packages.investigation.gateway import PLANNING_STAGE_OUTPUT_TOKENS, PlanningOutcomeCode
from packages.investigation.refusals import RefusalCode
from packages.investigation.state import OUTCOME_CATEGORIES, REFUSAL_CATEGORY, restore_state
from src.llm.bounded import DeadlineModelResult, PlanningDeadline
from src.llm.observability import report_usage
from src.llm.openai_responses_bounded import OpenAIResponsesBoundedAdapter
from tests import investigation_planning_fakes as planning
from tests.test_openai_responses_bounded import (
    CANCEL,
    COUNT,
    CREATE,
    FAKE_KEY,
    INSTRUCTIONS,
    POLL,
    PROVIDER_TEXT,
    RID,
    Clock,
    Provider,
    Step,
    after_create,
    cancelled,
    counted,
    message,
    ok,
    queued,
    running,
)
from tests.test_prod1_gateway_integration import (
    ANSWER_TEXT,
    EXEC_CAP,
    EXEC_MAX_INPUT,
    PLAN_INPUT,
    _no_network,  # noqa: F401  (autouse: any non-loopback connection fails the test)
    adapter,
    exec_deadline,
    exec_harness,
    generation_within,
    plan_done,
    planning_run,
    research,
)

PLAN_FULL = (6_000, PLANNING_STAGE_OUTPUT_TOKENS)  # the planning reservation, charged unverified


def limited(status: int = 429, retry_after: str = "0") -> httpx.Response:
    """A rate-limit or overload answer that explicitly invites an immediate retry."""
    return httpx.Response(
        status,
        headers={"Retry-After": retry_after, "x-ratelimit-remaining-requests": "0"},
        json={"error": {"type": "rate_limit_exceeded", "message": PROVIDER_TEXT}},
    )


def text(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, content=body.encode(), headers={"content-type": "text/plain"})


class Boom(RuntimeError):
    """An unexpected, non-httpx exception raised inside the transport."""


def delayed(clock: Clock, seconds: float, step: httpx.Response) -> Any:
    def answer(_: httpx.Request) -> httpx.Response:
        clock.now += seconds
        return step

    return answer


# --- invariant checks ---------------------------------------------------------------------------


def creates(provider: Provider) -> int:
    return provider.paths.count(CREATE)


def assert_accounted(provider: Provider, usage: BudgetUsage) -> None:
    """I1 and I2: every create is one ledger call, settled exactly once, nothing outstanding."""
    assert creates(provider) <= 1, provider.paths
    assert usage.model_calls == creates(provider), (usage, provider.paths)
    settled = usage.verified_model_settlements + usage.unmetered_model_calls
    assert settled == usage.model_calls, usage
    assert usage.outstanding_reservations == 0, usage


def assert_content_free(rendered: str) -> None:
    """I6."""
    for secret in (FAKE_KEY, INSTRUCTIONS, RID, PROVIDER_TEXT, planning.QUESTION, "ratelimit"):
        assert secret not in rendered, secret


def assert_halted_for_good(run_adapter: OpenAIResponsesBoundedAdapter, provider: Provider) -> None:
    """I5: a fresh gateway handed the same adapter sends nothing at all."""
    before = list(provider.paths)
    again = planning_run(provider=provider, model_adapter=run_adapter)
    result = again.initial()
    assert result.code is RefusalCode.METERING_UNBOUNDED, result
    assert provider.paths == before


# --- planning matrix ----------------------------------------------------------------------------

# Faults on the count: nothing may be created, nothing charged (the count is not a model call).
COUNT_FAULTS: dict[str, tuple[Step, ...]] = {
    "count-429-retry-after": (limited(),),
    "count-503-retry-after": (limited(503, "1"),),
    "count-500": (httpx.Response(500, json={"error": {"message": PROVIDER_TEXT}}),),
    "count-non-json": (text("<html>upstream</html>"),),
    "count-missing-tokens": (httpx.Response(200, json={"object": "response.input_tokens"}),),
    "count-unexpected-exception": (Boom(PROVIDER_TEXT),),
    "count-read-timeout": (httpx.ReadTimeout(PROVIDER_TEXT),),
}


@pytest.mark.parametrize("steps", COUNT_FAULTS.values(), ids=COUNT_FAULTS.keys())
def test_a_count_fault_never_reaches_generation_and_charges_nothing(
    steps: tuple[Step, ...], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    run = planning_run(*steps)
    result = run.initial()
    assert result.code is RefusalCode.METERING_UNBOUNDED, result
    assert result.proposal is None
    assert run.provider.paths == [COUNT]  # one count, never repeated, no create
    assert_accounted(run.provider, result.usage)
    assert result.usage.model_calls == 0
    generation_within(run.provider, run.deadline)
    assert_content_free(repr(result) + repr(run.adapter) + caplog.text)


# Faults on the create: the create may exist, so it is charged in full and never sent again.
CREATE_FAULTS: dict[str, tuple[Step, ...]] = {
    "create-429-retry-after": (limited(),),
    "create-503-retry-after": (limited(503, "1"),),
    "create-500": (httpx.Response(500, json={"error": {"message": PROVIDER_TEXT}}),),
    "create-non-json": (text("upstream reset"),),
    "create-json-array": (httpx.Response(200, json=[PROVIDER_TEXT]),),
    "create-missing-id": (httpx.Response(200, json={"object": "response", "status": "queued"}),),
    "create-unexpected-exception": (Boom(PROVIDER_TEXT),),
    "create-read-timeout": (httpx.ReadTimeout(PROVIDER_TEXT),),
    "create-remote-protocol-error": (httpx.RemoteProtocolError(PROVIDER_TEXT),),
}


@pytest.mark.parametrize("steps", CREATE_FAULTS.values(), ids=CREATE_FAULTS.keys())
def test_a_create_fault_is_charged_in_full_and_the_adapter_halts(
    steps: tuple[Step, ...], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    run = planning_run(counted(PLAN_INPUT), *steps)
    result = run.initial()
    assert result.code is PlanningOutcomeCode.PROVIDER_FAILURE, result
    assert result.proposal is None
    assert run.provider.paths == [COUNT, CREATE]  # Retry-After is never honoured
    assert_accounted(run.provider, result.usage)
    assert (result.usage.input_tokens, result.usage.output_tokens) == PLAN_FULL
    assert result.usage.unmetered_model_calls == 1
    assert run.adapter.halted
    refused_repair = run.gateway.repair()
    assert refused_repair.code is RefusalCode.GATEWAY_CLOSED
    assert_halted_for_good(run.adapter, run.provider)
    generation_within(run.provider, run.deadline)
    assert_content_free(repr(result) + repr(run.adapter) + caplog.text)


# Faults after the create was accepted: the adapter must stop the response at the provider.
# Each scenario ends with a confirmed provider cancellation, so termination is confirmed.
BACKGROUND_FAULTS: dict[str, tuple[tuple[Step, ...], object]] = {
    "poll-429": ((queued(), limited(), cancelled(None)), PlanningOutcomeCode.PROVIDER_FAILURE),
    "poll-503": (
        (queued(), limited(503, "1"), cancelled(None)),
        PlanningOutcomeCode.PROVIDER_FAILURE,
    ),
    "poll-non-json": (
        (queued(), text("gateway timeout"), cancelled(None)),
        PlanningOutcomeCode.PROVIDER_FAILURE,
    ),
    "poll-unexpected-exception": (
        (queued(), Boom(PROVIDER_TEXT), cancelled(None)),
        PlanningOutcomeCode.PROVIDER_FAILURE,
    ),
    "completed-without-usage": (
        (queued(), ok("completed", usage=None, output=message("{}"))),
        "unmetered",
    ),
    "completed-with-partial-usage": (
        (queued(), ok("completed", usage={"input_tokens": PLAN_INPUT}, output=message("{}"))),
        "unmetered",
    ),
    "completed-with-string-usage": (
        (
            queued(),
            ok("completed", usage={"input_tokens": "1500", "output_tokens": "3"}, output=[]),
        ),
        "unmetered",
    ),
    "completed-with-malformed-output": (
        (queued(), ok("completed", usage={"input_tokens": PLAN_INPUT, "output_tokens": 3})),
        "any",
    ),
    "incomplete-at-cap": (
        (
            queued(),
            ok(
                "incomplete",
                usage={"input_tokens": PLAN_INPUT, "output_tokens": PLANNING_STAGE_OUTPUT_TOKENS},
                incomplete_details={"reason": "max_output_tokens"},
            ),
        ),
        "any",
    ),
}


@pytest.mark.parametrize(
    "steps, code",
    BACKGROUND_FAULTS.values(),
    ids=BACKGROUND_FAULTS.keys(),
)
def test_a_background_fault_never_succeeds_and_settles_exactly_once(
    steps: tuple[Step, ...], code: object, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    run = planning_run(counted(PLAN_INPUT), *steps, then=cancelled)
    result = run.initial()
    assert result.proposal is None, result
    assert result.code is not None
    if code == "unmetered":
        assert result.usage.verified_model_settlements == 0
        assert (result.usage.input_tokens, result.usage.output_tokens) == PLAN_FULL
    elif code != "any":
        assert result.code is code, result
    assert creates(run.provider) == 1
    assert_accounted(run.provider, result.usage)
    generation_within(run.provider, run.deadline)
    assert_content_free(repr(result) + repr(run.adapter) + caplog.text)


THROTTLED: dict[str, tuple[Any, list[tuple[str, str]]]] = {
    # 429 on the cancel: one cancel, then silence (no status polling of a throttled provider).
    "cancel-429": (
        lambda r: limited() if r.url.path.endswith("/cancel") else running(),
        [COUNT, CREATE, CANCEL],
    ),
    "cancel-503": (
        lambda r: limited(503, "5") if r.url.path.endswith("/cancel") else running(),
        [COUNT, CREATE, CANCEL],
    ),
    # Everything after the create throttled: still exactly one cancel and nothing else.
    "all-429": (lambda r: limited(), [COUNT, CREATE, CANCEL]),
}


@pytest.mark.parametrize(("answer", "expected"), THROTTLED.values(), ids=THROTTLED.keys())
def test_a_throttled_provider_gets_one_cancel_and_is_never_polled_again(
    answer: Any, expected: list[tuple[str, str]]
) -> None:
    clock = Clock()
    provider = Provider(clock, counted(PLAN_INPUT), queued(), then=lambda: answer)
    run = planning_run(provider=provider, max_cancel_attempts=3, max_polls=60)
    run.gateway._cancellation = after_create(provider)
    result = run.initial()
    assert provider.paths == expected
    # Termination is unconfirmed: a violation, charged in full, and the adapter halts.
    assert result.code is RefusalCode.METERING_VIOLATION, result
    assert_accounted(provider, result.usage)
    assert (result.usage.input_tokens, result.usage.output_tokens) == PLAN_FULL
    assert run.adapter.halted
    assert_halted_for_good(run.adapter, provider)


def test_a_throttled_poll_is_followed_by_one_cancel_and_no_further_poll() -> None:
    clock = Clock()
    provider = Provider(clock, counted(PLAN_INPUT), queued(), limited(), running(), then=running)
    run = planning_run(provider=provider, max_polls=60)
    result = run.initial()
    assert provider.paths == [COUNT, CREATE, POLL, CANCEL]
    # Unconfirmed termination after a fault stop: refused, charged in full, adapter halted.
    assert result.code in (RefusalCode.METERING_VIOLATION, PlanningOutcomeCode.PROVIDER_FAILURE)
    assert (result.usage.input_tokens, result.usage.output_tokens) == PLAN_FULL
    assert run.adapter.halted
    assert_accounted(provider, result.usage)


def test_a_throttled_poll_still_settles_when_the_one_cancel_confirms() -> None:
    run = planning_run(counted(PLAN_INPUT), queued(), limited(), cancelled(None))
    result = run.initial()
    assert run.provider.paths == [COUNT, CREATE, POLL, CANCEL]
    assert result.code is PlanningOutcomeCode.PROVIDER_FAILURE, result
    assert_accounted(run.provider, result.usage)


def test_negative_control_without_the_throttle_rule_status_polling_continues(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from src.llm import openai_responses_bounded as bounded

    def requests_after_throttle() -> int:
        clock = Clock()
        provider = Provider(clock, counted(PLAN_INPUT), queued(), then=lambda: lambda r: limited())
        run = planning_run(provider=provider, max_polls=60)
        run.gateway._cancellation = after_create(provider)
        run.initial()
        return len(provider.paths) - 2

    assert requests_after_throttle() == 1
    monkeypatch.setattr(bounded, "THROTTLE_STATUSES", frozenset())
    assert requests_after_throttle() > 1  # the previous behaviour kept polling a 429 endpoint


def test_a_create_answer_delayed_past_the_deadline_is_never_used() -> None:
    clock = Clock()
    provider = Provider(clock, counted(PLAN_INPUT))
    provider.steps.append(delayed(clock, PLANNING_LIMITS.wall_clock_seconds, queued()))
    run = planning_run(provider=provider)
    result = run.initial()
    assert result.proposal is None and result.code is not None, result
    assert creates(provider) == 1
    assert_accounted(provider, result.usage)
    assert result.usage.verified_model_settlements == 0
    assert_halted_for_good(run.adapter, provider)


def test_a_completion_delayed_past_the_deadline_is_never_used() -> None:
    clock = Clock()
    late = PLANNING_LIMITS.wall_clock_seconds
    provider = Provider(clock, counted(PLAN_INPUT), queued())
    provider.steps.append(delayed(clock, late, plan_done()))
    run = planning_run(provider=provider)
    result = run.initial()
    assert result.proposal is None and result.code is not None, result
    assert_accounted(provider, result.usage)
    assert result.usage.verified_model_settlements == 0


def test_the_success_path_satisfies_the_same_invariants() -> None:
    """Positive control: the checks pass on a clean run, so they are not vacuous."""
    run = planning_run(counted(PLAN_INPUT), queued(), plan_done())
    result = run.initial()
    assert result.proposal is not None
    assert_accounted(run.provider, result.usage)
    assert result.usage.verified_model_settlements == 1
    assert (result.usage.input_tokens, result.usage.output_tokens) == (PLAN_INPUT, 300)


# --- execution matrix ---------------------------------------------------------------------------

EXEC_FAULTS: dict[str, tuple[Step, ...]] = {
    "count-429": (limited(),),
    "create-429": (counted(400), limited()),
    "create-503": (counted(400), limited(503, "1")),
    "create-unexpected-exception": (counted(400), Boom(PROVIDER_TEXT)),
    "create-non-json": (counted(400), text("reset")),
    "poll-429": (counted(400), queued(), limited(), cancelled(None)),
    "completed-without-usage": (
        counted(400),
        queued(),
        ok("completed", usage=None, output=message(ANSWER_TEXT)),
    ),
    "completed-over-cap": (
        counted(400),
        queued(),
        ok(
            "completed",
            usage={"input_tokens": 400, "output_tokens": EXEC_CAP + 1},
            output=message(ANSWER_TEXT),
        ),
    ),
    "completed-over-count": (
        counted(400),
        queued(),
        ok(
            "completed",
            usage={"input_tokens": 401, "output_tokens": 3},
            output=message(ANSWER_TEXT),
        ),
    ),
}


@pytest.mark.parametrize("steps", EXEC_FAULTS.values(), ids=EXEC_FAULTS.keys())
def test_an_execution_fault_never_becomes_evidence_and_settles_exactly_once(
    steps: tuple[Step, ...], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    h, provider, model = exec_harness(*steps, then=cancelled)
    result = research(h)
    assert result.evidence_id is None, result
    usage = h.ledger.usage()
    assert_accounted(provider, usage)
    assert usage.verified_model_settlements == 0
    if creates(provider):  # at least the full reservation; a reported overrun is charged too
        assert usage.input_tokens >= EXEC_MAX_INPUT and usage.output_tokens >= EXEC_CAP
    generation_within(provider, exec_deadline(provider))
    # The approved plan (including its objective) legitimately lives in state; the recorded
    # decision must carry only a fixed category, never provider text.
    view = restore_state(h.state)
    assert view.decisions and view.decisions[-1].category in {
        *OUTCOME_CATEGORIES,
        *REFUSAL_CATEGORY.values(),
    }
    assert_content_free(repr(result) + repr(model) + caplog.text)


def test_execution_never_retries_a_rate_limited_create_even_when_the_task_may_retry() -> None:
    from tests.test_prod1_gateway_integration import retryable_plan

    h, provider, model = exec_harness(counted(400), limited(), plan=retryable_plan())
    research(h)
    assert model.halted
    retry = h.begin()
    assert retry.refusal is None and retry.attempt is not None
    second = h.research(retry.attempt)
    assert second.refusal is RefusalCode.METERING_UNBOUNDED
    assert provider.paths == [COUNT, CREATE]
    assert_accounted(provider, h.ledger.usage())


# --- negative controls --------------------------------------------------------------------------


class _RetryingAdapter(OpenAIResponsesBoundedAdapter):
    """MUTANT: honours ``Retry-After`` by clearing its halt and creating again (forbidden)."""

    def generate_once_with_deadline(self, prompt: str, **kwargs: Any) -> DeadlineModelResult:
        pending = self.__dict__["_pending"]
        try:
            return super().generate_once_with_deadline(prompt, **kwargs)
        except Exception:
            self._halted = False
            self.__dict__["_pending"] = pending
            return super().generate_once_with_deadline(prompt, **kwargs)


class _DoubleReportingAdapter(OpenAIResponsesBoundedAdapter):
    """MUTANT: reports usage twice for one call (a duplicate settlement attempt)."""

    def generate_once_with_deadline(self, prompt: str, **kwargs: Any) -> DeadlineModelResult:
        result = super().generate_once_with_deadline(prompt, **kwargs)
        report_usage(prompt_tokens=PLAN_INPUT, output_tokens=300, retries=0)
        return result


class _UnhaltingAdapter(OpenAIResponsesBoundedAdapter):
    """MUTANT: forgets that an uncertain create may exist."""

    @property
    def halted(self) -> bool:
        return False

    def count_input_tokens_within(self, prompt: str, *, deadline: PlanningDeadline) -> int:
        self._halted = False
        return super().count_input_tokens_within(prompt, deadline=deadline)


def _mutant(cls: type[OpenAIResponsesBoundedAdapter], provider: Provider) -> Any:
    base = adapter(provider, cap=PLANNING_STAGE_OUTPUT_TOKENS)
    base.__class__ = cls
    return base


def test_negative_control_a_retrying_adapter_is_caught_by_the_accounting_invariant() -> None:
    clock = Clock()
    provider = Provider(clock, counted(PLAN_INPUT), limited(), queued(), plan_done())
    run = planning_run(provider=provider, model_adapter=_mutant(_RetryingAdapter, provider))
    result = run.initial()
    assert creates(provider) == 2  # the mutation really sent a second create
    with pytest.raises(AssertionError):
        assert_accounted(provider, result.usage)


def test_negative_control_a_duplicate_usage_report_is_refused_by_the_gateway() -> None:
    clock = Clock()
    provider = Provider(clock, counted(PLAN_INPUT), queued(), plan_done())
    run = planning_run(provider=provider, model_adapter=_mutant(_DoubleReportingAdapter, provider))
    result = run.initial()
    assert result.proposal is None
    assert result.code is RefusalCode.METERING_VIOLATION, result
    usage = result.usage
    assert usage.verified_model_settlements == 0  # never settled twice, nor once
    # The ledger books the extra report as a call: over-, never under-, accounted.
    assert usage.model_calls >= creates(provider) and usage.outstanding_reservations == 0
    assert (usage.input_tokens, usage.output_tokens) == PLAN_FULL


def test_negative_control_an_unhalting_adapter_is_caught_by_the_halt_invariant() -> None:
    clock = Clock()
    provider = Provider(clock, counted(PLAN_INPUT), limited(), counted(PLAN_INPUT), queued())
    provider.then = cancelled
    run = planning_run(provider=provider, model_adapter=_mutant(_UnhaltingAdapter, provider))
    run.initial()
    with pytest.raises(AssertionError):
        assert_halted_for_good(run.adapter, provider)
