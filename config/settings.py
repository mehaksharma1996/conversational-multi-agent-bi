"""Application settings loaded from environment variables."""

from __future__ import annotations

import ipaddress
import math
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import urlparse

# Empirically measured with all-MiniLM-L6-v2 cosine distance: on-topic
# questions (direct or loosely worded) against a small business-policy
# corpus landed at 0.21-0.66; clearly off-topic questions landed at
# 0.91-1.0. 0.7 sits in the gap, rejecting off-topic retrieval while still
# accepting on-topic questions phrased differently from the source text.
DEFAULT_RETRIEVAL_MAX_DISTANCE = 0.7
CALLBACK_PATH = "/api/v1/auth/callback"
_SCOPE_PATTERN = re.compile(r"[A-Za-z0-9._:/-]{1,64}")
KNOWN_LLM_PROVIDERS = ("gemini", "anthropic", "ollama")
LLM_TIERS = ("fast", "strong")
DEFAULT_PURPOSE_TIERS: tuple[tuple[str, str], ...] = (
    ("route", "fast"),
    ("criteria_extraction", "fast"),
    ("sql_generation", "strong"),
    ("sql_correction", "strong"),
    ("rag_answer", "strong"),
)
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_HOSTNAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")
ALLOWED_OIDC_SIGNING_ALGORITHMS = frozenset({"RS256", "RS384", "RS512", "ES256", "ES384", "ES512"})
# PROD-1 S4 (#198): the investigation model provider is server configuration only, off by default.
INVESTIGATION_MODEL_PROVIDERS = ("none", "openai_responses")
_MODEL_SNAPSHOT = re.compile(r"[a-z0-9][a-z0-9.\-]{0,80}-\d{4}-\d{2}-\d{2}")
_REVIEW_ID = re.compile(r"[a-z0-9][a-z0-9.\-]{0,63}")
# ADR 0027: ``sqlite`` is the default since SEC-2 S4; the ``chroma`` backend was removed in S5.
DOCUMENT_INDEX_BACKENDS = ("sqlite", "pgvector")
# Must equal src/documents/sqlite_index.py (asserted by tests; settings never import NumPy).
DOCUMENT_INDEX_CACHE_DEFAULT_MB = 256
DOCUMENT_INDEX_CACHE_MIN_MB = 32
DOCUMENT_INDEX_CACHE_MAX_MB = 4096


@dataclass(frozen=True)
class Settings:
    app_data_dir: Path
    sqlite_db_path: Path
    gemini_api_key: str | None
    gemini_model: str
    embedding_model: str
    tenant_id: str | None = None
    session_id: str | None = None
    max_tabular_upload_bytes: int = 50 * 1024 * 1024
    max_tabular_rows: int = 1_000_000
    max_workspace_export_bytes: int = 200 * 1024 * 1024
    max_pdf_upload_bytes: int = 25 * 1024 * 1024
    max_total_pdf_bytes: int = 50 * 1024 * 1024
    max_pdf_pages: int = 500
    max_document_chunks: int = 5_000
    retrieval_top_k: int = 4
    retrieval_max_distance: float | None = DEFAULT_RETRIEVAL_MAX_DISTANCE
    retrieval_hybrid: bool = True
    retrieval_reranker_model: str | None = None
    retrieval_reranker_revision: str | None = None
    session_retention_hours: int = 24
    session_cleanup_interval_minutes: int = 15
    sqlite_encryption_key: bytes | None = None
    local_only_mode: bool = False
    gemini_exclude_sample_values: bool = False
    debug_log_raw_content: bool = False
    max_chat_messages: int = 50
    max_chat_dataframes_retained: int = 10
    audit_log_dir: Path | None = None
    audit_max_segment_bytes: int | None = None
    sweep_orphaned_workspaces: bool = False
    durable_metadata: bool = False
    metrics_enabled: bool = False
    otlp_traces_endpoint: str | None = None
    api_auth_mode: str = "local"
    oidc_issuer_url: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_allowed_algorithms: tuple[str, ...] = ("RS256",)
    oidc_clock_skew_seconds: int = 60
    oidc_jwks_cache_seconds: int = 300
    oidc_http_timeout_seconds: float = 5.0
    oidc_roles_claim: str = "roles"
    web_origin: str | None = None
    session_max_age_seconds: int = 28_800
    session_idle_timeout_seconds: int = 1_800
    oidc_authorization_endpoint: str | None = None
    oidc_token_endpoint: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = field(default=None, repr=False)
    oidc_redirect_uri: str | None = None
    oidc_scopes: tuple[str, ...] = ("openid",)
    document_index_backend: str = "sqlite"
    # The sqlite backend's directory (``DOCUMENT_INDEX_DIR``); never the Chroma directory.
    document_index_dir: Path | None = None
    document_index_cache_max_mb: int = DOCUMENT_INDEX_CACHE_DEFAULT_MB
    postgres_dsn: str | None = field(default=None, repr=False)
    postgres_auto_migrate: bool = False
    llm_providers: tuple[str, ...] = ("gemini",)
    llm_purpose_tiers: tuple[tuple[str, str], ...] = DEFAULT_PURPOSE_TIERS
    gemini_model_fast: str | None = None
    anthropic_api_key: str | None = field(default=None, repr=False)
    anthropic_model: str = "claude-haiku-4-5-20251001"
    anthropic_model_fast: str | None = None
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str | None = None
    ollama_model_fast: str | None = None
    ollama_trusted_hosts: tuple[str, ...] = ()
    llm_input_cost_per_million_usd: float | None = None
    llm_output_cost_per_million_usd: float | None = None
    rate_limit_window_seconds: int = 60
    rate_limit_tabular_uploads: int = 60
    rate_limit_document_indexes: int = 20
    rate_limit_analyses: int = 60
    rate_limit_messages: int = 120
    rate_limit_investigations: int = 20
    rate_limit_investigation_decisions: int = 60
    embedding_cache_max_entries: int = 10_000
    investigation_routing_enabled: bool = False
    investigation_model_provider: str = "none"
    investigation_model_activation: bool = False
    # INV-12 (#275, ADR 0025 decision 5): durable plan-approval checkpoints. Off by default; on
    # requires APP_ENCRYPTION_KEY because checkpoints are never stored unkeyed.
    investigation_durable_checkpoints: bool = False
    investigation_model_snapshot: str | None = None
    investigation_model_review: str | None = None
    openai_api_key: str | None = field(default=None, repr=False)

    @property
    def oidc_login_configured(self) -> bool:
        return self.oidc_client_id is not None

    @property
    def audit_dir(self) -> Path:
        """Where append-only audit files live (outside every workspace directory)."""
        return self.audit_log_dir or self.app_data_dir / "audit"

    @property
    def gemini_configured(self) -> bool:
        return bool(self.gemini_api_key) and not self.local_only_mode

    def validate_identity_configuration(self) -> None:
        """Reject identity configuration that could silently fall back to local access."""
        if self.api_auth_mode not in {"local", "oidc"}:
            raise ValueError("API_AUTH_MODE must be either 'local' or 'oidc'.")

        oidc_values = (self.oidc_issuer_url, self.oidc_audience, self.oidc_jwks_url)
        if self.api_auth_mode == "local":
            if any(
                value is not None
                for value in (
                    *oidc_values,
                    self.web_origin,
                    *self._login_values(),
                    self.oidc_client_secret,
                )
            ):
                raise ValueError(
                    "OIDC settings require API_AUTH_MODE=oidc; refusing a silent local fallback."
                )
            return

        missing = [
            name
            for name, value in (
                ("OIDC_ISSUER_URL", self.oidc_issuer_url),
                ("OIDC_AUDIENCE", self.oidc_audience),
                ("OIDC_JWKS_URL", self.oidc_jwks_url),
            )
            if value is None or not value.strip()
        ]
        if missing:
            raise ValueError(f"OIDC mode requires: {', '.join(missing)}.")
        assert self.oidc_issuer_url is not None
        assert self.oidc_jwks_url is not None
        for name, value in (
            ("OIDC_ISSUER_URL", self.oidc_issuer_url),
            ("OIDC_JWKS_URL", self.oidc_jwks_url),
        ):
            parsed = urlparse(value)
            if parsed.scheme != "https" or not parsed.netloc or parsed.username is not None:
                raise ValueError(f"{name} must be an HTTPS URL without embedded credentials.")
            if name == "OIDC_ISSUER_URL" and (parsed.query or parsed.fragment):
                raise ValueError("OIDC_ISSUER_URL cannot contain a query string or fragment.")
        if not self.oidc_allowed_algorithms:
            raise ValueError("OIDC_ALLOWED_ALGORITHMS must contain at least one algorithm.")
        unsupported = set(self.oidc_allowed_algorithms) - ALLOWED_OIDC_SIGNING_ALGORITHMS
        if unsupported:
            raise ValueError(
                "OIDC_ALLOWED_ALGORITHMS contains unsupported values: "
                + ", ".join(sorted(unsupported))
            )
        if self.oidc_clock_skew_seconds < 0:
            raise ValueError("OIDC_CLOCK_SKEW_SECONDS cannot be negative.")
        if self.oidc_jwks_cache_seconds < 1:
            raise ValueError("OIDC_JWKS_CACHE_SECONDS must be at least 1.")
        if self.oidc_http_timeout_seconds <= 0:
            raise ValueError("OIDC_HTTP_TIMEOUT_SECONDS must be greater than zero.")
        if not self.oidc_roles_claim.strip() or len(self.oidc_roles_claim) > 64:
            raise ValueError("OIDC_ROLES_CLAIM must be a claim name of 1 to 64 characters.")
        if self.web_origin is not None:
            _validate_web_origin(self.web_origin)
        self._validate_login_configuration()
        if self.session_idle_timeout_seconds < 60:
            raise ValueError("API_SESSION_IDLE_TIMEOUT_SECONDS must be at least 60.")
        if self.session_max_age_seconds < self.session_idle_timeout_seconds:
            raise ValueError(
                "API_SESSION_MAX_AGE_SECONDS must not be shorter than the idle timeout."
            )

    @property
    def ollama_is_local(self) -> bool:
        """Loopback or an operator-declared container-internal host: nothing leaves the machine."""
        host = (urlparse(self.ollama_base_url).hostname or "").lower()
        if host in _LOOPBACK_HOSTS:
            return True
        try:
            if ipaddress.ip_address(host).is_loopback:
                return True
        except ValueError:
            pass  # a name, not an address
        return host in {trusted.lower() for trusted in self.ollama_trusted_hosts}

    def hosted_recipients(self) -> tuple[str, ...]:
        """Names of the providers that would receive uploaded-data content, in chain order.

        A provider is a recipient only when it is usable: hosted providers need a key and are
        withheld in local-only mode; Ollama is a recipient only when its endpoint is not local.
        """
        recipients: list[str] = []
        for provider in self.llm_providers:
            if provider == "gemini" and self.gemini_api_key and not self.local_only_mode:
                recipients.append("Gemini")
            elif provider == "anthropic" and self.anthropic_api_key and not self.local_only_mode:
                recipients.append("Anthropic")
            elif (
                provider == "ollama"
                and self.ollama_model
                and not self.ollama_is_local
                and not self.local_only_mode
            ):
                recipients.append("Ollama (remote)")
        return tuple(recipients)

    def investigation_recipients(self) -> tuple[str, ...]:
        """The configured investigation model's consent recipient (PROD-1 S4), or none.

        Naming a recipient here admits nothing: it only lets a workspace consent to it.
        """
        if (
            self.investigation_model_provider == "openai_responses"
            and self.investigation_model_activation
            and self.openai_api_key
            and not self.local_only_mode
        ):
            return ("OpenAI",)
        return ()

    def consent_recipients(self) -> tuple[str, ...]:
        """Every recipient a workspace's consent can name: the bounded chain, then investigation."""
        return (*self.hosted_recipients(), *self.investigation_recipients())

    @property
    def hosted_model_configured(self) -> bool:
        """True when a configured provider would send data off this machine (consent applies)."""
        return bool(self.hosted_recipients())

    @property
    def local_model_configured(self) -> bool:
        return "ollama" in self.llm_providers and bool(self.ollama_model) and self.ollama_is_local

    @property
    def model_backed_available(self) -> bool:
        return self.hosted_model_configured or self.local_model_configured

    def validate_investigation_model_configuration(self) -> None:
        """Reject malformed investigation provider settings; never echo a configured value.

        Valid settings admit nothing on their own: ``apps.api.investigation_providers`` still
        requires reviewed capability, evidence, and price records and a released gate.
        """
        if self.investigation_model_provider not in INVESTIGATION_MODEL_PROVIDERS:
            raise ValueError(
                "INVESTIGATION_MODEL_PROVIDER must be one of: "
                + ", ".join(INVESTIGATION_MODEL_PROVIDERS)
                + "."
            )
        snapshot = self.investigation_model_snapshot
        if snapshot is not None and _MODEL_SNAPSHOT.fullmatch(snapshot) is None:
            raise ValueError("INVESTIGATION_MODEL_SNAPSHOT must be a pinned dated snapshot ID.")
        review = self.investigation_model_review
        if review is not None and _REVIEW_ID.fullmatch(review) is None:
            raise ValueError("INVESTIGATION_MODEL_REVIEW must be a review record identifier.")

    @property
    def confidential_production(self) -> bool:
        """Interim confidential-production signal (ADR 0027 decision 5): ``API_AUTH_MODE=oidc``.

        OIDC is the only mode that serves users other than the local operator. This is a proxy
        until DEP-1 (#159) defines an explicit production profile; it is not a classification.
        """
        return self.api_auth_mode == "oidc"

    @property
    def document_index_encryption_required(self) -> bool:
        """Whether a sqlite document index must be keyed (contract section 8, layer 2)."""
        return self.confidential_production

    @property
    def document_index_encrypted(self) -> bool:
        """True when this application writes the document index encrypted (telemetry only)."""
        return self.document_index_backend == "sqlite" and self.sqlite_encryption_key is not None

    def validate_encryption_configuration(self) -> None:
        """Confidential production persistence needs a valid key (contract section 8, layer 1).

        Refuses startup in ``API_AUTH_MODE=oidc`` without ``APP_ENCRYPTION_KEY``, whatever the
        document index backend, so no backend choice can bypass it. It covers ``app.db`` and
        ``content.db`` as well as the document index. Messages name the variable, never a value.
        """
        key = self.sqlite_encryption_key
        if key is not None and len(key) != 32:
            raise ValueError("APP_ENCRYPTION_KEY must decode to exactly 32 bytes.")
        if self.confidential_production and key is None:
            raise ValueError(
                "API_AUTH_MODE=oidc is treated as confidential production and requires "
                "APP_ENCRYPTION_KEY (64 hexadecimal characters); refusing to start unencrypted."
            )

    def validate_investigation_checkpoint_configuration(self) -> None:
        """Durable checkpoints need the key: there is no plaintext mode (ADR 0025 decision 5).

        Runs before any store is opened, so a refused start creates no checkpoint file or table.
        The message names the variables only, never a value.
        """
        if self.investigation_durable_checkpoints and self.sqlite_encryption_key is None:
            raise ValueError(
                "INVESTIGATION_DURABLE_CHECKPOINTS requires APP_ENCRYPTION_KEY; checkpoints are "
                "never stored unencrypted, refusing to start."
            )

    def validate_document_index_configuration(self) -> None:
        """Known backend, bounded cache ceiling; pgvector fails closed without a DSN."""
        if self.document_index_backend == "chroma":
            raise ValueError(
                "DOCUMENT_INDEX_BACKEND=chroma was removed; use sqlite (the default). Collections "
                "it built are kept and must be uploaded again."
            )
        if self.document_index_backend not in DOCUMENT_INDEX_BACKENDS:
            raise ValueError("DOCUMENT_INDEX_BACKEND must be 'sqlite' or 'pgvector'.")
        ceiling = self.document_index_cache_max_mb
        if (
            isinstance(ceiling, bool)
            or not isinstance(ceiling, int)
            or not DOCUMENT_INDEX_CACHE_MIN_MB <= ceiling <= DOCUMENT_INDEX_CACHE_MAX_MB
        ):
            raise ValueError(
                f"DOCUMENT_INDEX_CACHE_MAX_MB must be an integer between "
                f"{DOCUMENT_INDEX_CACHE_MIN_MB} and {DOCUMENT_INDEX_CACHE_MAX_MB}."
            )
        if self.document_index_backend == "pgvector":
            dsn = (self.postgres_dsn or "").strip()
            if not dsn.startswith(("postgresql://", "postgres://")):
                raise ValueError(
                    "DOCUMENT_INDEX_BACKEND=pgvector requires POSTGRES_DSN (a postgresql:// URL) "
                    "supplied by the environment."
                )

    def validate_llm_configuration(self) -> None:
        """Fail closed on unknown, duplicate, or unsafe provider settings."""
        if not self.llm_providers:
            raise ValueError("LLM_PROVIDERS must name at least one provider.")
        unknown = [name for name in self.llm_providers if name not in KNOWN_LLM_PROVIDERS]
        if unknown:
            raise ValueError(f"LLM_PROVIDERS contains unknown providers: {', '.join(unknown)}.")
        if len(set(self.llm_providers)) != len(self.llm_providers):
            raise ValueError("LLM_PROVIDERS must not repeat a provider.")
        if "ollama" in self.llm_providers:
            if not self.ollama_model:
                raise ValueError("OLLAMA_MODEL is required when ollama is in LLM_PROVIDERS.")
            parsed = urlparse(self.ollama_base_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.query
                or parsed.fragment
            ):
                raise ValueError(
                    "OLLAMA_BASE_URL must be an http(s) URL without credentials or query."
                )
        if any(not _HOSTNAME.fullmatch(host) for host in self.ollama_trusted_hosts):
            raise ValueError("OLLAMA_TRUSTED_HOSTS must be comma-separated host names.")
        known_purposes = {purpose for purpose, _ in DEFAULT_PURPOSE_TIERS}
        tiers = dict(self.llm_purpose_tiers)
        if set(tiers) != known_purposes or any(tier not in LLM_TIERS for tier in tiers.values()):
            raise ValueError(
                "LLM_TIER_<PURPOSE> must be 'fast' or 'strong' for every model purpose."
            )

    def validate_llm_pricing(self) -> None:
        """Cost estimates need both prices; partial or absurd values are rejected."""
        prices = (self.llm_input_cost_per_million_usd, self.llm_output_cost_per_million_usd)
        if all(price is None for price in prices):
            return
        if any(price is None for price in prices):
            raise ValueError(
                "LLM_INPUT_COST_PER_MILLION_USD and LLM_OUTPUT_COST_PER_MILLION_USD must be "
                "set together."
            )
        if any(
            not math.isfinite(price) or price < 0 or price > 100_000
            for price in prices
            if price is not None
        ):
            raise ValueError("LLM cost per million tokens must be between 0 and 100000 USD.")

    def _login_values(self) -> tuple[str | None, ...]:
        return (
            self.oidc_authorization_endpoint,
            self.oidc_token_endpoint,
            self.oidc_client_id,
            self.oidc_redirect_uri,
        )

    def _validate_login_configuration(self) -> None:
        """Browser login is all-or-nothing; partial configuration fails startup."""
        if all(value is None for value in self._login_values()):
            if self.oidc_client_secret is not None:
                raise ValueError("OIDC_CLIENT_SECRET requires the browser login settings.")
            return
        missing = [
            name
            for name, value in (
                ("OIDC_AUTHORIZATION_ENDPOINT", self.oidc_authorization_endpoint),
                ("OIDC_TOKEN_ENDPOINT", self.oidc_token_endpoint),
                ("OIDC_CLIENT_ID", self.oidc_client_id),
                ("OIDC_REDIRECT_URI", self.oidc_redirect_uri),
                ("WEB_ORIGIN", self.web_origin),
            )
            if value is None or not value.strip()
        ]
        if missing:
            raise ValueError(f"Browser login requires: {', '.join(missing)}.")
        assert self.oidc_authorization_endpoint and self.oidc_token_endpoint
        assert self.oidc_redirect_uri and self.web_origin and self.oidc_client_id
        for name, value in (
            ("OIDC_AUTHORIZATION_ENDPOINT", self.oidc_authorization_endpoint),
            ("OIDC_TOKEN_ENDPOINT", self.oidc_token_endpoint),
        ):
            parsed = urlparse(value)
            if (
                parsed.scheme != "https"
                or not parsed.netloc
                or parsed.username is not None
                or parsed.fragment
            ):
                raise ValueError(f"{name} must be an HTTPS URL without credentials or fragment.")
        redirect = urlparse(self.oidc_redirect_uri)
        origin = urlparse(self.web_origin)
        if (
            (redirect.scheme, redirect.netloc) != (origin.scheme, origin.netloc)
            or redirect.path != CALLBACK_PATH
            or redirect.query
            or redirect.fragment
        ):
            raise ValueError(
                f"OIDC_REDIRECT_URI must be WEB_ORIGIN plus {CALLBACK_PATH}, "
                "with no query or fragment."
            )
        if "openid" not in self.oidc_scopes or any(
            not _SCOPE_PATTERN.fullmatch(scope) for scope in self.oidc_scopes
        ):
            raise ValueError("OIDC_SCOPES must include 'openid' and contain only scope tokens.")
        if len(self.oidc_client_id) > 256 or (
            self.oidc_client_secret is not None and not self.oidc_client_secret.strip()
        ):
            raise ValueError("OIDC_CLIENT_ID or OIDC_CLIENT_SECRET is invalid.")

    @property
    def session_dir(self) -> Path | None:
        if self.tenant_id is None or self.session_id is None:
            return None
        return self.app_data_dir / "sessions" / self.tenant_id / self.session_id

    def for_session(self, tenant_id: str, session_id: str) -> Settings:
        """Return storage settings isolated to one tenant's application session."""
        if not re.fullmatch(r"[a-f0-9]{32}", tenant_id):
            raise ValueError("tenant_id must be a 32-character hexadecimal identifier.")
        if not re.fullmatch(r"[a-f0-9]{32}", session_id):
            raise ValueError("session_id must be a 32-character hexadecimal identifier.")

        session_dir = self.app_data_dir / "sessions" / tenant_id / session_id
        return replace(
            self,
            sqlite_db_path=session_dir / "sqlite" / "app.db",
            document_index_dir=session_dir / "docindex",
            tenant_id=tenant_id,
            session_id=session_id,
        )


def get_settings() -> Settings:
    data_dir = Path(os.getenv("APP_DATA_DIR", "data"))
    backend = os.getenv("DOCUMENT_INDEX_BACKEND", "sqlite").strip().lower()
    if _optional_text("CHROMA_PERSIST_DIR") is not None:
        # The retired variable never silently configures anything (contract section 13).
        raise ValueError(
            "CHROMA_PERSIST_DIR configured the Chroma backend, which was removed; unset it. "
            "DOCUMENT_INDEX_DIR names the local index directory of the default sqlite backend."
        )

    settings = Settings(
        app_data_dir=data_dir,
        sqlite_db_path=Path(os.getenv("SQLITE_DB_PATH", data_dir / "sqlite" / "app.db")),
        gemini_api_key=os.getenv("GEMINI_API_KEY") or None,
        gemini_model=os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        embedding_model=os.getenv("EMBEDDING_MODEL", "all-MiniLM-L6-v2"),
        max_tabular_upload_bytes=_positive_int("MAX_TABULAR_UPLOAD_BYTES", 50 * 1024 * 1024),
        max_tabular_rows=_positive_int("MAX_TABULAR_ROWS", 1_000_000),
        max_workspace_export_bytes=_positive_int("MAX_WORKSPACE_EXPORT_BYTES", 200 * 1024 * 1024),
        max_pdf_upload_bytes=_positive_int("MAX_PDF_UPLOAD_BYTES", 25 * 1024 * 1024),
        max_total_pdf_bytes=_positive_int("MAX_TOTAL_PDF_BYTES", 50 * 1024 * 1024),
        max_pdf_pages=_positive_int("MAX_PDF_PAGES", 500),
        max_document_chunks=_positive_int("MAX_DOCUMENT_CHUNKS", 5_000),
        retrieval_top_k=_positive_int("RETRIEVAL_TOP_K", 4),
        retrieval_hybrid=os.getenv("RETRIEVAL_HYBRID", "true").strip().lower()
        not in {"0", "false", "no", "off"},
        retrieval_reranker_model=_optional_text("RETRIEVAL_RERANKER_MODEL"),
        retrieval_reranker_revision=_optional_text("RETRIEVAL_RERANKER_REVISION"),
        retrieval_max_distance=_optional_float(
            "RETRIEVAL_MAX_DISTANCE", DEFAULT_RETRIEVAL_MAX_DISTANCE
        ),
        session_retention_hours=_positive_int("SESSION_RETENTION_HOURS", 24),
        session_cleanup_interval_minutes=_positive_int("SESSION_CLEANUP_INTERVAL_MINUTES", 15),
        sqlite_encryption_key=_optional_hex_key("APP_ENCRYPTION_KEY", byte_length=32),
        local_only_mode=_flag("LOCAL_ONLY_MODE"),
        gemini_exclude_sample_values=_flag("GEMINI_EXCLUDE_SAMPLE_VALUES"),
        debug_log_raw_content=_flag("DEBUG_LOG_RAW_CONTENT"),
        max_chat_messages=_positive_int("MAX_CHAT_MESSAGES", 50),
        max_chat_dataframes_retained=_non_negative_int("MAX_CHAT_DATAFRAMES_RETAINED", 10),
        audit_log_dir=_optional_path("AUDIT_LOG_DIR"),
        audit_max_segment_bytes=_optional_positive_int("AUDIT_MAX_SEGMENT_BYTES"),
        sweep_orphaned_workspaces=_flag("SWEEP_ORPHANED_WORKSPACES"),
        durable_metadata=_flag("DURABLE_METADATA"),
        metrics_enabled=_flag("METRICS_ENABLED"),
        otlp_traces_endpoint=_optional_text("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"),
        api_auth_mode=os.getenv("API_AUTH_MODE", "local").strip().lower(),
        oidc_issuer_url=_optional_text("OIDC_ISSUER_URL"),
        oidc_audience=_optional_text("OIDC_AUDIENCE"),
        oidc_jwks_url=_optional_text("OIDC_JWKS_URL"),
        oidc_allowed_algorithms=_csv_values("OIDC_ALLOWED_ALGORITHMS", ("RS256",)),
        oidc_clock_skew_seconds=_non_negative_int("OIDC_CLOCK_SKEW_SECONDS", 60),
        oidc_jwks_cache_seconds=_positive_int("OIDC_JWKS_CACHE_SECONDS", 300),
        oidc_http_timeout_seconds=_positive_float("OIDC_HTTP_TIMEOUT_SECONDS", 5.0),
        oidc_roles_claim=os.getenv("OIDC_ROLES_CLAIM", "roles").strip() or "roles",
        web_origin=_optional_text("WEB_ORIGIN"),
        session_max_age_seconds=_positive_int("API_SESSION_MAX_AGE_SECONDS", 28_800),
        session_idle_timeout_seconds=_positive_int("API_SESSION_IDLE_TIMEOUT_SECONDS", 1_800),
        oidc_authorization_endpoint=_optional_text("OIDC_AUTHORIZATION_ENDPOINT"),
        oidc_token_endpoint=_optional_text("OIDC_TOKEN_ENDPOINT"),
        oidc_client_id=_optional_text("OIDC_CLIENT_ID"),
        oidc_client_secret=_optional_text("OIDC_CLIENT_SECRET"),
        oidc_redirect_uri=_optional_text("OIDC_REDIRECT_URI"),
        oidc_scopes=_scopes("OIDC_SCOPES"),
        document_index_backend=backend,
        document_index_dir=_optional_path("DOCUMENT_INDEX_DIR") or data_dir / "docindex",
        document_index_cache_max_mb=_integer(
            "DOCUMENT_INDEX_CACHE_MAX_MB", DOCUMENT_INDEX_CACHE_DEFAULT_MB
        ),
        postgres_dsn=os.getenv("POSTGRES_DSN") or None,
        postgres_auto_migrate=_flag("POSTGRES_AUTO_MIGRATE"),
        llm_providers=tuple(name.lower() for name in _csv_values("LLM_PROVIDERS", ("gemini",))),
        llm_purpose_tiers=(
            ("route", os.getenv("LLM_TIER_ROUTE", "fast").strip().lower()),
            (
                "criteria_extraction",
                os.getenv("LLM_TIER_CRITERIA_EXTRACTION", "fast").strip().lower(),
            ),
            ("sql_generation", os.getenv("LLM_TIER_SQL_GENERATION", "strong").strip().lower()),
            ("sql_correction", os.getenv("LLM_TIER_SQL_CORRECTION", "strong").strip().lower()),
            ("rag_answer", os.getenv("LLM_TIER_RAG_ANSWER", "strong").strip().lower()),
        ),
        gemini_model_fast=_optional_text("GEMINI_MODEL_FAST"),
        anthropic_api_key=os.getenv("ANTHROPIC_API_KEY") or None,
        anthropic_model=os.getenv("ANTHROPIC_MODEL", "claude-haiku-4-5-20251001").strip(),
        anthropic_model_fast=_optional_text("ANTHROPIC_MODEL_FAST"),
        ollama_base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434").strip(),
        ollama_model=_optional_text("OLLAMA_MODEL"),
        ollama_model_fast=_optional_text("OLLAMA_MODEL_FAST"),
        ollama_trusted_hosts=_csv_values("OLLAMA_TRUSTED_HOSTS", ()),
        llm_input_cost_per_million_usd=_optional_float("LLM_INPUT_COST_PER_MILLION_USD", None),
        llm_output_cost_per_million_usd=_optional_float("LLM_OUTPUT_COST_PER_MILLION_USD", None),
        rate_limit_window_seconds=_positive_int("RATE_LIMIT_WINDOW_SECONDS", 60),
        rate_limit_tabular_uploads=_positive_int("RATE_LIMIT_TABULAR_UPLOADS", 60),
        rate_limit_document_indexes=_positive_int("RATE_LIMIT_DOCUMENT_INDEXES", 20),
        rate_limit_analyses=_positive_int("RATE_LIMIT_ANALYSES", 60),
        rate_limit_messages=_positive_int("RATE_LIMIT_MESSAGES", 120),
        rate_limit_investigations=_positive_int("RATE_LIMIT_INVESTIGATIONS", 20),
        rate_limit_investigation_decisions=_positive_int("RATE_LIMIT_INVESTIGATION_DECISIONS", 60),
        embedding_cache_max_entries=_positive_int("EMBEDDING_CACHE_MAX_ENTRIES", 10_000),
        investigation_routing_enabled=_flag("INVESTIGATION_ROUTING_ENABLED"),
        investigation_model_provider=os.getenv("INVESTIGATION_MODEL_PROVIDER", "none")
        .strip()
        .lower()
        or "none",
        investigation_model_activation=_flag("INVESTIGATION_MODEL_ACTIVATION"),
        investigation_durable_checkpoints=_flag("INVESTIGATION_DURABLE_CHECKPOINTS"),
        investigation_model_snapshot=_optional_text("INVESTIGATION_MODEL_SNAPSHOT"),
        investigation_model_review=_optional_text("INVESTIGATION_MODEL_REVIEW"),
        openai_api_key=os.getenv("OPENAI_API_KEY") or None,
    )
    settings.validate_identity_configuration()
    settings.validate_encryption_configuration()
    settings.validate_investigation_checkpoint_configuration()
    settings.validate_llm_pricing()
    settings.validate_llm_configuration()
    settings.validate_document_index_configuration()
    settings.validate_investigation_model_configuration()
    return settings


def _validate_web_origin(value: str) -> None:
    """Accept only a bare HTTPS origin; plain HTTP is allowed solely for loopback development."""
    parsed = urlparse(value)
    loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
    scheme_ok = parsed.scheme == "https" or (parsed.scheme == "http" and loopback)
    if (
        not scheme_ok
        or not parsed.netloc
        or parsed.username is not None
        or parsed.path not in {"", "/"}
        or parsed.params
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError(
            "WEB_ORIGIN must be a bare HTTPS origin (HTTP only for loopback), "
            "without a path, query, fragment, or credentials."
        )


def _positive_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 1:
        raise ValueError(f"{name} must be at least 1.")
    return value


def _integer(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be an integer.") from exc


def _optional_positive_int(name: str) -> int | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    value = int(raw)
    if value < 1:
        raise ValueError(f"{name} must be at least 1.")
    return value


def _non_negative_int(name: str, default: int) -> int:
    value = int(os.getenv(name, str(default)))
    if value < 0:
        raise ValueError(f"{name} cannot be negative.")
    return value


def _optional_float(name: str, default: float | None = None) -> float | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = float(raw)
    if value < 0:
        raise ValueError(f"{name} cannot be negative.")
    return value


def _optional_path(name: str) -> Path | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return Path(raw.strip())


def _optional_text(name: str) -> str | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    return raw.strip()


def _scopes(name: str) -> tuple[str, ...]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return ("openid",)
    return tuple(raw.split())


def _csv_values(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _positive_float(name: str, default: float) -> float:
    value = float(os.getenv(name, str(default)))
    if value <= 0:
        raise ValueError(f"{name} must be greater than zero.")
    return value


def _flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"true", "1", "yes"}


def _optional_hex_key(name: str, *, byte_length: int) -> bytes | None:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        value = bytes.fromhex(raw.strip())
    except ValueError as exc:
        raise ValueError(f"{name} must be a hexadecimal string.") from exc
    if len(value) != byte_length:
        raise ValueError(f"{name} must decode to exactly {byte_length} bytes.")
    return value
