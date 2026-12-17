"""INV-12 (#275) acceptance specification for durable plan-approval checkpoints.

ADR 0025 decisions D1–D7 are approved. Two kinds of test live here:

1. Characterization tests (they pass today) of facts the design depends on: what a workspace
   backup and a workspace export carry when a workspace holds ``investigations.db``.
2. Executable skeletons, one per acceptance row of
   ``docs/architecture/investigation-restart-dispatch-tests.md``. Each is a strict ``xfail`` that
   raises ``NotImplementedError`` and names the approved decision it covers. Strict means a
   skeleton that starts passing without being rewritten fails the suite. Replace its body and
   remove its marker as the implementation lands under #275.

Nothing here enables durable checkpoints, restores a record, or contacts a provider.
"""

from __future__ import annotations

import sqlite3
import tarfile
import zipfile
from contextlib import closing
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import NoReturn

import pytest
from fastapi.testclient import TestClient

from scripts.workspace_backup import create_backup, verify_archive
from tests.test_api_durable_metadata import Deployment, _create_workspace, _upload

CANARY = "durable-checkpoint-canary-41c9"


def _plant_investigation_content(deployment: Deployment) -> Path:
    """A plain-SQLite ``investigations.db`` holding a canary, as an unkeyed workspace has today."""
    directory = next((deployment.root / "api").glob("*/ws_*"))
    target = directory / "investigations.db"
    with closing(sqlite3.connect(target)) as connection:
        connection.execute("CREATE TABLE investigation_plans (investigation_id TEXT, plan TEXT)")
        connection.execute("INSERT INTO investigation_plans VALUES ('inv_1', ?)", (CANARY,))
        connection.commit()
    return target


# --- characterization: facts the design relies on (pass today) -----------------------------------


def test_a_workspace_backup_carries_investigations_db_beside_the_metadata(tmp_path: Path) -> None:
    """MEASURED premise of decision D5: one archive holds both halves of a pause.

    ``scripts/workspace_backup.py`` copies the metadata database and every file of every known
    workspace, so restoring an older archive brings back a record and its checkpoint together; a
    sequence number on the record cannot tell them apart from a live pair.
    """
    deployment = Deployment("inv12_backup_pair", sqlite_encryption_key=None)
    with TestClient(deployment.app()) as client:
        workspace = _create_workspace(client)
        _upload(client, workspace["id"])  # creates the workspace directory
    _plant_investigation_content(deployment)
    archive = tmp_path / "pair.tar.gz"
    manifest = create_backup(deployment.root / "api", archive)
    names = set(manifest["files"])
    assert any(name.endswith(f"/{workspace['id']}/investigations.db") for name in names)
    assert any(name.endswith("metadata.db") for name in names)
    with tarfile.open(archive, "r:gz") as handle:
        assert any(member.name.endswith("/investigations.db") for member in handle.getmembers())
    assert verify_archive(archive).ok


def test_verification_does_not_integrity_check_investigations_db(tmp_path: Path) -> None:
    """MEASURED: a corrupt ``investigations.db`` verifies clean (only its checksum is checked).

    ``verify_archive`` integrity-checks the metadata, Chroma, and ``content.db`` files only. A
    durable checkpoint would live in ``investigations.db``; a restore must therefore treat an
    unreadable file as "interrupt", never as "verified".
    """
    deployment = Deployment("inv12_backup_corrupt", sqlite_encryption_key=None)
    with TestClient(deployment.app()) as client:
        _upload(client, _create_workspace(client)["id"])
    target = _plant_investigation_content(deployment)
    target.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4096)
    archive = tmp_path / "corrupt.tar.gz"
    create_backup(deployment.root / "api", archive)
    assert verify_archive(archive).ok


def test_a_workspace_export_never_carries_investigation_content() -> None:
    """MEASURED premise of ADR 0025 decision 7: the export is built from a logical snapshot, so
    neither ``investigations.db`` nor any of its text reaches the archive."""
    deployment = Deployment("inv12_export", sqlite_encryption_key=None)
    with TestClient(deployment.app()) as client:
        workspace = _create_workspace(client)
        _upload(client, workspace["id"])
        _plant_investigation_content(deployment)
        response = client.get(f"/api/v1/workspaces/{workspace['id']}/export")
    assert response.status_code == 200
    with zipfile.ZipFile(BytesIO(response.content)) as archive:
        names = archive.namelist()
        assert not any("investigation" in name for name in names)
        assert all(CANARY.encode() not in archive.read(name) for name in names)


# --- skeletons: approved acceptance rows awaiting implementation ---------------------------------


def _pending(*decisions: str) -> NoReturn:
    raise NotImplementedError("requires INV-12 #275 implementation of " + ", ".join(decisions))


def _skeleton(*decisions: str) -> pytest.MarkDecorator:
    return pytest.mark.xfail(
        strict=True,
        raises=NotImplementedError,
        reason="INV-12 #275 acceptance case awaiting implementation of " + ", ".join(decisions),
    )


def test_enabling_durable_checkpoints_without_a_key_refuses_startup(tmp_path: Path) -> None:
    """Setting on, no ``APP_ENCRYPTION_KEY``: startup refuses with a fixed configuration error
    before any checkpoint table or file is created. Wrong key, missing driver, plaintext legacy
    file, and corrupt page leave the store unopened and unchanged: covered against the checkpoint
    store in ``tests/test_investigation_checkpoints.py`` and against the opener in
    ``tests/test_keyed_sqlite.py``."""
    from dataclasses import replace

    from apps.api.main import create_app
    from config.settings import Settings

    settings = replace(
        Settings(
            app_data_dir=tmp_path,
            sqlite_db_path=tmp_path / "sqlite" / "app.db",
            gemini_api_key=None,
            gemini_model="fake-model",
            embedding_model="fake-embedding",
        ),
        investigation_durable_checkpoints=True,
    )
    with pytest.raises(ValueError, match="INVESTIGATION_DURABLE_CHECKPOINTS requires"):
        create_app(settings=settings)
    assert list(tmp_path.rglob("*")) == []


@_skeleton("D1", "D7")
def test_an_unreadable_checkpoint_store_interrupts_each_affected_pause() -> None:
    """Wrong key, missing driver, plaintext legacy file, or corrupt page at startup: each affected
    ``awaiting_plan_approval`` record becomes ``interrupted`` with a fixed reason code, and nothing
    is converted, replaced, or deleted."""
    _pending("D1", "D7")


def test_an_eligible_plan_pause_survives_two_restarts_unchanged() -> None:
    """A valid ``awaiting_plan_approval`` record with nonempty missing information survives two
    restarts: one occupied conversation slot, the original review (cost, missing information,
    derived requirements) and ``expires_at``, no second ``agent.investigation_proposed``, and no
    execution, SQL, provider, or retrieval call."""
    from tests import test_api_investigation_durable_restore as api

    api.test_an_eligible_plan_pause_survives_two_restarts_unchanged()


def test_a_restored_pause_runs_only_after_a_new_decision_and_only_once() -> None:
    """After restore, only the plan-decision endpoint can start work; one approval executes once,
    a duplicate decision is refused, and schema-dependent checks equal an uninterrupted run's."""
    from tests import test_api_investigation_durable_restore as api

    api.test_a_restored_pause_runs_only_after_a_fresh_decision_and_only_once()


@pytest.mark.parametrize(
    "missing_field",
    ["missing_information", "pending_approval", "planning_consent_recipients"],
)
def test_incomplete_review_interrupts_even_with_a_matching_digest(missing_field: str) -> None:
    """Omit one required review input and recompute the binding digest over the new bytes.

    Startup interrupts before presenting a partial review or providing authority. A present,
    validated empty list is distinguishable from an omitted missing-information field.
    No provider call or SQL query occurs during reconciliation.
    """
    from tests import test_investigation_checkpoints as ck

    ck.test_an_omitted_review_input_is_incomplete_even_with_a_matching_digest(
        ck._paused(), missing_field
    )
    # A decode failure of any kind interrupts at startup with no call (the runtime mapping).
    from tests import test_api_investigation_durable_restore as api

    api.test_a_missing_or_mismatched_checkpoint_interrupts("digest_changed")


def test_concurrent_fresh_decisions_cannot_claim_two_executions() -> None:
    """Race two authorized decisions against the restored plan using a synchronization barrier.

    Exactly one atomic claim starts execution. The loser gets a refusal even if it saw the
    pending record before the winner committed, and never opens a gateway or executes SQL.
    A replay after completion also cannot claim work. The cases live, against the real approval
    service and execution owner, in ``tests/test_investigation_restored_source.py``.
    """
    from tests import test_investigation_restored_source as d3
    from tests.investigation_execution_fakes import reset_replay_registry

    reset_replay_registry()
    d3.test_concurrent_fresh_decisions_claim_one_execution()
    reset_replay_registry()
    d3.test_a_restored_pause_runs_only_after_a_fresh_decision_and_only_once()


def test_caller_cannot_construct_restored_authority_or_bypass_schema_binding() -> None:
    """Submit caller-controlled proposal-source data and exercise a stale schema after restore.

    A copied binding digest cannot confer authenticity. No untrusted proposal source is
    minted, and the trusted source becomes unusable if the reviewed schema no longer matches.
    The cases live in ``tests/test_investigation_restored_source.py``.
    """
    from tests import test_investigation_restored_source as d3
    from tests.investigation_execution_fakes import reset_replay_registry

    reset_replay_registry()
    d3.test_a_caller_cannot_construct_copy_or_alter_a_source()
    d3.test_an_unvalidated_state_is_revalidated_when_minting()
    d3.test_a_copied_digest_or_stretched_window_confers_nothing()
    d3.test_a_changed_schema_refuses_the_source_at_restore_and_later()


@pytest.mark.parametrize("status", ["planning", "queued", "running", "awaiting_sql_approval"])
def test_every_other_non_terminal_status_is_interrupted(status: str) -> None:
    """With the setting on, each of these becomes ``interrupted`` (``interrupted_by_restart``)
    with no usable handle, grant, reservation, wave, or job; terminal records stay as they are."""
    from tests import test_api_investigation_durable_restore as api

    api.test_every_other_non_terminal_status_is_interrupted(status)


@_skeleton("D1", "D2")
@pytest.mark.parametrize(
    "field",
    [
        "tenant_id",
        "workspace_id",
        "investigation_id",
        "conversation_id",
        "state_version",
        "plan_digest",
        "authority_epoch",
        "expires_at",
        "sequence",
        "recipients",
    ],
)
def test_a_binding_mismatch_interrupts_without_running_a_node(field: str) -> None:
    """Changing any one bound field (or injecting malformed JSON, an unsupported version, or a
    state that fails ``restore_state`` under a recomputed digest) interrupts the record; no guarded
    node runs and no gateway is built."""
    _pending("D1", "D2")


def test_a_restore_never_extends_the_approval_deadline() -> None:
    """Just before, exactly at, and after the earlier of the stored ``expires_at`` and the
    workspace's current expiry: before restores, at or after becomes ``expired``. Extending the
    workspace's retention never extends the approval; an expired workspace stays inaccessible."""
    from tests import test_investigation_restored_source as d3
    from tests.investigation_execution_fakes import reset_replay_registry

    reset_replay_registry()
    d3.test_the_workspace_expiry_only_shortens_the_carried_deadline()
    for offset in (timedelta(0), timedelta(microseconds=1)):
        d3.test_a_restore_at_or_after_the_carried_deadline_registers_nothing(offset)
    d3.test_a_restore_just_before_the_carried_deadline_still_waits_for_a_decision()


def test_restored_planning_usage_must_be_closed_and_complete() -> None:
    """The checkpoint's planning usage must be ``completed`` with zero outstanding reservations
    and equal the record's; otherwise interrupt. Restore rebuilds no ledger (see
    ``tests/test_investigation_plan_pause_budget.py`` for the in-process premise)."""
    from tests import test_investigation_checkpoints as ck
    from tests import test_investigation_restored_source as d3

    paused = ck._paused()
    for usage in (
        {"closed_reason": None},
        {"closed_reason": "exhausted"},
        {"closed_reason": "completed", "outstanding_reservations": 1},
    ):
        ck.test_planning_usage_must_be_closed_and_settled(paused, usage)
    ck.test_planning_usage_in_the_envelope_matches_the_state(paused)
    d3.test_minting_requires_closed_planning_usage()


@pytest.mark.parametrize(
    "crash_after",
    [
        "checkpoint_written",
        "record_published",
        "record_retired",
        "checkpoint_deleted",
    ],
)
def test_a_crash_between_the_two_stores_never_authorizes_work(crash_after: str) -> None:
    """Stop the process after each commit of publish and retirement. A missing or mismatched half
    interrupts; an acknowledged decision, cancellation, or expiry never reappears as pending on an
    ordinary restart; orphaned checkpoint rows are purged under the chosen rule."""
    from tests import test_api_investigation_durable_restore as api

    if crash_after == "record_published":  # both halves committed: a valid restore
        api.test_an_eligible_plan_pause_survives_two_restarts_unchanged()
    elif crash_after == "checkpoint_deleted":  # both halves retired: the approved run
        api.test_a_restored_pause_runs_only_after_a_fresh_decision_and_only_once()
    else:
        api.test_a_crash_between_the_two_stores_never_authorizes_work(crash_after)


def test_retired_checkpoints_remain_inaccessible_when_cleanup_cannot_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retire the metadata, then interrupt cleanup or make the key unavailable.

    An orphan cannot reconstruct a pause, including after disabling and re-enabling the feature.
    Verify removal only when the approved lifecycle completes with access to the store.
    """
    from tests import test_api_investigation_durable_restore as api

    api.test_retired_checkpoints_remain_inaccessible_when_cleanup_cannot_run(monkeypatch)


@pytest.mark.parametrize("source_exit", ["decided", "cancelled"])
@pytest.mark.parametrize(
    "interrupt_at", ["before_invalidation_commit", "after_invalidation_before_marker_clear"]
)
def test_a_restored_backup_never_revives_a_retired_pause(
    source_exit: str, interrupt_at: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Restore an archive containing a once-pending approval and a valid terminal report.

    Stop reconciliation at the named boundary. The service cannot become ready with a usable
    stale pause. The marker survives and the next startup completes durable invalidation
    before clearing it. Verify a further restart remains safe and the terminal report survives.
    """
    from apps.api import main
    from apps.api.metadata_store import MetadataStore, StoredInvestigation
    from apps.api.workspace_restore import marker_exists, pending_marker
    from scripts.workspace_backup import METADATA_RELATIVE, restore_backup
    from tests import test_api_investigation_durable_restore as api

    deployment = api.Deployment("inv12_backup_restore")
    root = deployment.root / "api"
    archive = tmp_path / "paused.tar.gz"
    with TestClient(deployment.app()) as client:
        _, terminal_id, terminal_proposal = api._paused(client)
        assert api._approve(client, terminal_proposal).is_success
        api._until(client, terminal_id, api._status("awaiting_sql_approval"))
        assert api._approve_wave(client, terminal_id).is_success
        terminal = api._until(client, terminal_id, api._status("completed"))
        assert terminal["report"] is not None
        workspace, stale_id, stale_proposal = api._paused(client, key="backup-pause")
        store, record = api._store(client, stale_id)
        assert record.checkpoint_sequence is not None
        assert store.load(stale_id, record.checkpoint_sequence)
    create_backup(root, archive)
    with TestClient(deployment.app()) as client:
        if source_exit == "decided":
            assert api._approve(client, stale_proposal, decision="reject").is_success
            status = "plan_rejected"
        else:
            assert client.post(f"/api/v1/investigations/{stale_id}/cancel").is_success
            status = "cancelled"
        assert client.get(f"/api/v1/investigations/{stale_id}").json()["status"] == status
    assert restore_backup(archive, root, replace=True).ok
    marker = pending_marker(root)
    assert marker_exists(marker)

    def persisted() -> tuple[object, ...]:
        with closing(sqlite3.connect(root / METADATA_RELATIVE)) as connection:
            row = connection.execute(
                "SELECT status, checkpoint_sequence, checkpoint_digest FROM investigations "
                "WHERE id = ?",
                (stale_id,),
            ).fetchone()
        assert row is not None
        return tuple(row)

    assert persisted() == (
        "awaiting_plan_approval",
        record.checkpoint_sequence,
        record.checkpoint_digest,
    )
    assert store.load(stale_id, record.checkpoint_sequence)
    # Negative control: a parallel copy with the marker deliberately removed rehydrates
    # the identical archive, including its original deadline.
    control = api.Deployment("inv12_backup_restore_control")
    control_root = control.root / "api"
    restore_backup(archive, control_root)
    pending_marker(control_root).unlink()
    with TestClient(control.app()) as client:
        revived = client.get(f"/api/v1/investigations/{stale_id}").json()
        assert revived["status"] == "awaiting_plan_approval"
        assert revived["proposal"] == stale_proposal["proposal"]
        assert control.started()["investigations_restored"] == 1

    save = MetadataStore.save_investigation

    def stop_before_commit(metadata: MetadataStore, updated: StoredInvestigation) -> None:
        if updated.id == stale_id and updated.status == "interrupted":
            raise RuntimeError("invalidation interrupted")
        save(metadata, updated)

    def stop_before_clear(_root: Path) -> None:
        raise OSError("marker clear interrupted")

    with monkeypatch.context() as fault:
        if interrupt_at == "before_invalidation_commit":
            fault.setattr(MetadataStore, "save_investigation", stop_before_commit)
            error = "invalidation interrupted"
            expected_status = "awaiting_plan_approval"
        else:
            fault.setattr(main, "clear_pending_restore", stop_before_clear)
            error = "marker cannot be cleared"
            expected_status = "interrupted"
        with pytest.raises(RuntimeError, match=error), TestClient(deployment.app()):
            pytest.fail("Startup served an unreconciled archive")
    assert marker_exists(marker)
    assert persisted()[0] == expected_status
    assert not deployment.telemetry.named("service.started")
    for _ in range(2):
        with TestClient(deployment.app()) as client:
            assert persisted() == ("interrupted", None, None)
            assert not marker_exists(marker)
            assert deployment.started()["investigations_restored"] == 0
            stopped = client.get(f"/api/v1/investigations/{stale_id}").json()
            assert stopped["status"] == "interrupted" and stopped["proposal"] is None
            api._consent_exact_provider(client, workspace)
            assert api._approve(client, stale_proposal).status_code == 409
            found = client.get(f"/api/v1/investigations/{terminal_id}").json()
            assert found["status"] == "completed" and found["report"] == terminal["report"]
    assert deployment.adapters.planning_calls == 2
    assert deployment.adapters.execution_calls == 1  # only the terminal report's original run


@pytest.mark.parametrize("boundary", ["before_approval", "before_dispatch"])
@pytest.mark.parametrize("changed", ["consent", "capability", "ownership", "scope", "expiry"])
def test_live_authority_is_rechecked_after_restore(
    boundary: str, changed: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Change one live admission fact after rehydration at the selected authority boundary.

    The stored approval window never grows. Refusal admits zero unauthorized provider calls and
    SQL statements, even if approval previously succeeded and the frozen source still validates.
    """
    from tests import test_api_investigation_durable_restore as api

    api.assert_restored_authority_refused(boundary, changed, monkeypatch)


def test_restores_are_reported_with_fixed_codes_apart_from_interruptions() -> None:
    """``agent.investigation_reconciled`` keeps its attributes (status ``awaiting_plan_approval``
    for a restore); ``service.started`` reports restored and interrupted counts separately; audit,
    telemetry, and logs carry codes only, never plan text or missing information."""
    from tests import test_api_investigation_durable_restore as api

    api.test_an_eligible_plan_pause_survives_two_restarts_unchanged()  # restored counts
    api.test_a_missing_or_mismatched_checkpoint_interrupts("content_missing")  # codes only
