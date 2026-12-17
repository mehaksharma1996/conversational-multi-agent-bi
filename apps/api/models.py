"""Pydantic request and response contracts for API v1."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from packages.jobs import JobStatus
from src.orchestration.investigation_routing import InvestigationProposalReason


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ErrorDetail(StrictModel):
    field: str | None = None
    message: str
    type: str | None = None


class ErrorBody(StrictModel):
    code: str
    message: str
    request_id: str
    details: list[ErrorDetail] = Field(default_factory=list)


class ErrorResponse(StrictModel):
    error: ErrorBody


class HealthResponse(StrictModel):
    status: Literal["alive", "ready"]


class JobResponse(StrictModel):
    id: str
    workspace_id: str
    operation: str
    status: JobStatus
    progress_stage: str | None
    progress_completed: int
    progress_total: int | None
    error_category: str | None
    cancel_requested: bool
    retryable: bool
    attempt: int
    max_attempts: int
    request_id: str | None
    created_at: datetime
    updated_at: datetime
    expires_at: datetime


class JobListResponse(StrictModel):
    items: list[JobResponse]
    next_cursor: str | None


class WorkspaceResponse(StrictModel):
    id: str
    status: Literal["active"]
    authentication_mode: str
    expires_at: datetime
    retention_hours: int = Field(
        description=(
            "Hours of inactivity after which the workspace and all its data are deleted. "
            "Any use of the workspace extends `expires_at` by this amount."
        )
    )
    gemini_configured: bool
    local_only_mode: bool
    consent_required: bool
    consent_accepted: bool
    data_recipients: list[str] = Field(default_factory=list)
    created_at: datetime


class WorkspaceListResponse(StrictModel):
    items: list[WorkspaceResponse]


class WorkspaceOverviewResponse(StrictModel):
    """Identifiers that let a client rebuild its view of one workspace after a reload.

    Every identifier is the newest resource of its kind inside the workspace and is
    resolved through the same tenant-scoped lookups as the resource's own endpoint.
    """

    workspace: WorkspaceResponse
    dataset_id: str | None
    analysis_id: str | None
    document_collection_id: str | None
    conversation_id: str | None


class ConsentUpdateRequest(StrictModel):
    accepted: Literal[True]
    notice_version: str = Field(default="2026-09", min_length=1, max_length=32)
    notice_digest: str | None = Field(
        default=None,
        min_length=64,
        max_length=64,
        description=(
            "The `digest` of the notice the client displayed. The request is refused unless it is "
            "the notice this server would serve now, recipients included. Required for every "
            "version except the legacy `2026-09`, which can never authorize OpenAI."
        ),
    )


class ConsentNoticeSectionResponse(StrictModel):
    heading: str
    body: str


class ConsentNoticeResponse(StrictModel):
    version: str
    title: str
    sections: list[ConsentNoticeSectionResponse]
    recipients: list[str] = Field(
        description="Every external recipient accepting this notice would authorize."
    )
    digest: str = Field(description="Identifies this exact notice and recipient list.")


class ConsentResponse(StrictModel):
    workspace_id: str
    required: bool = Field(description="Whether this server would send data to any recipient.")
    accepted: bool = Field(description="Whether an acceptance of a recognized notice is in force.")
    status: Literal["not_required", "missing", "current", "stale", "withdrawn"]
    questions_enabled: bool = Field(
        description="Whether the consent in force covers every recipient of model-backed questions."
    )
    can_manage: bool = Field(
        description="Whether this caller holds `workspace:admin`, so may accept or withdraw."
    )
    notice_version: str | None
    accepted_at: datetime | None
    withdrawn_at: datetime | None = None
    data_recipients: list[str] = Field(
        default_factory=list,
        description="The recipients the consent in force really authorizes.",
    )
    notice: ConsentNoticeResponse | None = Field(
        default=None,
        description="The current notice, or null when this server shares data with no recipient.",
    )


class TabularUploadResponse(StrictModel):
    id: str
    workspace_id: str
    filename: str
    content_type: str | None
    size_bytes: int
    status: Literal["received"]
    created_at: datetime


class TabularCapabilitiesResponse(StrictModel):
    supported_extensions: list[str]
    max_upload_bytes: int
    max_rows: int


class WorkbookSheetsResponse(StrictModel):
    upload_id: str
    sheets: list[str]


class DatasetCreateRequest(StrictModel):
    sheet_name: str | int = 0


class ColumnProfileResponse(StrictModel):
    name: str
    dtype: str
    non_null_count: int
    missing_count: int
    missing_ratio: float
    unique_count: int
    unique_ratio: float
    inferred_type: str
    sample_values: list[str]


class DataProfileResponse(StrictModel):
    row_count: int
    column_count: int
    duplicate_row_count: int
    columns: list[ColumnProfileResponse]
    numeric_columns: list[str]
    date_columns: list[str]
    categorical_columns: list[str]
    boolean_columns: list[str]
    possible_id_columns: list[str]
    possible_label_columns: list[str]


class FieldMappingResponse(StrictModel):
    canonical_field: str
    source_column: str | None
    confidence: float
    reason: str


class SchemaMappingResponse(StrictModel):
    status: Literal["draft", "confirmed"]
    version: int
    mappings: dict[str, FieldMappingResponse]


class DatasetResponse(StrictModel):
    id: str
    workspace_id: str
    upload_id: str
    status: Literal["review_required", "ready"]
    filename: str
    sheet_name: str | None
    row_count: int
    column_count: int
    column_name_mapping: dict[str, str]
    column_warnings: dict[str, list[str]]
    profile: DataProfileResponse
    schema_mapping: SchemaMappingResponse
    recommended_anomaly_features: list[str]
    created_at: datetime


class SchemaMappingUpdateRequest(StrictModel):
    amount: str | None = None
    date: str | None = None
    customer_id: str | None = None
    merchant: str | None = None
    location: str | None = None
    label: str | None = None


class AnalysisCreateRequest(StrictModel):
    anomaly_features: list[str] | None = None
    anomaly_contamination: float = Field(default=0.05, gt=0, le=0.5)


class CapabilityResponse(StrictModel):
    name: str
    available: bool
    reason: str
    required_fields: list[str]
    missing_fields: list[str]


class AnomalyResponse(StrictModel):
    enabled: bool
    method: str
    feature_columns: list[str]
    flagged_count: int
    model_flagged_count: int
    rule_flagged_count: int
    total_flagged_count: int
    score_percentiles: dict[str, float]
    flagged_rows: list[dict[str, Any]]
    limitations: list[str]


class ClassificationMetricsResponse(StrictModel):
    precision: float
    recall: float
    f1: float
    roc_auc: float
    pr_auc: float
    cv_pr_auc: float
    threshold: float
    positive_rate: float
    true_negative: int
    false_positive: int
    false_negative: int
    true_positive: int


class ClassificationResponse(StrictModel):
    enabled: bool
    reason: str
    method: str
    label_column: str | None
    positive_label: str | None
    feature_columns: list[str]
    excluded_columns: dict[str, str]
    metrics: ClassificationMetricsResponse | None
    review_candidates: list[dict[str, Any]]
    limitations: list[str]


class ChartAlternativeResponse(StrictModel):
    """The same numbers as a chart: a one-sentence summary and a table of at most 50 rows (UI-4)."""

    summary: str
    columns: list[str]
    rows: list[list[str | int | float | None]]
    total_rows: int
    truncated: bool


class ChartResponse(StrictModel):
    title: str
    chart_type: str
    description: str
    metadata: dict[str, str | list[str]]
    figure: dict[str, Any]
    alternative: ChartAlternativeResponse | None = None


class ReportSectionResponse(StrictModel):
    title: str
    bullets: list[str]
    body: str | None


class BusinessReportResponse(StrictModel):
    title: str
    sections: list[ReportSectionResponse]


class AnalysisResponse(StrictModel):
    id: str
    workspace_id: str
    dataset_id: str
    dataset_mapping_version: int
    status: Literal["ready"]
    anomaly_contamination: float
    created_at: datetime
    capabilities: list[CapabilityResponse]
    dataset_summary: dict[str, int]
    numeric_summary: list[dict[str, Any]]
    categorical_breakdowns: dict[str, list[dict[str, Any]]]
    amount_by_category: dict[str, list[dict[str, Any]]]
    trend: list[dict[str, Any]] | None
    analytics_limitations: list[str]
    anomaly: AnomalyResponse
    classification: ClassificationResponse
    charts: list[ChartResponse]
    report: BusinessReportResponse


class DocumentCollectionResponse(StrictModel):
    id: str
    workspace_id: str
    # SEC-2 S4 (additive): ``requires_reupload`` marks documents indexed by the retired Chroma
    # backend; ``unavailable`` marks an index that failed closed after a restart. Neither answers
    # questions; uploading the PDFs again (after deleting an unavailable collection) restores it.
    status: Literal["ready", "requires_reupload", "unavailable"]
    document_count: int
    page_count: int
    chunk_count: int
    filenames: list[str]
    created_at: datetime


class ConversationCreateRequest(StrictModel):
    dataset_id: str | None = None
    document_collection_id: str | None = None


class ConversationResponse(StrictModel):
    id: str
    workspace_id: str
    status: Literal["active"]
    dataset_id: str | None
    document_collection_id: str | None
    message_count: int
    created_at: datetime


class MessageCreateRequest(StrictModel):
    question: str = Field(min_length=1, max_length=4_000)
    require_sql_approval: bool = False


class MessageApprovalRequest(StrictModel):
    decision: Literal["approve", "reject"]
    sql: str | None = Field(default=None, min_length=1, max_length=20_000)


class SourceResponse(StrictModel):
    citation: str


class ExecutionSummaryResponse(StrictModel):
    """Content-free counts describing what the workflow did for one answer.

    Every value comes from the diagnostics the orchestrator already records; there is
    no per-step trace, timestamp, prompt, or model output behind it.
    """

    sql_row_count: int | None
    sql_execution_ms: int | None
    sql_correction_attempted: bool
    retrieval_candidates: int | None
    retrieval_accepted: int | None
    llm_calls: int
    llm_fallbacks: int
    structured_output_repairs: int
    structured_output_failures: int


class ProvenanceResponse(StrictModel):
    """Content-free description of how an answer was checked.

    These are structural checks (citation numbers, verbatim quotes, literal
    criteria overlap), not proof that the answer is correct.
    """

    grounding_status: Literal["not_applicable", "checked_no_issues", "uncited", "warnings"]
    initial_model_route: Literal["memory", "sql", "rag", "hybrid", "unsupported"] | None
    initial_route_confidence: float | None
    route_reconsideration_triggered: bool
    final_route: Literal["memory", "sql", "rag", "hybrid", "unsupported", "investigation"] | None
    final_route_confidence: float | None
    deterministic_route_fallback: bool
    source_count: int
    citation_count: int
    invalid_citation_count: int
    unverified_quote_count: int
    uncited_claim_count: int
    evidence_statuses: list[
        Literal[
            "VERIFIED_REFERENCE",
            "INVALID_REFERENCE",
            "QUOTE_MISMATCH",
            "MISSING_EVIDENCE",
            "UNVERIFIED_CLAIM",
            "CONFLICTING_EVIDENCE",
            "NOT_EVALUATED",
        ]
    ]
    policy_sql_status: Literal[
        "not_applicable",
        "structurally_verified",
        "mismatch",
        "conflicting_evidence",
        "unverified",
        "not_evaluated",
    ]
    policy_predicate_count: int
    policy_business_predicate_count: int
    policy_unjustified_predicate_count: int
    policy_issue_count: int
    criteria_provenance: Literal[
        "not_applicable",
        "traced",
        "unreferenced",
        "no_structured_criteria",
        "excerpt_fallback",
    ]
    hybrid_fell_back_to_documents: bool
    execution: ExecutionSummaryResponse


class InvestigationProposalMessage(StrictModel):
    """A read-only recommendation, never an approval or execution handle."""

    type: Literal["investigation_proposed"]
    schema_version: Literal[1]
    summary: str
    request_reference: str
    reason_codes: list[InvestigationProposalReason]
    status: Literal["not_started"]
    approval_required: Literal[True]


class MessageResponse(StrictModel):
    id: str
    conversation_id: str
    role: Literal["assistant"]
    status: Literal["complete", "pending_approval", "rejected"]
    question: str
    answer: str
    route: Literal["memory", "sql", "rag", "hybrid", "unsupported", "investigation"]
    sql: str | None
    rows: list[dict[str, Any]] | None
    sources: list[SourceResponse]
    provenance: ProvenanceResponse
    proposal: InvestigationProposalMessage | None = None
    request_id: str
    created_at: datetime


class MessageListResponse(StrictModel):
    conversation_id: str
    messages: list[MessageResponse]
    next_cursor: str | None


class ReportCreateRequest(StrictModel):
    include_charts: bool = True


class ReportResponse(StrictModel):
    id: str
    analysis_id: str
    workspace_id: str
    status: Literal["ready"]
    formats: list[Literal["markdown", "pdf"]]
    created_at: datetime


class ExportCreateRequest(StrictModel):
    format: Literal["csv", "xlsx"]


class ExportResponse(StrictModel):
    id: str
    message_id: str
    workspace_id: str
    status: Literal["ready"]
    format: Literal["csv", "xlsx"]
    filename: str
    media_type: str
    size_bytes: int
    created_at: datetime
