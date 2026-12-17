"""INV-12 D1/D2 (#275, ADR 0025 decisions 5 and 6): keyed checkpoint store and strict envelope.

Synthetic, scripted planning only: no provider, tenant data, or real key. Every checkpoint here
comes from a real in-process proposal run paused at ``awaiting_plan_approval``.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from apps.api.investigation_checkpoints import (
    CHECKPOINT_TABLE,
    CheckpointBinding,
    CheckpointError,
    CheckpointReview,
    CheckpointSchemaField,
    InvestigationCheckpointStore,
    checkpoint_digest,
    decode_checkpoint,
    encode_checkpoint,
)
from apps.api.main import create_app
from config.settings import Settings
from packages.investigation import BudgetUsage
from packages.investigation.approval import PendingPlanApproval
from src.orchestration.investigation_proposal import InvestigationProposalRun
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

KEY = bytes(range(32))
OTHER_KEY = bytes(range(1, 33))
MISSING = ["Which fiscal calendar defines the quarter?"]
RECIPIENTS = ["OpenAI"]
CONVERSATION = "conv_1"


def _paused() -> dict[str, Any]:
    """A real proposal run paused for plan approval, as the parts a checkpoint carries."""
    plan = plan_of(sql_task("trend"))
    text = json.dumps({"plan": plan.model_dump(mode="json"), "missing_information": MISSING})
    run = InvestigationProposalRun(
        authority=authority(),
        context=context(),
        adapter=ScriptedDeadlineAdapter(answers=[text]),
        evidence=evidence(),
        pricing=pricing(),
        live=PlanningLive(),
        cancellation=PlanningCancellation(),
        clock=FakeClock(),
    )
    result = run.run()
    view = run.state()
    assert result.proposal is not None and view.proposal_record is not None
    assert view.scope is not None and view.plan is not None
    record = view.proposal_record
    assert record.plan_digest is not None
    registered = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    pending = PendingPlanApproval(
        scope=view.scope,
        conversation_id=CONVERSATION,
        plan_digest=record.plan_digest,
        plan_version=view.plan.schema_version,
        task_count=len(view.plan.tasks),
        authority_epoch=3,
        registered_at=registered,
        expires_at=registered + timedelta(hours=24),
    )
    binding = CheckpointBinding(
        tenant_id=view.scope.tenant_id,
        workspace_id=view.scope.workspace_id,
        investigation_id=view.scope.investigation_id,
        conversation_id=CONVERSATION,
        state_version=1,
        plan_digest=record.plan_digest,
        authority_epoch=3,
        expires_at=pending.expires_at,
        sequence=1,
    )
    review = CheckpointReview(
        proposal=result.proposal,
        missing_information=tuple(result.proposal.missing_information),
        pending_approval=pending,
        planning_consent_recipients=tuple(RECIPIENTS),
        schema_fields=tuple(
            CheckpointSchemaField(name=name, logical_type=kind) for name, kind in run.schema_fields
        ),
    )
    return {
        "binding": binding,
        "review": review,
        "planning_usage": record.planning_usage,
        "state": view.model_dump(mode="json"),
    }


@pytest.fixture(scope="module")
def paused() -> dict[str, Any]:
    return _paused()


def _encoded(paused: dict[str, Any]) -> bytes:
    return encode_checkpoint(**paused)


def _code(error: pytest.ExceptionInfo[CheckpointError]) -> str:
    assert str(error.value) == error.value.code  # the message is the fixed code alone
    assert error.value.__cause__ is None
    return error.value.code


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    base = Settings(
        app_data_dir=tmp_path,
        sqlite_db_path=tmp_path / "sqlite" / "app.db",
        gemini_api_key=None,
        gemini_model="fake-model",
        embedding_model="fake-embedding",
    )
    return replace(base, **overrides)  # type: ignore[arg-type]


# --- D1: default off, key required, keyed-only store --------------------------------------------


def test_durable_checkpoints_are_off_by_default(tmp_path: Path) -> None:
    assert _settings(tmp_path).investigation_durable_checkpoints is False


def test_enabling_without_a_key_refuses_startup_before_creating_anything(tmp_path: Path) -> None:
    settings = _settings(tmp_path, investigation_durable_checkpoints=True)
    with pytest.raises(ValueError, match="INVESTIGATION_DURABLE_CHECKPOINTS requires"):
        create_app(settings=settings)
    assert list(tmp_path.rglob("*")) == []  # no checkpoint file, table, or workspace directory


def test_enabling_with_a_key_passes_configuration(tmp_path: Path) -> None:
    settings = _settings(
        tmp_path, investigation_durable_checkpoints=True, sqlite_encryption_key=KEY
    )
    settings.validate_investigation_checkpoint_configuration()


def test_a_checkpoint_round_trips_through_the_keyed_store(
    tmp_path: Path, paused: dict[str, Any]
) -> None:
    store = InvestigationCheckpointStore(tmp_path / "investigations.db", encryption_key=KEY)
    data = _encoded(paused)
    digest = store.write(paused["binding"], data)
    content = store.read(paused["binding"], digest)
    assert content.binding == paused["binding"]
    assert content.review == paused["review"]
    assert content.review.missing_information == tuple(MISSING)
    assert content.planning_usage == paused["planning_usage"]
    assert content.state.model_dump(mode="json") == paused["state"]
    raw = (tmp_path / "investigations.db").read_bytes()
    assert not raw.startswith(b"SQLite format 3\x00")
    assert MISSING[0].encode() not in raw  # only ciphertext at rest


@pytest.mark.parametrize("key", [None, OTHER_KEY])
def test_a_missing_or_wrong_key_cannot_read_and_changes_nothing(
    tmp_path: Path, paused: dict[str, Any], key: bytes | None
) -> None:
    path = tmp_path / "investigations.db"
    digest = InvestigationCheckpointStore(path, encryption_key=KEY).write(
        paused["binding"], _encoded(paused)
    )
    before = path.read_bytes()
    with pytest.raises(CheckpointError) as raised:
        InvestigationCheckpointStore(path, encryption_key=key).read(paused["binding"], digest)
    assert _code(raised) == "store_unavailable"
    assert path.read_bytes() == before


def test_a_plaintext_legacy_file_is_never_opened_or_converted(
    tmp_path: Path, paused: dict[str, Any]
) -> None:
    path = tmp_path / "investigations.db"
    with closing(sqlite3.connect(path)) as connection:
        connection.execute("CREATE TABLE investigation_plans (investigation_id TEXT, plan TEXT)")
        connection.commit()
    before = path.read_bytes()
    store = InvestigationCheckpointStore(path, encryption_key=KEY)
    for action in (
        lambda: store.write(paused["binding"], _encoded(paused)),
        lambda: store.read(paused["binding"], "0" * 64),
        lambda: store.remove("inv_1"),
    ):
        with pytest.raises(CheckpointError) as raised:
            action()
        assert _code(raised) == "store_unavailable"
    assert path.read_bytes() == before


def test_a_read_never_creates_a_store(tmp_path: Path, paused: dict[str, Any]) -> None:
    path = tmp_path / "investigations.db"
    with pytest.raises(CheckpointError) as raised:
        InvestigationCheckpointStore(path, encryption_key=KEY).read(paused["binding"], "0" * 64)
    assert _code(raised) == "store_unavailable"
    assert not path.exists()


def test_a_sequence_is_written_once(tmp_path: Path, paused: dict[str, Any]) -> None:
    store = InvestigationCheckpointStore(tmp_path / "investigations.db", encryption_key=KEY)
    store.write(paused["binding"], _encoded(paused))
    with pytest.raises(CheckpointError) as raised:
        store.write(paused["binding"], _encoded(paused))
    assert _code(raised) == "store_unavailable"


def test_removal_deletes_only_that_investigation(tmp_path: Path, paused: dict[str, Any]) -> None:
    store = InvestigationCheckpointStore(tmp_path / "investigations.db", encryption_key=KEY)
    digest = store.write(paused["binding"], _encoded(paused))
    assert store.remove("inv_other") == 0
    assert store.read(paused["binding"], digest).binding == paused["binding"]
    assert store.remove(paused["binding"].investigation_id) == 1
    with pytest.raises(CheckpointError) as raised:
        store.read(paused["binding"], digest)
    assert _code(raised) == "checkpoint_missing"


def test_the_table_holds_no_plaintext_columns_beyond_identifiers(
    tmp_path: Path, paused: dict[str, Any]
) -> None:
    from src.storage.keyed_sqlite import connect_keyed

    path = tmp_path / "investigations.db"
    InvestigationCheckpointStore(path, encryption_key=KEY).write(
        paused["binding"], _encoded(paused)
    )
    with closing(connect_keyed(path, encryption_key=KEY, create=False)) as connection:
        columns = [row[1] for row in connection.execute(f"PRAGMA table_info({CHECKPOINT_TABLE})")]
    assert columns == ["investigation_id", "sequence", "digest", "payload"]


# --- D2: strict JSON envelope -------------------------------------------------------------------


def _decode(data: bytes, binding: CheckpointBinding) -> str:
    with pytest.raises(CheckpointError) as raised:
        decode_checkpoint(data, expected_binding=binding, expected_digest=checkpoint_digest(data))
    return _code(raised)


def _mutated(paused: dict[str, Any], change: Any) -> bytes:
    """Re-encode the envelope after ``change`` and recompute nothing else: a matching digest."""
    envelope = json.loads(_encoded(paused))
    change(envelope)
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


def test_the_envelope_is_canonical_json_with_a_fixed_shape(paused: dict[str, Any]) -> None:
    envelope = json.loads(_encoded(paused))
    assert sorted(envelope) == ["binding", "planning_usage", "review", "schema_version", "state"]
    assert envelope["schema_version"] == 1
    assert sorted(envelope["review"]) == [
        "missing_information",
        "pending_approval",
        "planning_consent_recipients",
        "proposal",
        "schema_fields",
    ]


@pytest.mark.parametrize(
    "missing_field",
    [
        "missing_information",
        "pending_approval",
        "planning_consent_recipients",
        "proposal",
        "schema_fields",
    ],
)
def test_an_omitted_review_input_is_incomplete_even_with_a_matching_digest(
    paused: dict[str, Any], missing_field: str
) -> None:
    data = _mutated(paused, lambda envelope: envelope["review"].pop(missing_field))
    assert _decode(data, paused["binding"]) == "review_incomplete"


def test_a_present_empty_missing_information_list_is_distinct_from_an_omitted_one(
    paused: dict[str, Any],
) -> None:
    def empty(envelope: dict[str, Any]) -> None:
        envelope["review"]["missing_information"] = []

    # Present and empty is a valid shape; it fails only because it no longer matches the proposal.
    assert _decode(_mutated(paused, empty), paused["binding"]) == "review_mismatch"


@pytest.mark.parametrize(
    "data",
    [
        b"\x80\x04\x95",  # pickle protocol header
        b"\x85\xa6status",  # msgpack map
        b"not json",
        b'{"schema_version": NaN}',
        b"[]",
    ],
)
def test_non_json_payloads_are_refused(paused: dict[str, Any], data: bytes) -> None:
    assert _decode(data, paused["binding"]) in {"checkpoint_not_json", "envelope_invalid"}


def test_non_canonical_bytes_are_refused(paused: dict[str, Any]) -> None:
    envelope = json.loads(_encoded(paused))
    spaced = json.dumps(envelope, sort_keys=True).encode("utf-8")
    assert _decode(spaced, paused["binding"]) == "checkpoint_not_canonical"


def test_duplicate_keys_are_refused(paused: dict[str, Any]) -> None:
    data = _encoded(paused)
    duplicated = b'{"schema_version":1,' + data[1:]
    assert _decode(duplicated, paused["binding"]) == "checkpoint_not_json"


def test_an_unsupported_schema_version_is_refused(paused: dict[str, Any]) -> None:
    def bump(envelope: dict[str, Any]) -> None:
        envelope["schema_version"] = 2

    assert _decode(_mutated(paused, bump), paused["binding"]) == "schema_unsupported"


def test_a_digest_mismatch_is_refused_before_parsing(paused: dict[str, Any]) -> None:
    data = _encoded(paused)
    with pytest.raises(CheckpointError) as raised:
        decode_checkpoint(data, expected_binding=paused["binding"], expected_digest="0" * 64)
    assert _code(raised) == "digest_mismatch"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tenant_id", "tenant_b"),
        ("workspace_id", "ws_2"),
        ("investigation_id", "inv_2"),
        ("conversation_id", "conv_2"),
        ("plan_digest", "f" * 64),
        ("authority_epoch", 4),
        ("sequence", 2),
    ],
)
def test_a_binding_mismatch_with_the_record_is_refused(
    paused: dict[str, Any], field: str, value: object
) -> None:
    other = paused["binding"].model_copy(update={field: value})
    assert _decode(_encoded(paused), other) == "binding_mismatch"


def test_a_shortened_deadline_in_the_record_is_a_mismatch(paused: dict[str, Any]) -> None:
    binding = paused["binding"]
    other = binding.model_copy(update={"expires_at": binding.expires_at - timedelta(minutes=1)})
    assert _decode(_encoded(paused), other) == "binding_mismatch"


def test_a_swapped_internal_binding_is_refused_even_when_the_record_agrees(
    paused: dict[str, Any],
) -> None:
    """Payload and record both claim another tenant: the revalidated state's scope disagrees."""

    def swap(envelope: dict[str, Any]) -> None:
        envelope["binding"]["tenant_id"] = "tenant_b"

    other = paused["binding"].model_copy(update={"tenant_id": "tenant_b"})
    assert _decode(_mutated(paused, swap), other) == "binding_mismatch"


def test_a_pending_approval_for_another_plan_is_refused(paused: dict[str, Any]) -> None:
    def other_plan(envelope: dict[str, Any]) -> None:
        envelope["review"]["pending_approval"]["plan_digest"] = "e" * 64

    assert _decode(_mutated(paused, other_plan), paused["binding"]) == "review_mismatch"


def test_a_changed_proposal_text_is_refused(paused: dict[str, Any]) -> None:
    def rewrite(envelope: dict[str, Any]) -> None:
        envelope["review"]["proposal"]["missing_information"] = ["Something else entirely?"]

    assert _decode(_mutated(paused, rewrite), paused["binding"]) == "review_mismatch"


def test_invalid_state_is_refused(paused: dict[str, Any]) -> None:
    def corrupt(envelope: dict[str, Any]) -> None:
        envelope["state"]["status"] = "not_a_status"

    assert _decode(_mutated(paused, corrupt), paused["binding"]) == "state_invalid"


def test_state_outside_the_plan_pause_is_refused(paused: dict[str, Any]) -> None:
    def running(envelope: dict[str, Any]) -> None:
        envelope["state"]["status"] = "rejected"

    assert _decode(_mutated(paused, running), paused["binding"]) in {
        "state_invalid",
        "state_not_awaiting_plan_approval",
    }


@pytest.mark.parametrize(
    "usage",
    [
        {"closed_reason": None},
        {"closed_reason": "exhausted"},
        {"closed_reason": "completed", "outstanding_reservations": 1},
    ],
)
def test_planning_usage_must_be_closed_and_settled(
    paused: dict[str, Any], usage: dict[str, Any]
) -> None:
    changed = paused | {"planning_usage": paused["planning_usage"].model_copy(update=usage)}
    with pytest.raises(CheckpointError) as raised:
        encode_checkpoint(**changed)
    assert _code(raised) == "usage_not_closed"


def test_an_oversized_payload_is_refused_unread(paused: dict[str, Any]) -> None:
    data = b"{" + b" " * 1_048_576 + b"}"
    assert _decode(data, paused["binding"]) == "checkpoint_too_large"


def test_planning_usage_in_the_envelope_matches_the_state(paused: dict[str, Any]) -> None:
    assert isinstance(paused["planning_usage"], BudgetUsage)
    other = paused["planning_usage"].model_copy(update={"model_calls": 99})
    changed = paused | {"planning_usage": other}
    with pytest.raises(CheckpointError) as raised:
        encode_checkpoint(**changed)
    assert _code(raised) == "binding_mismatch"
