"""Offline DEP-1 review of redacted evidence, independent of runtime settings.

The caller supplies facts from one run. Never pass secrets, configuration dumps,
or raw telemetry. No production authorization is implied by an empty result.
"""

from collections.abc import Mapping

_PRODUCTION_CHECKS = (
    "key_valid",
    "sqlite_encrypted",
    "document_index_encrypted",
    "index_canary_passed",
)


def persistence_blockers(evidence: Mapping[str, object]) -> tuple[str, ...]:
    """Return only fixed reason codes, never supplied values or unknown field names."""
    profile = evidence.get("deployment_class")
    if profile not in ("local", "synthetic", "confidential_production"):
        return ("deployment_class",)

    auth = evidence.get("api_auth_mode")
    blockers: list[str] = []
    if auth not in ("local", "oidc"):
        blockers.append("api_auth_mode")

    # Retain the SEC-2 OIDC proxy while the explicit runtime profile is pending.
    # A local identity cannot lower the production key requirement.
    if profile == "confidential_production" or auth == "oidc":
        if auth == "local":
            blockers.append("production_local_identity")
        if evidence.get("document_index_backend") != "sqlite":
            blockers.append("sqlite_index_evidence_required")
        blockers.extend(name for name in _PRODUCTION_CHECKS if evidence.get(name) is not True)
    return tuple(blockers)
