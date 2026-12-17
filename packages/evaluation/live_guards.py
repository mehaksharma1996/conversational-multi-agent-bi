"""EVAL-2 (#147) S3: offline-tested live-mode guards for the comparison and its judge.

S3 builds the safety layer a later, separately approved live run (S4) would need. It **enables
nothing**: S2's ``require_offline_mode`` and ``JudgeIdentity`` still refuse a live judge, no live
executor exists, and :func:`refuse_live_execution` is the last step of every path that passes the
guards. Everything here is pure: no network, no file I/O, no key read except from the mapping the
caller passes, and no model client.

The guards follow the pattern of the reviewed PROD-1 live smoke script and reuse the PROD-1 budget
contracts (``packages.investigation.budget``):

- **Explicit opt-in.** A live run needs ``confirm_live`` and ``confirm_spend``. A spend plan is
  printable without either, and a plan grants nothing: only :func:`preflight` returns a
  :class:`LiveAuthorization`, and only after every check below.
- **Never under CI or tests.** Any CI marker, or ``PYTEST_CURRENT_TEST``, refuses the run.
- **Credentials from approved environment variables only.** :data:`APPROVED_CREDENTIALS` maps a
  provider to one variable; nothing else is read, and the key is read last, after every other
  check. A :class:`Credential` never prints its value.
- **Reviewed prices and enforced bounds.** Each component is costed with
  ``estimate_cost`` at the highest price of *every eligible provider, fallbacks included*. Anything
  short of an ``enforced_upper_bound`` (unknown price, uncapped output, input not bounded before
  the call, unmetered retries) refuses the run, so a hidden retry or fallback cannot escape the
  budget. Unreviewed prices refuse a live run.
- **Caps.** A run's own approved USD and call budgets must be valid values within the absolute
  hard caps (USD 10.00, 250 model calls) and must cover the worst-case plan before anything
  starts. The hard caps are code constants: no option or environment variable changes them.
- **Reserve, then settle.** :class:`SpendGuard` reserves every call's worst case before it is
  made and settles it only on a provider-confirmed outcome with reported usage. Missing usage,
  usage above the reservation, an extra attempt, a different serving model, or any error keeps the
  full reservation and **aborts the run**: there is no automatic continuation.
- **Judge input envelope.** :func:`check_envelope` refuses (never truncates) a packet or prompt over
  a table, reference, byte, or token limit.
- **Content-free telemetry.** :class:`LiveEventLog` keeps closed codes and counts only.

The hard caps were set by the owner on 2026-12-10 as provisional ceilings; envelope limits are
provisional engineering values for owner review before S4.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, Decimal
from typing import Any, Final, Literal, NoReturn, Protocol

from packages.evaluation import comparison_judge as cj
from packages.investigation.budget import (
    BudgetLimits,
    CostEstimate,
    ProviderCostProfile,
    ProviderPricingTable,
    estimate_cost,
)

GUARDS_VERSION: Final = "eval2-live-guards-v1"

# --- hard caps ------------------------------------------------------------------------------------
# Absolute implementation ceilings set by the owner on 2026-12-10 (provisional until S4). They are
# upper bounds, not default budgets and not a spending authorization: every run needs its own,
# separately approved budget at or below them. Nothing reads them from the command line or the
# environment. Raising either needs a quantified justification and owner approval.

HARD_MAX_USD: Final = Decimal("10.00")
HARD_MAX_MODEL_CALLS: Final = 250
MILLION: Final = Decimal(1_000_000)

# --- judge input envelope (provisional; owner review before S4) ----------------------------------

MAX_ANSWER_TABLES: Final = 8
MAX_EVIDENCE_TABLES: Final = 16
MAX_PACKET_BYTES: Final = 48_000
MAX_PROMPT_BYTES: Final = 56_000
FRAMING_ALLOWANCE_TOKENS: Final = 64
JUDGE_MAX_OUTPUT_TOKENS: Final = 4_000
# A byte-level BPE token covers at least one UTF-8 byte, so bytes plus framing bound the count.
MAX_PROMPT_TOKENS: Final = MAX_PROMPT_BYTES + FRAMING_ALLOWANCE_TOKENS
# The references a judge reply may cite (S2's own grammar, so the two can never drift apart).
REFERENCE_PATTERN: Final = cj._REFERENCE

# --- refusals ------------------------------------------------------------------------------------

CI_VARIABLES: Final = (
    "CI",
    "GITHUB_ACTIONS",
    "GITLAB_CI",
    "BUILDKITE",
    "CIRCLECI",
    "JENKINS_URL",
    "TF_BUILD",
    "TEAMCITY_VERSION",
    "PYTEST_CURRENT_TEST",
)
APPROVED_CREDENTIALS: Final = {"openai": "OPENAI_API_KEY", "gemini": "GEMINI_API_KEY"}

REFUSAL_CODES: Final = frozenset(
    {
        # preflight, in check order
        "live_opt_in_required",
        "ci_environment",
        "confirm_spend_required",
        "live_admission_not_released",
        "price_missing",
        "price_review_missing",
        "max_usd_out_of_range",
        "max_calls_out_of_range",
        "token_budget_out_of_range",
        "no_components",
        "no_eligible_provider",
        "cost_bound_not_enforced",
        "component_bound_unreviewed",
        "plan_exceeds_ceiling",
        "plan_exceeds_call_cap",
        "credential_source_unapproved",
        "key_missing",
        # after every guard: S3 has no executor
        "live_executor_unavailable",
        # during a run
        "run_aborted",
        "call_cap_reached",
        "spend_ceiling_reached",
        "token_cap_reached",
        "uncertain_outcome",
        "usage_unreported",
        "reservation_exceeded",
        "reservation_invalid",
        "settlement_invalid",
        "cancelled",
        "hidden_retry",
        "identity_mismatch",
        # judge envelope
        "envelope_answer_tables",
        "envelope_evidence_tables",
        "envelope_reference_unrepresentable",
        "envelope_packet_bytes",
        "envelope_prompt_bytes",
        "envelope_prompt_tokens",
    }
)


class LiveRefused(Exception):  # noqa: N818 - a refusal, in the PROD-1 smoke's vocabulary
    """A fixed-code refusal. The message is the code: it never carries content."""

    def __init__(self, code: str) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError("unknown refusal code")
        self.code = code
        super().__init__(code)


class LiveRunAborted(RuntimeError):
    """The run stopped on an uncertain or over-budget outcome; nothing continues automatically.

    Deliberately not a judge exception, so S2's ``judge_packet`` cannot record it as an
    "unavailable" judgement and carry on: it propagates and ends the run.
    """

    def __init__(self, code: str) -> None:
        if code not in REFUSAL_CODES:
            raise ValueError("unknown abort code")
        self.code = code
        super().__init__(code)


# --- content-free telemetry ----------------------------------------------------------------------

EventKind = Literal["refused", "plan", "authorized", "reserved", "settled", "aborted"]
EVENT_FIELDS: Final = ("event", "code", "component", "calls", "committed_micro_usd")


@dataclass(frozen=True)
class LiveEvent:
    event: EventKind
    code: str | None = None
    component: str | None = None
    calls: int | None = None
    committed_micro_usd: int | None = None

    def __post_init__(self) -> None:
        if self.code is not None and self.code not in REFUSAL_CODES:
            raise ValueError("unknown event code")
        if self.component is not None and self.component not in COMPONENT_NAMES:
            raise ValueError("unknown component")

    def as_dict(self) -> dict[str, Any]:
        return {name: getattr(self, name) for name in EVENT_FIELDS}


@dataclass
class LiveEventLog:
    events: list[LiveEvent] = field(default_factory=list)

    def add(self, event: LiveEvent) -> None:
        self.events.append(event)

    def as_list(self) -> list[dict[str, Any]]:
        return [event.as_dict() for event in self.events]


def _micro(amount: Decimal) -> int:
    return int((amount * MILLION).to_integral_value(rounding=ROUND_CEILING))


# --- credentials ---------------------------------------------------------------------------------


class Credential:
    """A provider key read from its one approved variable. Its value never prints."""

    __slots__ = ("_value", "provider")

    def __init__(self, provider: str, value: str) -> None:
        self.provider = provider
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Credential(provider={self.provider!r}, value=<redacted>)"

    __str__ = __repr__


def read_credential(environ: Mapping[str, str], provider: str) -> Credential:
    variable = APPROVED_CREDENTIALS.get(provider)
    if variable is None:
        raise LiveRefused("credential_source_unapproved")
    value = environ.get(variable) or ""
    if not value.strip():
        raise LiveRefused("key_missing")
    return Credential(provider, value)


# --- the spend plan ------------------------------------------------------------------------------

ComponentName = Literal["arm_a", "arm_b", "judge"]
COMPONENT_NAMES: Final = ("arm_a", "arm_b", "judge")


@dataclass(frozen=True)
class PlannedComponent:
    """One part of a live run: ``runs`` repetitions, each bounded by ``limits``.

    ``providers`` lists every provider/model that may serve a call, fallbacks included. ``limits``
    is ``None`` when no reviewed per-run bound exists, which refuses the plan. ``credential`` names
    the provider whose key the component needs.
    """

    name: ComponentName
    runs: int
    limits: BudgetLimits | None
    providers: tuple[ProviderCostProfile, ...]
    credential: str
    requires_live_admission: bool

    def __post_init__(self) -> None:
        if self.name not in COMPONENT_NAMES:
            raise ValueError("unknown component")
        if self.runs < 1:
            raise ValueError("a component runs at least once")


@dataclass(frozen=True)
class ComponentPlan:
    name: str
    runs: int
    estimate: CostEstimate | None
    usd: Decimal | None
    model_calls: int | None
    refusal: str | None


@dataclass(frozen=True)
class SpendPlan:
    """The worst case of a live run. Printing or holding a plan authorizes nothing."""

    components: tuple[ComponentPlan, ...]
    price_table_version: str | None
    price_reviewed: bool

    @property
    def refusal(self) -> str | None:
        if not self.components:
            return "no_components"
        return next((c.refusal for c in self.components if c.refusal is not None), None)

    @property
    def usd(self) -> Decimal | None:
        if self.refusal is not None:
            return None
        return sum((c.usd for c in self.components if c.usd is not None), Decimal(0))

    @property
    def model_calls(self) -> int | None:
        if self.refusal is not None:
            return None
        return sum(c.model_calls or 0 for c in self.components)

    def digest(self) -> str:
        record = {
            "guards": GUARDS_VERSION,
            "price_table_version": self.price_table_version,
            "price_reviewed": self.price_reviewed,
            "components": [
                [c.name, c.runs, str(c.usd), c.model_calls, c.refusal] for c in self.components
            ],
        }
        encoded = json.dumps(record, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("ascii")).hexdigest()

    def render(self) -> str:
        lines = [
            f"{GUARDS_VERSION}: worst-case spend plan (estimate, not billing)",
            "THIS PLAN IS NOT AN AUTHORIZATION: it starts nothing and permits nothing.",
            f"prices: table {self.price_table_version or 'none'}, "
            f"{'reviewed' if self.price_reviewed else 'NOT reviewed (planning only)'}",
        ]
        for c in self.components:
            usd = "unavailable" if c.usd is None else f"${c.usd}"
            calls = "unavailable" if c.model_calls is None else str(c.model_calls)
            refusal = f", refused: {c.refusal}" if c.refusal else ""
            lines.append(f"- {c.name}: {c.runs} run(s), worst case {usd}, calls {calls}{refusal}")
        total = "unavailable" if self.usd is None else f"${self.usd}"
        lines.append(f"total worst case {total}, model calls {self.model_calls or 'unavailable'}")
        lines.append(f"plan sha256 {self.digest()}")
        return "\n".join(lines)


_REFUSAL_FOR_LIMITATION: Final = {
    "no_eligible_provider": "no_eligible_provider",
    "pricing_unknown": "price_missing",
}


def plan_component(component: PlannedComponent, price_table_version: str | None) -> ComponentPlan:
    if component.limits is None:
        return ComponentPlan(
            component.name, component.runs, None, None, None, "component_bound_unreviewed"
        )
    if price_table_version is None:  # no pricing table at all
        return ComponentPlan(component.name, component.runs, None, None, None, "price_missing")
    estimate = estimate_cost(
        component.limits, component.providers, price_table_version=price_table_version
    )
    if estimate.bound == "unavailable":
        code = _REFUSAL_FOR_LIMITATION.get(estimate.limitations[0], "price_missing")
        return ComponentPlan(component.name, component.runs, estimate, None, None, code)
    if estimate.bound != "enforced_upper_bound" or estimate.amount_usd is None:
        return ComponentPlan(
            component.name, component.runs, estimate, None, None, "cost_bound_not_enforced"
        )
    per_run = Decimal(str(estimate.amount_usd))
    return ComponentPlan(
        component.name,
        component.runs,
        estimate,
        per_run * component.runs,
        component.limits.model_calls * component.runs,
        None,
    )


def plan(
    components: Sequence[PlannedComponent],
    pricing: ProviderPricingTable | None,
    *,
    price_reviewed: bool,
) -> SpendPlan:
    """Cost every component at the worst case. Never reads a key or touches a provider."""
    version = pricing.version if pricing is not None else None
    return SpendPlan(tuple(plan_component(c, version) for c in components), version, price_reviewed)


def judge_limits() -> BudgetLimits:
    """One judge call, bounded by the envelope: no tools, retrievals, or rounds."""
    return BudgetLimits(
        model_calls=1,
        input_tokens=MAX_PROMPT_TOKENS,
        output_tokens=JUDGE_MAX_OUTPUT_TOKENS,
        sql_executions=0,
        retrievals=0,
        task_attempts=0,
        replan_rounds=0,
        critic_rounds=0,
        wall_clock_seconds=120.0,
    )


# --- preflight -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class LiveRequest:
    """What the operator asked for. Every field defaults to the refusing value."""

    confirm_live: bool = False
    confirm_spend: bool = False
    max_usd: Decimal | None = None
    max_model_calls: int | None = None


@dataclass(frozen=True)
class LiveAuthorization:
    """Proof that every preflight check passed. Constructed only by :func:`preflight`."""

    ceiling_usd: Decimal
    max_model_calls: int
    plan_sha256: str
    credentials: tuple[Credential, ...] = field(repr=False)
    _token: object = field(repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._token is not _PREFLIGHT_TOKEN:
            raise TypeError("only preflight() can authorize a live run")


_PREFLIGHT_TOKEN: Final = object()


def valid_budget_usd(value: object) -> bool:
    """A finite ``Decimal`` above zero and at or below :data:`HARD_MAX_USD`; nothing else."""
    return isinstance(value, Decimal) and value.is_finite() and Decimal(0) < value <= HARD_MAX_USD


def valid_budget_calls(value: object) -> bool:
    """A true ``int`` (never ``bool``) from 1 to :data:`HARD_MAX_MODEL_CALLS`."""
    return type(value) is int and 1 <= value <= HARD_MAX_MODEL_CALLS


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _ci(environ: Mapping[str, str]) -> bool:
    return any((environ.get(name) or "").strip() for name in CI_VARIABLES)


def preflight(
    request: LiveRequest,
    spend_plan: SpendPlan,
    components: Sequence[PlannedComponent],
    environ: Mapping[str, str],
    *,
    live_admission_released: bool,
    log: LiveEventLog | None = None,
) -> LiveAuthorization:
    """Every check, in a fixed order, before any key is read; the key is read last."""
    events = log if log is not None else LiveEventLog()
    try:
        authorization = _preflight(
            request, spend_plan, components, environ, live_admission_released
        )
    except LiveRefused as refusal:
        events.add(LiveEvent("refused", refusal.code))
        raise
    events.add(LiveEvent("authorized", calls=authorization.max_model_calls))
    return authorization


def _preflight(
    request: LiveRequest,
    spend_plan: SpendPlan,
    components: Sequence[PlannedComponent],
    environ: Mapping[str, str],
    live_admission_released: bool,
) -> LiveAuthorization:
    if request.confirm_live is not True:
        raise LiveRefused("live_opt_in_required")
    if _ci(environ):
        raise LiveRefused("ci_environment")
    if request.confirm_spend is not True:
        raise LiveRefused("confirm_spend_required")
    if not components:
        raise LiveRefused("no_components")
    if any(c.requires_live_admission for c in components) and live_admission_released is not True:
        raise LiveRefused("live_admission_not_released")
    if spend_plan.price_table_version is None:
        raise LiveRefused("price_missing")
    if spend_plan.price_reviewed is not True:
        raise LiveRefused("price_review_missing")
    max_usd, max_calls = request.max_usd, request.max_model_calls
    if max_usd is None or not valid_budget_usd(max_usd):
        raise LiveRefused("max_usd_out_of_range")
    if max_calls is None or not valid_budget_calls(max_calls):
        raise LiveRefused("max_calls_out_of_range")
    if spend_plan.refusal is not None:
        raise LiveRefused(spend_plan.refusal)
    usd, calls = spend_plan.usd, spend_plan.model_calls
    if usd is None or usd > max_usd:
        raise LiveRefused("plan_exceeds_ceiling")
    if calls is None or calls > max_calls:
        raise LiveRefused("plan_exceeds_call_cap")
    credentials = tuple(
        read_credential(environ, provider)
        for provider in sorted({c.credential for c in components})
    )
    return LiveAuthorization(
        max_usd,
        max_calls,
        spend_plan.digest(),
        credentials,
        _PREFLIGHT_TOKEN,
    )


def refuse_live_execution(
    authorization: LiveAuthorization, log: LiveEventLog | None = None
) -> None:
    """S3 stops here even with a valid authorization: no live executor exists in this slice.

    Running live needs S4: a reviewed live judge path (never an EVAL-2 client), PROD-1 S6 for
    arm B, a reviewed arm A bound and price, S2b for judge claims, and a spend approval.
    """
    if not isinstance(authorization, LiveAuthorization):
        raise TypeError("an authorization is required")
    if log is not None:
        log.add(LiveEvent("refused", "live_executor_unavailable"))
    raise LiveRefused("live_executor_unavailable")


# --- reserve, then settle ------------------------------------------------------------------------


@dataclass(frozen=True)
class Reservation:
    component: str
    usd: Decimal
    input_tokens: int
    output_tokens: int


@dataclass
class SpendGuard:
    """Reserve every call's worst case before it is made; settle only on confirmed usage.

    Once aborted, the guard refuses every further reservation: a run never continues by itself.
    Each reservation settles at most once, and only as the exact object :meth:`reserve` issued: a
    second settlement, a copy, or an altered reservation would release spend that was never
    accounted for, so it aborts the run and keeps everything committed.
    """

    ceiling_usd: Decimal
    max_model_calls: int
    max_input_tokens: int
    max_output_tokens: int
    log: LiveEventLog = field(default_factory=LiveEventLog)
    committed_usd: Decimal = Decimal(0)
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    aborted: str | None = None
    _outstanding: dict[int, Reservation] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        """A guard is never built around the hard caps, whoever constructs it."""
        if not valid_budget_usd(self.ceiling_usd):
            raise LiveRefused("max_usd_out_of_range")
        if not valid_budget_calls(self.max_model_calls):
            raise LiveRefused("max_calls_out_of_range")
        if not (_positive_int(self.max_input_tokens) and _positive_int(self.max_output_tokens)):
            raise LiveRefused("token_budget_out_of_range")

    def reserve(
        self, component: str, usd: Decimal, input_tokens: int, output_tokens: int
    ) -> Reservation:
        if self.aborted is not None:
            raise LiveRefused("run_aborted")
        if not (isinstance(usd, Decimal) and usd.is_finite() and usd >= 0) or not all(
            type(n) is int and n >= 0 for n in (input_tokens, output_tokens)
        ):
            self.abort("reservation_invalid")
        if self.calls + 1 > self.max_model_calls:
            raise LiveRefused("call_cap_reached")
        if self.committed_usd + usd > self.ceiling_usd:
            raise LiveRefused("spend_ceiling_reached")
        if (
            self.input_tokens + input_tokens > self.max_input_tokens
            or self.output_tokens + output_tokens > self.max_output_tokens
        ):
            raise LiveRefused("token_cap_reached")
        self.calls += 1
        self.committed_usd += usd
        self.input_tokens += input_tokens
        self.output_tokens += output_tokens
        reservation = Reservation(component, usd, input_tokens, output_tokens)
        self._outstanding[id(reservation)] = reservation
        self.log.add(
            LiveEvent(
                "reserved",
                component=component,
                calls=self.calls,
                committed_micro_usd=_micro(self.committed_usd),
            )
        )
        return reservation

    def settle(self, reservation: Reservation, actual_usd: Decimal | None) -> None:
        """Replace a reservation by its measured cost; ``None`` (no usage) keeps it and aborts."""
        if self._outstanding.get(id(reservation)) is not reservation:
            self.abort("settlement_invalid")  # unknown, copied, or already settled
        del self._outstanding[id(reservation)]
        if not isinstance(actual_usd, Decimal) or not actual_usd.is_finite() or actual_usd < 0:
            self.abort("usage_unreported")
        self.committed_usd += actual_usd - reservation.usd
        if actual_usd > reservation.usd:
            self.abort("reservation_exceeded")
        self.log.add(
            LiveEvent(
                "settled",
                component=reservation.component,
                calls=self.calls,
                committed_micro_usd=_micro(self.committed_usd),
            )
        )

    @property
    def outstanding(self) -> int:
        """Reservations issued and not yet settled; each stays fully committed."""
        return len(self._outstanding)

    def abort(self, code: str) -> NoReturn:
        self.stop(code)
        raise LiveRunAborted(code)

    def stop(self, code: str) -> None:
        """Record the run's end without raising, for a caller that must re-raise its own error."""
        if self.aborted is None:
            self.aborted = code
            self.log.add(
                LiveEvent(
                    "aborted",
                    code,
                    calls=self.calls,
                    committed_micro_usd=_micro(self.committed_usd),
                )
            )


# --- the judge envelope --------------------------------------------------------------------------


def upper_bound_tokens(text: str) -> int:
    return len(text.encode("utf-8")) + FRAMING_ALLOWANCE_TOKENS


def check_envelope(packet: cj.JudgePacket) -> str:
    """Refuse a packet the judge could not see whole or cite validly. Returns its prompt.

    Nothing is truncated to fit: S2's row and text bounds stay as they are, and anything beyond the
    limits here is refused with its code.
    """
    if len(packet.answer_tables) > MAX_ANSWER_TABLES:
        raise LiveRefused("envelope_answer_tables")
    if len(packet.evidence_tables) > MAX_EVIDENCE_TABLES:
        raise LiveRefused("envelope_evidence_tables")
    if not all(REFERENCE_PATTERN.match(reference) for reference in packet.references()):
        raise LiveRefused("envelope_reference_unrepresentable")
    if len(packet.canonical().encode("utf-8")) > MAX_PACKET_BYTES:
        raise LiveRefused("envelope_packet_bytes")
    prompt = cj.build_prompt(packet)
    check_prompt(prompt)
    return prompt


def check_prompt(prompt: str) -> int:
    """The prompt-level limits; returns the prompt's token upper bound."""
    if len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise LiveRefused("envelope_prompt_bytes")
    tokens = upper_bound_tokens(prompt)
    if tokens > MAX_PROMPT_TOKENS:
        raise LiveRefused("envelope_prompt_tokens")
    return tokens


# --- a budgeted judge transport -----------------------------------------------------------------


@dataclass(frozen=True)
class MeteredReply:
    """What a metered provider reports for one judge request."""

    status: Literal["completed", "declined", "incomplete", "unknown"]
    text: str = field(repr=False)
    input_tokens: int | None
    output_tokens: int | None
    served_model: str
    attempts: int


class MeteredJudgeProvider(Protocol):
    """A provider seam that reports usage, attempts, and the serving model. S3 has only fakes."""

    @property
    def identity(self) -> cj.JudgeIdentity: ...

    def complete_metered(self, prompt: str, *, max_output_tokens: int) -> MeteredReply: ...


class BudgetedJudgeTransport:
    """S2's ``JudgeTransport`` over a metered provider, under the envelope and a spend guard.

    Certain outcomes continue: a completed reply, or a provider-confirmed decline (passed on as
    S2's ``JudgeDeclined``). Anything uncertain aborts the run with :class:`LiveRunAborted`.
    """

    def __init__(
        self,
        provider: MeteredJudgeProvider,
        guard: SpendGuard,
        price: ProviderCostProfile,
        planned_model: str,
    ) -> None:
        if price.input_per_million_usd is None or price.output_per_million_usd is None:
            raise LiveRefused("price_missing")
        self._provider = provider
        self._guard = guard
        self._input_rate = Decimal(str(price.input_per_million_usd))
        self._output_rate = Decimal(str(price.output_per_million_usd))
        self._planned_model = planned_model

    @property
    def identity(self) -> cj.JudgeIdentity:
        return self._provider.identity

    def _cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        return (
            Decimal(input_tokens) * self._input_rate + Decimal(output_tokens) * self._output_rate
        ) / MILLION

    def complete(self, prompt: str) -> str:
        if self._guard.aborted is not None:
            raise LiveRefused("run_aborted")
        input_bound = check_prompt(prompt)
        reservation = self._guard.reserve(
            "judge",
            self._cost(input_bound, JUDGE_MAX_OUTPUT_TOKENS),
            input_bound,
            JUDGE_MAX_OUTPUT_TOKENS,
        )
        try:
            reply = self._provider.complete_metered(
                prompt, max_output_tokens=JUDGE_MAX_OUTPUT_TOKENS
            )
        except Exception:  # noqa: BLE001 - any provider error is an uncertain outcome
            self._guard.abort("uncertain_outcome")
            raise  # unreachable: abort always raises
        except BaseException:
            # An operator cancellation (for example ``KeyboardInterrupt``) mid-call: the provider
            # may still bill it. The reservation stays committed and the run ends; the original
            # signal is re-raised so the process stops as asked.
            self._guard.stop("cancelled")
            raise
        if reply.attempts != 1:
            self._guard.abort("hidden_retry")
        if reply.served_model != self._planned_model:
            self._guard.abort("identity_mismatch")
        if reply.status not in ("completed", "declined"):
            self._guard.abort("uncertain_outcome")
        if reply.input_tokens is None or reply.output_tokens is None:
            self._guard.abort("usage_unreported")
        assert reply.input_tokens is not None and reply.output_tokens is not None
        self._guard.settle(reservation, self._cost(reply.input_tokens, reply.output_tokens))
        if reply.status == "declined":
            raise cj.JudgeDeclined()
        return reply.text


_SNAPSHOT = re.compile(r"^[a-z0-9][a-z0-9.\-]{0,80}-\d{4}-\d{2}-\d{2}$")


def is_pinned_snapshot(model: str) -> bool:
    """A dated snapshot, as the PROD-1 smoke requires; aliases and families are refused."""
    return bool(_SNAPSHOT.fullmatch(model))
