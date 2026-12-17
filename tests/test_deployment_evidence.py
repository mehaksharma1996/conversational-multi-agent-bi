"""Synthetic DEP-1 evidence only. These checks never read a real deployment."""

import json
from pathlib import Path

import pytest

from scripts.deployment_evidence import confidential_release_blockers, main, persistence_blockers

PRODUCTION: dict[str, object] = {
    "deployment_class": "confidential_production",
    "api_auth_mode": "oidc",
    "document_index_backend": "sqlite",
    "key_valid": True,
    "sqlite_encrypted": True,
    "document_index_encrypted": True,
    "index_canary_passed": True,
    "commit": "0" * 40,
    "image_digest": "sha256:" + "a" * 64,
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


class _EqualsEverything(str):
    """A malformed fact that claims equality with any string."""

    def __eq__(self, other: object) -> bool:
        return True

    __hash__ = str.__hash__


@pytest.mark.parametrize("field", ["deployment_class", "api_auth_mode", "document_index_backend"])
def test_string_subclasses_cannot_impersonate_a_declaration(field: str) -> None:
    assert persistence_blockers({**PRODUCTION, field: _EqualsEverything("x")})


def test_a_non_mapping_record_is_refused_without_raising() -> None:
    records: tuple[object, ...] = (None, [], "confidential_production", PRODUCTION.items())
    for record in records:
        assert persistence_blockers(record) == ("evidence",)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("commit", "0" * 39),
        ("commit", "A" * 40),
        ("commit", "0" * 40 + "\n"),
        ("image_digest", "a" * 64),
        ("image_digest", "sha256:" + "a" * 63),
        ("image_digest", "conversational-bi/api:local"),
    ],
)
def test_production_records_must_name_the_exact_build(field: str, value: str) -> None:
    assert persistence_blockers({**PRODUCTION, field: value}) == (field,)


@pytest.mark.parametrize("profile", ["local", "synthetic"])
def test_nonproduction_records_do_not_need_build_provenance(profile: str) -> None:
    keyed = {k: v for k, v in PRODUCTION.items() if k not in {"commit", "image_digest"}}
    assert persistence_blockers({**keyed, "deployment_class": profile}) == ()


RELEASE: dict[str, object] = {
    "backup_consistency": "quiesced",
    "legacy_plaintext": "absent",
    "model_execution": "disabled",
    "mcp_journal": "mcp_disabled",
    "oidc_authorization_verified": True,
    "scripted_containers_smoke_passed": True,
}


def test_complete_synthetic_release_evidence_admits_both_supported_control_paths() -> None:
    assert confidential_release_blockers({**PRODUCTION, **RELEASE}) == ()
    assert (
        confidential_release_blockers(
            {
                **PRODUCTION,
                **RELEASE,
                "backup_consistency": "consistent_snapshot",
                "legacy_plaintext": "migrated_and_plaintext_removed",
                "model_execution": "bounded_verified",
                "mcp_journal": "restrictions_verified",
            }
        )
        == ()
    )


@pytest.mark.parametrize("field", RELEASE)
def test_complete_persistence_cannot_substitute_for_release_controls(field: str) -> None:
    record = {**PRODUCTION, **RELEASE}
    del record[field]
    assert confidential_release_blockers(record) == (field,)
    for value in (_EqualsEverything("x"), 1, False, "sensitive-placeholder"):
        assert confidential_release_blockers({**record, field: value}) == (field,)


def test_release_checks_keep_persistence_and_classification_blockers() -> None:
    assert confidential_release_blockers(None) == ("evidence",)
    assert confidential_release_blockers({**RELEASE, "api_auth_mode": "local"}) == (
        "deployment_class",
    )
    assert confidential_release_blockers(
        {**RELEASE, "deployment_class": "synthetic", "api_auth_mode": "local"}
    ) == ("confidential_classification_required",)
    assert confidential_release_blockers({**PRODUCTION, **RELEASE, "key_valid": False}) == (
        "key_valid",
    )


@pytest.mark.parametrize(
    ("record", "exit_code", "blockers"),
    [
        ({**PRODUCTION, **RELEASE}, 0, []),
        (
            {**PRODUCTION, **RELEASE, "legacy_plaintext": "private-record-value"},
            1,
            ["legacy_plaintext"],
        ),
    ],
)
def test_cli_reports_only_fixed_codes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    record: dict[str, object],
    exit_code: int,
    blockers: list[str],
) -> None:
    path = tmp_path / "private-record-name.json"
    path.write_text(json.dumps(record), encoding="utf-8")

    assert main([str(path)]) == exit_code
    output = capsys.readouterr()
    assert json.loads(output.out) == {"blockers": blockers}
    assert output.err == ""


@pytest.mark.parametrize(
    "text",
    [
        None,
        '{"private-record-value":',
        '{"key_valid": false, "key_valid": true}',
        '{"unexpected": NaN}',
    ],
)
def test_cli_refuses_unreadable_or_ambiguous_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], text: str | None
) -> None:
    path = tmp_path / "private-record-name.json"
    if text is not None:
        path.write_text(text, encoding="utf-8")

    assert main([str(path)]) == 2
    output = capsys.readouterr()
    assert json.loads(output.out) == {"blockers": ["invalid_evidence_json"]}
    assert output.err == ""
