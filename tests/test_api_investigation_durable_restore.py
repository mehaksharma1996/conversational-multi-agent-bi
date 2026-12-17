"""INV-12 (#275): a plan pause survives a real application restart, and nothing else does.

Each test builds a fresh FastAPI app on the same data directory (a restart), with durable metadata,
``APP_ENCRYPTION_KEY`` set, and ``INVESTIGATION_DURABLE_CHECKPOINTS`` on. Planning and execution use
the scripted reviewed-adapter stand-ins; no provider, network, or private data is involved.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from apps.api.auth import RequestIdentityProvider
from apps.api.investigation_checkpoints import (
    CHECKPOINT_TABLE,
    CheckpointError,
    InvestigationCheckpointStore,
    checkpoint_digest,
)
from apps.api.investigation_store import InvestigationRecord, InvestigationRecordStore
from apps.api.investigations import InvestigationRuntime, PlanningProvider
from apps.api.main import create_app
from packages.connectors import IdentityContext
from packages.jobs import JobContext
from src.agents import sql_agent
from src.orchestration.investigation_proposal import InvestigationProposalRun
from src.orchestration.investigation_proposal_source import ProposalSource
from src.storage import keyed_sqlite
from tests.investigation_planning_fakes import ENVELOPE, ScriptedDeadlineAdapter, evidence, pricing
from tests.test_api_auth import TEST_ENCRYPTION_KEY
from tests.test_api_features import FakeEmbedder, FakeLLM, _settings
from tests.test_api_investigations import (
    OTHER_TENANT,
    ScriptedAdapters,
    _approve,
    _approve_wave,
    _as,
    _create,
    _proposal,
    _status,
    _until,
)
from tests.test_prod1_s5a_authority_resume import Gate
from tests.test_utils import isolated_directory_path

pytestmark = pytest.mark.filterwarnings("ignore::ResourceWarning")
MISSING = ["Which fiscal calendar defines the quarter?"]


class CountingAdapters(ScriptedAdapters):
    """The scripted adapters, with a missing-information question and call counts."""

    def __init__(self) -> None:
        super().__init__()
        self.planning_calls = 0
        self.execution_calls = 0

    def planning(self) -> PlanningProvider:
        self.planning_calls += 1
        text = json.dumps(
            {"plan": self.plan.model_dump(mode="json"), "missing_information": MISSING}
        )
        return PlanningProvider(
            adapter=ScriptedDeadlineAdapter(answers=[text]),
            evidence=evidence(),
            pricing=pricing(),
            envelope=ENVELOPE,
        )

    def execution(self) -> Any:
        self.execution_calls += 1
        return super().execution()


class Deployment:
    def __init__(self, name: str, *, durable: bool = True) -> None:
        from packages.governance.audit import InMemoryAuditSink

        self.root = isolated_directory_path(name)
        self.adapters = CountingAdapters()
        self.audit = InMemoryAuditSink()
        self.durable = durable
        self.telemetry: Any = None

    def app(
        self,
        *,
        durable: bool | None = None,
        identity_provider: RequestIdentityProvider | None = None,
        key: bytes = TEST_ENCRYPTION_KEY,
    ) -> FastAPI:
        from packages.observability import InMemoryTelemetrySink

        self.telemetry = InMemoryTelemetrySink()
        settings = replace(
            _settings(self.root),
            durable_metadata=True,
            investigation_routing_enabled=True,
            sqlite_encryption_key=key,
            investigation_durable_checkpoints=self.durable if durable is None else durable,
        )
        return create_app(
            settings=settings,
            embedder_factory=lambda _model: FakeEmbedder(),
            llm_client_factory=lambda _settings: FakeLLM(),
            telemetry_sink=self.telemetry,
            audit_sink=self.audit,
            investigation_adapters=self.adapters,
            identity_provider=identity_provider,
        )

    def started(self) -> dict[str, Any]:
        return dict(self.telemetry.named("service.started")[-1].attributes)

    def names(self, name: str) -> list[Any]:
        return [event for event in self.audit.events if event.name == name]


def _records(client: TestClient) -> InvestigationRecordStore:
    store: InvestigationRecordStore = client.app.state.investigation_records
    return store


def _runtime(client: TestClient) -> InvestigationRuntime:
    runtime: InvestigationRuntime = client.app.state.investigations
    return runtime


def _consent_exact_provider(client: TestClient, workspace_id: str) -> None:
    """``_proposal`` adds the scripted execution recipient in process; a restart forgets it."""
    repository = client.app.state.repository
    record = repository._workspaces[workspace_id]
    if "Exact Provider" not in record.consent_recipients:
        repository._workspaces[workspace_id] = replace(
            record, consent_recipients=(*record.consent_recipients, "Exact Provider")
        )


def _paused(
    client: TestClient, *, key: str = "k1", workspace_id: str | None = None
) -> tuple[str, str, dict[str, Any]]:
    workspace_id, conversation_id, message_id = _proposal(client, workspace_id=workspace_id)
    investigation_id = _create(client, conversation_id, message_id, key=key).json()["id"]
    body = _until(client, investigation_id, _status("awaiting_plan_approval", "failed"))
    assert body["status"] == "awaiting_plan_approval", body
    return workspace_id, investigation_id, body


def _store(
    client: TestClient, investigation_id: str
) -> tuple[InvestigationCheckpointStore, InvestigationRecord]:
    record = next(r for r in _records(client).records() if r.id == investigation_id)
    path = _records(client).content_path(record)
    return InvestigationCheckpointStore(path, encryption_key=TEST_ENCRYPTION_KEY), record


def _assert_interrupted(
    client: TestClient, identifier: str, proposal: dict[str, Any]
) -> InvestigationRecord:
    response = client.get(f"/api/v1/investigations/{identifier}")
    assert response.is_success
    after = response.json()
    assert after["status"] == "interrupted"
    assert after["proposal"] is None and after["progress"] is None and after["job_id"] is None
    assert _approve(client, proposal).status_code == 409
    _, record = _store(client, identifier)
    assert record.checkpoint_digest is None and record.checkpoint_sequence is None
    return record


def assert_checkpoint_binding_refused(field: str) -> None:
    """Exercise real startup using an independently damaged, synthetic checkpoint fixture."""
    deployment = Deployment("inv12_checkpoint_integrity")
    with TestClient(deployment.app()) as client:
        _, identifier, proposal = _paused(client)
    with TestClient(deployment.app()) as client:
        # Positive control: the original checkpoint restores before the fixture changes.
        assert (
            client.get(f"/api/v1/investigations/{identifier}").json()["proposal"]
            == (proposal["proposal"])
        )
        store, record = _store(client, identifier)
        assert record.checkpoint_sequence is not None
        data = store.load(identifier, record.checkpoint_sequence)
        assert checkpoint_digest(data) == record.checkpoint_digest
        parsed = json.loads(data)
        reasons = {
            "tenant_id": "binding_mismatch",
            "workspace_id": "binding_mismatch",
            "investigation_id": "binding_mismatch",
            "conversation_id": "binding_mismatch",
            "state_version": "envelope_invalid",
            "plan_digest": "binding_mismatch",
            "authority_epoch": "binding_mismatch",
            "expires_at": "review_mismatch",
            "sequence": "binding_mismatch",
            "recipients": "digest_mismatch",
            "malformed_json": "checkpoint_not_json",
            "envelope_version": "schema_unsupported",
            "invalid_state": "state_invalid",
        }
        if field == "recipients":
            parsed["review"]["planning_consent_recipients"] = ["Synthetic different recipient"]
        elif field == "envelope_version":
            parsed["schema_version"] += 1
        elif field == "invalid_state":
            parsed["state"]["status"] = "invalid_status"
        elif field != "malformed_json":
            binding = parsed["binding"]
            current = binding[field]
            if field == "expires_at":
                binding[field] = (datetime.fromisoformat(current) + timedelta(hours=1)).isoformat()
            elif isinstance(current, int):
                binding[field] += 1
            else:
                binding[field] = current[:-1] + ("d" if current[-1] != "d" else "e")
        changed = (
            b"{"
            if field == "malformed_json"
            else json.dumps(
                parsed, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8")
        )
        digest = checkpoint_digest(changed)
        assert digest != record.checkpoint_digest
        _rewrite(client, record, checkpoint_digest=digest)
        database = _records(client).content_path(record)
        # The digest in the authenticated row pins review-only inputs. The remaining cases
        # supply a self-consistent content digest so the envelope checks are exercised.
        row_digest = record.checkpoint_digest if field == "recipients" else digest
        with closing(
            keyed_sqlite.connect_keyed(database, encryption_key=TEST_ENCRYPTION_KEY, create=False)
        ) as connection:
            connection.execute(
                f"UPDATE {CHECKPOINT_TABLE} SET payload = ?, digest = ? "
                "WHERE investigation_id = ? AND sequence = ?",
                (changed, row_digest, identifier, record.checkpoint_sequence),
            )
            connection.commit()
    with TestClient(deployment.app()) as client:
        _assert_interrupted(client, identifier, proposal)
        assert deployment.started()["investigations_restored"] == 0
        assert deployment.started()["investigations_interrupted"] == 1
        _as(client.app, OTHER_TENANT)
        assert client.get(f"/api/v1/investigations/{identifier}").status_code == 404
    reason = reasons[field]
    if not reason.startswith("checkpoint_"):
        reason = "checkpoint_" + reason
    assert deployment.names("agent.investigation_reconciled")[-1].attributes["reason"] == reason
    assert deployment.adapters.planning_calls == 1
    assert deployment.adapters.execution_calls == 0 and not deployment.adapters.llm.prompts


@pytest.mark.parametrize("field", ["malformed_json", "envelope_version", "invalid_state"])
def test_a_malformed_checkpoint_envelope_interrupts_during_startup(field: str) -> None:
    assert_checkpoint_binding_refused(field)


def assert_unreadable_store_interrupts(damage: str, monkeypatch: pytest.MonkeyPatch) -> None:
    deployment = Deployment("inv12_unreadable_store")
    with TestClient(deployment.app()) as client:
        workspace_id, first, first_review = _paused(client)
        _, second, second_review = _paused(client, key="second", workspace_id=workspace_id)
        store, first_record = _store(client, first)
        _, second_record = _store(client, second)
        database = _records(client).content_path(first_record)
        assert database == _records(client).content_path(second_record)
        for identifier, record in [(first, first_record), (second, second_record)]:
            assert record.checkpoint_sequence is not None
            assert store.load(identifier, record.checkpoint_sequence)
    original = database.read_bytes()
    assert not original.startswith(b"SQLite format 3\x00")
    assert MISSING[0].encode() not in original

    active_key = TEST_ENCRYPTION_KEY
    with monkeypatch.context() as fault:
        if damage == "wrong_key":
            active_key = bytes(32)
        elif damage == "plaintext":
            database.unlink()
            with closing(sqlite3.connect(database)) as connection:
                connection.execute("CREATE TABLE legacy_fixture (body TEXT NOT NULL)")
                connection.execute("INSERT INTO legacy_fixture VALUES ('legacy test content')")
                connection.commit()
        elif damage == "corrupt_page":
            damaged = bytearray(original)
            damaged[64] ^= 1  # the first encrypted page fails its integrity check
            database.write_bytes(damaged)
        else:
            assert damage == "missing_driver"

            def unavailable() -> None:
                raise keyed_sqlite.KeyedStoreError("driver_unavailable")

            fault.setattr(keyed_sqlite, "_driver", unavailable)
        expected = database.read_bytes()
        files = set(database.parent.iterdir())
        with TestClient(deployment.app(key=active_key)) as client:
            assert deployment.started()["investigations_restored"] == 0
            assert deployment.started()["investigations_interrupted"] == 2
            for identifier, review in [(first, first_review), (second, second_review)]:
                _assert_interrupted(client, identifier, review)
                assert client.get(f"/api/v1/investigations/{identifier}").json()["report"] is None
        assert database.read_bytes() == expected
        assert set(database.parent.iterdir()) == files
    assert [
        event.attributes["reason"] for event in deployment.names("agent.investigation_reconciled")
    ] == ["checkpoint_store_unavailable"] * 2
    # Even the original encrypted bytes and key cannot revive a durably interrupted pause.
    database.write_bytes(original)
    with TestClient(deployment.app()) as client:
        _assert_interrupted(client, first, first_review)
        _assert_interrupted(client, second, second_review)
    assert deployment.adapters.planning_calls == 2
    assert deployment.adapters.execution_calls == 0 and not deployment.adapters.llm.prompts


class _ChangingIdentity:
    """The trusted provider can report different capabilities at the next authority check."""

    def __init__(self, tenant_id: str) -> None:
        self.current = IdentityContext(
            tenant_id=tenant_id,
            subject="reviewer",
            authentication_mode="oidc",
            roles=frozenset({"analyst"}),
        )
        self.next_request: IdentityContext | None = None

    def authenticate(self, _credential: str | None) -> IdentityContext:
        if self.next_request is not None:
            identity, self.next_request = self.next_request, None
            return identity
        return self.current


def assert_restored_authority_refused(
    boundary: str, changed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment = Deployment("inv12_live_authority")
    with TestClient(deployment.app()) as client:
        workspace_id, investigation_id, before = _paused(client)
        _, record = _store(client, investigation_id)
    identity = _ChangingIdentity(record.tenant_id)
    deadline = datetime.fromisoformat(before["proposal"]["plan_expires_at"])
    with TestClient(deployment.app(identity_provider=identity)) as client:
        _consent_exact_provider(client, workspace_id)
        assert deployment.started()["investigations_restored"] == 1
        runtime = _runtime(client)
        repository = client.app.state.repository
        gate = Gate(1)
        execute = runtime._execute_claimed

        def gated(ctx: JobContext, identifier: str, live: Any, claim: int) -> None:
            gate.hit()
            execute(ctx, identifier, live, claim)

        sql_calls: list[str] = []
        counts: list[str] = []
        read_query = sql_agent.execute_read_query
        count_input = deployment.adapters.llm.count_input_tokens

        def counted_sql(database: Any, sql: str, **kwargs: Any) -> Any:
            sql_calls.append(sql)
            return read_query(database, sql, **kwargs)

        def counted_input(prompt: str) -> int:
            counts.append(prompt)
            return count_input(prompt)

        monkeypatch.setattr(sql_agent, "execute_read_query", counted_sql)
        monkeypatch.setattr(deployment.adapters.llm, "count_input_tokens", counted_input)
        if boundary == "before_dispatch":
            monkeypatch.setattr(runtime, "_execute_claimed", gated)
        try:
            if boundary == "before_dispatch":
                approved = _approve(client, before)
                assert approved.is_success, approved.text
                assert gate.entered.wait(10), "execution job did not reach dispatch"
                grant = runtime._live[investigation_id].grant
                assert grant is not None and grant.deadline == deadline
            if changed == "consent":
                # Change the current snapshot without notifying the runtime. This exercises
                # its mandatory boundary read independently of the normal withdrawal listener.
                workspace = repository._workspaces[workspace_id]
                repository._workspaces[workspace_id] = replace(
                    workspace, consent_withdrawn_at=datetime.now(UTC)
                )
            elif changed == "capability":
                if boundary == "before_approval":
                    # The HTTP capability check still sees the original signed-in analyst.
                    identity.next_request = identity.current
                identity.current = replace(identity.current, roles=frozenset({"viewer"}))
            elif changed == "ownership":
                message = repository._messages[record.message_id]
                repository._messages[record.message_id] = replace(message, tenant_id=OTHER_TENANT)
            elif changed == "scope":
                conversation = repository._conversations[record.conversation_id]
                repository._conversations[record.conversation_id] = replace(
                    conversation, workspace_id="ws_" + "d" * 32
                )
            else:
                assert changed == "expiry"
                monkeypatch.setattr(runtime._clock, "now", lambda: deadline)
            if boundary == "before_approval":
                refused = _approve(client, before)
                assert refused.status_code == 409
                expected = {
                    "consent": "authority_revoked",
                    "capability": "capability_missing",
                    "ownership": "authority_revoked",
                    "scope": "authority_revoked",
                    "expiry": "approval_expired",
                }
                assert refused.json()["error"]["code"] == expected[changed]
                assert runtime._live[investigation_id].grant is None
        finally:
            gate.release.set()
        if boundary == "before_dispatch":
            after = _until(
                client, investigation_id, _status("failed", "awaiting_sql_approval", "completed")
            )
            assert after["status"] == "failed", after
            _, record = _store(client, investigation_id)
            assert record.explanation_code == (
                "approval_expired" if changed == "expiry" else "authority_revoked"
            )
        assert deployment.adapters.planning_calls == 1
        assert not counts and not deployment.adapters.llm.prompts and not sql_calls


def test_an_eligible_plan_pause_survives_two_restarts_unchanged() -> None:
    deployment = Deployment("inv12_two_restarts")
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)
        store, record = _store(client, investigation_id)
        assert record.checkpoint_sequence == 1 and record.checkpoint_digest is not None
        assert store.load(investigation_id, 1)  # encrypted content was published
        original = _runtime(client)._live[investigation_id].proposal
        assert isinstance(original, InvestigationProposalRun)
        planning = original.state().proposal_record
        assert planning is not None
        assert planning.planning_usage.closed_reason == "completed"
        assert planning.planning_usage.outstanding_reservations == 0
    assert len(deployment.names("agent.investigation_proposed")) == 1
    for _ in range(2):
        with TestClient(deployment.app()) as client:
            after = client.get(f"/api/v1/investigations/{investigation_id}").json()
            assert after["status"] == "awaiting_plan_approval"
            assert after["proposal"] == before["proposal"]  # original review and deadline
            assert after["proposal"]["missing_information"] == MISSING
            assert after["plan"] == before["plan"] and after["plan_digest"] == before["plan_digest"]
            assert deployment.started()["investigations_restored"] == 1
            assert deployment.started()["investigations_interrupted"] == 0
            live_pause = _runtime(client)._live[investigation_id]
            assert isinstance(live_pause.proposal, ProposalSource)
            assert live_pause.proposal.state.proposal_record == planning
            assert live_pause.proposal.state.budget_usage is None
            assert live_pause.grant is None and live_pause.run is None
            _, live = _store(client, investigation_id)
            busy = _create(client, live.conversation_id, live.message_id, key="k2")
            assert busy.status_code == 409  # the conversation's one slot is taken
            assert busy.json()["error"]["code"] == "conversation_busy"
    assert len(deployment.names("agent.investigation_proposed")) == 1  # never a second one
    reconciled = deployment.names("agent.investigation_reconciled")
    assert [e.attributes for e in reconciled] == [
        {
            "outcome": "success",
            "investigation_status": "awaiting_plan_approval",
            "reason": "restored",
        }
    ] * 2
    assert deployment.adapters.planning_calls == 1 and deployment.adapters.execution_calls == 0


def test_a_restored_pause_runs_only_after_a_fresh_decision_and_only_once() -> None:
    deployment = Deployment("inv12_fresh_decision")
    with TestClient(deployment.app()) as client:
        workspace_id, investigation_id, before = _paused(client)
    with TestClient(deployment.app()) as client:
        _consent_exact_provider(client, workspace_id)
        assert deployment.adapters.execution_calls == 0  # nothing ran on restore
        approved = _approve(client, before)
        assert approved.status_code == 200, approved.text
        assert _approve(client, before).status_code == 409  # a duplicate decision is refused
        _until(client, investigation_id, _status("awaiting_sql_approval", "failed"))
        assert _approve_wave(client, investigation_id).status_code == 202
        done = _until(client, investigation_id, _status("completed", "completed_partial", "failed"))
        assert done["status"] == "completed", done
        assert deployment.adapters.execution_calls == 1
        store, record = _store(client, investigation_id)
        assert record.checkpoint_digest is None and record.checkpoint_sequence is None
        with pytest.raises(CheckpointError, match="checkpoint_missing"):
            store.load(investigation_id, 1)  # retired: metadata first, then content
    with TestClient(deployment.app()) as client:  # a finished investigation stays finished
        assert client.get(f"/api/v1/investigations/{investigation_id}").json()["status"] == (
            "completed"
        )
        assert deployment.started()["investigations_restored"] == 0


def test_a_shortened_retention_bounds_dispatch_even_if_retention_later_extends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = Deployment("inv12_shortened_retention")
    with TestClient(deployment.app()) as client:
        workspace_id, investigation_id, before = _paused(client)
    original_deadline = datetime.fromisoformat(before["proposal"]["plan_expires_at"])
    shortened = original_deadline - timedelta(hours=1)
    with TestClient(deployment.app()) as client:
        _consent_exact_provider(client, workspace_id)
        runtime = _runtime(client)
        repository = client.app.state.repository
        workspace = repository._workspaces[workspace_id]
        repository._workspaces[workspace_id] = replace(workspace, expires_at=shortened)
        gate = Gate(1)
        execute = runtime._execute_claimed

        def gated(ctx: JobContext, identifier: str, live: Any, claim: int) -> None:
            gate.hit()
            execute(ctx, identifier, live, claim)

        monkeypatch.setattr(runtime, "_execute_claimed", gated)
        try:
            approved = _approve(client, before)
            assert approved.is_success, approved.text
            assert gate.entered.wait(10)
            grant = runtime._live[investigation_id].grant
            assert grant is not None and grant.deadline == shortened
            assert repository._workspaces[workspace_id].expires_at == shortened
            repository._workspaces[workspace_id] = workspace
            monkeypatch.setattr(runtime._clock, "now", lambda: shortened)
        finally:
            gate.release.set()
        _until(client, investigation_id, _status("failed"))
        _, record = _store(client, investigation_id)
        assert record.explanation_code == "approval_expired"
        assert not deployment.adapters.llm.prompts


def test_cancelling_a_restored_pause_retires_its_checkpoint() -> None:
    deployment = Deployment("inv12_cancel")
    with TestClient(deployment.app()) as client:
        _, investigation_id, _ = _paused(client)
    with TestClient(deployment.app()) as client:
        assert client.post(f"/api/v1/investigations/{investigation_id}/cancel").is_success
        store, record = _store(client, investigation_id)
        assert record.checkpoint_digest is None
        with pytest.raises(CheckpointError, match="checkpoint_missing"):
            store.load(investigation_id, 1)
    with TestClient(deployment.app()) as client:
        body = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert body["status"] == "cancelled"


@pytest.mark.parametrize("damage", ["content_missing", "digest_changed", "feature_off"])
def test_a_missing_or_mismatched_checkpoint_interrupts(damage: str) -> None:
    deployment = Deployment("inv12_damage_" + damage)
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)
        store, record = _store(client, investigation_id)
        if damage == "content_missing":
            store.remove(investigation_id)
        if damage == "digest_changed":
            metadata = client.app.state.repository.metadata_store
            metadata.save_investigation(replace(record.stored(), checkpoint_digest="0" * 64))
    with TestClient(deployment.app(durable=damage != "feature_off")) as client:
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "interrupted" and after["proposal"] is None
        assert after["explanation_code"] == "interrupted_by_restart"
        assert _approve(client, before).status_code == 409
        _, record = _store(client, investigation_id)
        assert record.checkpoint_digest is None  # retired with the interruption
    reasons = [e.attributes["reason"] for e in deployment.names("agent.investigation_reconciled")]
    assert reasons == [
        {
            "content_missing": "checkpoint_missing",
            "digest_changed": "checkpoint_digest_mismatch",
            "feature_off": "interrupted_by_restart",
        }[damage]
    ]
    assert deployment.adapters.execution_calls == 0


def test_a_pause_restored_after_its_deadline_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api import investigations

    deployment = Deployment("inv12_expired")
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)
    deadline = datetime.fromisoformat(before["proposal"]["plan_expires_at"])
    monkeypatch.setattr(investigations._SystemClock, "now", lambda _self: deadline)
    with TestClient(deployment.app()) as client:
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "expired" and after["proposal"] is None
        _, record = _store(client, investigation_id)
        assert record.checkpoint_digest is None
    reasons = [e.attributes for e in deployment.names("agent.investigation_reconciled")]
    assert reasons == [
        {"outcome": "success", "investigation_status": "expired", "reason": "approval_expired"}
    ]


def test_a_pause_restored_just_before_its_deadline_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    from apps.api import investigations

    deployment = Deployment("inv12_before_deadline")
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)
    deadline = datetime.fromisoformat(before["proposal"]["plan_expires_at"])
    monkeypatch.setattr(
        investigations._SystemClock, "now", lambda _self: deadline - timedelta(seconds=1)
    )
    with TestClient(deployment.app()) as client:
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "awaiting_plan_approval"
        assert after["proposal"]["plan_expires_at"] == before["proposal"]["plan_expires_at"]


def test_a_changed_schema_refuses_the_restored_plan_at_the_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = Deployment("inv12_schema")
    with TestClient(deployment.app()) as client:
        workspace_id, investigation_id, before = _paused(client)
    with TestClient(deployment.app()) as client:
        _consent_exact_provider(client, workspace_id)
        runtime = _runtime(client)
        monkeypatch.setattr(runtime, "_current_schema", lambda _scope: (("renamed", "text"),))
        refused = _approve(client, before)
        assert refused.status_code == 409 and refused.json()["error"]["code"] == "schema_changed"
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "failed"
        assert deployment.adapters.execution_calls == 0


def test_without_durable_checkpoints_a_pause_is_interrupted_as_before() -> None:
    deployment = Deployment("inv12_off", durable=False)
    with TestClient(deployment.app()) as client:
        _, investigation_id, _ = _paused(client)
        _, record = _store(client, investigation_id)
        assert record.checkpoint_digest is None  # nothing was published
    with TestClient(deployment.app()) as client:
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "interrupted"
        assert deployment.started()["investigations_restored"] == 0


def test_the_wall_clock_used_here_is_utc() -> None:
    assert datetime.now(UTC).tzinfo is UTC


def _rewrite(client: TestClient, record: Any, **changes: Any) -> None:
    """Write a metadata row directly, as a crash between two commits would have left it."""
    metadata = client.app.state.repository.metadata_store
    metadata.save_investigation(replace(record.stored(), **changes))


@pytest.mark.parametrize("crash_after", ["checkpoint_written", "record_retired"])
def test_a_crash_between_the_two_stores_never_authorizes_work(crash_after: str) -> None:
    deployment = Deployment("inv12_crash_" + crash_after)
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)
        store, record = _store(client, investigation_id)
        if crash_after == "checkpoint_written":  # content committed, metadata never published
            _rewrite(client, record, checkpoint_sequence=None, checkpoint_digest=None)
        else:  # an approval's metadata committed (retired), its content was never removed
            _rewrite(
                client, record, status="queued", checkpoint_sequence=None, checkpoint_digest=None
            )
    with TestClient(deployment.app()) as client:
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "interrupted" and after["proposal"] is None
        assert _approve(client, before).status_code == 409
        store, _ = _store(client, investigation_id)
        with pytest.raises(CheckpointError, match="checkpoint_missing"):
            store.load(investigation_id, 1)  # the orphan was purged when the record settled
    assert deployment.adapters.execution_calls == 0


def test_retired_checkpoints_remain_inaccessible_when_cleanup_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deployment = Deployment("inv12_cleanup_fails")
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)

        def unavailable(_record: Any) -> None:
            raise CheckpointError("store_unavailable")

        monkeypatch.setattr(_runtime(client), "retire_checkpoint", unavailable)
        assert client.post(f"/api/v1/investigations/{investigation_id}/cancel").is_success
        store, record = _store(client, investigation_id)
        assert record.checkpoint_digest is None  # metadata retired first
        assert store.load(investigation_id, 1)  # the content is an unreachable orphan
    monkeypatch.undo()
    for durable in (False, True):  # disabling and re-enabling the feature revives nothing
        with TestClient(deployment.app(durable=durable)) as client:
            after = client.get(f"/api/v1/investigations/{investigation_id}").json()
            assert after["status"] == "cancelled" and after["proposal"] is None
            assert _approve(client, before).status_code == 409
            assert deployment.started()["investigations_restored"] == 0
            store, _ = _store(client, investigation_id)
            with pytest.raises(CheckpointError, match="checkpoint_missing"):
                store.load(investigation_id, 1)
    assert deployment.adapters.execution_calls == 0


def test_startup_sweeps_stale_rows_and_keeps_the_one_published_checkpoint() -> None:
    deployment = Deployment("inv12_sweep_sequences")
    with TestClient(deployment.app()) as client:
        _, investigation_id, before = _paused(client)
        store, record = _store(client, investigation_id)
        database = _records(client).content_path(record)
        original = store.load(investigation_id, 1)
        stale_rows = [(investigation_id, 2), ("inv_retired_fixture", 1)]
        data = b"unused orphan fixture"
        with closing(
            keyed_sqlite.connect_keyed(database, encryption_key=TEST_ENCRYPTION_KEY, create=False)
        ) as connection:
            connection.executemany(
                f"INSERT INTO {CHECKPOINT_TABLE} (investigation_id, sequence, digest, payload) "
                "VALUES (?, ?, ?, ?)",
                [
                    (identifier, sequence, checkpoint_digest(data), data)
                    for identifier, sequence in stale_rows
                ],
            )
            connection.commit()
    with TestClient(deployment.app()) as client:
        assert (
            client.get(f"/api/v1/investigations/{investigation_id}").json()["proposal"]
            == (before["proposal"])
        )
        assert store.load(investigation_id, 1) == original
        for identifier, sequence in stale_rows:
            with pytest.raises(CheckpointError, match="checkpoint_missing"):
                store.load(identifier, sequence)
    assert deployment.adapters.execution_calls == 0


def test_expired_workspace_is_removed_before_any_checkpoint_reconciliation() -> None:
    deployment = Deployment("inv12_workspace_expired")
    with TestClient(deployment.app()) as client:
        workspace_id, investigation_id, _ = _paused(client)
        _, record = _store(client, investigation_id)
        directory = _records(client).content_path(record).parent
        metadata = client.app.state.repository.metadata_store
        metadata.update_expiry(workspace_id, datetime.now(UTC) - timedelta(seconds=1))
        assert directory.exists()
    with TestClient(deployment.app()) as client:
        assert deployment.started()["workspaces_expired_on_start"] == 1
        assert deployment.started()["investigations_restored"] == 0
        assert deployment.started()["investigations_interrupted"] == 0
        assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 404
        assert client.get(f"/api/v1/investigations/{investigation_id}").status_code == 404
        assert not directory.exists()
    assert deployment.adapters.execution_calls == 0


@pytest.mark.parametrize("status", ["planning", "queued", "running", "awaiting_sql_approval"])
def test_every_other_non_terminal_status_is_interrupted(status: str) -> None:
    deployment = Deployment("inv12_other_" + status)
    with TestClient(deployment.app()) as client:
        _, investigation_id, _ = _paused(client)
        _, record = _store(client, investigation_id)
        # Even a stale published checkpoint on another status is never restored.
        _rewrite(client, record, status=status)
    with TestClient(deployment.app()) as client:
        after = client.get(f"/api/v1/investigations/{investigation_id}").json()
        assert after["status"] == "interrupted"
        assert after["explanation_code"] == "interrupted_by_restart"
        assert after["job_id"] is None and after["progress"] is None
        assert deployment.started()["investigations_restored"] == 0
    assert deployment.adapters.execution_calls == 0
