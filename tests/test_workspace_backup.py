"""Backup, verification, and restore of durable workspace state."""

from __future__ import annotations

import hashlib
import io
import json
import sqlite3
import subprocess
import sys
import tarfile
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from apps.api.workspace_restore import installing_marker, marker_exists, pending_marker
from scripts import workspace_backup
from scripts.workspace_backup import (
    BackupError,
    create_backup,
    main,
    restore_backup,
    verify_archive,
)
from tests.test_api_durable_metadata import (
    Deployment,
    _create_workspace,
    _upload,
)

Members = dict[str, bytes]


def _seed(deployment: Deployment) -> tuple[str, str]:
    """Create one workspace with an upload and a (valid) vector index file; return their ids."""
    with TestClient(deployment.app()) as client:
        workspace = _create_workspace(client, key="backup-key")
        upload_id = _upload(client, workspace["id"])
        directory = next((deployment.root / "api").glob("*/ws_*"))
        index = directory / "vectorstore" / "chroma.sqlite3"
        index.parent.mkdir()
        with closing(sqlite3.connect(index, isolation_level=None)) as connection:
            connection.execute("CREATE TABLE embeddings (id INTEGER)")
    return str(workspace["id"]), upload_id


def _read(archive: Path) -> Members:
    with tarfile.open(archive, "r:gz") as handle:
        return {
            member.name: (handle.extractfile(member) or io.BytesIO()).read()
            for member in handle.getmembers()
        }


def _write(archive: Path, members: Members) -> Path:
    with tarfile.open(archive, "w:gz") as handle:
        for name, payload in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(payload)
            handle.addfile(info, io.BytesIO(payload))
    return archive


def _mutated(archive: Path, tmp_path: Path, change: Callable[[Members], None]) -> Path:
    members = _read(archive)
    change(members)
    return _write(tmp_path / "mutated.tar.gz", members)


def _manifest(members: Members) -> dict[str, Any]:
    manifest: dict[str, Any] = json.loads(members["manifest.json"])
    return manifest


def _save_manifest(members: Members, manifest: dict[str, Any]) -> None:
    members["manifest.json"] = json.dumps(manifest).encode("utf-8")


@pytest.fixture
def backup(tmp_path: Path) -> tuple[Deployment, Path, str, str]:
    deployment = Deployment("backup_source")
    workspace_id, upload_id = _seed(deployment)
    archive = tmp_path / "workspaces.tar.gz"
    create_backup(deployment.root / "api", archive)
    return deployment, archive, workspace_id, upload_id


def test_a_backup_verifies_and_restores_into_a_working_deployment(
    backup: tuple[Deployment, Path, str, str],
) -> None:
    deployment, archive, workspace_id, upload_id = backup

    report = verify_archive(archive)
    assert report.ok, report.problems
    assert (report.workspaces, report.uploads) == (1, 1)

    target = Deployment("backup_target")
    restore_backup(archive, target.root / "api")
    with TestClient(target.app()) as client:
        assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 200
        dataset = client.post(f"/api/v1/tabular-uploads/{upload_id}/dataset", json={})
        assert dataset.status_code == 201 and dataset.json()["row_count"] == 2
    assert deployment.root != target.root


def test_a_backup_can_be_taken_while_the_api_is_running(tmp_path: Path) -> None:
    deployment = Deployment("backup_online")
    with TestClient(deployment.app()) as client:
        workspace = _create_workspace(client)
        _upload(client, workspace["id"])

        manifest = create_backup(deployment.root / "api", tmp_path / "online.tar.gz")

        assert [w["id"] for w in manifest["workspaces"]] == [workspace["id"]]
        # The service keeps working after a backup.
        assert client.get(f"/api/v1/workspaces/{workspace['id']}").status_code == 200
    assert verify_archive(tmp_path / "online.tar.gz").ok


def test_tampered_file_content_is_detected(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith(".bin"))
        members[name] = b"x" + members[name][1:]

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("recorded checksum" in problem for problem in problems)


def test_a_missing_upload_file_is_detected(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith(".bin"))
        del members[name]
        manifest = _manifest(members)
        del manifest["files"][name]
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("upload file is missing" in problem for problem in problems)


def test_a_file_under_a_foreign_tenant_is_detected(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith(".bin"))
        foreign = name.replace("workspaces/", "workspaces/", 1).split("/")
        foreign[1] = "e" * 32
        moved = "/".join(foreign)
        members[moved] = members.pop(name)
        manifest = _manifest(members)
        manifest["files"][moved] = manifest["files"].pop(name)
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("does not own" in problem for problem in problems)


def test_a_file_that_metadata_does_not_own_is_detected(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith(".bin"))
        parts = name.split("/")
        parts[2] = "ws_" + "9" * 32
        stray = "/".join(parts[:3] + ["stray.bin"])
        members[stray] = b"stray"
        manifest = _manifest(members)
        manifest["files"][stray] = {
            "sha256": hashlib.sha256(b"stray").hexdigest(),
            "size": 5,
        }
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("does not own" in problem for problem in problems)


def test_datasets_with_a_foreign_tenant_or_a_missing_parent_are_detected(tmp_path: Path) -> None:
    deployment = Deployment("backup_resources")
    with TestClient(deployment.app()) as client:
        workspace = _create_workspace(client)
        upload_id = _upload(client, workspace["id"])
        dataset = client.post(f"/api/v1/tabular-uploads/{upload_id}/dataset", json={}).json()
        assert client.post(f"/api/v1/datasets/{dataset['id']}/analyses", json={}).status_code == 409
    with closing(sqlite3.connect(deployment.metadata_db, isolation_level=None)) as connection:
        connection.execute("UPDATE datasets SET tenant_id = ?", ("e" * 32,))
        connection.execute("UPDATE datasets SET upload_id = 'upl_missing'")
    archive = tmp_path / "bad-resources.tar.gz"
    create_backup(deployment.root / "api", archive)

    problems = verify_archive(archive).problems

    assert any("does not own its workspace" in problem for problem in problems)
    assert any("refers to a upload that does not exist" in problem for problem in problems)


def test_a_clean_backup_with_datasets_analyses_and_reports_verifies(tmp_path: Path) -> None:
    deployment = Deployment("backup_clean_resources")
    with TestClient(deployment.app()) as client:
        workspace = _create_workspace(client)
        upload_id = _upload(client, workspace["id"])
        dataset = client.post(f"/api/v1/tabular-uploads/{upload_id}/dataset", json={}).json()
        client.put(
            f"/api/v1/datasets/{dataset['id']}/schema-mapping",
            json={"amount": "amount", "date": "transaction_date"},
        )
        analysis = client.post(f"/api/v1/datasets/{dataset['id']}/analyses", json={}).json()
        client.post(f"/api/v1/analyses/{analysis['id']}/reports", json={})
    archive = tmp_path / "clean-resources.tar.gz"
    create_backup(deployment.root / "api", archive)

    report = verify_archive(archive)

    assert report.ok, report.problems


def test_a_corrupt_vector_index_database_is_detected(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith("chroma.sqlite3"))
        members[name] = b"garbage" * 200
        manifest = _manifest(members)
        manifest["files"][name] = {
            "sha256": hashlib.sha256(members[name]).hexdigest(),
            "size": len(members[name]),
        }
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("vector index database" in problem for problem in problems)


@pytest.mark.parametrize("name", ["../evil.txt", "/abs/evil.txt", "workspaces/x/y/evil"])
def test_unsafe_archive_members_are_rejected(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path, name: str
) -> None:
    _, archive, *_ = backup

    problems = verify_archive(
        _mutated(archive, tmp_path, lambda members: members.update({name: b"x"}))
    ).problems

    assert any("unsafe path" in problem for problem in problems)


def test_an_archive_from_a_newer_schema_is_refused(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup

    def change(members: Members) -> None:
        manifest = _manifest(members)
        manifest["schema_version"] = 99
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("newer than this build" in problem for problem in problems)


def test_truncated_and_non_archives_are_reported(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup
    truncated = tmp_path / "truncated.tar.gz"
    truncated.write_bytes(archive.read_bytes()[:200])
    junk = tmp_path / "junk.tar.gz"
    junk.write_bytes(b"not an archive")

    assert not verify_archive(truncated).ok
    assert not verify_archive(junk).ok
    assert not verify_archive(tmp_path / "missing.tar.gz").ok


def test_restore_refuses_an_occupied_root_and_never_deletes_it_with_replace(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, workspace_id, _ = backup
    target = Deployment("backup_occupied")
    existing = _seed(target)[0]

    with pytest.raises(BackupError, match="--replace"):
        restore_backup(archive, target.root / "api")

    restore_backup(archive, target.root / "api", replace=True)
    aside = list(target.root.glob("api.pre-restore-*"))
    assert len(aside) == 1, "the previous state is moved aside, not deleted"
    assert any(aside[0].glob(f"*/{existing}")), "the old workspace is still on disk"
    with TestClient(target.app()) as client:
        assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 200


def test_restore_refuses_while_the_api_holds_the_database(
    backup: tuple[Deployment, Path, str, str],
) -> None:
    deployment, archive, *_ = backup
    holder = sqlite3.connect(deployment.metadata_db, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(BackupError, match="in use"):
            restore_backup(archive, deployment.root / "api", replace=True)
    finally:
        holder.execute("ROLLBACK")
        holder.close()


def test_interrupted_install_blocks_api_before_it_can_recreate_the_root(
    backup: tuple[Deployment, Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment, archive, *_ = backup
    root = (deployment.root / "api").resolve()
    publish = workspace_backup.publish_path

    def stop_before_install(source: Path, target: Path, *, replace: bool = True) -> None:
        if target == root:
            raise OSError("installation interrupted")
        publish(source, target, replace=replace)

    monkeypatch.setattr(workspace_backup, "publish_path", stop_before_install)
    with pytest.raises(OSError, match="installation interrupted"):
        restore_backup(archive, root, replace=True)
    assert not root.exists()
    assert marker_exists(installing_marker(root))
    assert not marker_exists(pending_marker(root))
    assert len(list(root.parent.glob("api.pre-restore-*"))) == 1
    assert len(list(root.parent.glob("api.restoring-*"))) == 1
    with pytest.raises(RuntimeError, match="restore installation is incomplete"):
        with TestClient(deployment.app()):
            pytest.fail("Startup accepted a partially installed restore")
    assert not root.exists()


def test_restore_rejects_a_bad_archive_before_touching_anything(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path
) -> None:
    _, archive, *_ = backup
    tampered = _mutated(archive, tmp_path, lambda m: m.update({"metadata.db": b"broken"}))
    target = tmp_path / "untouched"

    with pytest.raises(BackupError, match="Refusing to restore"):
        restore_backup(tampered, target)

    assert not target.exists() and not list(tmp_path.glob("untouched.restoring-*"))


def test_backup_refuses_when_there_is_nothing_to_back_up(tmp_path: Path) -> None:
    with pytest.raises(BackupError, match="nothing to back up"):
        create_backup(tmp_path / "empty", tmp_path / "out.tar.gz")


def test_the_command_line_reports_success_and_failure(
    backup: tuple[Deployment, Path, str, str],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    deployment, archive, *_ = backup
    output = tmp_path / "cli.tar.gz"

    assert (
        main(["backup", "--storage-root", str(deployment.root / "api"), "--output", str(output)])
        == 0
    )
    assert main(["verify", str(output)]) == 0
    assert "OK: 1 workspace(s), 1 upload(s)" in capsys.readouterr().out
    broken = _mutated(archive, tmp_path, lambda m: m.update({"metadata.db": b"broken"}))
    assert main(["verify", str(broken)]) == 1
    assert main(["restore", str(broken), "--storage-root", str(tmp_path / "x")]) == 1


def test_a_backup_with_conversations_and_a_document_index_restores_everything(
    tmp_path: Path,
) -> None:
    from tests.test_api_recovered_conversations import HYBRID, RAG, Context, _ask, _messages

    source = Deployment("backup_conversations", sqlite_encryption_key=None)
    with TestClient(source.app()) as client:
        ctx = Context(client)
        _ask(client, ctx.conversation_id, RAG)
        hybrid = _ask(client, ctx.conversation_id, HYBRID)
        export = client.post(f"/api/v1/messages/{hybrid['id']}/exports", json={"format": "csv"})
        before = _messages(client, ctx.conversation_id)
        exported = client.get(f"/api/v1/exports/{export.json()['id']}/content").content
    archive = tmp_path / "conversations.tar.gz"
    create_backup(source.root / "api", archive)

    report = verify_archive(archive)
    assert report.ok, report.problems

    target = Deployment("backup_conversations_target", sqlite_encryption_key=None)
    restore_backup(archive, target.root / "api")
    with TestClient(target.app()) as client:
        assert _messages(client, ctx.conversation_id) == before
        assert client.get(f"/api/v1/exports/{export.json()['id']}/content").content == exported
        assert _ask(client, ctx.conversation_id, RAG)["sources"], "the restored index answers"


def test_a_corrupt_workspace_content_database_is_detected(tmp_path: Path) -> None:
    from tests.test_api_recovered_conversations import HYBRID, Context, _ask

    source = Deployment("backup_corrupt_content", sqlite_encryption_key=None)
    with TestClient(source.app()) as client:
        ctx = Context(client)
        for _ in range(3):
            _ask(client, ctx.conversation_id, HYBRID)
    archive = tmp_path / "content.tar.gz"
    create_backup(source.root / "api", archive)

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith("/content.db"))
        damaged = bytearray(members[name])
        for offset in range(4096, min(len(damaged), 4096 + 2048)):
            damaged[offset] ^= 0xFF  # keep the SQLite header, corrupt the pages
        members[name] = bytes(damaged)
        manifest = _manifest(members)
        manifest["files"][name] = {
            "sha256": hashlib.sha256(members[name]).hexdigest(),
            "size": len(members[name]),
        }
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("content database failed" in problem for problem in problems)


# --- SEC-2 S4: the SQLite document index (synthetic data only) -----------------------------------

INDEX_KEY = bytes.fromhex("5e" * 32)
POLICY_TEXT = b"Transactions over 50 require escalation"


def _indexed_deployment(name: str, key: bytes | None) -> tuple[Deployment, Any, Path]:
    from tests.test_api_recovered_conversations import RAG, Context, _ask

    deployment = Deployment(name, sqlite_encryption_key=key)
    with TestClient(deployment.app()) as client:
        ctx = Context(client)
        assert _ask(client, ctx.conversation_id, RAG)["sources"]
    [index] = (deployment.root / "api").glob("*/ws_*/docindex/index.sqlite3")
    return deployment, ctx, index


def _collection(client: TestClient, collection_id: str) -> dict[str, Any]:
    response = client.get(f"/api/v1/document-collections/{collection_id}")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def test_an_encrypted_document_index_restores_encrypted_and_opens_only_with_its_key(
    tmp_path: Path,
) -> None:
    from tests.test_api_recovered_conversations import RAG, _ask

    source, ctx, index = _indexed_deployment("backup_index_keyed", INDEX_KEY)
    assert not index.read_bytes().startswith(b"SQLite format 3"), "the index is encrypted"
    archive = tmp_path / "keyed.tar.gz"
    create_backup(source.root / "api", archive)
    report = verify_archive(archive)
    assert report.ok, report.problems
    assert report.legacy_indexes == 0
    [member] = [data for name, data in _read(archive).items() if name.endswith("index.sqlite3")]
    assert member == index.read_bytes(), "copied byte for byte"
    assert POLICY_TEXT not in member and b"SQLite format 3" not in member[:16]

    same_key = Deployment("backup_index_keyed_same", sqlite_encryption_key=INDEX_KEY)
    restore_backup(archive, same_key.root / "api")
    [restored] = (same_key.root / "api").glob("*/ws_*/docindex/index.sqlite3")
    assert restored.relative_to(same_key.root) == index.relative_to(source.root), "same identity"
    assert restored.read_bytes() == member, "still encrypted after restore"
    with TestClient(same_key.app()) as client:
        assert _collection(client, ctx.documents_id)["status"] == "ready"
        assert _ask(client, ctx.conversation_id, RAG)["sources"], "the restored index answers"

    other_key = Deployment("backup_index_keyed_other", sqlite_encryption_key=bytes(32))
    restore_backup(archive, other_key.root / "api")
    [kept] = (other_key.root / "api").glob("*/ws_*/docindex/index.sqlite3")
    with TestClient(other_key.app()) as client:
        # Fails closed: never opened as plaintext, never rebuilt, never deleted.
        assert _collection(client, ctx.documents_id)["status"] == "unavailable"
    assert kept.read_bytes() == member
    recorded = " ".join(str(event) for event in other_key.telemetry.events)
    assert INDEX_KEY.hex() not in recorded and bytes(32).hex() not in recorded


def test_an_encrypted_index_without_its_key_fails_closed_after_restore(tmp_path: Path) -> None:
    source, ctx, index = _indexed_deployment("backup_index_no_key", INDEX_KEY)
    archive = tmp_path / "keyed.tar.gz"
    create_backup(source.root / "api", archive)

    keyless = Deployment("backup_index_no_key_target", sqlite_encryption_key=None)
    restore_backup(archive, keyless.root / "api")
    [kept] = (keyless.root / "api").glob("*/ws_*/docindex/index.sqlite3")
    with TestClient(keyless.app()) as client:
        assert _collection(client, ctx.documents_id)["status"] == "unavailable"
    assert kept.read_bytes() == index.read_bytes()


def test_a_corrupt_plaintext_document_index_is_detected(tmp_path: Path) -> None:
    source, _, index = _indexed_deployment("backup_index_plain", None)
    assert index.read_bytes().startswith(b"SQLite format 3"), "an unkeyed index is plaintext"
    archive = tmp_path / "plain.tar.gz"
    create_backup(source.root / "api", archive)
    assert verify_archive(archive).ok

    def change(members: Members) -> None:
        name = next(n for n in members if n.endswith("/docindex/index.sqlite3"))
        damaged = bytearray(members[name])
        for offset in range(4096, min(len(damaged), 4096 + 2048)):
            damaged[offset] ^= 0xFF  # keep the SQLite header, corrupt the pages
        members[name] = bytes(damaged)
        manifest = _manifest(members)
        manifest["files"][name] = {
            "sha256": hashlib.sha256(members[name]).hexdigest(),
            "size": len(members[name]),
        }
        _save_manifest(members, manifest)

    problems = verify_archive(_mutated(archive, tmp_path, change)).problems

    assert any("document index database failed" in problem for problem in problems)


def test_a_legacy_chroma_index_is_reported_and_restored_in_place_not_into_the_new_store(
    backup: tuple[Deployment, Path, str, str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    deployment, archive, workspace_id, _ = backup
    [legacy] = (deployment.root / "api").glob("*/ws_*/vectorstore/chroma.sqlite3")

    report = verify_archive(archive)
    assert report.ok and report.legacy_indexes == 1
    assert main(["verify", str(archive)]) == 0
    assert "1 workspace(s) hold a legacy Chroma document index" in capsys.readouterr().out

    target = tmp_path / "restored"
    assert main(["restore", str(archive), "--storage-root", str(target)]) == 0
    assert "upload those PDFs again" in capsys.readouterr().out
    [restored] = target.glob(f"*/{workspace_id}/vectorstore/chroma.sqlite3")
    assert restored.read_bytes() == legacy.read_bytes(), "kept byte for byte"
    assert not list(target.glob("*/ws_*/docindex")), "never restored into the SQLite store"


# --- DEP-1 (#159): the storage lock enforces API quiescence for restores ------------------------


def _hold_lock_in_child(root: Path) -> subprocess.Popen[str]:
    """Start a separate process that takes the storage lock, as a running API or restore does."""
    code = (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from apps.api.workspace_restore import StorageLock\n"
        "lock = StorageLock(Path(sys.argv[1]))\n"
        "print('held', flush=True)\n"
        "time.sleep(120)\n"
    )
    child = subprocess.Popen(
        [sys.executable, "-c", code, str(root)],
        cwd=Path(__file__).resolve().parents[1],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert child.stdout is not None and child.stdout.readline().strip() == "held"
    return child


def test_restore_refuses_while_a_running_api_holds_the_storage_root(
    backup: tuple[Deployment, Path, str, str],
) -> None:
    deployment, archive, workspace_id, _ = backup
    root = deployment.root / "api"
    with TestClient(deployment.app()) as client:
        # The API is idle: no SQLite transaction is open, so only the lock can refuse here.
        with pytest.raises(BackupError, match="in use"):
            restore_backup(archive, root, replace=True)
        assert client.get(f"/api/v1/workspaces/{workspace_id}").status_code == 200
    assert not list(root.parent.glob("api.pre-restore-*")), "the live root was not moved"
    assert not marker_exists(installing_marker(root.resolve()))
    restore_backup(archive, root, replace=True)  # the API released the lock on shutdown
    assert marker_exists(pending_marker(root.resolve()))


def test_negative_control_without_the_lock_an_idle_api_does_not_stop_a_restore(
    backup: tuple[Deployment, Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQLite probe alone passes while the API runs idle: the lock is what refuses."""
    deployment, archive, *_ = backup

    class NoLock:
        def __init__(self, _root: Path) -> None:
            pass

        def __enter__(self) -> NoLock:
            return self

        def __exit__(self, *_exc: object) -> None:
            pass

        def release(self) -> None:
            pass

    class ReachedInstallation(Exception):
        pass

    def stop_at_installation(*_args: object, **_kwargs: object) -> None:
        raise ReachedInstallation

    monkeypatch.setattr(workspace_backup, "StorageLock", NoLock)
    monkeypatch.setattr(workspace_backup, "publish_path", stop_at_installation)
    with TestClient(deployment.app()), pytest.raises(ReachedInstallation):
        # Every quiescence check passed with the API running; on Linux the swap would follow.
        restore_backup(archive, deployment.root / "api", replace=True)


def test_the_api_refuses_to_start_while_another_process_holds_the_storage_root(
    tmp_path: Path,
) -> None:
    deployment = Deployment("lock_held_start")
    root = deployment.root / "api"
    child = _hold_lock_in_child(root.resolve())
    try:
        with pytest.raises(RuntimeError, match="in use"), TestClient(deployment.app()):
            pytest.fail("The API started while the storage root was held")
        assert not (root / ".metadata").exists(), "startup opened no store"
    finally:
        child.kill()
        child.wait()
    # The operating system released the dead holder's lock: no stale lock blocks recovery.
    with TestClient(deployment.app()) as client:
        assert client.get("/health/ready").status_code == 200


def test_the_restore_holds_the_lock_until_its_pending_marker_is_published(
    backup: tuple[Deployment, Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment, archive, *_ = backup
    root = (deployment.root / "api").resolve()
    publish = workspace_backup.publish_path
    attempts: list[str] = []

    def start_api_during_each_step(source: Path, target: Path, *, replace: bool = True) -> None:
        with pytest.raises(RuntimeError, match="in use"), TestClient(deployment.app()):
            pytest.fail("The API started during a restore")
        attempts.append(target.name)
        publish(source, target, replace=replace)

    monkeypatch.setattr(workspace_backup, "publish_path", start_api_during_each_step)
    restore_backup(archive, root, replace=True)
    assert attempts[-1] == pending_marker(root).name
    assert len(attempts) == 4  # installing marker, move aside, install, pending marker
    monkeypatch.setattr(workspace_backup, "publish_path", publish)
    with TestClient(deployment.app()) as client:
        assert client.get("/health/ready").status_code == 200
    assert not marker_exists(pending_marker(root))


def test_an_interrupted_restore_leaves_its_marker_but_no_lock(
    backup: tuple[Deployment, Path, str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment, archive, *_ = backup
    root = (deployment.root / "api").resolve()
    publish = workspace_backup.publish_path

    def crash_after_marker(source: Path, target: Path, *, replace: bool = True) -> None:
        publish(source, target, replace=replace)
        if target == installing_marker(root):
            raise KeyboardInterrupt  # the operator or the host stops the restore here

    monkeypatch.setattr(workspace_backup, "publish_path", crash_after_marker)
    with pytest.raises(KeyboardInterrupt):
        restore_backup(archive, root, replace=True)
    # The lock is free again, so it is the durable marker, not the lock, that keeps the API down.
    from apps.api.workspace_restore import StorageLock

    StorageLock(root).release()
    with pytest.raises(RuntimeError, match="restore installation is incomplete"):
        with TestClient(deployment.app()):
            pytest.fail("Startup accepted an interrupted restore")
