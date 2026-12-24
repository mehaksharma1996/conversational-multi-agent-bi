"""FastAPI application composition root."""

from __future__ import annotations

import logging
import shutil
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from pathlib import Path
from time import perf_counter

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse

from apps.api.approvals import ApprovalCheckpoints
from apps.api.auth import RequestIdentityProvider, build_identity_provider
from apps.api.auth_routes import router as auth_router
from apps.api.content_store import WorkspaceContentStore
from apps.api.dependencies import get_repository
from apps.api.errors import ApiError, install_exception_handlers
from apps.api.feature_routes import router as feature_router
from apps.api.investigation_evidence_routes import router as investigation_evidence_router
from apps.api.investigation_providers import select_investigation_adapters
from apps.api.investigation_routes import router as investigation_router
from apps.api.investigation_store import RESTORED, InvestigationRecord, InvestigationRecordStore
from apps.api.investigations import InvestigationAdapters, InvestigationRuntime
from apps.api.job_routes import router as job_router
from apps.api.metadata_store import MetadataError, MetadataStore
from apps.api.models import ErrorResponse, HealthResponse
from apps.api.observability import ApiObservability
from apps.api.oidc_login import IdTokenVerifier, OidcLoginService
from apps.api.rate_limit import InMemoryRateLimiter
from apps.api.rehydration import ApiRehydrator
from apps.api.repository import LocalResourceRepository, WorkspaceRecord
from apps.api.routes import router
from apps.api.sessions import InMemorySessionStore
from apps.api.workspace_restore import (
    StorageLock,
    clear_pending_restore,
    installing_marker,
    marker_exists,
    pending_marker,
)
from config.settings import Settings, get_settings
from config.tracing_guard import enforce_local_only_tracing
from packages.analytics import TabularApplicationService
from packages.connectors import AuditSink
from packages.governance import JsonlAuditSink, record_configuration
from packages.jobs import InMemoryJobStore, InProcessJobExecutor, JobEvent, JobExecutorStats
from packages.observability import (
    FanOutTelemetrySink,
    LoggingTelemetrySink,
    MetricsRegistry,
    TelemetrySink,
    TraceManager,
    bind_request_id,
    configure_telemetry_logging,
    new_request_id,
)
from packages.observability.metrics import Labels
from packages.retrieval import DocumentApplicationService
from src.documents.embedding import SentenceTransformerEmbedder, TextEmbedder
from src.documents.embedding_cache import EmbeddingVectorCache
from src.documents.index_selection import index_cache_metric_samples
from src.documents.reranker import Reranker, SentenceTransformerReranker
from src.documents.sqlite_index import configure_vector_cache
from src.llm.base import LLMClient
from src.llm.factory import build_llm_client
from src.orchestration.investigation_telemetry import report_investigation_ended

LOGGER = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    repository: LocalResourceRepository | None = None,
    embedder_factory: Callable[[str], TextEmbedder] | None = None,
    llm_client_factory: Callable[[Settings], LLMClient] | None = None,
    telemetry_sink: TelemetrySink | None = None,
    audit_sink: AuditSink | None = None,
    identity_provider: RequestIdentityProvider | None = None,
    session_store: InMemorySessionStore | None = None,
    login_service: OidcLoginService | None = None,
    rate_limiter: InMemoryRateLimiter | None = None,
    embedding_cache: EmbeddingVectorCache | None = None,
    job_executor: InProcessJobExecutor | None = None,
    trace_manager: TraceManager | None = None,
    reranker: Reranker | None = None,
    investigation_adapters: InvestigationAdapters | None = None,
) -> FastAPI:
    enforce_local_only_tracing()
    active_settings = settings or get_settings()
    active_settings.validate_identity_configuration()
    active_settings.validate_encryption_configuration()
    active_settings.validate_investigation_checkpoint_configuration()
    active_settings.validate_document_index_configuration()
    active_settings.validate_investigation_model_configuration()
    if active_settings.document_index_backend == "sqlite":
        # The process-wide ceiling is fixed at start (contract section 5.1, item 4).
        configure_vector_cache(active_settings.document_index_cache_max_mb)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            _start(app)
        except BaseException:
            app.state.repository.close()
            _release_storage_lock(app)
            raise
        try:
            yield
        finally:
            _stop(app)

    application = FastAPI(
        title="Conversational BI API",
        summary="Versioned local API for conversational business intelligence workflows.",
        version="0.6.0",
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    application.state.settings = active_settings
    application.state.identity_provider = identity_provider or build_identity_provider(
        active_settings
    )
    application.state.session_store = _build_session_store(active_settings, session_store)
    application.state.login_service = _build_login_service(
        active_settings,
        application.state.identity_provider,
        application.state.session_store,
        login_service,
    )
    storage_root = active_settings.app_data_dir / "api"
    application.state.repository = repository or LocalResourceRepository(
        storage_root=storage_root,
        retention_hours=active_settings.session_retention_hours,
        metadata_store=(
            MetadataStore(storage_root.resolve() / ".metadata" / "metadata.db")
            if active_settings.durable_metadata
            else None
        ),
        content_store=(
            WorkspaceContentStore(storage_root.resolve(), active_settings.sqlite_encryption_key)
            if active_settings.durable_metadata
            else None
        ),
    )
    if telemetry_sink is None:
        configure_telemetry_logging()
    # Metrics and traces are derived from the same allowlisted events as the logs. Tracing remains
    # completely disabled unless an endpoint is configured (packages/observability/tracing.py).
    metrics_registry = MetricsRegistry() if active_settings.metrics_enabled else None
    application.state.metrics_registry = metrics_registry
    active_trace_manager = trace_manager
    if active_trace_manager is None and active_settings.otlp_traces_endpoint is not None:
        active_trace_manager = TraceManager.from_otlp_endpoint(active_settings.otlp_traces_endpoint)
    application.state.trace_manager = active_trace_manager
    base_sink = telemetry_sink or LoggingTelemetrySink()
    telemetry_sinks = [base_sink]
    if metrics_registry is not None:
        telemetry_sinks.append(metrics_registry)
    if active_trace_manager is not None:
        telemetry_sinks.append(active_trace_manager.telemetry_sink)
    observability = ApiObservability.create(
        telemetry_sink=(
            FanOutTelemetrySink(telemetry_sinks) if len(telemetry_sinks) > 1 else base_sink
        ),
        audit_sink=audit_sink
        or JsonlAuditSink(
            active_settings.audit_dir, max_segment_bytes=active_settings.audit_max_segment_bytes
        ),
    )
    application.state.observability = observability
    application.state.approval_checkpoints = ApprovalCheckpoints()
    application.state.rate_limiter = rate_limiter or InMemoryRateLimiter(
        observer=lambda tenant_id, operation, limited, remaining: observability.telemetry.emit(
            "rate_limit.decision",
            tenant_id=tenant_id,
            rate_limit_operation=operation,
            rate_limited=limited,
            rate_limit_remaining=remaining,
        )
    )
    application.state.embedding_cache = embedding_cache or EmbeddingVectorCache(
        active_settings.embedding_cache_max_entries
    )
    application.state.job_executor = job_executor or InProcessJobExecutor(
        InMemoryJobStore(), observer=_job_observer(observability)
    )
    if metrics_registry is not None:
        _register_runtime_gauges(
            metrics_registry, application.state.job_executor, active_settings.app_data_dir
        )
        if active_settings.document_index_backend == "sqlite":
            _register_document_index_gauges(metrics_registry)
    # INV-11: investigation records (content-free metadata, encrypted workspace content).
    application.state.investigation_records = InvestigationRecordStore(
        storage_root=application.state.repository.storage_root,
        metadata=application.state.repository.metadata_store,
        encryption_key=application.state.repository.encryption_key,
        on_terminal=_investigation_ended(observability),
        on_checkpoint_retired=lambda record: application.state.investigations.retire_checkpoint(
            record
        ),
    )
    # Trusted provider configuration comes from this factory's caller (tests inject scripted
    # adapters) or else from server settings through the PROD-1 admission sequence, which admits
    # nothing until a reviewed, released provider exists: production stays ``FailClosedAdapters``.
    if investigation_adapters is None:
        selection = select_investigation_adapters(active_settings)
        investigation_adapters = selection.adapters
        application.state.investigation_provider_decision = selection.decision
    application.state.investigations = InvestigationRuntime(
        enabled=active_settings.investigation_routing_enabled,
        repository=application.state.repository,
        records=application.state.investigation_records,
        executor=application.state.job_executor,
        recorder=observability.recorder,
        adapters=investigation_adapters,
        telemetry=observability.telemetry,
        durable_checkpoints=active_settings.investigation_durable_checkpoints,
        encryption_key=application.state.repository.encryption_key,
    )
    application.state.repository.lifecycle_listener = _workspace_lifecycle_listener(
        observability,
        application.state.approval_checkpoints,
        application.state.rate_limiter,
        application.state.embedding_cache,
        application.state.job_executor,
        application.state.investigation_records,
        application.state.investigations,
    )
    application.state.tabular_service = TabularApplicationService()
    active_embedder_factory = embedder_factory or SentenceTransformerEmbedder
    application.state.document_service = DocumentApplicationService(
        active_embedder_factory,
        application.state.embedding_cache,
        reranker=reranker or _build_reranker(active_settings),
        cache_observer=lambda tenant_id, hits, misses, entries: observability.telemetry.emit(
            "embedding.cache",
            tenant_id=tenant_id,
            cache_hits=hits,
            cache_misses=misses,
            cache_entries=entries,
        ),
    )
    application.state.repository.rehydrator = ApiRehydrator(
        application.state.tabular_service,
        active_settings,
        application.state.document_service,
    )
    application.state.llm_client_factory = llm_client_factory or build_llm_client

    @application.middleware("http")
    async def correlate_request(request: Request, call_next):
        request_id = new_request_id()
        request.state.request_id = request_id
        started = perf_counter()
        status_code = 500
        observed = not request.url.path.startswith(("/health/", "/metrics"))
        tracing = (
            active_trace_manager.request_span(
                method=request.method,
                request_id=request_id,
                propagation_headers=request.headers,
            )
            if active_trace_manager is not None and observed
            else nullcontext(None)
        )
        with bind_request_id(request_id), tracing as request_span:
            try:
                response = await call_next(request)
                status_code = response.status_code
                response.headers["X-Request-ID"] = request_id
                return response
            finally:
                if observed:
                    route = request.scope.get("route")
                    route_path = getattr(route, "path", "unmatched")
                    error_code = getattr(request.state, "error_code", None)
                    observability.telemetry.emit(
                        "http.request",
                        http_method=request.method,
                        http_route=route_path,
                        status_code=status_code,
                        duration_ms=(perf_counter() - started) * 1000,
                        error_code=error_code,
                    )
                    if request_span is not None:
                        request_span.finish(
                            route=route_path,
                            status_code=status_code,
                            error_code=error_code,
                        )

    install_exception_handlers(application)

    @application.get(
        "/health/live",
        response_model=HealthResponse,
        tags=["health"],
    )
    def liveness() -> HealthResponse:
        return HealthResponse(status="alive")

    @application.get(
        "/health/ready",
        response_model=HealthResponse,
        responses={503: {"model": ErrorResponse, "description": "Service not ready"}},
        tags=["health"],
    )
    def readiness(request: Request) -> HealthResponse:
        active_repository = get_repository(request)
        audit_ready = getattr(request.app.state.observability.audit_sink, "ready", None)
        if not active_repository.ready() or (audit_ready is not None and not audit_ready()):
            raise ApiError(503, "service_not_ready", "The API is not ready to accept work.")
        return HealthResponse(status="ready")

    if metrics_registry is not None:

        @application.get("/metrics", include_in_schema=False)
        def metrics() -> PlainTextResponse:
            """Prometheus text exposition. Outside /api and not in the OpenAPI contract."""
            return PlainTextResponse(
                metrics_registry.render(),
                media_type="text/plain; version=0.0.4; charset=utf-8",
                headers={"Cache-Control": "no-store"},
            )

    application.include_router(auth_router)
    application.include_router(router)
    application.include_router(feature_router)
    application.include_router(job_router)
    application.include_router(investigation_router)
    application.include_router(investigation_evidence_router)
    return application


def _build_session_store(
    settings: Settings, injected: InMemorySessionStore | None
) -> InMemorySessionStore | None:
    """Browser sessions exist only in OIDC mode; local mode never reads a session cookie."""
    if settings.api_auth_mode != "oidc":
        return None
    return injected or InMemorySessionStore(
        max_age_seconds=settings.session_max_age_seconds,
        idle_timeout_seconds=settings.session_idle_timeout_seconds,
    )


def _build_login_service(
    settings: Settings,
    provider: object,
    sessions: InMemorySessionStore | None,
    injected: OidcLoginService | None,
) -> OidcLoginService | None:
    """Enable browser sign-in only when fully configured; never half-enabled."""
    if injected is not None:
        return injected
    if not settings.oidc_login_configured:
        return None
    if sessions is None or not isinstance(provider, IdTokenVerifier):
        raise ValueError("Browser sign-in requires the OIDC identity provider and session store.")
    return OidcLoginService(settings=settings, verifier=provider, sessions=sessions)


def _register_runtime_gauges(
    registry: MetricsRegistry, executor: InProcessJobExecutor, data_dir: Path
) -> None:
    """Scrape-time gauges: job admission state and data-volume usage (fixed labels, no content)."""

    def jobs(pick: Callable[[JobExecutorStats], int]) -> Callable[[], dict[Labels, float]]:
        return lambda: {(): float(pick(executor.stats()))}

    registry.register_gauge(
        "bi_jobs_queued", "Jobs admitted and waiting for a worker.", jobs(lambda s: s.queued)
    )
    registry.register_gauge(
        "bi_jobs_running", "Jobs currently executing on a worker.", jobs(lambda s: s.running)
    )
    registry.register_gauge(
        "bi_jobs_capacity",
        "Maximum jobs admitted at once (workers plus queue); admission beyond this is refused.",
        jobs(lambda s: s.capacity),
    )

    def volume() -> dict[Labels, float]:
        usage = shutil.disk_usage(data_dir)
        return {
            (("state", "free"),): float(usage.free),
            (("state", "total"),): float(usage.total),
            (("state", "used"),): float(usage.used),
        }

    registry.register_gauge(
        "bi_data_volume_bytes",
        "Bytes on the volume that holds the application data directory, by state.",
        volume,
    )


_DOCUMENT_INDEX_GAUGES: tuple[tuple[str, str, str], ...] = (
    (
        "bi_document_index_cache_operations",
        "Vector cache operations since process start, by operation (all tenants).",
        "operations",
    ),
    (
        "bi_document_index_cache_invalidations",
        "Vector cache invalidations since process start, by closed reason (all tenants).",
        "invalidations",
    ),
    (
        "bi_document_index_cache_bytes",
        "Vector cache bytes in use and the process-wide ceiling, by state.",
        "bytes",
    ),
    ("bi_document_index_cache_entries", "Vector cache resident entries.", "entries"),
    (
        "bi_document_index_cache_last_load_ms",
        "Duration of the most recent vector cache load in milliseconds.",
        "last_load_ms",
    ),
)


def _register_document_index_gauges(registry: MetricsRegistry) -> None:
    """Process-wide vector cache state as service-level metrics (SEC-2 S2; fixed labels only).

    These values aggregate every tenant's activity, so they are read at scrape time instead of
    being copied onto a tenant's request span. The process cache is looked up on every scrape.
    """

    def sample(family: str) -> Callable[[], dict[Labels, float]]:
        return lambda: index_cache_metric_samples()[family]

    for name, help_text, family in _DOCUMENT_INDEX_GAUGES:
        registry.register_gauge(name, help_text, sample(family))


def _build_reranker(settings: Settings) -> Reranker | None:
    """Off unless a model is configured; construction validates pinning but loads nothing."""
    if settings.retrieval_reranker_model is None:
        return None
    return SentenceTransformerReranker(
        settings.retrieval_reranker_model, settings.retrieval_reranker_revision
    )


def _job_observer(observability: ApiObservability) -> Callable[[JobEvent], None]:
    """Turn job lifecycle events into content-free telemetry (counts, status, duration only)."""

    def observe(event: JobEvent) -> None:
        outcome = {"succeeded": "success", "failed": "failure"}.get(event.status.value)
        with bind_request_id(event.request_id) if event.request_id else nullcontext():
            observability.telemetry.emit(
                "job.transition",
                tenant_id=event.tenant_id,
                job_operation=event.operation,
                job_status=event.status.value,
                job_attempt=event.attempt,
                outcome=outcome,
                error_category=event.error_category,
                duration_ms=event.duration_ms,
            )

    return observe


def _record_configuration(settings: Settings, observability: ApiObservability) -> None:
    """Audit the governed configuration at startup: new or changed values, never secrets."""
    providers = "+".join(settings.llm_providers) or "none"
    values: dict[str, str | bool | int | None] = {
        "llm_providers": providers,
        "gemini_model": settings.gemini_model,
        "gemini_model_fast": settings.gemini_model_fast,
        "anthropic_model": settings.anthropic_model,
        "ollama_model": settings.ollama_model,
        "embedding_model": settings.embedding_model,
        "document_index_backend": settings.document_index_backend,
        "retrieval_hybrid": settings.retrieval_hybrid,
        "local_only_mode": settings.local_only_mode,
        "api_auth_mode": settings.api_auth_mode,
        "durable_metadata": settings.durable_metadata,
        "trace_export_enabled": settings.otlp_traces_endpoint is not None,
        "session_retention_hours": settings.session_retention_hours,
        "sweep_orphaned_workspaces": settings.sweep_orphaned_workspaces,
        "hosted_recipients": "+".join(settings.hosted_recipients()),
        "investigation_model_provider": settings.investigation_model_provider,
        "investigation_model_activation": settings.investigation_model_activation,
        "investigation_model_snapshot": settings.investigation_model_snapshot,
        "investigation_model_review": settings.investigation_model_review,
        "investigation_recipients": "+".join(settings.investigation_recipients()),
    }
    record_configuration(
        observability.recorder,
        observability.audit_sink,
        values,
        llm_provider=providers,
        llm_model=settings.gemini_model,
        authentication_mode=settings.api_auth_mode,
        local_only_mode=settings.local_only_mode,
        durable_metadata=settings.durable_metadata,
    )


def _start(app: FastAPI) -> None:
    """Fail closed on unusable storage, optionally sweep orphans, and announce startup."""
    settings: Settings = app.state.settings
    repository: LocalResourceRepository = app.state.repository
    observability: ApiObservability = app.state.observability
    audit_ready = getattr(observability.audit_sink, "ready", None)
    not_writable = "Workspace or audit storage is not writable; refusing to start."
    root = repository.storage_root
    # First, before reading markers or opening any store: a restore holds this lock from before it
    # inspects the root until it publishes the pending marker, so the two never overlap. A held lock
    # refuses as "in use"; storage where the lock cannot even be created refuses as not writable.
    try:
        app.state.storage_lock = StorageLock(root)
    except OSError as exc:
        raise RuntimeError(not_writable) from exc
    try:
        if marker_exists(installing_marker(root)):
            raise RuntimeError("Workspace restore installation is incomplete; refusing to start.")
        restore_pending = marker_exists(pending_marker(root))
        if restore_pending:
            metadata = repository.metadata_store
            if metadata is None or not metadata.path.is_file():
                raise RuntimeError("Restored workspace metadata is unavailable; refusing to start.")
            recovery = repository.recover(quarantine_corrupt_metadata=False)
        else:
            recovery = repository.recover()
    except MetadataError as exc:
        # A newer or altered schema, or a database that cannot be opened even after quarantine.
        raise RuntimeError(f"Workspace metadata cannot be used; refusing to start. {exc}") from exc
    except OSError as exc:
        raise RuntimeError(not_writable) from exc
    if not repository.ready() or (audit_ready is not None and not audit_ready()):
        raise RuntimeError(not_writable)
    # After workspace recovery and expiry (above), so a restore sees each workspace's final state.
    reconciled, restored = _reconcile_investigations(
        app.state.investigation_records,
        observability,
        app.state.investigations,
        restore_pending=restore_pending,
    )
    if restore_pending:
        try:
            clear_pending_restore(root)
        except OSError as exc:
            raise RuntimeError(
                "Workspace restore marker cannot be cleared; refusing to start."
            ) from exc
    swept_count = 0
    failures = 0
    # If the metadata database was quarantined, now or on an earlier start, every workspace it
    # described looks orphaned. Keep them until an operator moves the set-aside database away.
    metadata_quarantined = recovery.metadata_quarantined or repository.has_quarantined_metadata()
    if metadata_quarantined:
        LOGGER.warning(
            "Workspace metadata could not be read and was set aside. Existing workspace files are "
            "kept and RETENTION IS PAUSED for them until an operator acts. Restore a backup, or "
            "move the .metadata/metadata.db*.corrupt-* files away to discard them. See "
            "docs/operations/incident-debugging.md."
        )
    if settings.sweep_orphaned_workspaces and not metadata_quarantined:
        result = repository.sweep_orphaned_storage()
        swept_count, failures = len(result.removed), result.failed
        for tenant_id, workspace_id in result.removed:
            observability.recorder.record(
                "workspace.expired",
                tenant_id=tenant_id,
                resource_id=workspace_id,
                reason="orphan_swept",
            )
    _record_configuration(settings, observability)
    observability.telemetry.emit(
        "service.started",
        gemini_configured=settings.hosted_model_configured,
        local_only_mode=settings.local_only_mode,
        sqlite_encrypted=settings.sqlite_encryption_key is not None,
        document_index_backend=settings.document_index_backend,
        document_index_encrypted=settings.document_index_encrypted,
        sweep_enabled=settings.sweep_orphaned_workspaces,
        orphans_swept=swept_count,
        orphan_sweep_failures=failures,
        durable_metadata=recovery.enabled,
        metadata_schema_version=recovery.schema_version,
        metadata_migrations_applied=recovery.migrations_applied,
        metadata_quarantined=metadata_quarantined,
        workspaces_restored=recovery.workspaces_restored,
        workspaces_expired_on_start=recovery.workspaces_expired,
        uploads_restored=recovery.uploads_restored,
        uploads_dropped=recovery.uploads_dropped,
        datasets_pending=recovery.datasets_pending,
        analyses_pending=recovery.analyses_pending,
        reports_pending=recovery.reports_pending,
        document_collections_pending=recovery.collections_pending,
        conversations_pending=recovery.conversations_pending,
        investigations_interrupted=reconciled,
        investigations_restored=restored,
    )


def _investigation_ended(observability: ApiObservability) -> Callable[[InvestigationRecord], None]:
    """OBS-1 (#146): report a record's terminal status once, whichever path ended it."""

    def observe(record: InvestigationRecord) -> None:
        report_investigation_ended(
            observability.telemetry,
            tenant_id=record.tenant_id,
            investigation_id=record.id,
            status=record.status,
            category=record.terminal_category,
        )

    return observe


def _reconcile_investigations(
    records: InvestigationRecordStore,
    observability: ApiObservability,
    runtime: InvestigationRuntime,
    *,
    restore_pending: bool,
) -> tuple[int, int]:
    """INV-11 E8 and INV-12: settle every investigation that was live before this start.

    Runs, grants, waves, and jobs were process-local, so nothing resumes running. With durable
    checkpoints on, a plan pause whose checkpoint validates is restored and waits for a fresh
    decision (ADR 0025); every other one is ``interrupted`` (or ``expired``). Each is audited from
    the stored record's own tenant with a fixed reason (``agent.investigation_reconciled``).
    Returns the interrupted or expired count and the restored count.
    """
    try:
        records.load()
        if restore_pending:
            # An archived metadata/content pair carries no live approval authority.
            settled = records.reconcile(restore=lambda _record: "backup_restored")
        else:
            settled = records.reconcile(restore=runtime.restore_pause)
    except MetadataError as exc:
        raise RuntimeError(
            f"Investigation records cannot be used; refusing to start. {exc}"
        ) from exc
    runtime.prune_checkpoint_orphans()
    for record, reason in settled:
        observability.recorder.record(
            "agent.investigation_reconciled",
            tenant_id=record.tenant_id,
            resource_id=record.id,
            outcome="success",
            investigation_status=record.status.value,
            reason=reason,
        )
    restored = sum(1 for _, reason in settled if reason == RESTORED)
    return len(settled) - restored, restored


def _stop(app: FastAPI) -> None:
    app.state.job_executor.shutdown()
    app.state.repository.close()
    _release_storage_lock(app)
    app.state.observability.telemetry.emit("service.stopped")
    trace_manager: TraceManager | None = app.state.trace_manager
    if trace_manager is not None:
        trace_manager.shutdown()


def _release_storage_lock(app: FastAPI) -> None:
    lock: StorageLock | None = getattr(app.state, "storage_lock", None)
    if lock is not None:
        app.state.storage_lock = None
        lock.release()


def _workspace_lifecycle_listener(
    observability: ApiObservability,
    approval_checkpoints: ApprovalCheckpoints,
    rate_limiter: InMemoryRateLimiter,
    embedding_cache: EmbeddingVectorCache,
    job_executor: InProcessJobExecutor,
    investigation_records: InvestigationRecordStore,
    investigations: InvestigationRuntime,
) -> Callable[[str, WorkspaceRecord, str], None]:
    """Audit workspace lifecycle from the stored (server-side) record's tenant."""

    def listener(event: str, workspace: WorkspaceRecord, reason: str) -> None:
        if event in {"expired", "deleted"}:
            approval_checkpoints.delete_workspace(workspace.id)
            rate_limiter.delete_workspace(workspace.tenant_id, workspace.id)
            embedding_cache.delete_workspace(workspace.tenant_id, workspace.id)
            job_executor.purge_workspace(workspace.tenant_id, workspace.id)
            investigations.delete_workspace(workspace.tenant_id, workspace.id)
            investigation_records.delete_workspace(workspace.tenant_id, workspace.id)
        observability.telemetry.emit(
            "workspace.lifecycle",
            tenant_id=workspace.tenant_id,
            workspace_event=event,
            authentication_mode=workspace.authentication_mode,
        )
        attributes: dict[str, object] = {"reason": reason}
        if event == "created":
            attributes.update(
                authentication_mode=workspace.authentication_mode,
                gemini_configured=workspace.gemini_configured,
                local_only_mode=workspace.local_only_mode,
            )
        observability.recorder.record(
            f"workspace.{event}",
            tenant_id=workspace.tenant_id,
            resource_id=workspace.id,
            **attributes,
        )

    return listener
