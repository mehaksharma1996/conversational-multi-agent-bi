"""Lock-protected process-local resources for the initial API vertical slice."""

from __future__ import annotations

import copy
import logging
import re
import shutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any, Literal, Protocol, cast
from uuid import uuid4

import pandas as pd

from apps.api.content_store import (
    ContentStoreError,
    StoredConversation,
    StoredExport,
    StoredMessage,
    WorkspaceContentStore,
)
from apps.api.errors import ResourceConflictError, ResourceNotFoundError
from apps.api.metadata_store import (
    MetadataCorruptError,
    MetadataStore,
    StoredAnalysis,
    StoredDataset,
    StoredDocumentCollection,
    StoredReport,
    StoredUpload,
    StoredWorkspace,
    file_sha256,
    key_hash,
    write_payload_atomically,
)
from packages.investigation.state import InvestigationScope
from src.agents.report_agent import BusinessReport
from src.analytics.pipeline import AnalysisBundle
from src.charts.chart_builder import ChartSpec
from src.documents.index_selection import (
    CHROMA_DIRECTORY,
    SQLITE_DIRECTORY,
    DocumentIndexStore,
)
from src.documents.index_types import DocumentIndexError
from src.documents.retriever import DocumentRetriever
from src.ingestion.tabular_loader import LoadedTable
from src.memory.session_memory import SessionMemory
from src.orchestration.graph_state import AnswerDiagnostics
from src.profiling.data_profiler import DataProfile
from src.profiling.schema_mapper import FieldMapping, SchemaMapping
from src.storage.sqlite_store import StoredTable

LOGGER = logging.getLogger(__name__)

DocumentCollectionStatus = Literal["ready", "requires_reupload", "unavailable"]
LEGACY_INDEX_CATEGORY = "legacy_index_requires_reupload"

_TENANT_DIR = re.compile(r"[a-f0-9]{32}")
_WORKSPACE_DIR = re.compile(r"ws_[a-f0-9]{32}")
_UPLOAD_ID = re.compile(r"upl_[a-f0-9]{32}")
_APPROVAL_LOST_ANSWER = (
    "This SQL approval request was cancelled because the service restarted. "
    "No query was run. Ask the question again."
)
_EXPIRY_PERSIST_INTERVAL = timedelta(minutes=5)
"""A sliding-expiry touch is persisted at most this often; a crash can lose at most this much."""


@dataclass(frozen=True)
class OrphanSweepResult:
    removed: tuple[tuple[str, str], ...]
    failed: int


@dataclass(frozen=True)
class RecoveryReport:
    """Content-free counts describing what startup recovery found and did."""

    enabled: bool = False
    schema_version: int = 0
    migrations_applied: int = 0
    workspaces_restored: int = 0
    workspaces_expired: int = 0
    uploads_restored: int = 0
    uploads_dropped: int = 0
    rows_invalid: int = 0
    metadata_quarantined: bool = False
    datasets_pending: int = 0
    analyses_pending: int = 0
    reports_pending: int = 0
    collections_pending: int = 0
    conversations_pending: int = 0


class ResourceRehydrator(Protocol):
    """Rebuilds derived resources from persisted inputs (see ``apps/api/rehydration.py``)."""

    def load_table(
        self, payload: bytes, filename: str, sheet: str | int
    ) -> tuple[LoadedTable, DataProfile]: ...

    def save_table(
        self, workspace_dir: Path, table: LoadedTable, mapping: SchemaMapping
    ) -> StoredTable: ...

    def analyze(
        self,
        table: LoadedTable,
        profile: DataProfile,
        mapping: SchemaMapping,
        anomaly_features: tuple[str, ...],
        anomaly_contamination: float,
    ) -> tuple[AnalysisBundle, SessionMemory]: ...

    def open_documents(
        self,
        tenant_id: str,
        workspace_id: str,
        workspace_dir: Path,
        index_backend: str,
        chunk_count: int,
    ) -> DocumentRetriever: ...


@dataclass
class _PendingWorkspace:
    """Persisted resource rows for one workspace, rebuilt on its first use after a restart."""

    datasets: list[StoredDataset] = field(default_factory=list)
    analyses: list[StoredAnalysis] = field(default_factory=list)
    reports: list[StoredReport] = field(default_factory=list)
    collections: list[StoredDocumentCollection] = field(default_factory=list)
    content_ids: list[str] = field(default_factory=list)


def _mapping_to_json(mapping: SchemaMapping) -> dict[str, dict[str, Any]]:
    return {
        name: {
            "canonical_field": item.canonical_field,
            "source_column": item.source_column,
            "confidence": item.confidence,
            "reason": item.reason,
        }
        for name, item in mapping.mappings.items()
    }


def _mapping_from_json(raw: dict[str, dict[str, Any]]) -> SchemaMapping:
    return SchemaMapping(
        {
            name: FieldMapping(
                canonical_field=str(item["canonical_field"]),
                source_column=item["source_column"],
                confidence=float(item["confidence"]),
                reason=str(item["reason"]),
            )
            for name, item in raw.items()
        }
    )


WorkspaceLifecycleListener = Callable[[str, "WorkspaceRecord", str], None]
"""Called as ``listener(event, workspace, reason)`` for created/expired/deleted."""


def _resource_id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _now() -> datetime:
    return datetime.now(UTC)


def _stored_conversation(record: ConversationRecord) -> StoredConversation:
    return StoredConversation(
        id=record.id,
        tenant_id=record.tenant_id,
        dataset_id=record.dataset_id,
        document_collection_id=record.document_collection_id,
        memory=record.memory,
        message_ids=record.message_ids,
        created_at=record.created_at,
    )


def _stored_message(record: MessageRecord) -> StoredMessage:
    return StoredMessage(
        id=record.id,
        conversation_id=record.conversation_id,
        tenant_id=record.tenant_id,
        question=record.question,
        answer=record.answer,
        route=record.route,
        sql=record.sql,
        dataframe=record.dataframe,
        sources=record.sources,
        request_id=record.request_id,
        diagnostics=record.diagnostics,
        status=record.status,
        checkpoint_thread_id=record.checkpoint_thread_id,
        created_at=record.created_at,
    )


def _stored_export(record: ExportRecord) -> StoredExport:
    return StoredExport(
        id=record.id,
        message_id=record.message_id,
        tenant_id=record.tenant_id,
        format=record.format,
        filename=record.filename,
        media_type=record.media_type,
        payload=record.payload,
        created_at=record.created_at,
    )


def _stored_dataset(dataset: DatasetRecord, requested_sheet: str | int) -> StoredDataset:
    return StoredDataset(
        id=dataset.id,
        workspace_id=dataset.workspace_id,
        tenant_id=dataset.tenant_id,
        upload_id=dataset.upload_id,
        requested_sheet=requested_sheet,
        schema_mapping=_mapping_to_json(dataset.schema_mapping),
        recommended_features=dataset.recommended_anomaly_features,
        mapping_confirmed=dataset.mapping_confirmed,
        mapping_version=dataset.mapping_version,
        created_at=dataset.created_at,
    )


def _stored_workspace(workspace: WorkspaceRecord) -> StoredWorkspace:
    return StoredWorkspace(
        id=workspace.id,
        tenant_id=workspace.tenant_id,
        authentication_mode=workspace.authentication_mode,
        expires_at=workspace.expires_at,
        gemini_configured=workspace.gemini_configured,
        local_only_mode=workspace.local_only_mode,
        consent_notice_version=workspace.consent_notice_version,
        consent_accepted_at=workspace.consent_accepted_at,
        created_at=workspace.created_at,
        data_recipients=workspace.data_recipients,
        consent_recipients=workspace.consent_recipients,
        consent_withdrawn_at=workspace.consent_withdrawn_at,
    )


@dataclass(frozen=True)
class WorkspaceRecord:
    id: str
    tenant_id: str
    authentication_mode: str
    expires_at: datetime
    gemini_configured: bool
    local_only_mode: bool
    consent_notice_version: str | None
    consent_accepted_at: datetime | None
    created_at: datetime
    data_recipients: tuple[str, ...] = ()
    consent_recipients: tuple[str, ...] = ()
    consent_withdrawn_at: datetime | None = None


@dataclass(frozen=True)
class TabularUploadRecord:
    id: str
    workspace_id: str
    tenant_id: str
    filename: str
    content_type: str | None
    payload: bytes
    created_at: datetime


@dataclass(frozen=True)
class DatasetRecord:
    id: str
    workspace_id: str
    upload_id: str
    tenant_id: str
    table: LoadedTable
    profile: DataProfile
    schema_mapping: SchemaMapping
    recommended_anomaly_features: tuple[str, ...]
    mapping_confirmed: bool
    mapping_version: int
    stored_table: StoredTable | None
    created_at: datetime


@dataclass(frozen=True)
class AnalysisRecord:
    id: str
    workspace_id: str
    dataset_id: str
    tenant_id: str
    dataset_mapping_version: int
    anomaly_contamination: float
    bundle: AnalysisBundle
    memory: SessionMemory
    created_at: datetime


@dataclass(frozen=True)
class DocumentCollectionRecord:
    """A workspace's indexed documents.

    ``status`` is ``ready`` when ``retriever`` answers. After a restart a collection whose index
    cannot be used keeps its row and metadata (SEC-2 S4, contract section 11) and has no
    retriever:

    - ``requires_reupload``: the index was built by the retired Chroma backend. It is never
      opened.
    - ``unavailable``: the recorded index failed closed (corrupt, missing, wrong key and so on).
      ``failure`` holds the closed category, and the file is kept for inspection.

    Neither status ever reaches a model.
    """

    id: str
    workspace_id: str
    tenant_id: str
    filenames: tuple[str, ...]
    document_hashes: tuple[str, ...]
    page_count: int
    chunk_count: int
    retriever: DocumentRetriever | None
    created_at: datetime
    status: DocumentCollectionStatus = "ready"
    index_backend: str = "sqlite"
    failure: str | None = None


@dataclass(frozen=True)
class ConversationRecord:
    id: str
    workspace_id: str
    tenant_id: str
    dataset_id: str | None
    document_collection_id: str | None
    memory: SessionMemory | None
    message_ids: tuple[str, ...]
    created_at: datetime


@dataclass(frozen=True)
class MessageRecord:
    id: str
    conversation_id: str
    workspace_id: str
    tenant_id: str
    question: str
    answer: str
    route: str
    sql: str | None
    dataframe: pd.DataFrame | None
    sources: tuple[str, ...]
    created_at: datetime
    request_id: str = "unknown"
    diagnostics: AnswerDiagnostics = AnswerDiagnostics()
    status: str = "complete"
    checkpoint_thread_id: str | None = None


@dataclass(frozen=True)
class ReportRecord:
    id: str
    analysis_id: str
    workspace_id: str
    tenant_id: str
    report: BusinessReport
    chart_specs: tuple[ChartSpec, ...]
    include_charts: bool
    created_at: datetime


@dataclass(frozen=True)
class ExportRecord:
    id: str
    message_id: str
    workspace_id: str
    tenant_id: str
    format: str
    filename: str
    media_type: str
    payload: bytes
    created_at: datetime


class _Stamped(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def workspace_id(self) -> str: ...
    @property
    def tenant_id(self) -> str: ...
    @property
    def created_at(self) -> datetime: ...


@dataclass(frozen=True)
class WorkspaceOverview:
    """Identifiers of the latest resource of each kind in one tenant-owned workspace."""

    workspace: WorkspaceRecord
    dataset: DatasetRecord | None
    analysis: AnalysisRecord | None
    document_collection: DocumentCollectionRecord | None
    conversation: ConversationRecord | None


@dataclass(frozen=True)
class WorkspaceSnapshot:
    """A tenant-checked, point-in-time copy of one workspace's records (for data export)."""

    workspace: WorkspaceRecord
    uploads: tuple[TabularUploadRecord, ...]
    conversations: tuple[ConversationRecord, ...]
    messages: tuple[MessageRecord, ...]
    reports: tuple[ReportRecord, ...]
    exports: tuple[ExportRecord, ...]
    document_collections: tuple[DocumentCollectionRecord, ...]
    datasets: tuple[DatasetRecord, ...]


@dataclass
class _IndexBuild:
    store: DocumentIndexStore | None = None


class LocalResourceRepository:
    """Initial single-process repository with ownership checks on every lookup.

    The API contract is intentionally independent of this implementation. A
    durable repository can replace it in a later persistence phase without
    changing resource identifiers or response schemas.
    """

    def __init__(
        self,
        storage_root: Path | None = None,
        retention_hours: int = 24,
        metadata_store: MetadataStore | None = None,
        content_store: WorkspaceContentStore | None = None,
    ) -> None:
        if retention_hours < 1:
            raise ValueError("retention_hours must be at least 1.")
        self._lock = RLock()
        self._store = metadata_store
        self._content = content_store
        self._persisted_expiry: dict[str, datetime] = {}
        self._lazy_uploads: dict[str, StoredUpload] = {}
        self.rehydrator: ResourceRehydrator | None = None
        self._pending: dict[str, _PendingWorkspace] = {}
        self._pending_index: dict[str, str] = {}
        self._requested_sheets: dict[str, str | int] = {}
        self.lifecycle_listener: WorkspaceLifecycleListener | None = None
        self.storage_root = (storage_root or Path("data/api")).resolve()
        self.retention_hours = retention_hours
        self._workspaces: dict[str, WorkspaceRecord] = {}
        self._workspace_creation_keys: dict[tuple[str, str], str] = {}
        self._uploads: dict[str, TabularUploadRecord] = {}
        self._datasets: dict[str, DatasetRecord] = {}
        self._analyses: dict[str, AnalysisRecord] = {}
        self._index_builds: dict[str, _IndexBuild] = {}
        self._document_collections: dict[str, DocumentCollectionRecord] = {}
        # workspace_id -> (version, replacements in progress); see ``document_change`` (#262).
        self._document_changes: dict[str, tuple[int, int]] = {}
        self._conversations: dict[str, ConversationRecord] = {}
        self._messages: dict[str, MessageRecord] = {}
        self._reports: dict[str, ReportRecord] = {}
        self._exports: dict[str, ExportRecord] = {}

    @property
    def metadata_store(self) -> MetadataStore | None:
        """The durable metadata store, opened by ``recover`` (INV-11 keeps investigations there)."""
        return self._store

    @property
    def encryption_key(self) -> bytes | None:
        """The workspace content encryption key, when content is stored durably."""
        return None if self._content is None else self._content.encryption_key

    def ready(self) -> bool:
        """True when the workspace storage root exists and accepts writes."""
        try:
            self.storage_root.mkdir(parents=True, exist_ok=True)
            probe = self.storage_root / f".ready-{uuid4().hex}"
            probe.write_bytes(b"")
            probe.unlink()
        except OSError:
            return False
        return self._store.ping() if self._store is not None else True

    def close(self) -> None:
        """Release open vector indexes and the metadata store (used at graceful shutdown)."""
        with self._lock:
            for record in self._document_collections.values():
                if record.retriever is not None:
                    record.retriever.close()
            if self._store is not None:
                self._store.close()

    def recover(self, *, quarantine_corrupt_metadata: bool = True) -> RecoveryReport:
        """Open the metadata store and rebuild process state from it (a no-op when disabled).

        Reconciliation is conservative: an unreadable database is quarantined, never deleted;
        expired workspaces are removed through the normal audited path; and metadata rows whose
        files are missing or the wrong size are dropped as partial state. A schema written by a
        newer build raises ``MetadataVersionError`` and stops startup.
        """
        store = self._store
        if store is None:
            return RecoveryReport()
        with self._lock:
            self.storage_root.mkdir(parents=True, exist_ok=True)
            quarantined = False
            try:
                opened = store.open()
            except MetadataCorruptError:
                if not quarantine_corrupt_metadata:
                    raise
                store.quarantine(_now().strftime("%Y%m%dT%H%M%SZ"))
                opened = store.open()
                quarantined = True
            self._workspaces.clear()
            self._workspace_creation_keys.clear()
            self._uploads.clear()
            self._lazy_uploads.clear()
            self._persisted_expiry.clear()
            self._requested_sheets.clear()
            now = _now()
            invalid = 0
            expired: list[WorkspaceRecord] = []
            for stored in store.load_workspaces():
                if (
                    _TENANT_DIR.fullmatch(stored.tenant_id) is None
                    or _WORKSPACE_DIR.fullmatch(stored.id) is None
                ):
                    store.delete_workspace(stored.id)
                    invalid += 1
                    continue
                record = WorkspaceRecord(
                    id=stored.id,
                    tenant_id=stored.tenant_id,
                    authentication_mode=stored.authentication_mode,
                    expires_at=stored.expires_at,
                    gemini_configured=stored.gemini_configured,
                    local_only_mode=stored.local_only_mode,
                    consent_notice_version=stored.consent_notice_version,
                    consent_accepted_at=stored.consent_accepted_at,
                    created_at=stored.created_at,
                    data_recipients=stored.data_recipients,
                    consent_recipients=stored.consent_recipients,
                    consent_withdrawn_at=stored.consent_withdrawn_at,
                )
                if record.expires_at <= now:
                    expired.append(record)
                    continue
                self._workspaces[record.id] = record
                self._persisted_expiry[record.id] = record.expires_at
            for tenant_id, hashed, workspace_id in store.load_creation_keys():
                if workspace_id in self._workspaces:
                    self._workspace_creation_keys[(tenant_id, hashed)] = workspace_id
            restored_uploads = 0
            dropped_uploads = 0
            for stored_upload in store.load_uploads():
                workspace = self._workspaces.get(stored_upload.workspace_id)
                path = self._upload_path(
                    stored_upload.tenant_id, stored_upload.workspace_id, stored_upload.id
                )
                valid = (
                    workspace is not None
                    and workspace.tenant_id == stored_upload.tenant_id
                    and _UPLOAD_ID.fullmatch(stored_upload.id) is not None
                    and path is not None
                    and path.is_file()
                    and path.stat().st_size == stored_upload.size_bytes
                )
                if not valid:
                    store.delete_upload(stored_upload.id)
                    if path is not None and path.is_file():
                        path.unlink(missing_ok=True)
                    dropped_uploads += 1
                    continue
                self._lazy_uploads[stored_upload.id] = stored_upload
                self._uploads[stored_upload.id] = TabularUploadRecord(
                    id=stored_upload.id,
                    workspace_id=stored_upload.workspace_id,
                    tenant_id=stored_upload.tenant_id,
                    filename=stored_upload.filename,
                    content_type=stored_upload.content_type,
                    payload=b"",
                    created_at=stored_upload.created_at,
                )
                restored_uploads += 1
            self._pending.clear()
            self._pending_index.clear()
            pending = self._load_pending_unlocked(store)
            for workspace in expired:
                self._delete_workspace_unlocked(workspace, "retention_expired")
            return RecoveryReport(
                enabled=True,
                schema_version=opened.schema_version,
                migrations_applied=len(opened.migrations_applied),
                workspaces_restored=len(self._workspaces),
                workspaces_expired=len(expired),
                uploads_restored=restored_uploads,
                uploads_dropped=dropped_uploads,
                rows_invalid=invalid,
                metadata_quarantined=quarantined,
                datasets_pending=pending[0],
                analyses_pending=pending[1],
                reports_pending=pending[2],
                collections_pending=pending[3],
                conversations_pending=pending[4],
            )

    def _load_pending_unlocked(self, store: MetadataStore) -> tuple[int, int, int, int, int]:
        """Index persisted resources; each workspace's are rebuilt when it is first used."""
        counts = [0, 0, 0, 0, 0]
        for dataset in store.load_datasets():
            owner = self._workspaces.get(dataset.workspace_id)
            if owner is None or owner.tenant_id != dataset.tenant_id:
                continue
            self._pending.setdefault(owner.id, _PendingWorkspace()).datasets.append(dataset)
            self._pending_index[dataset.id] = owner.id
            counts[0] += 1
        for analysis in store.load_analyses():
            owner = self._workspaces.get(analysis.workspace_id)
            if owner is None or owner.tenant_id != analysis.tenant_id:
                continue
            self._pending.setdefault(owner.id, _PendingWorkspace()).analyses.append(analysis)
            self._pending_index[analysis.id] = owner.id
            counts[1] += 1
        for report in store.load_reports():
            owner = self._workspaces.get(report.workspace_id)
            if owner is None or owner.tenant_id != report.tenant_id:
                continue
            self._pending.setdefault(owner.id, _PendingWorkspace()).reports.append(report)
            self._pending_index[report.id] = owner.id
            counts[2] += 1
        for collection in store.load_document_collections():
            owner = self._workspaces.get(collection.workspace_id)
            if owner is None or owner.tenant_id != collection.tenant_id:
                continue
            self._pending.setdefault(owner.id, _PendingWorkspace()).collections.append(collection)
            self._pending_index[collection.id] = owner.id
            counts[3] += 1
        if self._content is not None:
            for owner in self._workspaces.values():
                try:
                    if not self._content.exists(owner.tenant_id, owner.id):
                        continue
                    content_ids = self._content.resource_ids(owner.tenant_id, owner.id)
                except ContentStoreError as exc:
                    LOGGER.warning(
                        "workspace content unreadable at startup: %s", type(exc).__name__
                    )
                    continue
                entry = self._pending.setdefault(owner.id, _PendingWorkspace())
                entry.content_ids = content_ids
                for content_id in content_ids:
                    self._pending_index[content_id] = owner.id
                counts[4] += sum(1 for item in content_ids if item.startswith("conv_"))
        return counts[0], counts[1], counts[2], counts[3], counts[4]

    def _hydrate_workspace_unlocked(self, workspace_id: str) -> None:
        """Rebuild a workspace's datasets, analyses, and reports from persisted inputs.

        Everything is derived deterministically from the stored upload, the confirmed mapping, and
        the analysis parameters, so nothing heavy is serialised. An item that cannot be rebuilt
        (missing or corrupt upload, a parser or limit change) is dropped together with what depends
        on it, and the failure is logged by category only.
        """
        rehydrator = self.rehydrator
        store = self._store
        if rehydrator is None or store is None:
            return
        pending = self._pending.pop(workspace_id, None)
        if pending is None:
            return
        for resource_id in (
            *(row.id for row in pending.datasets),
            *(row.id for row in pending.analyses),
            *(row.id for row in pending.reports),
            *(row.id for row in pending.collections),
            *pending.content_ids,
        ):
            self._pending_index.pop(resource_id, None)
        dropped = 0
        for dataset_row in pending.datasets:
            try:
                upload = self._upload_with_payload_unlocked(dataset_row.upload_id)
                table, profile = rehydrator.load_table(
                    upload.payload, upload.filename, dataset_row.requested_sheet
                )
                mapping = _mapping_from_json(dataset_row.schema_mapping)
                stored_table = (
                    rehydrator.save_table(
                        self._workspace_path(dataset_row.tenant_id, dataset_row.workspace_id),
                        table,
                        mapping,
                    )
                    if dataset_row.mapping_confirmed
                    else None
                )
            except Exception as exc:
                LOGGER.warning("dataset recovery failed: %s", type(exc).__name__)
                store.delete_dataset(dataset_row.id)
                dropped += 1
                continue
            self._requested_sheets[dataset_row.id] = dataset_row.requested_sheet
            self._datasets[dataset_row.id] = DatasetRecord(
                id=dataset_row.id,
                workspace_id=dataset_row.workspace_id,
                upload_id=dataset_row.upload_id,
                tenant_id=dataset_row.tenant_id,
                table=table,
                profile=profile,
                schema_mapping=mapping,
                recommended_anomaly_features=dataset_row.recommended_features,
                mapping_confirmed=dataset_row.mapping_confirmed,
                mapping_version=dataset_row.mapping_version,
                stored_table=stored_table,
                created_at=dataset_row.created_at,
            )
        for analysis_row in pending.analyses:
            dataset = self._datasets.get(analysis_row.dataset_id)
            if dataset is None:
                store.delete_analysis(analysis_row.id)
                dropped += 1
                continue
            try:
                bundle, memory = rehydrator.analyze(
                    dataset.table,
                    dataset.profile,
                    _mapping_from_json(analysis_row.schema_mapping),
                    analysis_row.anomaly_features,
                    analysis_row.anomaly_contamination,
                )
            except Exception as exc:
                LOGGER.warning("analysis recovery failed: %s", type(exc).__name__)
                store.delete_analysis(analysis_row.id)
                dropped += 1
                continue
            self._analyses[analysis_row.id] = AnalysisRecord(
                id=analysis_row.id,
                workspace_id=analysis_row.workspace_id,
                dataset_id=analysis_row.dataset_id,
                tenant_id=analysis_row.tenant_id,
                dataset_mapping_version=analysis_row.mapping_version,
                anomaly_contamination=analysis_row.anomaly_contamination,
                bundle=bundle,
                memory=memory,
                created_at=analysis_row.created_at,
            )
        for report_row in pending.reports:
            analysis = self._analyses.get(report_row.analysis_id)
            if analysis is None:
                store.delete_report(report_row.id)
                dropped += 1
                continue
            self._reports[report_row.id] = ReportRecord(
                id=report_row.id,
                analysis_id=analysis.id,
                workspace_id=report_row.workspace_id,
                tenant_id=report_row.tenant_id,
                report=analysis.bundle.business_report,
                chart_specs=tuple(analysis.bundle.chart_specs),
                include_charts=report_row.include_charts,
                created_at=report_row.created_at,
            )
        dropped += self._hydrate_documents_unlocked(pending, rehydrator, store)
        dropped += self._hydrate_content_unlocked(workspace_id, pending)
        if dropped:
            LOGGER.warning("recovery dropped %d resource(s) that could not be rebuilt", dropped)

    def _hydrate_documents_unlocked(
        self,
        pending: _PendingWorkspace,
        rehydrator: ResourceRehydrator,
        store: MetadataStore,
    ) -> int:
        """Reopen each persisted document index and verify it still holds what was recorded.

        A collection whose index cannot be used is kept, never dropped (SEC-2 S4, contract
        sections 6 and 11). Its row, metadata and the conversations bound to it survive, and it
        is marked:

        - ``requires_reupload`` for a Chroma-built index, which the rehydrator refuses without
          opening;
        - ``unavailable`` for any other failure, which keeps its closed category.

        Only the category is logged, never a path or an exception message.
        """
        for row in pending.collections:
            retriever: DocumentRetriever | None = None
            failure: str | None = None
            try:
                retriever = rehydrator.open_documents(
                    row.tenant_id,
                    row.workspace_id,
                    self._workspace_path(row.tenant_id, row.workspace_id),
                    row.index_backend,
                    row.chunk_count,
                )
            except DocumentIndexError as exc:
                failure = exc.category
            except Exception:
                failure = "index_unreadable"
            if failure is not None:
                LOGGER.warning("document index not recovered: category=%s", failure)
            self._document_collections[row.id] = DocumentCollectionRecord(
                id=row.id,
                workspace_id=row.workspace_id,
                tenant_id=row.tenant_id,
                filenames=row.filenames,
                document_hashes=row.document_hashes,
                page_count=row.page_count,
                chunk_count=row.chunk_count,
                retriever=retriever,
                created_at=row.created_at,
                status=(
                    "ready"
                    if failure is None
                    else "requires_reupload"
                    if failure == LEGACY_INDEX_CATEGORY
                    else "unavailable"
                ),
                index_backend=row.index_backend,
                failure=failure,
            )
        return 0

    def _hydrate_content_unlocked(self, workspace_id: str, pending: _PendingWorkspace) -> int:
        """Restore conversations, messages, and exports from the workspace content database."""
        content = self._content
        if content is None or not pending.content_ids:
            return 0
        owner = self._workspaces.get(workspace_id)
        if owner is None:
            return 0
        try:
            snapshot = content.load(owner.tenant_id, owner.id)
        except Exception as exc:
            LOGGER.warning("workspace content recovery failed: %s", type(exc).__name__)
            return 1
        dropped = 0
        kept_conversations: set[str] = set()
        for stored in snapshot.conversations:
            usable = (
                stored.tenant_id == owner.tenant_id
                and (stored.dataset_id is None or stored.dataset_id in self._datasets)
                and (
                    stored.document_collection_id is None
                    or stored.document_collection_id in self._document_collections
                )
            )
            if not usable:
                dropped += 1
                continue
            kept_conversations.add(stored.id)
            self._conversations[stored.id] = ConversationRecord(
                id=stored.id,
                workspace_id=owner.id,
                tenant_id=stored.tenant_id,
                dataset_id=stored.dataset_id,
                document_collection_id=stored.document_collection_id,
                memory=stored.memory,
                message_ids=stored.message_ids,
                created_at=stored.created_at,
            )
        referenced = {
            message_id
            for conversation_id in kept_conversations
            for message_id in self._conversations[conversation_id].message_ids
        }
        kept_messages: set[str] = set()
        for message in snapshot.messages:
            if (
                message.conversation_id not in kept_conversations
                or message.id not in referenced
                or message.tenant_id != owner.tenant_id
            ):
                continue
            record = MessageRecord(
                id=message.id,
                conversation_id=message.conversation_id,
                workspace_id=owner.id,
                tenant_id=message.tenant_id,
                question=message.question,
                answer=message.answer,
                route=message.route,
                sql=message.sql,
                dataframe=message.dataframe,
                sources=message.sources,
                created_at=message.created_at,
                request_id=message.request_id,
                diagnostics=message.diagnostics,
                status=message.status,
                checkpoint_thread_id=message.checkpoint_thread_id,
            )
            if record.status == "pending_approval":
                # The approval checkpoint lived in process memory and is gone: fail safe.
                record = replace(
                    record,
                    answer=_APPROVAL_LOST_ANSWER,
                    dataframe=None,
                    status="rejected",
                    checkpoint_thread_id=None,
                )
                content.save_message(owner.id, _stored_message(record))
            kept_messages.add(record.id)
            self._messages[record.id] = record
        for stored_export in snapshot.exports:
            if stored_export.message_id not in kept_messages:
                continue
            self._exports[stored_export.id] = ExportRecord(
                id=stored_export.id,
                message_id=stored_export.message_id,
                workspace_id=owner.id,
                tenant_id=stored_export.tenant_id,
                format=stored_export.format,
                filename=stored_export.filename,
                media_type=stored_export.media_type,
                payload=stored_export.payload,
                created_at=stored_export.created_at,
            )
        return dropped

    def _workspace_path(self, tenant_id: str, workspace_id: str) -> Path:
        target = (self.storage_root / tenant_id / workspace_id).resolve()
        if not target.is_relative_to(self.storage_root):
            raise ValueError("Refusing to use storage outside the API data directory.")
        target.mkdir(parents=True, exist_ok=True)
        return target

    def _upload_path(self, tenant_id: str, workspace_id: str, upload_id: str) -> Path | None:
        """Where an upload payload lives, or None if the identifiers would escape the root."""
        if (
            _TENANT_DIR.fullmatch(tenant_id) is None
            or _WORKSPACE_DIR.fullmatch(workspace_id) is None
            or _UPLOAD_ID.fullmatch(upload_id) is None
        ):
            return None
        target = self.storage_root / tenant_id / workspace_id / "uploads" / f"{upload_id}.bin"
        return target if target.resolve().is_relative_to(self.storage_root) else None

    def has_quarantined_metadata(self) -> bool:
        """Whether a metadata database set aside by this or an earlier start is still on disk.

        Its workspaces look like orphans but may be recoverable. The directory is checked even when
        durable metadata is now off. If it cannot be listed, assume it holds such a database.
        """
        directory = (
            self._store.path.parent if self._store is not None else self.storage_root / ".metadata"
        )
        try:
            return any(".corrupt-" in entry.name for entry in directory.iterdir())
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def sweep_orphaned_storage(self) -> OrphanSweepResult:
        """Delete workspace directories that no in-memory record owns.

        Resource metadata is process-local, so after a restart every directory
        under the storage root is unreachable by any user. Only run this when a
        single API process owns the storage root; it is opt-in for that reason.
        Symlinks and unexpectedly named entries are never followed or removed.
        Nothing is removed while a quarantined metadata database exists.
        """
        removed: list[tuple[str, str]] = []
        failed = 0
        with self._lock:
            if not self.storage_root.is_dir() or self.has_quarantined_metadata():
                return OrphanSweepResult((), 0)
            known = {(record.tenant_id, record.id) for record in self._workspaces.values()}
            for tenant_dir in sorted(self.storage_root.iterdir()):
                if (
                    tenant_dir.is_symlink()
                    or not tenant_dir.is_dir()
                    or _TENANT_DIR.fullmatch(tenant_dir.name) is None
                ):
                    continue
                for workspace_dir in sorted(tenant_dir.iterdir()):
                    if (
                        workspace_dir.is_symlink()
                        or not workspace_dir.is_dir()
                        or _WORKSPACE_DIR.fullmatch(workspace_dir.name) is None
                        or (tenant_dir.name, workspace_dir.name) in known
                        or workspace_dir.resolve().parent != tenant_dir.resolve()
                    ):
                        continue
                    try:
                        shutil.rmtree(workspace_dir)
                    except OSError:
                        failed += 1
                        continue
                    removed.append((tenant_dir.name, workspace_dir.name))
        return OrphanSweepResult(tuple(removed), failed)

    def create_workspace(
        self,
        tenant_id: str,
        authentication_mode: str,
        idempotency_key: str | None,
        *,
        gemini_configured: bool = False,
        data_recipients: tuple[str, ...] = (),
        local_only_mode: bool = False,
    ) -> WorkspaceRecord:
        with self._lock:
            self._purge_expired_unlocked()
            creation_key = key_hash(idempotency_key) if idempotency_key is not None else None
            if creation_key is not None:
                existing_id = self._workspace_creation_keys.get((tenant_id, creation_key))
                if existing_id is not None:
                    existing = self._workspaces.get(existing_id)
                    if existing is not None and existing.expires_at > _now():
                        return self._touch_workspace_unlocked(existing)
            workspace = WorkspaceRecord(
                id=_resource_id("ws"),
                tenant_id=tenant_id,
                authentication_mode=authentication_mode,
                expires_at=_now() + timedelta(hours=self.retention_hours),
                gemini_configured=gemini_configured,
                data_recipients=data_recipients,
                local_only_mode=local_only_mode,
                consent_notice_version=None,
                consent_accepted_at=None,
                created_at=_now(),
            )
            if self._store is not None:
                self._store.save_workspace(_stored_workspace(workspace))
                if creation_key is not None:
                    self._store.save_creation_key(tenant_id, creation_key, workspace.id)
                self._persisted_expiry[workspace.id] = workspace.expires_at
            self._workspaces[workspace.id] = workspace
            if creation_key is not None:
                self._workspace_creation_keys[(tenant_id, creation_key)] = workspace.id
            self._notify("created", workspace, "requested")
            return workspace

    def get_workspace(self, workspace_id: str, tenant_id: str) -> WorkspaceRecord:
        with self._lock:
            return self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")

    def workspace_for_dispatch(
        self, workspace_id: str, tenant_id: str, collection_id: str | None
    ) -> WorkspaceRecord:
        """Read current authority without extending retention or hydrating deleted resources."""
        with self._lock:
            workspace = self._workspaces.get(workspace_id)
            if (
                workspace is None
                or workspace.tenant_id != tenant_id
                or workspace.expires_at <= _now()
            ):
                raise ResourceNotFoundError("Workspace")
            if collection_id is not None:
                collection = self._document_collections.get(collection_id)
                if (
                    collection is None
                    or collection.workspace_id != workspace_id
                    or collection.tenant_id != tenant_id
                ):
                    raise ResourceNotFoundError("Document collection")
            return workspace

    def workspace_for_investigation(
        self, scope: InvestigationScope, *, conversation_id: str, message_id: str
    ) -> WorkspaceRecord:
        """Resolve a restored investigation's current ownership without extending retention."""
        with self._lock:
            owner = scope.tenant_id, scope.workspace_id
            self.workspace_for_dispatch(scope.workspace_id, scope.tenant_id, None)
            self._hydrate_workspace_unlocked(scope.workspace_id)
            workspace = self.workspace_for_dispatch(
                scope.workspace_id, scope.tenant_id, scope.document_collection_id
            )
            conversation = self._conversations.get(conversation_id)
            message = self._messages.get(message_id)
            if (
                conversation is None
                or (conversation.tenant_id, conversation.workspace_id) != owner
                or (conversation.dataset_id, conversation.document_collection_id)
                != (scope.dataset_id, scope.document_collection_id)
                or message is None
                or (message.tenant_id, message.workspace_id) != owner
                or message.conversation_id != conversation_id
                or message_id not in conversation.message_ids
                or message.route != "investigation"
            ):
                raise ResourceNotFoundError("Investigation source")
            if scope.dataset_id is not None:
                dataset = self._datasets.get(scope.dataset_id)
                if (
                    dataset is None
                    or (dataset.tenant_id, dataset.workspace_id) != owner
                    or not dataset.mapping_confirmed
                ):
                    raise ResourceNotFoundError("Dataset")
            if scope.document_collection_id is not None:
                collection = self._document_collections[scope.document_collection_id]
                if collection.status != "ready" or collection.retriever is None:
                    raise ResourceNotFoundError("Document collection")
            return workspace

    def persist_workspace_expiry(self, workspace_id: str, tenant_id: str) -> datetime:
        """Record the effective retention before publishing a durable approval deadline."""
        with self._lock:
            workspace = self.workspace_for_dispatch(workspace_id, tenant_id, None)
            expires_at = workspace.expires_at
            if self._store is not None and self._persisted_expiry.get(workspace_id) != expires_at:
                self._store.update_expiry(workspace_id, expires_at)
                self._persisted_expiry[workspace_id] = expires_at
            return expires_at

    @contextmanager
    def document_change(self, workspace_id: str) -> Iterator[None]:
        """Mark a replacement of the workspace's document index, from before its first write
        until its collection record is registered (#262).

        A question that retrieved before a re-upload, or a SQL approval resumed with criteria
        retrieved by an earlier request, could otherwise dispatch superseded evidence while the old
        collection is still registered (pgvector has no index generation at all). Every begin
        and end advances the version; it reads ``None`` meanwhile.
        """
        with self._lock:
            version, active = self._document_changes.get(workspace_id, (0, 0))
            self._document_changes[workspace_id] = (version + 1, active + 1)
        try:
            yield
        finally:
            with self._lock:
                version, active = self._document_changes[workspace_id]
                self._document_changes[workspace_id] = (version + 1, active - 1)

    def document_version(self, workspace_id: str) -> int | None:
        """The workspace's document-change version, or ``None`` while a replacement runs."""
        with self._lock:
            version, active = self._document_changes.get(workspace_id, (0, 0))
            return None if active else version

    def list_workspaces(self, tenant_id: str) -> list[WorkspaceRecord]:
        """The caller's unexpired workspaces, newest first.

        Listing is read-only: unlike a lookup it does not extend retention, so merely
        discovering a workspace cannot keep it alive.
        """
        with self._lock:
            self._purge_expired_unlocked()
            owned = [
                workspace
                for workspace in self._workspaces.values()
                if workspace.tenant_id == tenant_id
            ]
            return sorted(owned, key=lambda item: (item.created_at, item.id), reverse=True)

    def workspace_overview(self, workspace_id: str, tenant_id: str) -> WorkspaceOverview:
        """Latest dataset, analysis, document collection, and conversation of one workspace."""
        with self._lock:
            workspace = self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            self._hydrate_workspace_unlocked(workspace_id)

            def latest[RecordT: _Stamped](records: dict[str, RecordT]) -> RecordT | None:
                matches = [
                    record
                    for record in records.values()
                    if record.workspace_id == workspace_id and record.tenant_id == tenant_id
                ]
                return max(matches, key=lambda item: (item.created_at, item.id), default=None)

            dataset = latest(self._datasets)
            analysis = (
                self.latest_analysis_for_dataset(dataset.id, tenant_id)
                if dataset is not None
                else None
            )
            return WorkspaceOverview(
                workspace=workspace,
                dataset=dataset,
                analysis=analysis,
                document_collection=latest(self._document_collections),
                conversation=latest(self._conversations),
            )

    def set_consent(
        self,
        workspace_id: str,
        tenant_id: str,
        notice_version: str,
        recipients: tuple[str, ...] = (),
    ) -> WorkspaceRecord:
        with self._lock:
            workspace = self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            updated = replace(
                workspace,
                consent_notice_version=notice_version,
                consent_accepted_at=_now(),
                consent_recipients=recipients,
                consent_withdrawn_at=None,
            )
            if self._store is not None:
                self._store.save_workspace(_stored_workspace(updated))
            self._workspaces[workspace_id] = updated
            return self._touch_workspace_unlocked(updated)

    def withdraw_consent(
        self, workspace_id: str, tenant_id: str
    ) -> tuple[WorkspaceRecord, WorkspaceRecord | None]:
        """Clear the workspace's consent, returning the new record and what it replaced.

        Idempotent: a repeated withdrawal, or one with nothing on record, changes nothing, keeps
        any earlier ``consent_withdrawn_at``, and returns ``None`` as the replaced record.
        """
        with self._lock:
            workspace = self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            if (
                workspace.consent_accepted_at is None
                and workspace.consent_notice_version is None
                and not workspace.consent_recipients
            ):
                return workspace, None
            updated = replace(
                workspace,
                consent_notice_version=None,
                consent_accepted_at=None,
                consent_recipients=(),
                consent_withdrawn_at=workspace.consent_withdrawn_at or _now(),
            )
            if self._store is not None:
                self._store.save_workspace(_stored_workspace(updated))
            self._workspaces[workspace_id] = updated
            return self._touch_workspace_unlocked(updated), workspace

    def workspace_dir(self, workspace_id: str, tenant_id: str) -> Path:
        workspace = self.get_workspace(workspace_id, tenant_id)
        return self._workspace_path(workspace.tenant_id, workspace.id)

    def create_upload(
        self,
        workspace_id: str,
        tenant_id: str,
        filename: str,
        content_type: str | None,
        payload: bytes,
    ) -> TabularUploadRecord:
        with self._lock:
            self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            upload = TabularUploadRecord(
                id=_resource_id("upl"),
                workspace_id=workspace_id,
                tenant_id=tenant_id,
                filename=filename,
                content_type=content_type,
                payload=payload,
                created_at=_now(),
            )
            if self._store is not None:
                path = self._upload_path(tenant_id, workspace_id, upload.id)
                if path is None:
                    raise ValueError("Refusing to use storage outside the API data directory.")
                digest = write_payload_atomically(path, payload)
                try:
                    self._store.save_upload(
                        StoredUpload(
                            id=upload.id,
                            workspace_id=workspace_id,
                            tenant_id=tenant_id,
                            filename=filename,
                            content_type=content_type,
                            size_bytes=len(payload),
                            sha256=digest,
                            created_at=upload.created_at,
                        )
                    )
                except Exception:
                    path.unlink(missing_ok=True)
                    raise
            self._uploads[upload.id] = upload
            return upload

    def get_upload(self, upload_id: str, tenant_id: str) -> TabularUploadRecord:
        with self._lock:
            self._owned(self._uploads, upload_id, tenant_id, "Tabular upload")
            return self._upload_with_payload_unlocked(upload_id)

    def _upload_with_payload_unlocked(self, upload_id: str) -> TabularUploadRecord:
        """An upload with its payload; a recovered one is read back and digest-checked."""
        upload = self._uploads.get(upload_id)
        if upload is None:
            raise ResourceNotFoundError("Tabular upload")
        stored = self._lazy_uploads.get(upload_id)
        if stored is None:
            return upload
        path = self._upload_path(stored.tenant_id, stored.workspace_id, stored.id)
        if path is None or not path.is_file() or file_sha256(path) != stored.sha256:
            self._drop_upload_unlocked(upload_id)
            raise ResourceNotFoundError("Tabular upload")
        return replace(upload, payload=path.read_bytes())

    def _drop_upload_unlocked(self, upload_id: str) -> None:
        """Forget an upload whose payload is missing or fails its checksum (partial state)."""
        stored = self._lazy_uploads.pop(upload_id, None)
        self._uploads.pop(upload_id, None)
        if self._store is not None:
            self._store.delete_upload(upload_id)
        if stored is not None:
            path = self._upload_path(stored.tenant_id, stored.workspace_id, stored.id)
            if path is not None:
                path.unlink(missing_ok=True)

    def create_dataset(
        self,
        upload: TabularUploadRecord,
        table: LoadedTable,
        profile: DataProfile,
        schema_mapping: SchemaMapping,
        recommended_anomaly_features: tuple[str, ...],
        requested_sheet: str | int = 0,
    ) -> DatasetRecord:
        with self._lock:
            self._owned(self._uploads, upload.id, upload.tenant_id, "Tabular upload")
            dataset = DatasetRecord(
                id=_resource_id("ds"),
                workspace_id=upload.workspace_id,
                upload_id=upload.id,
                tenant_id=upload.tenant_id,
                table=table,
                profile=profile,
                schema_mapping=schema_mapping,
                recommended_anomaly_features=recommended_anomaly_features,
                mapping_confirmed=False,
                mapping_version=0,
                stored_table=None,
                created_at=_now(),
            )
            if self._store is not None:
                self._store.save_dataset(_stored_dataset(dataset, requested_sheet))
                self._requested_sheets[dataset.id] = requested_sheet
            self._datasets[dataset.id] = dataset
            return dataset

    def get_dataset(
        self, dataset_id: str, tenant_id: str, *, touch_workspace: bool = True
    ) -> DatasetRecord:
        with self._lock:
            return self._owned(
                self._datasets, dataset_id, tenant_id, "Dataset", touch_workspace=touch_workspace
            )

    def confirm_dataset_mapping(
        self,
        dataset_id: str,
        tenant_id: str,
        schema_mapping: SchemaMapping,
        recommended_anomaly_features: tuple[str, ...],
        stored_table: StoredTable,
    ) -> DatasetRecord:
        with self._lock:
            dataset = self._owned(self._datasets, dataset_id, tenant_id, "Dataset")
            updated = replace(
                dataset,
                schema_mapping=schema_mapping,
                recommended_anomaly_features=recommended_anomaly_features,
                mapping_confirmed=True,
                mapping_version=dataset.mapping_version + 1,
                stored_table=stored_table,
            )
            if self._store is not None:
                self._store.save_dataset(
                    _stored_dataset(updated, self._requested_sheets.get(dataset_id, 0))
                )
            self._datasets[dataset_id] = updated
            return updated

    def create_analysis(
        self,
        dataset: DatasetRecord,
        anomaly_contamination: float,
        bundle: AnalysisBundle,
        memory: SessionMemory,
        anomaly_features: tuple[str, ...] = (),
    ) -> AnalysisRecord:
        with self._lock:
            current = self._owned(self._datasets, dataset.id, dataset.tenant_id, "Dataset")
            analysis = AnalysisRecord(
                id=_resource_id("an"),
                workspace_id=current.workspace_id,
                dataset_id=current.id,
                tenant_id=current.tenant_id,
                dataset_mapping_version=current.mapping_version,
                anomaly_contamination=anomaly_contamination,
                bundle=bundle,
                memory=memory,
                created_at=_now(),
            )
            if self._store is not None:
                self._store.save_analysis(
                    StoredAnalysis(
                        id=analysis.id,
                        workspace_id=analysis.workspace_id,
                        tenant_id=analysis.tenant_id,
                        dataset_id=analysis.dataset_id,
                        mapping_version=analysis.dataset_mapping_version,
                        schema_mapping=_mapping_to_json(current.schema_mapping),
                        anomaly_contamination=anomaly_contamination,
                        anomaly_features=anomaly_features,
                        created_at=analysis.created_at,
                    )
                )
            self._analyses[analysis.id] = analysis
            return analysis

    def get_analysis(self, analysis_id: str, tenant_id: str) -> AnalysisRecord:
        with self._lock:
            return self._owned(self._analyses, analysis_id, tenant_id, "Analysis")

    def latest_analysis_for_dataset(
        self,
        dataset_id: str,
        tenant_id: str,
    ) -> AnalysisRecord | None:
        with self._lock:
            self._owned(self._datasets, dataset_id, tenant_id, "Dataset")
            matches = [
                record
                for record in self._analyses.values()
                if record.dataset_id == dataset_id and record.tenant_id == tenant_id
            ]
            return max(matches, key=lambda record: record.created_at) if matches else None

    @contextmanager
    def sqlite_index_build(
        self, workspace_id: str, tenant_id: str
    ) -> Iterator[Callable[[Callable[[], DocumentIndexStore]], DocumentIndexStore]]:
        """Own a pending SQLite handle until the collection takes ownership.

        Serialize open with cleanup, never PDF extraction or provider calls. Two builds
        must not race to publish different metadata for the same SQLite file.
        """
        build = _IndexBuild()
        with self._lock:
            self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            if workspace_id in self._index_builds:
                raise ResourceConflictError(
                    "index_in_progress", "Document indexing is in progress."
                )
            self._index_builds[workspace_id] = build

        def register(open_store: Callable[[], DocumentIndexStore]) -> DocumentIndexStore:
            with self._lock:
                self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
                if self._index_builds.get(workspace_id) is not build:
                    raise ResourceNotFoundError("Document collection")
                build.store = open_store()
                return build.store

        try:
            yield register
        except BaseException as exc:
            with self._lock:
                if build.store is not None:
                    build.store.close()
                if (
                    isinstance(exc, RuntimeError)
                    and self._index_builds.get(workspace_id) is not build
                ):
                    raise ResourceNotFoundError("Document collection") from exc
            raise
        finally:
            with self._lock:
                if self._index_builds.get(workspace_id) is build:
                    del self._index_builds[workspace_id]

    def _cancel_build_unlocked(self, workspace_id: str) -> None:
        build = self._index_builds.pop(workspace_id, None)
        if build is not None and build.store is not None:
            build.store.close()

    def create_document_collection(
        self,
        *,
        workspace_id: str,
        tenant_id: str,
        filenames: tuple[str, ...],
        document_hashes: tuple[str, ...],
        page_count: int,
        chunk_count: int,
        retriever: DocumentRetriever,
        index_backend: str = "sqlite",
    ) -> DocumentCollectionRecord:
        with self._lock:
            self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            self._hydrate_workspace_unlocked(workspace_id)
            if index_backend == "sqlite":
                # Cleanup can run after the worker finishes but before this lock is taken.
                build = self._index_builds.get(workspace_id)
                if build is None or build.store is not retriever.store:
                    raise ResourceNotFoundError("Document collection")
            previous_ids = [
                key
                for key, existing in self._document_collections.items()
                if existing.workspace_id == workspace_id
            ]
            for previous_id in previous_ids:
                previous = self._document_collections.pop(previous_id).retriever
                if previous is not None:
                    previous.close()
            record = DocumentCollectionRecord(
                id=_resource_id("docs"),
                workspace_id=workspace_id,
                tenant_id=tenant_id,
                filenames=filenames,
                document_hashes=document_hashes,
                page_count=page_count,
                chunk_count=chunk_count,
                retriever=retriever,
                created_at=_now(),
                index_backend=index_backend,
            )
            if self._store is not None:
                self._store.replace_document_collection(
                    StoredDocumentCollection(
                        id=record.id,
                        workspace_id=workspace_id,
                        tenant_id=tenant_id,
                        filenames=filenames,
                        document_hashes=document_hashes,
                        page_count=page_count,
                        chunk_count=chunk_count,
                        index_backend=index_backend,
                        created_at=record.created_at,
                    )
                )
            self._document_collections[record.id] = record
            if index_backend == "sqlite":
                # Contract section 11: the next successful upload, after its new index has
                # committed, removes a legacy Chroma directory. It is never opened.
                self._remove_index_directory(
                    self._workspace_path(tenant_id, workspace_id), CHROMA_DIRECTORY
                )
            return record

    @staticmethod
    def _remove_index_directory(workspace_dir: Path, name: str) -> None:
        """Delete one index directory by name, without opening anything in it.

        ``name`` is a fixed constant (``docindex`` or ``vectorstore``), never request input. A link
        that leaves the workspace is not followed. A failure is logged as a type name only and
        leaves the directory for the workspace deletion or expiry paths.
        """
        target = workspace_dir / name
        try:
            resolved = target.resolve()
        except OSError:
            return
        if target.is_symlink() or resolved.parent != workspace_dir.resolve():
            LOGGER.warning("index directory removal refused: outside its workspace")
            return
        if not resolved.is_dir():
            return
        try:
            shutil.rmtree(resolved)
        except OSError as exc:
            LOGGER.warning("index directory removal deferred: %s", type(exc).__name__)

    def get_document_collection(
        self,
        collection_id: str,
        tenant_id: str,
    ) -> DocumentCollectionRecord:
        with self._lock:
            return self._owned(
                self._document_collections,
                collection_id,
                tenant_id,
                "Document collection",
            )

    def delete_document_collection(
        self,
        collection_id: str,
        tenant_id: str,
        *,
        purge_cache: Callable[[str, str], None] | None = None,
    ) -> DocumentCollectionRecord:
        """Remove a collection, its stored record, and its index data (UI-5, #153).

        A foreign, unknown, or already deleted ID is the usual 404. The index is cleared before the
        record is forgotten, so a failure leaves the collection listed rather than orphaning data.
        """
        with self._lock:
            record = self._owned(
                self._document_collections,
                collection_id,
                tenant_id,
                "Document collection",
            )
            self._cancel_build_unlocked(record.workspace_id)
            workspace_dir = self._workspace_path(record.tenant_id, record.workspace_id)
            if record.retriever is None:
                # A collection that could not be recovered is never opened, not even to delete it
                # (contract section 11). Its directory is removed by name: Chroma's for a legacy
                # collection, the kept sqlite file for one that failed closed.
                self._remove_index_directory(
                    workspace_dir,
                    CHROMA_DIRECTORY if record.status == "requires_reupload" else SQLITE_DIRECTORY,
                )
            elif record.index_backend == "sqlite":
                # SEC-2 S4 (contract section 6): retirement first. Once it returns no store object
                # in any process answers from the file, which is then removed.
                record.retriever.retire()
                record.retriever.close()
                self._remove_index_directory(workspace_dir, SQLITE_DIRECTORY)
            else:
                record.retriever.clear()
                record.retriever.close()
            self._document_collections.pop(collection_id, None)
            if self._store is not None:
                self._store.delete_document_collection(collection_id)
            if purge_cache is not None:
                purge_cache(tenant_id, record.workspace_id)
            return record

    def latest_document_collection_for_workspace(
        self,
        workspace_id: str,
        tenant_id: str,
    ) -> DocumentCollectionRecord | None:
        with self._lock:
            self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            self._hydrate_workspace_unlocked(workspace_id)
            matches = [
                record
                for record in self._document_collections.values()
                if record.workspace_id == workspace_id and record.tenant_id == tenant_id
            ]
            return max(matches, key=lambda record: record.created_at) if matches else None

    def create_conversation(
        self,
        *,
        workspace_id: str,
        tenant_id: str,
        dataset_id: str | None,
        document_collection_id: str | None,
    ) -> ConversationRecord:
        with self._lock:
            self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            memory = None
            if dataset_id is not None:
                dataset = self._owned(self._datasets, dataset_id, tenant_id, "Dataset")
                if dataset.workspace_id != workspace_id:
                    raise ResourceNotFoundError("Dataset")
                latest = self.latest_analysis_for_dataset(dataset_id, tenant_id)
                memory = copy.deepcopy(latest.memory) if latest is not None else None
            if document_collection_id is not None:
                documents = self._owned(
                    self._document_collections,
                    document_collection_id,
                    tenant_id,
                    "Document collection",
                )
                if documents.workspace_id != workspace_id:
                    raise ResourceNotFoundError("Document collection")
                if memory is not None:
                    memory.document_summary = [
                        f"Indexed documents: {len(documents.filenames)}",
                        f"Document chunks: {documents.chunk_count}",
                        "Files: " + ", ".join(documents.filenames),
                    ]
            if dataset_id is None and document_collection_id is None and memory is None:
                raise ValueError("A conversation requires a dataset or document collection.")
            record = ConversationRecord(
                id=_resource_id("conv"),
                workspace_id=workspace_id,
                tenant_id=tenant_id,
                dataset_id=dataset_id,
                document_collection_id=document_collection_id,
                memory=memory,
                message_ids=(),
                created_at=_now(),
            )
            if self._content is not None:
                self._content.save_conversation(workspace_id, _stored_conversation(record))
            self._conversations[record.id] = record
            return record

    def get_conversation(self, conversation_id: str, tenant_id: str) -> ConversationRecord:
        with self._lock:
            return self._owned(
                self._conversations,
                conversation_id,
                tenant_id,
                "Conversation",
            )

    def add_message(
        self,
        *,
        message_id: str | None = None,
        conversation_id: str,
        tenant_id: str,
        question: str,
        answer: str,
        route: str,
        sql: str | None,
        dataframe: pd.DataFrame | None,
        sources: tuple[str, ...],
        memory: SessionMemory | None,
        max_messages: int,
        max_dataframes: int,
        request_id: str = "unknown",
        diagnostics: AnswerDiagnostics | None = None,
        status: str = "complete",
        checkpoint_thread_id: str | None = None,
    ) -> MessageRecord:
        with self._lock:
            conversation = self._owned(
                self._conversations,
                conversation_id,
                tenant_id,
                "Conversation",
            )
            message = MessageRecord(
                id=message_id or _resource_id("msg"),
                conversation_id=conversation.id,
                workspace_id=conversation.workspace_id,
                tenant_id=tenant_id,
                question=question,
                answer=answer,
                route=route,
                sql=sql,
                dataframe=dataframe.copy() if dataframe is not None else None,
                sources=sources,
                created_at=_now(),
                request_id=request_id,
                diagnostics=diagnostics or AnswerDiagnostics(),
                status=status,
                checkpoint_thread_id=checkpoint_thread_id,
            )
            if self._content is not None:
                self._content.save_message(conversation.workspace_id, _stored_message(message))
            self._messages[message.id] = message
            all_message_ids = (*conversation.message_ids, message.id)
            message_ids = all_message_ids[-max_messages:]
            dropped_message_ids = set(all_message_ids) - set(message_ids)
            if self._content is not None:
                self._content.delete_messages(
                    tenant_id, conversation.workspace_id, sorted(dropped_message_ids)
                )
            for dropped_id in dropped_message_ids:
                self._messages.pop(dropped_id, None)
                for export_id in [
                    export_id
                    for export_id, export in self._exports.items()
                    if export.message_id == dropped_id
                ]:
                    self._exports.pop(export_id, None)
            dataframe_message_ids = [
                message_id
                for message_id in message_ids
                if self._messages[message_id].dataframe is not None
            ]
            retained_with_frames = (
                set(dataframe_message_ids[-max_dataframes:]) if max_dataframes else set()
            )
            for message_id in message_ids:
                existing = self._messages[message_id]
                if existing.dataframe is not None and message_id not in retained_with_frames:
                    cleared = replace(existing, dataframe=None)
                    self._messages[message_id] = cleared
                    if self._content is not None:
                        self._content.save_message(
                            conversation.workspace_id, _stored_message(cleared)
                        )
            updated = replace(
                conversation,
                memory=memory,
                message_ids=tuple(message_ids),
            )
            if self._content is not None:
                self._content.update_conversation(
                    tenant_id,
                    conversation.workspace_id,
                    conversation.id,
                    memory,
                    updated.message_ids,
                )
            self._conversations[conversation.id] = updated
            return message

    def resolve_message(
        self,
        *,
        message_id: str,
        tenant_id: str,
        answer: str,
        route: str,
        sql: str | None,
        dataframe: pd.DataFrame | None,
        sources: tuple[str, ...],
        diagnostics: AnswerDiagnostics,
        status: str,
        memory: SessionMemory | None,
    ) -> MessageRecord:
        """Replace a pending message after a tenant-checked approval decision."""
        with self._lock:
            message = self._owned(self._messages, message_id, tenant_id, "Message")
            if message.status != "pending_approval":
                raise ValueError("This message no longer has a pending approval.")
            updated = replace(
                message,
                answer=answer,
                route=route,
                sql=sql,
                dataframe=dataframe.copy() if dataframe is not None else None,
                sources=sources,
                diagnostics=diagnostics,
                status=status,
                checkpoint_thread_id=(
                    message.checkpoint_thread_id if status == "pending_approval" else None
                ),
            )
            conversation = self._owned(
                self._conversations,
                message.conversation_id,
                tenant_id,
                "Conversation",
            )
            if self._content is not None:
                self._content.save_message(message.workspace_id, _stored_message(updated))
                self._content.update_conversation(
                    tenant_id,
                    conversation.workspace_id,
                    conversation.id,
                    memory,
                    conversation.message_ids,
                )
            self._messages[message.id] = updated
            self._conversations[conversation.id] = replace(conversation, memory=memory)
            return updated

    def list_messages(self, conversation_id: str, tenant_id: str) -> list[MessageRecord]:
        conversation = self.get_conversation(conversation_id, tenant_id)
        with self._lock:
            return [self._messages[message_id] for message_id in conversation.message_ids]

    def list_messages_page(
        self,
        conversation_id: str,
        tenant_id: str,
        *,
        limit: int,
        after: tuple[datetime, str] | None = None,
    ) -> tuple[list[MessageRecord], bool]:
        """Return a stable page of retained messages plus a next-page flag."""
        if limit < 1:
            raise ValueError("limit must be positive.")
        conversation = self.get_conversation(conversation_id, tenant_id)
        with self._lock:
            records = [self._messages[message_id] for message_id in conversation.message_ids]
            records.sort(key=lambda record: (record.created_at, record.id))
            if after is not None:
                records = [record for record in records if (record.created_at, record.id) > after]
            page = records[: limit + 1]
            return page[:limit], len(page) > limit

    def get_message(self, message_id: str, tenant_id: str) -> MessageRecord:
        with self._lock:
            return self._owned(self._messages, message_id, tenant_id, "Message")

    def create_report(
        self,
        *,
        analysis: AnalysisRecord,
        tenant_id: str,
        include_charts: bool,
    ) -> ReportRecord:
        with self._lock:
            self._owned(self._analyses, analysis.id, tenant_id, "Analysis")
            record = ReportRecord(
                id=_resource_id("report"),
                analysis_id=analysis.id,
                workspace_id=analysis.workspace_id,
                tenant_id=tenant_id,
                report=analysis.bundle.business_report,
                chart_specs=tuple(analysis.bundle.chart_specs),
                include_charts=include_charts,
                created_at=_now(),
            )
            if self._store is not None:
                self._store.save_report(
                    StoredReport(
                        id=record.id,
                        workspace_id=record.workspace_id,
                        tenant_id=record.tenant_id,
                        analysis_id=record.analysis_id,
                        include_charts=include_charts,
                        created_at=record.created_at,
                    )
                )
            self._reports[record.id] = record
            return record

    def get_report(self, report_id: str, tenant_id: str) -> ReportRecord:
        with self._lock:
            return self._owned(self._reports, report_id, tenant_id, "Report")

    def create_export(
        self,
        *,
        message: MessageRecord,
        tenant_id: str,
        format: str,
        filename: str,
        media_type: str,
        payload: bytes,
    ) -> ExportRecord:
        with self._lock:
            self._owned(self._messages, message.id, tenant_id, "Message")
            record = ExportRecord(
                id=_resource_id("export"),
                message_id=message.id,
                workspace_id=message.workspace_id,
                tenant_id=tenant_id,
                format=format,
                filename=filename,
                media_type=media_type,
                payload=payload,
                created_at=_now(),
            )
            if self._content is not None:
                self._content.save_export(message.workspace_id, _stored_export(record))
            self._exports[record.id] = record
            return record

    def get_export(self, export_id: str, tenant_id: str) -> ExportRecord:
        with self._lock:
            return self._owned(self._exports, export_id, tenant_id, "Export")

    def workspace_snapshot(self, workspace_id: str, tenant_id: str) -> WorkspaceSnapshot:
        """Everything the workspace holds for its owner, for a data export.

        Recovered resources are rebuilt first, and each upload is returned with its (verified)
        payload. Nothing here is visible to another tenant.
        """
        with self._lock:
            workspace = self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            self._hydrate_workspace_unlocked(workspace_id)
            uploads: list[TabularUploadRecord] = []
            for upload_id, record in list(self._uploads.items()):
                if record.workspace_id != workspace_id or record.tenant_id != tenant_id:
                    continue
                try:
                    uploads.append(self._upload_with_payload_unlocked(upload_id))
                except ResourceNotFoundError:
                    continue  # a corrupt upload was dropped; it is not exported

            def owned[RecordT](records: dict[str, RecordT]) -> tuple[RecordT, ...]:
                return tuple(
                    record
                    for record in records.values()
                    if getattr(record, "workspace_id", None) == workspace_id
                    and getattr(record, "tenant_id", None) == tenant_id
                )

            conversations = owned(self._conversations)
            messages = sorted(owned(self._messages), key=lambda item: (item.created_at, item.id))
            return WorkspaceSnapshot(
                workspace=workspace,
                uploads=tuple(uploads),
                conversations=conversations,
                messages=tuple(messages),
                reports=owned(self._reports),
                exports=owned(self._exports),
                document_collections=owned(self._document_collections),
                datasets=owned(self._datasets),
            )

    def delete_workspace(self, workspace_id: str, tenant_id: str) -> None:
        with self._lock:
            workspace = self._owned(self._workspaces, workspace_id, tenant_id, "Workspace")
            self._delete_workspace_unlocked(workspace, "user_requested")

    def purge_expired(self) -> int:
        """Delete every expired workspace now; returns how many were removed.

        Expiry is otherwise lazy (checked when a resource is touched), so this
        gives retention a deterministic trigger and each removal an audit event.
        """
        with self._lock:
            return self._purge_expired_unlocked()

    def _purge_expired_unlocked(self) -> int:
        expired = [
            workspace for workspace in self._workspaces.values() if workspace.expires_at <= _now()
        ]
        for workspace in expired:
            self._delete_workspace_unlocked(workspace, "retention_expired")
        return len(expired)

    def _notify(self, event: str, workspace: WorkspaceRecord, reason: str) -> None:
        listener = self.lifecycle_listener
        if listener is not None:
            listener(event, workspace, reason)

    def _touch_workspace_unlocked(self, workspace: WorkspaceRecord) -> WorkspaceRecord:
        updated = replace(
            workspace,
            expires_at=_now() + timedelta(hours=self.retention_hours),
        )
        self._workspaces[workspace.id] = updated
        if self._store is not None:
            persisted = self._persisted_expiry.get(workspace.id)
            if persisted is None or updated.expires_at - persisted >= _EXPIRY_PERSIST_INTERVAL:
                self._store.update_expiry(workspace.id, updated.expires_at)
                self._persisted_expiry[workspace.id] = updated.expires_at
        return updated

    def _delete_workspace_unlocked(
        self,
        workspace: WorkspaceRecord,
        reason: str = "retention_expired",
    ) -> None:
        self._cancel_build_unlocked(workspace.id)
        collection_ids = [
            key
            for key, record in self._document_collections.items()
            if record.workspace_id == workspace.id
        ]
        for collection_id in collection_ids:
            retriever = self._document_collections.pop(collection_id).retriever
            if retriever is None:
                continue  # never opened; removed with the workspace directory below
            # Retirement first (sqlite backend, ADR 0027): once it returns, no store object in any
            # process answers from the index, even where the OS keeps a removed file open.
            retriever.retire()
            retriever.purge()  # a database-backed index is not removed with the workspace directory
            retriever.close()

        for records in (
            self._uploads,
            self._datasets,
            self._analyses,
            self._conversations,
            self._messages,
            self._reports,
            self._exports,
        ):
            for key in [
                key
                for key, record in records.items()
                if getattr(record, "workspace_id", None) == workspace.id
            ]:
                records.pop(key, None)

        self._workspaces.pop(workspace.id, None)
        self._persisted_expiry.pop(workspace.id, None)
        discarded = self._pending.pop(workspace.id, None)
        if discarded is not None:
            for row_id in (
                *(row.id for row in discarded.datasets),
                *(row.id for row in discarded.analyses),
                *(row.id for row in discarded.reports),
                *(row.id for row in discarded.collections),
                *discarded.content_ids,
            ):
                self._pending_index.pop(row_id, None)
        for dataset_id in [key for key in self._requested_sheets if key not in self._datasets]:
            self._requested_sheets.pop(dataset_id, None)
        for creation_key, value in list(self._workspace_creation_keys.items()):
            if value == workspace.id:
                self._workspace_creation_keys.pop(creation_key)
        for upload_id in [
            key for key, stored in self._lazy_uploads.items() if stored.workspace_id == workspace.id
        ]:
            self._lazy_uploads.pop(upload_id)
        if self._store is not None:
            # Row first: a crash before the directory is removed leaves an orphan directory,
            # which the startup sweep deletes, never a row pointing at missing files.
            self._store.delete_workspace(workspace.id)

        target = (self.storage_root / workspace.tenant_id / workspace.id).resolve()
        if target.is_relative_to(self.storage_root) and target.exists():
            shutil.rmtree(target)
        self._notify("expired" if reason == "retention_expired" else "deleted", workspace, reason)

    def _owned[RecordT](
        self,
        records: dict[str, RecordT],
        resource_id: str,
        tenant_id: str,
        resource_name: str,
        *,
        touch_workspace: bool = True,
    ) -> RecordT:
        pending_workspace = self._pending_index.get(resource_id)
        if pending_workspace is not None:
            owner = self._workspaces.get(pending_workspace)
            if owner is not None and owner.expires_at > _now():
                self._hydrate_workspace_unlocked(pending_workspace)
        record = records.get(resource_id)
        if record is None or getattr(record, "tenant_id", None) != tenant_id:
            raise ResourceNotFoundError(resource_name)
        workspace: WorkspaceRecord
        if isinstance(record, WorkspaceRecord):
            workspace = record
        else:
            workspace_id = getattr(record, "workspace_id", None)
            if not isinstance(workspace_id, str):
                raise ResourceNotFoundError(resource_name)
            resource_workspace = self._workspaces.get(workspace_id)
            if resource_workspace is None or resource_workspace.tenant_id != tenant_id:
                raise ResourceNotFoundError(resource_name)
            workspace = resource_workspace
        if workspace.expires_at <= _now():
            if touch_workspace:
                self._delete_workspace_unlocked(workspace, "retention_expired")
            raise ResourceNotFoundError(resource_name)
        if not touch_workspace:
            return record
        touched = self._touch_workspace_unlocked(workspace)
        if isinstance(record, WorkspaceRecord):
            return cast(RecordT, touched)
        return record
