"""INV-12 D3 (#275): the trusted rehydration seam of a restored plan pause.

A real proposal run reaches ``awaiting_plan_approval`` under one approval service, is encoded as a
checkpoint, decoded, and minted as a ``ProposalSource`` for a *fresh* service (a new process). The
tests pin that a restored pause re-occupies one slot with the carried deadline and no second
proposal event, runs only after a fresh decision and only once, and that nothing a caller builds,
copies, or tampers with becomes a trusted source. No provider, SQL, or retrieval call happens on
restore. Startup wiring (D1 runtime) is a later slice.
"""

from __future__ import annotations

import copy
import dataclasses
import json
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest

from apps.api.investigation_checkpoints import (
    CheckpointBinding,
    CheckpointReview,
    CheckpointSchemaField,
    checkpoint_digest,
    decode_checkpoint,
    encode_checkpoint,
)
from packages.governance.audit import AuditRecorder, InMemoryAuditSink
from packages.investigation import InvestigationStatus
from packages.investigation.approval import (
    ApprovalRefused,
    PendingPlanApproval,
    PlanApprovalGrant,
    PlanDecisionRequest,
)
from packages.investigation.gateway import ConsentSnapshot
from packages.investigation.state import plan_digest
from packages.investigation.validation import SchemaContext
from src.orchestration.investigation_approval import InvestigationApprovalService
from src.orchestration.investigation_execution import ExecutionRunError
from src.orchestration.investigation_proposal import InvestigationProposalRun, ProposalResult
from src.orchestration.investigation_proposal_source import (
    ProposalSource,
    ProposalSourceError,
    is_minted,
    restored_proposal_source,
)
from tests.investigation_execution_fakes import (
    APPROVER,
    CONVERSATION,
    Approvals,
    ServiceClock,
    execution,
    reset_replay_registry,
)
from tests.investigation_fixtures import APPROVED_AT, LiveAuthority, churn_plan, plan_of, sql_task
from tests.investigation_planning_fakes import Cancellation as PlanningCancellation
from tests.investigation_planning_fakes import FakeClock as PlanningClock
from tests.investigation_planning_fakes import LiveAuthority as PlanningLive
from tests.investigation_planning_fakes import (
    ScriptedDeadlineAdapter,
    authority,
    context,
    evidence,
    pricing,
    scope,
)

S = InvestigationStatus
T0 = datetime.fromisoformat(APPROVED_AT)
REGISTERED = T0 - timedelta(hours=1)  # the pause began an hour before the restart
MISSING = ["Which fiscal calendar defines the quarter?"]


@pytest.fixture(autouse=True)
def _fresh_registry() -> None:
    reset_replay_registry()


@dataclass
class Restart:
    """What a fresh process holds after decoding one checkpoint, plus the original live run."""

    run: InvestigationProposalRun
    result: ProposalResult
    pending: PendingPlanApproval
    review: CheckpointReview
    content: Any


def _proposal(
    missing: list[str] = MISSING, investigation_id: str = "inv_1"
) -> tuple[InvestigationProposalRun, ProposalResult]:
    text = json.dumps(
        {"plan": churn_plan().model_dump(mode="json"), "missing_information": missing}
    )
    run = InvestigationProposalRun(
        authority=authority(scope=scope(investigation_id=investigation_id)),
        context=context(investigation_id=investigation_id),
        adapter=ScriptedDeadlineAdapter(answers=[text]),
        evidence=evidence(),
        pricing=pricing(),
        live=PlanningLive(),
        cancellation=PlanningCancellation(),
        clock=PlanningClock(),
    )
    return run, run.run()


def _restart(missing: list[str] = MISSING) -> Restart:
    """Pause under a first service, then encode, store-free decode, as a restart reads it."""
    run, result = _proposal(missing)
    first = InvestigationApprovalService(
        clock=ServiceClock(REGISTERED),
        live=LiveAuthority(),
        audit=AuditRecorder(InMemoryAuditSink()),
    )
    pending = first.register_proposal(run, conversation_id=CONVERSATION)
    view = run.state()
    assert view.scope is not None and view.proposal_record is not None
    assert result.proposal is not None
    binding = CheckpointBinding(
        tenant_id=view.scope.tenant_id,
        workspace_id=view.scope.workspace_id,
        investigation_id=view.scope.investigation_id,
        conversation_id=CONVERSATION,
        state_version=1,
        plan_digest=pending.plan_digest,
        authority_epoch=pending.authority_epoch,
        expires_at=pending.expires_at,
        sequence=1,
    )
    review = CheckpointReview(
        proposal=result.proposal,
        missing_information=tuple(result.proposal.missing_information),
        pending_approval=pending,
        planning_consent_recipients=tuple(sorted(run.planning_authority.consent_recipients)),
        schema_fields=tuple(
            CheckpointSchemaField(name=name, logical_type=kind) for name, kind in run.schema_fields
        ),
    )
    data = encode_checkpoint(
        binding=binding,
        review=review,
        planning_usage=view.proposal_record.planning_usage,
        state=view.model_dump(mode="json"),
    )
    content = decode_checkpoint(
        data, expected_binding=binding, expected_digest=checkpoint_digest(data)
    )
    return Restart(run=run, result=result, pending=pending, review=content.review, content=content)


def _mint(restart: Restart, **overrides: Any) -> ProposalSource:
    fields: dict[str, Any] = {
        "state": restart.content.state,
        "pending": restart.review.pending_approval,
        "consent_recipients": restart.review.planning_consent_recipients,
        "schema_fields": restart.review.schema_pairs,
        "current_schema_fields": restart.run.schema_fields,
    }
    return restored_proposal_source(**(fields | overrides))


class Fresh:
    """A new process's approval service, its audit, and its live authority check."""

    def __init__(self, at: datetime = T0) -> None:
        self.sink = InMemoryAuditSink()
        self.clock = ServiceClock(at)
        self.live = LiveAuthority()
        self.service = InvestigationApprovalService(
            clock=self.clock, live=self.live, audit=AuditRecorder(self.sink)
        )

    def decide(self, pending: PendingPlanApproval) -> PlanApprovalGrant | None:
        request = PlanDecisionRequest(
            decision="approve",
            tenant_id=pending.scope.tenant_id,
            workspace_id=pending.scope.workspace_id,
            investigation_id=pending.scope.investigation_id,
            plan_digest=pending.plan_digest,
            authority_epoch=pending.authority_epoch,
        )
        return self.service.decide_plan(request, APPROVER, consent=authority().consent)


def _refused(code: str) -> Any:
    return pytest.raises(ApprovalRefused, match=f"^{code}$")


def _source_refused(code: str) -> Any:
    return pytest.raises(ProposalSourceError, match=f"^{code}$")


# --- restore re-occupies one slot with the carried review and deadline ---------------------------


def test_a_restored_pause_keeps_its_deadline_and_emits_no_second_proposal() -> None:
    restart = _restart()
    fresh = Fresh()
    source = _mint(restart)
    pending = fresh.service.restore_proposal(source)
    assert pending == restart.pending  # registration time and expiry carried, never recomputed
    assert pending.expires_at == REGISTERED + timedelta(hours=24)
    assert fresh.service.status(pending.scope) is S.AWAITING_PLAN_APPROVAL
    assert fresh.sink.names() == []  # no second ``agent.investigation_proposed``
    assert fresh.live.calls == []  # restore checks no live authority and runs nothing
    with _refused("conversation_busy"):  # the conversation's one slot is occupied again
        fresh.service.register_proposal(
            _proposal(investigation_id="inv_2")[0], conversation_id=CONVERSATION
        )
    with _refused("proposal_not_pending"):  # and the investigation restores once
        fresh.service.restore_proposal(_mint(restart))


def test_the_restored_review_is_the_original_one() -> None:
    restart = _restart()
    review, proposal = restart.review, restart.result.proposal
    assert proposal is not None
    assert review.proposal == proposal
    assert list(review.missing_information) == MISSING
    assert review.proposal.cost_estimate == proposal.cost_estimate
    assert review.schema_pairs == restart.run.schema_fields


def test_the_workspace_expiry_only_shortens_the_carried_deadline() -> None:
    restart = _restart()
    later = restart.pending.expires_at + timedelta(days=30)
    assert Fresh().service.restore_proposal(_mint(restart), workspace_expires_at=later) == (
        restart.pending
    )
    sooner = T0 + timedelta(hours=2)
    pending = Fresh().service.restore_proposal(_mint(restart), workspace_expires_at=sooner)
    assert pending.expires_at == sooner
    assert pending.registered_at == restart.pending.registered_at


@pytest.mark.parametrize("offset", [timedelta(0), timedelta(microseconds=1), timedelta(hours=5)])
def test_a_restore_at_or_after_the_carried_deadline_registers_nothing(offset: timedelta) -> None:
    restart = _restart()
    fresh = Fresh(at=restart.pending.expires_at + offset)
    with _refused("approval_expired"):
        fresh.service.restore_proposal(_mint(restart))
    assert fresh.service.status(restart.pending.scope) is None
    assert fresh.sink.names() == []


def test_a_restore_just_before_the_carried_deadline_still_waits_for_a_decision() -> None:
    restart = _restart()
    fresh = Fresh(at=restart.pending.expires_at - timedelta(microseconds=1))
    pending = fresh.service.restore_proposal(_mint(restart))
    assert fresh.service.status(pending.scope) is S.AWAITING_PLAN_APPROVAL


# --- only a fresh decision starts work, and only once --------------------------------------------


def test_a_restored_pause_runs_only_after_a_fresh_decision_and_only_once() -> None:
    restart = _restart()
    fresh = Fresh()
    source = _mint(restart)
    pending = fresh.service.restore_proposal(source)
    grant = fresh.decide(pending)
    assert grant is not None and grant.deadline == grant.approved_at + timedelta(hours=24)
    with _refused("approval_not_pending"):  # a duplicate decision is refused
        fresh.decide(pending)
    approvals = Approvals(
        service=fresh.service, grant=grant, sink=fresh.sink, clock=fresh.clock, live=fresh.live
    )
    first = execution(proposal=source, approvals=approvals)
    first.run.run()
    # Schema-dependent checks see the reviewed schema, exactly as the uninterrupted run did.
    live_schema = SchemaContext.of(name for name, _ in restart.run.schema_fields)
    assert first.run._schema == live_schema  # noqa: SLF001
    with pytest.raises(ExecutionRunError):  # a replay after completion claims nothing
        execution(proposal=source, approvals=approvals)
    assert fresh.sink.names()[:1] == ["agent.investigation_approved"]


def test_concurrent_fresh_decisions_claim_one_execution() -> None:
    restart = _restart()
    fresh = Fresh()
    pending = fresh.service.restore_proposal(_mint(restart))
    barrier = threading.Barrier(2)
    outcomes: list[object] = []
    lock = threading.Lock()

    def decide() -> None:
        barrier.wait()
        try:
            outcome: object = fresh.decide(pending)
        except ApprovalRefused as refused:
            outcome = refused.code
        with lock:
            outcomes.append(outcome)

    threads = [threading.Thread(target=decide) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    grants = [o for o in outcomes if isinstance(o, PlanApprovalGrant)]
    assert len(grants) == 1 and outcomes.count("approval_not_pending") == 1
    assert fresh.sink.names() == ["agent.investigation_approved"]
    fresh.service.consume_grant(grants[0])
    with _refused("grant_consumed"):  # the one grant claims one execution
        fresh.service.consume_grant(grants[0])


# --- nothing a caller builds, copies, or alters becomes a trusted source -------------------------


def test_a_caller_cannot_construct_copy_or_alter_a_source() -> None:
    restart = _restart()
    minted = _mint(restart)
    assert is_minted(minted)
    built = ProposalSource(
        scope=minted.scope,
        state=minted.state,
        pending=minted.pending,
        consent_recipients=minted.consent_recipients,
        schema_fields=minted.schema_fields,
    )
    later = PendingPlanApproval.model_validate(
        restart.pending.model_dump() | {"expires_at": restart.pending.expires_at}
    )
    forgeries: list[object] = [
        built,
        copy.copy(minted),
        copy.deepcopy(minted),
        dataclasses.replace(minted, pending=later),
        dataclasses.asdict(minted),
        type("Sub", (ProposalSource,), {})(
            **{f.name: getattr(minted, f.name) for f in dataclasses.fields(minted)}
        ),
    ]
    for forged in forgeries:
        assert not is_minted(forged)
        with _refused("proposal_untrusted"):
            Fresh().service.restore_proposal(forged)  # type: ignore[arg-type]
    with _refused("proposal_untrusted"):  # the live path takes only a live proposal run
        Fresh().service.register_proposal(minted, conversation_id=CONVERSATION)  # type: ignore[arg-type]
    fresh = Fresh()
    pending = fresh.service.restore_proposal(minted)
    grant = fresh.decide(pending)
    assert grant is not None
    approvals = Approvals(
        service=fresh.service, grant=grant, sink=fresh.sink, clock=fresh.clock, live=fresh.live
    )
    with pytest.raises(ExecutionRunError, match="proposal_untrusted"):
        execution(proposal=built, approvals=approvals)


def test_an_unvalidated_state_is_revalidated_when_minting() -> None:
    restart = _restart()
    view = restart.content.state
    # ``model_construct`` skips validation: a pause with no scope, then one with no proposal.
    unscoped = type(view).model_construct(**(dict(view) | {"scope": None}))
    with _source_refused("state_invalid"):
        _mint(restart, state=unscoped)
    unproposed = type(view).model_construct(**(dict(view) | {"proposal_record": None}))
    with _source_refused("proposal_invalid"):
        _mint(restart, state=unproposed)
    with _source_refused("source_untrusted"):
        _mint(restart, state=view.model_dump(mode="json"))


def test_a_copied_digest_or_stretched_window_confers_nothing() -> None:
    restart = _restart()
    other = plan_of(sql_task("trend"))  # a different plan: its digest is copied into the binding
    copied = PendingPlanApproval.model_validate(
        restart.pending.model_dump() | {"plan_digest": plan_digest(other)}
    )
    with _source_refused("binding_mismatch"):
        _mint(restart, pending=copied)
    stretched = PendingPlanApproval.model_construct(
        **(dict(restart.pending) | {"expires_at": restart.pending.expires_at + timedelta(days=2)})
    )
    with _source_refused("binding_mismatch"):  # revalidated: never more than 24 hours
        _mint(restart, pending=stretched)
    foreign = restart.pending.model_copy(
        update={"scope": restart.pending.scope.model_copy(update={"workspace_id": "ws_other"})}
    )
    with _source_refused("binding_mismatch"):
        _mint(restart, pending=foreign)


def test_a_changed_schema_refuses_the_source_at_restore_and_later() -> None:
    restart = _restart()
    current = restart.run.schema_fields
    renamed = ((current[0][0] + "_v2", current[0][1]), *current[1:])
    retyped = ((current[0][0], "number"), *current[1:])
    for changed in (renamed, retyped, current[1:], (*current, ("extra", "text"))):
        with _source_refused("schema_mismatch"):
            _mint(restart, current_schema_fields=changed)
    source = _mint(restart)
    source.require_schema(current)
    with _source_refused("schema_mismatch"):
        source.require_schema(renamed)
    duplicated = (*current, (current[0][0].upper(), "text"))
    with _source_refused("schema_mismatch"):
        _mint(restart, schema_fields=duplicated, current_schema_fields=duplicated)


def test_minting_requires_closed_planning_usage() -> None:
    restart = _restart()
    view = restart.content.state
    record = view.proposal_record
    open_usage = record.planning_usage.model_copy(update={"closed_reason": None})
    forged = type(view).model_construct(
        **(
            dict(view)
            | {"proposal_record": record.model_copy(update={"planning_usage": open_usage})}
        )
    )
    with pytest.raises(ProposalSourceError):  # rejected by revalidation or the usage check
        _mint(restart, state=forged)


def test_consent_recipients_are_bound_and_checked_at_the_decision() -> None:
    restart = _restart()
    fresh = Fresh()
    source = _mint(restart, consent_recipients=("Some Other Provider",))
    pending = fresh.service.restore_proposal(source)
    with _refused("consent_missing"):  # the workspace never consented to that recipient
        fresh.decide(pending)
    assert fresh.service.status(pending.scope) is S.AWAITING_PLAN_APPROVAL


def test_live_authority_is_checked_at_the_fresh_decision() -> None:
    from packages.investigation.gateway import AuthorityStatus

    restart = _restart()
    fresh = Fresh()
    pending = fresh.service.restore_proposal(_mint(restart))
    fresh.live.status = AuthorityStatus.REVOKED
    with _refused("authority_revoked"):
        fresh.decide(pending)


def test_a_consent_snapshot_is_required_at_the_decision() -> None:
    restart = _restart()
    fresh = Fresh()
    pending = fresh.service.restore_proposal(_mint(restart))
    assert isinstance(authority().consent, ConsentSnapshot)
    assert fresh.decide(pending) is not None


def test_the_trusted_registry_does_not_retain_sources() -> None:
    import gc

    from src.orchestration import investigation_proposal_source as module

    restart = _restart()
    gc.collect()
    before = len(module._MINTED)
    source = _mint(restart)
    assert len(module._MINTED) == before + 1
    del source
    gc.collect()
    assert len(module._MINTED) == before  # only live holders keep a source trusted
