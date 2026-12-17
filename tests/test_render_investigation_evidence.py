"""The HIRE-2 scripted evidence report stays generated from committed fixtures (#205)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from scripts import render_investigation_evidence as evidence


def test_committed_report_matches_the_rendered_fixtures() -> None:
    committed = evidence.REPORT.read_text(encoding="utf-8")

    assert evidence.render() == committed


def test_check_mode_reports_a_match(capsys: pytest.CaptureFixture[str]) -> None:
    import sys

    argv = sys.argv
    sys.argv = ["render_investigation_evidence", "--check"]
    try:
        assert evidence.main() == 0
    finally:
        sys.argv = argv
    assert "Report matches" in capsys.readouterr().out


def test_a_live_baseline_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fixtures = tmp_path / "v1"
    shutil.copytree(evidence.FIXTURES, fixtures)
    baseline_path = fixtures / "trajectory-baseline.json"
    baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    baseline["evidence"]["model_is_live"] = True
    baseline_path.write_text(json.dumps(baseline), encoding="utf-8")
    monkeypatch.setattr(evidence, "FIXTURES", fixtures)

    with pytest.raises(ValueError, match="scripted baseline"):
        evidence.render()
