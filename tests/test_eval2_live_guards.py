"""EVAL-2 (#147) S3: every live-mode guard is refused offline, and weakened guards are caught.

No test here sends a request, reads a real key, or builds a provider client: providers are
deterministic fakes, environments are plain mappings, and S2's refusal of a live judge is unchanged.
"""

from __future__ import annotations

import ast
import json
from collections.abc import Iterator, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from packages.evaluation import comparison_judge as cj
from packages.evaluation import live_guards as lg
from packages.evaluation import workflow_comparison as wc
from packages.investigation.budget import BudgetLimits, ProviderCostProfile, ProviderPricingTable
from tests.e2e import workflow_comparison_live as live_cli
from tests.e2e.workflow_comparison_judge_script import JUDGE_IDENTITY, canned_reply

ROOT = Path(__file__).resolve().parents[1]
# A synthetic canary, assembled so no key-shaped literal sits in the source (#245 gitleaks).
SECRET = "-".join(("sk", "test", "NEVER", "LOGGED", "7f3a"))
MARKER = "CONFIDENTIAL-QUESTION-MARKER"
MODEL = "judge-model-2026-01-01"


def _profile(**overrides: Any) -> ProviderCostProfile:
    values: dict[str, Any] = {
        "provider": "openai",
        "model": MODEL,
        "input_per_million_usd": 2.0,
        "output_per_million_usd": 8.0,
        "output_cap_enforced": True,
        "input_bounded_before_call": True,
        "retries_metered": True,
    }
    values.update(overrides)
    return ProviderCostProfile(**values)


def _table(*profiles: ProviderCostProfile) -> ProviderPricingTable:
    return ProviderPricingTable(
        version="test-2026-12", currency="USD", profiles=profiles or (_profile(),)
    )


SMALL = BudgetLimits(
    model_calls=3,
    input_tokens=10_000,
    output_tokens=2_000,
    sql_executions=0,
    retrievals=0,
    task_attempts=0,
    replan_rounds=0,
    critic_rounds=0,
    wall_clock_seconds=60.0,
)


def _components(table: ProviderPricingTable) -> tuple[lg.PlannedComponent, ...]:
    return (
        lg.PlannedComponent("arm_b", 2, SMALL, table.profiles, "openai", True),
        lg.PlannedComponent("judge", 4, lg.judge_limits(), table.profiles, "openai", True),
    )


class RecordingEnviron(Mapping[str, str]):
    """An environment that records which variables were read."""

    def __init__(self, values: Mapping[str, str]) -> None:
        self._values = dict(values)
        self.read: list[str] = []

    def __getitem__(self, key: str) -> str:
        self.read.append(key)
        return self._values[key]

    def get(self, key: str, default: Any = None) -> Any:
        self.read.append(key)
        return self._values.get(key, default)

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)


GOOD_REQUEST = lg.LiveRequest(
    confirm_live=True, confirm_spend=True, max_usd=Decimal("10"), max_model_calls=100
)


def _preflight(
    request: lg.LiveRequest = GOOD_REQUEST,
    *,
    environ: Mapping[str, str] | None = None,
    admission: bool = True,
    reviewed: bool = True,
    table: ProviderPricingTable | None = None,
    log: lg.LiveEventLog | None = None,
) -> lg.LiveAuthorization:
    pricing = table or _table()
    components = _components(pricing)
    spend_plan = lg.plan(components, pricing, price_reviewed=reviewed)
    return lg.preflight(
        request,
        spend_plan,
        components,
        {"OPENAI_API_KEY": SECRET} if environ is None else environ,
        live_admission_released=admission,
        log=log,
    )


def _refusal(**kwargs: Any) -> str | None:
    try:
        _preflight(**kwargs)
    except lg.LiveRefused as refusal:
        return refusal.code
    return None


# --- the plan -------------------------------------------------------------------------------------


def test_the_plan_is_the_worst_case_at_the_highest_eligible_price() -> None:
    fallback = _profile(model="fallback-2026-01-01", input_per_million_usd=4.0)
    spend_plan = lg.plan(_components(_table(_profile(), fallback)), _table(), price_reviewed=True)

    per_arm_b = (Decimal(10_000) * 4 + Decimal(2_000) * 8) / 1_000_000
    per_judge = (
        Decimal(lg.MAX_PROMPT_TOKENS) * 4 + Decimal(lg.JUDGE_MAX_OUTPUT_TOKENS) * 8
    ) / 1_000_000
    assert spend_plan.refusal is None
    assert spend_plan.model_calls == 2 * 3 + 4 * 1
    assert spend_plan.usd is not None
    assert spend_plan.usd >= 2 * per_arm_b + 4 * per_judge  # rounded up, never down


def test_a_printed_plan_authorizes_nothing() -> None:
    spend_plan = lg.plan(_components(_table()), _table(), price_reviewed=True)
    text = spend_plan.render()

    assert "NOT AN AUTHORIZATION" in text and "estimate" in text
    assert not hasattr(spend_plan, "authorize") and not hasattr(spend_plan, "run")
    with pytest.raises(TypeError):
        lg.LiveAuthorization(Decimal(1), 1, "x", (), object())


@pytest.mark.parametrize(
    ("providers", "pricing", "code"),
    [
        ((), _table(), "no_eligible_provider"),
        ((_profile(),), None, "price_missing"),
        ((_profile(input_per_million_usd=None),), _table(), "price_missing"),
        ((_profile(retries_metered=False),), _table(), "cost_bound_not_enforced"),
        ((_profile(output_cap_enforced=False),), _table(), "cost_bound_not_enforced"),
        ((_profile(input_bounded_before_call=False),), _table(), "cost_bound_not_enforced"),
        (
            (_profile(), _profile(model="fb-2026-01-01", retries_metered=False)),
            _table(),
            "cost_bound_not_enforced",
        ),
    ],
)
def test_uncertain_costs_refuse_the_plan(
    providers: tuple[ProviderCostProfile, ...], pricing: ProviderPricingTable | None, code: str
) -> None:
    component = lg.PlannedComponent("judge", 1, lg.judge_limits(), providers, "openai", True)
    spend_plan = lg.plan((component,), pricing, price_reviewed=True)

    assert spend_plan.refusal == code
    assert spend_plan.usd is None and spend_plan.model_calls is None


def test_a_component_without_a_reviewed_bound_refuses() -> None:
    component = lg.PlannedComponent("arm_a", 4, None, (_profile(),), "gemini", False)
    assert (
        lg.plan((component,), _table(), price_reviewed=True).refusal == "component_bound_unreviewed"
    )


# --- preflight ------------------------------------------------------------------------------------


def test_every_guard_passing_still_refuses_to_execute() -> None:
    log = lg.LiveEventLog()
    authorization = _preflight(log=log)

    with pytest.raises(lg.LiveRefused) as refused:
        lg.refuse_live_execution(authorization, log)
    assert refused.value.code == "live_executor_unavailable"


@pytest.mark.parametrize(
    ("kwargs", "code"),
    [
        ({"request": lg.LiveRequest()}, "live_opt_in_required"),
        ({"request": lg.LiveRequest(confirm_live=True)}, "confirm_spend_required"),
        ({"admission": False}, "live_admission_not_released"),
        ({"reviewed": False}, "price_review_missing"),
        ({"request": lg.LiveRequest(True, True, None, 100)}, "max_usd_out_of_range"),
        ({"request": lg.LiveRequest(True, True, Decimal(0), 100)}, "max_usd_out_of_range"),
        ({"request": lg.LiveRequest(True, True, lg.HARD_MAX_USD + 1, 100)}, "max_usd_out_of_range"),
        ({"request": lg.LiveRequest(True, True, Decimal(10), None)}, "max_calls_out_of_range"),
        ({"request": lg.LiveRequest(True, True, Decimal(10), 0)}, "max_calls_out_of_range"),
        (
            {"request": lg.LiveRequest(True, True, Decimal(10), lg.HARD_MAX_MODEL_CALLS + 1)},
            "max_calls_out_of_range",
        ),
        ({"request": lg.LiveRequest(True, True, Decimal("0.01"), 100)}, "plan_exceeds_ceiling"),
        ({"request": lg.LiveRequest(True, True, Decimal(10), 5)}, "plan_exceeds_call_cap"),
        ({"environ": {}}, "key_missing"),
        ({"environ": {"OPENAI_API_KEY": "   "}}, "key_missing"),
        ({"environ": {"OPENAI_KEY": SECRET}}, "key_missing"),
    ],
)
def test_each_preflight_guard_refuses_with_its_code(kwargs: dict[str, Any], code: str) -> None:
    assert _refusal(**kwargs) == code


@pytest.mark.parametrize("variable", lg.CI_VARIABLES)
def test_any_ci_or_test_marker_refuses_a_live_run(variable: str) -> None:
    assert _refusal(environ={"OPENAI_API_KEY": SECRET, variable: "true"}) == "ci_environment"


def test_the_real_test_environment_cannot_run_live() -> None:
    import os

    assert os.environ.get("PYTEST_CURRENT_TEST")
    assert _refusal(environ=os.environ) == "ci_environment"


def test_the_key_is_read_last_and_never_before_a_refusal() -> None:
    environ = RecordingEnviron({"OPENAI_API_KEY": SECRET})
    assert _refusal(environ=environ, admission=False) == "live_admission_not_released"
    assert "OPENAI_API_KEY" not in environ.read

    environ = RecordingEnviron({"OPENAI_API_KEY": SECRET})
    authorization = _preflight(environ=environ)
    assert environ.read[-1] == "OPENAI_API_KEY"
    assert [c.provider for c in authorization.credentials] == ["openai"]


def test_credentials_come_only_from_their_approved_variable_and_never_print() -> None:
    credential = lg.read_credential({"OPENAI_API_KEY": SECRET}, "openai")

    assert credential.reveal() == SECRET
    assert SECRET not in repr(credential) and SECRET not in str(credential)
    assert SECRET not in repr(_preflight())
    with pytest.raises(lg.LiveRefused) as refused:
        lg.read_credential({"ANY_KEY": SECRET}, "unlisted-provider")
    assert refused.value.code == "credential_source_unapproved"
    assert lg.APPROVED_CREDENTIALS == {"openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}


def test_s2_still_refuses_a_live_judge() -> None:
    with pytest.raises(cj.JudgeRefused):
        cj.require_offline_mode("live")
    with pytest.raises(cj.JudgeRefused):
        cj.JudgeIdentity(kind=wc.MEASURED_LIVE, provider="openai", model=MODEL, version="1")
    assert cj.JUDGE_MODES == ("off", "scripted")
    assert cj.rubric_fingerprint() == "cc4d6faa682afefe"  # the frozen S2 rubric


# --- reserve, then settle ------------------------------------------------------------------------


def _guard(**overrides: Any) -> lg.SpendGuard:
    values: dict[str, Any] = {
        "ceiling_usd": Decimal("1.00"),
        "max_model_calls": 3,
        "max_input_tokens": 100_000,
        "max_output_tokens": 10_000,
    }
    values.update(overrides)
    return lg.SpendGuard(**values)


def test_budget_exhaustion_refuses_further_calls() -> None:
    guard = _guard(max_model_calls=1)
    guard.reserve("judge", Decimal("0.10"), 10, 10)
    with pytest.raises(lg.LiveRefused, match="call_cap_reached"):
        guard.reserve("judge", Decimal("0.10"), 10, 10)

    with pytest.raises(lg.LiveRefused, match="spend_ceiling_reached"):
        _guard().reserve("judge", Decimal("1.01"), 10, 10)
    with pytest.raises(lg.LiveRefused, match="token_cap_reached"):
        _guard().reserve("judge", Decimal("0.01"), 100_001, 10)
    with pytest.raises(lg.LiveRefused, match="token_cap_reached"):
        _guard().reserve("judge", Decimal("0.01"), 10, 10_001)


def test_missing_usage_keeps_the_reservation_and_aborts() -> None:
    guard = _guard()
    reservation = guard.reserve("judge", Decimal("0.40"), 10, 10)
    with pytest.raises(lg.LiveRunAborted, match="usage_unreported"):
        guard.settle(reservation, None)

    assert guard.committed_usd == Decimal("0.40") and guard.aborted == "usage_unreported"
    with pytest.raises(lg.LiveRefused, match="run_aborted"):
        guard.reserve("judge", Decimal("0.01"), 1, 1)


def test_usage_above_the_reservation_is_recorded_and_aborts() -> None:
    guard = _guard()
    reservation = guard.reserve("judge", Decimal("0.10"), 10, 10)
    with pytest.raises(lg.LiveRunAborted, match="reservation_exceeded"):
        guard.settle(reservation, Decimal("0.30"))
    assert guard.committed_usd == Decimal("0.30")


def test_confirmed_usage_settles_down() -> None:
    guard = _guard()
    reservation = guard.reserve("judge", Decimal("0.50"), 10, 10)
    guard.settle(reservation, Decimal("0.05"))
    assert guard.committed_usd == Decimal("0.05") and guard.aborted is None


# --- the budgeted judge transport -----------------------------------------------------------------


class FakeProvider:
    """A deterministic metered provider. ``behaviour`` decides the reply; calls are recorded."""

    def __init__(self, behaviour: str = "completed") -> None:
        self.behaviour = behaviour
        self.calls = 0

    @property
    def identity(self) -> cj.JudgeIdentity:
        return JUDGE_IDENTITY

    def complete_metered(self, prompt: str, *, max_output_tokens: int) -> lg.MeteredReply:
        self.calls += 1
        if self.behaviour == "timeout":
            raise TimeoutError("provider timed out")
        status = {"incomplete": "incomplete", "unknown": "unknown", "declined": "declined"}.get(
            self.behaviour, "completed"
        )
        return lg.MeteredReply(
            status=status,  # type: ignore[arg-type]
            text=canned_reply(prompt),
            input_tokens=None if self.behaviour == "no_usage" else 900,
            output_tokens=None if self.behaviour == "no_usage" else 300,
            served_model="other-model-2026-01-01" if self.behaviour == "fallback" else MODEL,
            attempts=2 if self.behaviour == "retried" else 1,
        )


def _packet(question: str = "Which region had the highest revenue?") -> cj.JudgePacket:
    return cj.build_packet(
        question,
        prose=["North had the highest revenue at 1,200."],
        answer_tables=[cj._table(["region", "total"], [["North", 1200], ["South", 900]])],
    )


def _transport(
    behaviour: str = "completed", guard: lg.SpendGuard | None = None
) -> tuple[lg.BudgetedJudgeTransport, FakeProvider, lg.SpendGuard]:
    provider = FakeProvider(behaviour)
    spend = guard or _guard()
    return lg.BudgetedJudgeTransport(provider, spend, _profile(), MODEL), provider, spend


def test_a_completed_reply_is_judged_and_settled_to_reported_usage() -> None:
    transport, provider, guard = _transport()
    outcome = cj.judge_packet(transport, _packet())

    assert outcome.status == cj.ASSESSED and provider.calls == 1
    assert guard.committed_usd == (Decimal(900) * 2 + Decimal(300) * 8) / 1_000_000


@pytest.mark.parametrize(
    ("behaviour", "code"),
    [
        ("timeout", "uncertain_outcome"),
        ("incomplete", "uncertain_outcome"),
        ("unknown", "uncertain_outcome"),
        ("no_usage", "usage_unreported"),
        ("retried", "hidden_retry"),
        ("fallback", "identity_mismatch"),
    ],
)
def test_uncertain_outcomes_abort_the_run_instead_of_continuing(behaviour: str, code: str) -> None:
    transport, provider, guard = _transport(behaviour)

    with pytest.raises(lg.LiveRunAborted) as aborted:  # S2's judge_packet does not swallow it
        cj.judge_packet(transport, _packet())
    assert aborted.value.code == code and guard.aborted == code
    assert guard.committed_usd > 0  # the full reservation is kept

    with pytest.raises(lg.LiveRefused, match="run_aborted"):
        cj.judge_packet(transport, _packet())
    assert provider.calls == 1  # nothing was sent after the abort


def test_a_confirmed_decline_is_a_certain_outcome_and_is_metered() -> None:
    transport, _, guard = _transport("declined")
    outcome = cj.judge_packet(transport, _packet())

    assert (outcome.status, outcome.reason) == (cj.UNAVAILABLE, "refused")
    assert guard.aborted is None and guard.calls == 1


def test_the_transport_reserves_before_it_calls() -> None:
    transport, provider, _ = _transport(guard=_guard(ceiling_usd=Decimal("0.0001")))
    with pytest.raises(lg.LiveRefused, match="spend_ceiling_reached"):
        cj.judge_packet(transport, _packet())
    assert provider.calls == 0


# --- the envelope ---------------------------------------------------------------------------------


def _many(count: int) -> list[cj.JudgeTable]:
    return [cj._table(["a"], [[index]]) for index in range(count)]


def test_the_envelope_returns_the_unchanged_s2_prompt() -> None:
    packet = _packet()
    assert lg.check_envelope(packet) == cj.build_prompt(packet)
    assert lg.REFERENCE_PATTERN is cj._REFERENCE


@pytest.mark.parametrize(
    ("packet", "code"),
    [
        (
            cj.build_packet("q", answer_tables=_many(lg.MAX_ANSWER_TABLES + 1)),
            "envelope_answer_tables",
        ),
        (
            cj.build_packet("q", evidence_tables=_many(lg.MAX_EVIDENCE_TABLES + 1)),
            "envelope_evidence_tables",
        ),
        (
            cj.build_packet("q", prose=["x" * 1_990] * 30),
            "envelope_packet_bytes",
        ),
    ],
)
def test_oversized_packets_are_refused_not_truncated(packet: cj.JudgePacket, code: str) -> None:
    before = packet.canonical()
    with pytest.raises(lg.LiveRefused) as refused:
        lg.check_envelope(packet)
    assert refused.value.code == code
    assert packet.canonical() == before


def test_an_unrepresentable_reference_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(lg, "MAX_EVIDENCE_TABLES", 1_000)
    with pytest.raises(lg.LiveRefused, match="envelope_reference_unrepresentable"):
        lg.check_envelope(cj.build_packet("q", evidence_tables=_many(100)))  # E100 is not citable


def test_oversized_prompts_are_refused() -> None:
    with pytest.raises(lg.LiveRefused, match="envelope_prompt_bytes"):
        lg.check_prompt("x" * (lg.MAX_PROMPT_BYTES + 1))
    with pytest.raises(lg.LiveRefused, match="run_aborted|envelope_prompt_bytes"):
        _transport()[0].complete("x" * (lg.MAX_PROMPT_BYTES + 1))


# --- content-free telemetry ----------------------------------------------------------------------


def test_events_and_refusals_carry_no_content() -> None:
    log = lg.LiveEventLog()
    authorization = _preflight(log=log)
    with pytest.raises(lg.LiveRefused):
        lg.refuse_live_execution(authorization, log)
    transport, _, guard = _transport()
    guard.log = log
    cj.judge_packet(transport, _packet(f"{MARKER} which region?"))
    timeout, _, timeout_guard = _transport("timeout")
    timeout_guard.log = log
    with pytest.raises(lg.LiveRunAborted) as aborted:
        cj.judge_packet(timeout, _packet(MARKER))

    dumped = json.dumps(log.as_list())
    assert {event["event"] for event in log.as_list()} >= {
        "authorized",
        "refused",
        "reserved",
        "settled",
        "aborted",
    }
    assert all(tuple(event) == lg.EVENT_FIELDS for event in log.as_list())
    for text in (SECRET, MARKER, "North", "revenue"):
        assert text not in dumped and text not in str(aborted.value)


def test_unknown_codes_cannot_enter_telemetry() -> None:
    with pytest.raises(ValueError):
        lg.LiveRefused("free text with a question in it")
    with pytest.raises(ValueError):
        lg.LiveEvent("refused", code="arbitrary")


def test_the_guards_module_imports_no_client_network_or_application_code() -> None:
    tree = ast.parse(
        (ROOT / "packages" / "evaluation" / "live_guards.py").read_text(encoding="utf-8")
    )
    modules = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    modules |= {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    }
    banned = (
        "httpx",
        "openai",
        "google",
        "requests",
        "urllib",
        "socket",
        "apps",
        "src",
        "os",
        "dotenv",
    )
    assert not [m for m in modules if m.split(".")[0] in banned]


# --- the plan CLI ---------------------------------------------------------------------------------


def _price_file(tmp_path: Path) -> str:
    path = tmp_path / "prices.json"
    path.write_text(_table().model_dump_json(), encoding="utf-8")
    return str(path)


def test_the_cli_prints_a_plan_and_reads_no_key(capsys: pytest.CaptureFixture[str]) -> None:
    environ = RecordingEnviron({"OPENAI_API_KEY": SECRET})
    assert live_cli.main([], environ=environ) == 0
    out = capsys.readouterr().out

    assert "NOT AN AUTHORIZATION" in out and "arm_a" in out
    assert "component_bound_unreviewed" in out and "price_missing" in out
    assert environ.read == []


def test_the_cli_refuses_unreviewed_prices_and_never_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["--price-table", _price_file(tmp_path), "--confirm-live", "--confirm-spend"]
    argv += ["--max-usd", "10", "--max-calls", "250"]
    environ = RecordingEnviron({"OPENAI_API_KEY": SECRET})

    assert live_cli.main(argv, environ=environ, live_admission_released=True) == 2
    captured = capsys.readouterr()
    assert "Refused: price_review_missing" in captured.err
    assert SECRET not in captured.out + captured.err
    assert "OPENAI_API_KEY" not in environ.read


def test_the_cli_uses_the_closed_production_admission_gate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["--price-table", _price_file(tmp_path), "--confirm-live", "--confirm-spend"]
    assert live_cli.main(argv, environ={"OPENAI_API_KEY": SECRET}) == 2
    assert "Refused: live_admission_not_released" in capsys.readouterr().err


def test_production_holds_no_reviewed_price() -> None:
    assert live_cli.reviewed_pricing() is None


# --- hard caps: absolute ceilings, never defaults ------------------------------------------------


def test_the_hard_caps_are_the_owner_set_ceilings() -> None:
    assert lg.HARD_MAX_USD == Decimal("10.00")
    assert lg.HARD_MAX_MODEL_CALLS == 250


def test_budgets_exactly_at_the_hard_caps_are_accepted() -> None:
    request = lg.LiveRequest(True, True, lg.HARD_MAX_USD, lg.HARD_MAX_MODEL_CALLS)
    assert _refusal(request=request) is None


def test_a_request_carries_no_default_budget() -> None:
    assert lg.LiveRequest().max_usd is None and lg.LiveRequest().max_model_calls is None
    assert _refusal(request=lg.LiveRequest(True, True)) == "max_usd_out_of_range"


@pytest.mark.parametrize(
    "max_usd",
    [
        None,
        Decimal(0),
        Decimal("-1"),
        Decimal("10.01"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        5.0,
        5,
        "5",
        True,
    ],
)
def test_missing_or_invalid_usd_budgets_fail_closed(max_usd: Any) -> None:
    request = lg.LiveRequest(True, True, max_usd, 100)
    assert _refusal(request=request) == "max_usd_out_of_range"


@pytest.mark.parametrize("max_calls", [None, 0, -1, 251, True, 5.0, "5"])
def test_missing_or_invalid_call_budgets_fail_closed(max_calls: Any) -> None:
    request = lg.LiveRequest(True, True, Decimal(10), max_calls)
    assert _refusal(request=request) == "max_calls_out_of_range"


@pytest.mark.parametrize(
    ("overrides", "code"),
    [
        ({"ceiling_usd": lg.HARD_MAX_USD + Decimal("0.01")}, "max_usd_out_of_range"),
        ({"ceiling_usd": Decimal("NaN")}, "max_usd_out_of_range"),
        ({"ceiling_usd": 1.0}, "max_usd_out_of_range"),
        ({"max_model_calls": lg.HARD_MAX_MODEL_CALLS + 1}, "max_calls_out_of_range"),
        ({"max_model_calls": True}, "max_calls_out_of_range"),
        ({"max_input_tokens": 0}, "token_budget_out_of_range"),
        ({"max_output_tokens": -1}, "token_budget_out_of_range"),
    ],
)
def test_a_spend_guard_cannot_be_built_beyond_the_hard_caps(
    overrides: dict[str, Any], code: str
) -> None:
    with pytest.raises(lg.LiveRefused) as refused:
        _guard(**overrides)
    assert refused.value.code == code


@pytest.mark.parametrize(
    ("usd", "tokens"),
    [
        (Decimal("-0.01"), (10, 10)),
        (Decimal("NaN"), (10, 10)),
        (0.1, (10, 10)),
        (Decimal("0.01"), (-1, 10)),
        (Decimal("0.01"), (10, True)),
    ],
)
def test_an_invalid_reservation_aborts_the_run(usd: Any, tokens: tuple[Any, Any]) -> None:
    guard = _guard()
    with pytest.raises(lg.LiveRunAborted, match="reservation_invalid"):
        guard.reserve("judge", usd, *tokens)
    assert guard.calls == 0 and guard.committed_usd == 0
    with pytest.raises(lg.LiveRefused, match="run_aborted"):
        guard.reserve("judge", Decimal("0.01"), 10, 10)


def test_usage_that_is_not_a_decimal_keeps_the_reservation_and_aborts() -> None:
    guard = _guard()
    reservation = guard.reserve("judge", Decimal("0.10"), 10, 10)
    usage: Any = 0.05
    with pytest.raises(lg.LiveRunAborted, match="usage_unreported"):
        guard.settle(reservation, usage)
    assert guard.committed_usd == Decimal("0.10")


def test_no_option_or_environment_variable_reaches_the_hard_caps() -> None:
    options = {action.dest for action in live_cli._parser()._actions} - {"help"}
    assert options == {
        "repeats",
        "price_table",
        "confirm_live",
        "confirm_spend",
        "max_usd",
        "max_calls",
    }

    tree = ast.parse(Path(lg.__file__).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    stores = [
        node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and isinstance(node.ctx, ast.Store)
        and node.id.startswith("HARD_MAX")
    ]
    assert "os" not in imported and not attributes & {"getenv", "putenv"}
    assert sorted(stores) == ["HARD_MAX_MODEL_CALLS", "HARD_MAX_USD"]

    lookalikes = {
        "OPENAI_API_KEY": SECRET,
        "HARD_MAX_USD": "1000",
        "HARD_MAX_MODEL_CALLS": "100000",
        "EVAL2_MAX_USD": "1000",
    }
    request = lg.LiveRequest(True, True, lg.HARD_MAX_USD + Decimal("0.01"), 100)
    assert _refusal(request=request, environ=lookalikes) == "max_usd_out_of_range"
    request = lg.LiveRequest(True, True, Decimal(10), lg.HARD_MAX_MODEL_CALLS + 1)
    assert _refusal(request=request, environ=lookalikes) == "max_calls_out_of_range"


def test_the_planned_design_exceeds_the_call_cap_and_is_refused() -> None:
    from tests.e2e.workflow_comparison_adapters import COMPARED_CASES

    table = _table()
    planned = live_cli.components(len(COMPARED_CASES) * 5, table)[1:]  # arm A refuses on its own
    arm_b, judge = planned
    assert arm_b.limits is not None and judge.limits is not None
    worst = arm_b.limits.model_calls * arm_b.runs + judge.limits.model_calls * judge.runs
    assert (arm_b.limits.model_calls, judge.limits.model_calls) == (32, 1)
    assert worst == 680 > lg.HARD_MAX_MODEL_CALLS

    spend_plan = lg.plan(planned, table, price_reviewed=True)
    assert spend_plan.model_calls == worst
    request = lg.LiveRequest(True, True, lg.HARD_MAX_USD, lg.HARD_MAX_MODEL_CALLS)
    with pytest.raises(lg.LiveRefused) as refused:
        lg.preflight(
            request,
            spend_plan,
            planned,
            {"OPENAI_API_KEY": SECRET},
            live_admission_released=True,
        )
    assert refused.value.code in {"plan_exceeds_ceiling", "plan_exceeds_call_cap"}


# --- negative controls: a weakened guard must be detected -----------------------------------------


def test_negative_control_without_the_ci_check(monkeypatch: pytest.MonkeyPatch) -> None:
    def detected() -> bool:
        return _refusal(environ={"OPENAI_API_KEY": SECRET, "CI": "true"}) == "ci_environment"

    assert detected()
    monkeypatch.setattr(lg, "CI_VARIABLES", ())
    assert not detected()


def test_negative_control_with_an_inflated_hard_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    over = lg.HARD_MAX_USD + Decimal("0.01")  # fixed before the cap is weakened

    def detected() -> bool:
        request = lg.LiveRequest(True, True, over, 100)
        return _refusal(request=request) == "max_usd_out_of_range"

    assert detected()
    monkeypatch.setattr(lg, "HARD_MAX_USD", Decimal("1000"))
    assert not detected()


def test_negative_control_if_uncertain_outcomes_were_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def detected() -> bool:
        transport, _, _ = _transport("timeout")
        try:
            cj.judge_packet(transport, _packet())
        except lg.LiveRunAborted:
            return True
        return False

    assert detected()

    def weak_abort(self: lg.SpendGuard, code: str) -> None:
        self.aborted = code
        raise cj.JudgeTimeout()  # what a judge-side exception would do: S2 records it, moves on

    monkeypatch.setattr(lg.SpendGuard, "abort", weak_abort)
    assert not detected()


def test_negative_control_if_unmetered_retries_were_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def detected() -> bool:
        component = lg.PlannedComponent(
            "judge", 1, lg.judge_limits(), (_profile(retries_metered=False),), "openai", True
        )
        return (
            lg.plan((component,), _table(), price_reviewed=True).refusal
            == "cost_bound_not_enforced"
        )

    assert detected()
    real = lg.estimate_cost

    def lenient(limits: BudgetLimits, providers: Any, **kwargs: Any) -> Any:
        flagged = tuple(p.model_copy(update={"retries_metered": True}) for p in providers)
        return real(limits, flagged, **kwargs)

    monkeypatch.setattr(lg, "estimate_cost", lenient)
    assert not detected()


def test_negative_control_if_usage_were_trusted_without_a_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def detected() -> bool:
        guard = _guard()
        reservation = guard.reserve("judge", Decimal("0.4"), 1, 1)
        try:
            guard.settle(reservation, None)
        except lg.LiveRunAborted:
            return guard.committed_usd == Decimal("0.4")
        return False

    assert detected()

    def trusting(self: lg.SpendGuard, reservation: lg.Reservation, actual: Decimal | None) -> None:
        self.committed_usd += (actual or Decimal(0)) - reservation.usd

    monkeypatch.setattr(lg.SpendGuard, "settle", trusting)
    assert not detected()


def test_negative_control_with_value_only_budget_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    def detected() -> bool:
        request = lg.LiveRequest(True, True, Decimal(10), True)
        return _refusal(request=request) == "max_calls_out_of_range"

    assert detected()
    monkeypatch.setattr(lg, "valid_budget_calls", lambda value: 1 <= value <= 250)
    assert not detected()


# --- settlement identity and operator cancellation (2026-12-17) ----------------------------------


def test_a_second_settlement_of_one_reservation_aborts_and_releases_nothing() -> None:
    guard = _guard()
    reservation = guard.reserve("judge", Decimal("0.50"), 10, 10)
    guard.settle(reservation, Decimal("0.05"))
    with pytest.raises(lg.LiveRunAborted, match="settlement_invalid"):
        guard.settle(reservation, Decimal("0"))
    assert guard.committed_usd == Decimal("0.05") and guard.aborted == "settlement_invalid"


def test_a_copied_or_altered_reservation_cannot_settle() -> None:
    import dataclasses

    for forged in (
        lambda r: dataclasses.replace(r),
        lambda r: dataclasses.replace(r, usd=Decimal("0.90")),
        lambda r: lg.Reservation(r.component, r.usd, r.input_tokens, r.output_tokens),
    ):
        guard = _guard()
        reservation = guard.reserve("judge", Decimal("0.50"), 10, 10)
        with pytest.raises(lg.LiveRunAborted, match="settlement_invalid"):
            guard.settle(forged(reservation), Decimal("0.01"))
        assert guard.committed_usd == Decimal("0.50") and guard.outstanding == 1


def test_outstanding_reservations_are_counted_until_settled() -> None:
    guard = _guard()
    first = guard.reserve("judge", Decimal("0.10"), 1, 1)
    second = guard.reserve("judge", Decimal("0.10"), 1, 1)
    assert guard.outstanding == 2
    guard.settle(second, Decimal("0.01"))
    guard.settle(first, Decimal("0.02"))
    assert guard.outstanding == 0 and guard.committed_usd == Decimal("0.03")


def test_an_operator_cancellation_mid_call_ends_the_run_and_keeps_the_reservation() -> None:
    class Interrupted(FakeProvider):
        def complete_metered(self, prompt: str, *, max_output_tokens: int) -> lg.MeteredReply:
            self.calls += 1
            raise KeyboardInterrupt

    guard = _guard()
    transport = lg.BudgetedJudgeTransport(Interrupted(), guard, _profile(), MODEL)
    with pytest.raises(KeyboardInterrupt):  # the operator's signal is not swallowed
        transport.complete("Which region had the highest revenue?")
    assert guard.aborted == "cancelled" and guard.outstanding == 1
    assert guard.committed_usd > 0  # the call may still be billed
    with pytest.raises(lg.LiveRefused, match="run_aborted"):
        transport.complete("Which region had the highest revenue?")
    events = guard.log.as_list()
    assert events[-1]["event"] == "aborted" and events[-1]["code"] == "cancelled"


def test_negative_control_if_settlement_trusted_any_reservation_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def detected() -> bool:
        guard = _guard()
        reservation = guard.reserve("judge", Decimal("0.50"), 10, 10)
        guard.settle(reservation, Decimal("0.50"))
        try:
            guard.settle(reservation, Decimal("0"))
        except lg.LiveRunAborted:
            return guard.committed_usd == Decimal("0.50")
        return False

    assert detected()

    def by_value(self: lg.SpendGuard, reservation: lg.Reservation, actual: Decimal | None) -> None:
        self.committed_usd += (actual or Decimal(0)) - reservation.usd  # the previous behaviour

    monkeypatch.setattr(lg.SpendGuard, "settle", by_value)
    assert not detected()  # the duplicate would have released 0.50 never accounted for


def test_negative_control_if_only_exceptions_were_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    def detected() -> bool:
        class Interrupted(FakeProvider):
            def complete_metered(self, prompt: str, *, max_output_tokens: int) -> lg.MeteredReply:
                raise KeyboardInterrupt

        guard = _guard()
        transport = lg.BudgetedJudgeTransport(Interrupted(), guard, _profile(), MODEL)
        try:
            transport.complete("Which region?")
        except KeyboardInterrupt:
            pass
        return guard.aborted == "cancelled"

    assert detected()
    monkeypatch.setattr(lg.SpendGuard, "stop", lambda self, code: None)  # cancellation ignored
    assert not detected()
