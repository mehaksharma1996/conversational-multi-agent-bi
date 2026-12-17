"""Streamlit entry point for the Conversational BI Platform."""

from __future__ import annotations

from uuid import uuid4

from config.runtime import load_runtime_dotenv
from config.tracing_guard import enforce_local_only_tracing

# Streamlit reruns this module. Loading is idempotent because existing process values win.
load_runtime_dotenv()
# Refuse external LangSmith/LangChain tracing before any graph or tracing client exists.
enforce_local_only_tracing()

import streamlit as st  # noqa: E402 - runtime dotenv must load before framework imports

from config.settings import get_settings  # noqa: E402
from src.documents.sqlite_index import configure_vector_cache  # noqa: E402
from src.memory.session_keys import SESSION_ID, UPLOADER_GENERATION  # noqa: E402
from src.memory.state_management import clear_all_workflow_state  # noqa: E402
from src.storage.session_cleanup import (  # noqa: E402
    maybe_run_periodic_cleanup,
    renew_session_heartbeat,
    touch_session_heartbeat,
)
from src.ui.chat_panel import render_chat_panel  # noqa: E402
from src.ui.dashboard import render_dashboard  # noqa: E402
from src.ui.upload_panel import render_upload_panel  # noqa: E402
from src.utils.identity import LOCAL_DEV_TENANT_ID, derive_tenant_id  # noqa: E402


def configure_page() -> None:
    st.set_page_config(
        page_title="Conversational BI Platform",
        page_icon="BI",
        layout="wide",
        initial_sidebar_state="expanded",
    )


def _auth_configured() -> bool:
    """Return True only if a real secrets.toml with an [auth] section exists.

    st.secrets raises StreamlitSecretNotFoundError on any access (including
    "in") when no secrets file exists at all, which is the default local-dev
    and CI case. load_if_toml_exists() is the same primitive Streamlit's own
    st.login() implementation uses to distinguish "no file" (fall back) from
    "file present but malformed" (let it raise, fail loud).
    """
    if not st.secrets.load_if_toml_exists():
        return False
    return "auth" in st.secrets


def _resolve_tenant_id() -> str | None:
    """Gate the app behind login when configured; otherwise use the local tenant.

    Returns None if a login wall was rendered and the caller should stop.
    """
    if not _auth_configured():
        st.sidebar.warning(
            "Running without authentication (local/dev mode). Configure "
            ".streamlit/secrets.toml before hosting this app for multiple users."
        )
        return LOCAL_DEV_TENANT_ID

    if not st.user.is_logged_in:
        st.title("Conversational Business Intelligence Workbench")
        st.write("Sign in to continue.")
        st.button("Log in", on_click=st.login)
        return None

    with st.sidebar:
        st.caption(f"Logged in as {st.user.email}")
        st.button("Log out", on_click=st.logout)
    return derive_tenant_id(st.user.sub)


def main() -> None:
    print("Starting Conversational BI Platform")
    configure_page()
    tenant_id = _resolve_tenant_id()
    if tenant_id is None:
        return

    base_settings = get_settings()
    if SESSION_ID in st.session_state:
        settings = base_settings.for_session(tenant_id, st.session_state[SESSION_ID])
        if settings.session_dir is None or not renew_session_heartbeat(
            settings.session_dir, base_settings.session_retention_hours
        ):
            clear_all_workflow_state(st.session_state)
            st.session_state[UPLOADER_GENERATION] = st.session_state.get(UPLOADER_GENERATION, 0) + 1
            del st.session_state[SESSION_ID]
    if SESSION_ID not in st.session_state:
        st.session_state[SESSION_ID] = uuid4().hex
        settings = base_settings.for_session(tenant_id, st.session_state[SESSION_ID])
        if settings.session_dir is not None:
            touch_session_heartbeat(settings.session_dir)
    if settings.document_index_backend == "sqlite":
        configure_vector_cache(settings.document_index_cache_max_mb)

    maybe_run_periodic_cleanup(
        base_settings.app_data_dir,
        base_settings.session_retention_hours,
        interval_seconds=base_settings.session_cleanup_interval_minutes * 60,
        exclude_session_ids={st.session_state[SESSION_ID]},
    )

    if settings.sqlite_encryption_key is None:
        st.sidebar.warning(
            "Data at rest is not encrypted. Set APP_ENCRYPTION_KEY before hosting "
            "this app with sensitive data."
        )

    st.title("Conversational Business Intelligence Workbench")
    st.caption(
        "Upload business data and PDFs, then coordinate deterministic analytics, "
        "read-only SQL, document retrieval, and report workflows."
    )

    with st.sidebar:
        render_upload_panel(settings=settings)

    render_dashboard(settings=settings)
    render_chat_panel(settings=settings)


if __name__ == "__main__":
    main()
