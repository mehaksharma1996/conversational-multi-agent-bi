"""EVAL-2 (#147) S3: the live-mode plan and preflight for the comparison. It never runs live.

DEVELOPMENT AND TEST ONLY. This prints the worst-case spend plan for a future, separately approved
live run (S4), and checks every live-mode guard in ``packages.evaluation.live_guards``. Even when
every guard passes, it stops with ``live_executor_unavailable``: S3 adds no live executor, no live
judge, and no provider client, and EVAL-2 never builds its own (decision D6).

    python -m tests.e2e.workflow_comparison_live                      # plan only
    python -m tests.e2e.workflow_comparison_live --price-table t.json # plan at unreviewed prices

The plan reuses the PROD-1 contracts. Arm B is bounded by the investigation planning plus
execution limits, and the judge by the S3 envelope. Both are costed with ``estimate_cost`` at the
highest price of every eligible provider. Prices come only from ``REVIEWED_PROVIDER_EVIDENCE``,
which production leaves empty. A ``--price-table`` file is for planning and is labelled
unreviewed, so it can never authorize a run. Arm A has no reviewed per-question bound or price, so
its component refuses (an S4 prerequisite).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from scripts.offline_execution import ensure_offline_module, invocation_path

if __name__ == "__main__":
    ensure_offline_module("tests.e2e.workflow_comparison_live")

from packages.evaluation import live_guards as lg  # noqa: E402
from packages.investigation.budget import (  # noqa: E402
    EXECUTION_LIMITS,
    PLANNING_LIMITS,
    BudgetLimits,
    ProviderPricingTable,
)

ARMS = 2


def combined(first: BudgetLimits, second: BudgetLimits) -> BudgetLimits:
    """One investigation run: planning, then execution, each with its own ledger."""
    return BudgetLimits(
        model_calls=first.model_calls + second.model_calls,
        input_tokens=first.input_tokens + second.input_tokens,
        output_tokens=first.output_tokens + second.output_tokens,
        sql_executions=first.sql_executions + second.sql_executions,
        retrievals=first.retrievals + second.retrievals,
        task_attempts=first.task_attempts + second.task_attempts,
        replan_rounds=first.replan_rounds + second.replan_rounds,
        critic_rounds=first.critic_rounds + second.critic_rounds,
        wall_clock_seconds=first.wall_clock_seconds + second.wall_clock_seconds,
    )


ARM_B_LIMITS = combined(PLANNING_LIMITS, EXECUTION_LIMITS)


def reviewed_pricing(
    evidence: Mapping[str, object] | None = None,
) -> ProviderPricingTable | None:
    """The one reviewed, current pricing table, or ``None``. Production holds no bundle."""
    from apps.api.investigation_providers import REVIEWED_PROVIDER_EVIDENCE
    from apps.api.provider_evidence import evidence_refusal, revalidated

    bundles = REVIEWED_PROVIDER_EVIDENCE if evidence is None else evidence
    today = datetime.now(UTC).date()
    current = []
    for bundle in bundles.values():
        checked = revalidated(bundle)
        if checked is not None and evidence_refusal(checked, today) is None:
            current.append(checked.pricing)
    return current[0] if len(current) == 1 else None


def components(
    runs_per_arm: int, pricing: ProviderPricingTable | None
) -> tuple[lg.PlannedComponent, ...]:
    providers = pricing.profiles if pricing is not None else ()
    return (
        lg.PlannedComponent("arm_a", runs_per_arm, None, (), "gemini", False),
        lg.PlannedComponent("arm_b", runs_per_arm, ARM_B_LIMITS, providers, "openai", True),
        lg.PlannedComponent(
            "judge", runs_per_arm * ARMS, lg.judge_limits(), providers, "openai", True
        ),
    )


def _decimal(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("not a decimal number") from None
    if not value.is_finite():
        raise argparse.ArgumentTypeError("not a finite number")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--price-table", type=invocation_path, help="planning only; unreviewed")
    parser.add_argument("--confirm-live", action="store_true", help="opt in to a live run")
    parser.add_argument("--confirm-spend", action="store_true", help="confirm the spend ceiling")
    parser.add_argument("--max-usd", type=_decimal)
    parser.add_argument("--max-calls", type=int)
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    live_admission_released: bool | None = None,
    evidence: Mapping[str, object] | None = None,
) -> int:
    from tests.e2e.workflow_comparison_adapters import COMPARED_CASES

    environment = os.environ if environ is None else environ
    if live_admission_released is None:
        from apps.api.investigation_providers import LIVE_ADMISSION_RELEASED

        live_admission_released = LIVE_ADMISSION_RELEASED
    args = _parser().parse_args(argv)
    if args.repeats < 1:
        print("Refused: repeats must be at least 1", file=sys.stderr)
        return 2
    pricing = reviewed_pricing(evidence)
    reviewed = pricing is not None
    if args.price_table is not None:
        document = json.loads(Path(args.price_table).read_text(encoding="utf-8"))
        pricing, reviewed = ProviderPricingTable.model_validate(document), False
    planned = components(len(COMPARED_CASES) * args.repeats, pricing)
    spend_plan = lg.plan(planned, pricing, price_reviewed=reviewed)
    print(spend_plan.render())
    if not args.confirm_live:
        return 0
    log = lg.LiveEventLog()
    try:
        authorization = lg.preflight(
            lg.LiveRequest(
                confirm_live=args.confirm_live,
                confirm_spend=args.confirm_spend,
                max_usd=args.max_usd,
                max_model_calls=args.max_calls,
            ),
            spend_plan,
            planned,
            environment,
            live_admission_released=live_admission_released,
            log=log,
        )
        lg.refuse_live_execution(authorization, log)
    except lg.LiveRefused as refusal:
        print(f"Refused: {refusal.code}", file=sys.stderr)
        print(json.dumps(log.as_list(), sort_keys=True), file=sys.stderr)
        return 2
    return 2  # unreachable: refuse_live_execution always raises


if __name__ == "__main__":
    sys.exit(main())
