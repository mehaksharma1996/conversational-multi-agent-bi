"""The frozen proposal source of a restored plan pause (INV-12 D3, ADR 0025 decisions 2 and 3).

Plan approval (``InvestigationApprovalService``) and execution (``InvestigationExecutionRun``) take
a proposal that awaits plan approval: its validated state, the planning authority's epoch and
consent recipients, and the schema the plan was proposed against. In process that is the live
``InvestigationProposalRun``. After a restart it is a ``ProposalSource``, minted here by
``restored_proposal_source`` from the parts of a decoded, encrypted checkpoint.

Minting trusts no input as given. It revalidates the state through ``restore_state`` again (so a
view built without validation is never accepted), requires a plan that awaits approval with a
closed planning usage, revalidates the carried ``PendingPlanApproval``, binds it to the state's
scope, plan digest, plan version, and task count, and requires the reviewed schema to equal the
workspace's current confirmed schema. Any failure raises ``ProposalSourceError`` with a fixed code.

Only the very instance minted here is trusted: a source built any other way, a copy, or a
``dataclasses.replace`` of a minted one is not (``is_minted``). A source holds no gateway, adapter,
ledger, or graph, so it can run nothing, and nothing it holds is authority: approval still requires
a fresh decision through the approval service, which then issues the one grant execution consumes.
"""

from __future__ import annotations

import threading
import weakref
from dataclasses import dataclass, field

from packages.investigation.approval import PendingPlanApproval
from packages.investigation.hypotheses import InvestigationPlanV2
from packages.investigation.lifecycle import InvestigationStatus
from packages.investigation.state import (
    InvestigationScope,
    InvestigationStateError,
    InvestigationStateView,
    plan_digest,
    restore_state,
)

SchemaFields = tuple[tuple[str, str], ...]

_MINTED: weakref.WeakValueDictionary[int, ProposalSource] = weakref.WeakValueDictionary()
_MINTED_LOCK = threading.Lock()


class ProposalSourceError(ValueError):
    """A proposal source that cannot be minted or used. The message is a fixed code."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ProposalSource:
    """A validated plan awaiting approval, restored from a checkpoint; see the module docstring.

    ``schema_fields`` mirrors ``InvestigationProposalRun.schema_fields``: (name, logical type)
    pairs, never descriptions. ``state`` is the revalidated view; nothing here is display text.
    """

    scope: InvestigationScope
    state: InvestigationStateView = field(repr=False)
    pending: PendingPlanApproval
    consent_recipients: frozenset[str]
    schema_fields: SchemaFields

    @property
    def authority_epoch(self) -> int:
        return self.pending.authority_epoch

    def require_schema(self, current: SchemaFields) -> None:
        """Refuse (``schema_mismatch``) once the workspace's confirmed schema has changed."""
        if _schema(current) != self.schema_fields:
            raise ProposalSourceError("schema_mismatch")


def is_minted(source: object) -> bool:
    """True only for the very ``ProposalSource`` instance ``restored_proposal_source`` returned."""
    if type(source) is not ProposalSource:
        return False
    with _MINTED_LOCK:
        return _MINTED.get(id(source)) is source


def _schema(fields: object) -> SchemaFields:
    if not isinstance(fields, tuple):
        raise ProposalSourceError("schema_mismatch")
    pairs: list[tuple[str, str]] = []
    for item in fields:
        if (
            not isinstance(item, tuple)
            or len(item) != 2
            or not all(type(part) is str and part for part in item)
        ):
            raise ProposalSourceError("schema_mismatch")
        pairs.append((item[0], item[1]))
    if len({name.casefold() for name, _ in pairs}) != len(pairs):
        raise ProposalSourceError("schema_mismatch")
    return tuple(pairs)


def _recipients(recipients: object) -> frozenset[str]:
    if not isinstance(recipients, tuple | frozenset) or not all(
        type(item) is str and 0 < len(item) <= 64 for item in recipients
    ):
        raise ProposalSourceError("recipients_invalid")
    return frozenset(recipients)


def restored_proposal_source(
    *,
    state: InvestigationStateView,
    pending: PendingPlanApproval,
    consent_recipients: tuple[str, ...],
    schema_fields: SchemaFields,
    current_schema_fields: SchemaFields,
) -> ProposalSource:
    """Mint the trusted source of a restored plan pause, or raise ``ProposalSourceError``."""
    if type(state) is not InvestigationStateView or type(pending) is not PendingPlanApproval:
        raise ProposalSourceError("source_untrusted")
    try:
        view = restore_state(state.model_dump(mode="json"))
    except InvestigationStateError:
        raise ProposalSourceError("state_invalid") from None
    try:
        carried = PendingPlanApproval.model_validate(pending.model_dump())
    except ValueError:
        raise ProposalSourceError("binding_mismatch") from None
    record = view.proposal_record
    if (
        view.status is not InvestigationStatus.AWAITING_PLAN_APPROVAL
        or record is None
        or record.outcome != "proposed"
        or view.plan is None
        or view.scope is None
        or view.plan_approval is not None
        or record.plan_digest != plan_digest(view.plan)
    ):
        raise ProposalSourceError("proposal_invalid")
    usage = record.planning_usage
    if usage.closed_reason != "completed" or usage.outstanding_reservations:
        raise ProposalSourceError("usage_not_closed")
    if (
        carried.scope != view.scope
        or carried.plan_digest != record.plan_digest
        or carried.plan_version != (2 if isinstance(view.plan, InvestigationPlanV2) else 1)
        or carried.task_count != len(view.plan.tasks)
    ):
        raise ProposalSourceError("binding_mismatch")
    reviewed = _schema(schema_fields)
    if _schema(current_schema_fields) != reviewed:
        raise ProposalSourceError("schema_mismatch")
    source = ProposalSource(
        scope=view.scope,
        state=view,
        pending=carried,
        consent_recipients=_recipients(consent_recipients),
        schema_fields=reviewed,
    )
    with _MINTED_LOCK:
        _MINTED[id(source)] = source
    return source
