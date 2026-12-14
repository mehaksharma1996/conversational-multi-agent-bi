"""Synthetic DEP-1 evidence only. These checks never read a real deployment."""

import pytest

from scripts.deployment_evidence import persistence_blockers

PRODUCTION: dict[str, object] = {
    "deployment_class": "confidential_production",
    "api_auth_mode": "oidc",
    "document_index_backend": "sqlite",
    "key_valid": True,
    "sqlite_encrypted": True,
    "document_index_encrypted": True,
    "index_canary_passed": True,
}


def test_complete_synthetic_record() -> None:
    assert persistence_blockers(PRODUCTION) == ()


@pytest.mark.parametrize("profile", ["local", "synthetic"])
def test_only_nonproduction_local_use_can_omit_encryption_evidence(profile: str) -> None:
    record = {"deployment_class": profile, "api_auth_mode": "local"}
    assert persistence_blockers(record) == ()
    assert "key_valid" in persistence_blockers({**record, "api_auth_mode": "oidc"})


def test_production_cannot_opt_out_by_selecting_local_auth() -> None:
    record = {**PRODUCTION, "api_auth_mode": "local", "key_valid": False}
    assert persistence_blockers(record) == ("production_local_identity", "key_valid")


@pytest.mark.parametrize("field", list(PRODUCTION))
def test_missing_or_malformed_facts_block_without_echoing_values(field: str) -> None:
    record = PRODUCTION.copy()
    del record[field]
    assert persistence_blockers(record)
    for value in (False, None, 1, "true", "sensitive-placeholder"):
        result = persistence_blockers({**record, field: value})
        assert result
        assert "sensitive-placeholder" not in repr(result)


@pytest.mark.parametrize("backend", ["chroma", "pgvector"])
def test_other_backends_cannot_borrow_sqlite_proof(backend: str) -> None:
    assert persistence_blockers({**PRODUCTION, "document_index_backend": backend}) == (
        "sqlite_index_evidence_required",
    )
