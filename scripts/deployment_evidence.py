"""Offline DEP-1 review of redacted evidence, independent of runtime settings.

The caller supplies facts from one run. Never pass secrets, configuration dumps,
or raw telemetry. No production authorization is implied by an empty result.

Run `python -m scripts.deployment_evidence <redacted-evidence.json>` to review
a confidential release record. Exit 0 means all declared facts pass this
offline check, 1 means the record has blockers, and 2 means it could not be
read as unambiguous JSON. The JSON output contains only fixed blocker codes.
"""

import argparse
import json
import re
from collections.abc import Mapping
from pathlib import Path

_CLASSES = ("local", "synthetic", "confidential_production")
_AUTH_MODES = ("local", "oidc")
_PRODUCTION_CHECKS = (
    "key_valid",
    "sqlite_encrypted",
    "document_index_encrypted",
    "index_canary_passed",
)
# A production record must name the exact build it describes, or its facts cannot be
# tied to the release image the canary has to be repeated against.
_PROVENANCE = (
    ("commit", re.compile(r"[0-9a-f]{40}")),
    ("image_digest", re.compile(r"sha256:[0-9a-f]{64}")),
)
_RELEASE_DECLARATIONS = (
    ("backup_consistency", ("quiesced", "consistent_snapshot")),
    ("legacy_plaintext", ("absent", "removed", "migrated_and_plaintext_removed")),
    ("model_execution", ("disabled", "bounded_verified")),
    ("mcp_journal", ("mcp_disabled", "restrictions_verified")),
)
_RELEASE_CHECKS = ("oidc_authorization_verified", "scripted_containers_smoke_passed")


def _exact_text(value: object, allowed: tuple[str, ...]) -> str | None:
    """Accept only a plain ``str`` from ``allowed``; subclasses cannot redefine equality."""
    if type(value) is str and value in allowed:
        return value
    return None


def persistence_blockers(evidence: object) -> tuple[str, ...]:
    """Return only fixed reason codes, never supplied values or unknown field names."""
    if not isinstance(evidence, Mapping):
        return ("evidence",)
    profile = _exact_text(evidence.get("deployment_class"), _CLASSES)
    if profile is None:
        return ("deployment_class",)

    auth = _exact_text(evidence.get("api_auth_mode"), _AUTH_MODES)
    blockers: list[str] = []
    if auth is None:
        blockers.append("api_auth_mode")

    # Retain the SEC-2 OIDC proxy while the explicit runtime profile is pending.
    # A local identity cannot lower the production key requirement.
    if profile == "confidential_production" or auth == "oidc":
        if auth == "local":
            blockers.append("production_local_identity")
        if _exact_text(evidence.get("document_index_backend"), ("sqlite",)) is None:
            blockers.append("sqlite_index_evidence_required")
        blockers.extend(name for name in _PRODUCTION_CHECKS if evidence.get(name) is not True)
    if profile == "confidential_production":
        for name, pattern in _PROVENANCE:
            value = evidence.get(name)
            if type(value) is not str or pattern.fullmatch(value) is None:
                blockers.append(name)
    return tuple(blockers)


def confidential_release_blockers(evidence: object) -> tuple[str, ...]:
    """Review redacted release facts in addition to the existing persistence checks.

    All fields must describe the same release. A backup needs an enforced quiescence window or a
    verified consistent snapshot. Legacy plaintext must be absent or have a verified disposition.
    Model execution and MCP require positive evidence of disablement or the relevant controls.
    A record with model execution disabled cannot support a real-model readiness claim.
    """
    blockers = persistence_blockers(evidence)
    if not isinstance(evidence, Mapping) or blockers == ("deployment_class",):
        return blockers
    if _exact_text(evidence.get("deployment_class"), _CLASSES) != "confidential_production":
        return (*blockers, "confidential_classification_required")
    release_blockers = [
        field
        for field, accepted in _RELEASE_DECLARATIONS
        if _exact_text(evidence.get(field), accepted) is None
    ]
    release_blockers.extend(field for field in _RELEASE_CHECKS if evidence.get(field) is not True)
    return (*blockers, *release_blockers)


def _unique_object(members: list[tuple[str, object]]) -> dict[str, object]:
    record = dict(members)
    if len(record) != len(members):
        raise ValueError("duplicate JSON member")
    return record


def _invalid_constant(_constant: str) -> object:
    raise ValueError("invalid JSON constant")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check a redacted DEP-1 release record.")
    parser.add_argument("record", type=Path, help="Path to the redacted JSON record")
    args = parser.parse_args(argv)
    try:
        with args.record.open(encoding="utf-8") as source:
            evidence = json.load(
                source, object_pairs_hook=_unique_object, parse_constant=_invalid_constant
            )
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"blockers": ["invalid_evidence_json"]}))
        return 2

    blockers = confidential_release_blockers(evidence)
    print(json.dumps({"blockers": blockers}))
    return int(bool(blockers))


if __name__ == "__main__":
    raise SystemExit(main())
