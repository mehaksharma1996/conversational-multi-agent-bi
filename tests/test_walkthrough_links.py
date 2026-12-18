"""Interview walkthroughs stay short and every reference in them resolves (HIRE-4, #207)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WALKTHROUGHS = ROOT / "docs" / "walkthroughs"
INDEX = ROOT / "docs" / "README.md"
PAGES = sorted(WALKTHROUGHS.glob("*.md"))

LINK = re.compile(r"\]\(([^)#\s]+)(?:#[^)]*)?\)")
# `path/to/file.py::name` or `path/to/file.py` inside backticks.
CODE_REFERENCE = re.compile(
    r"`((?:apps|config|docs|evals|ops|packages|scripts|src|tests)/[\w./-]+?\.\w+)(?:::(\w+))?`"
)
# Roughly 200 words a minute: anything longer is not a ten-minute read.
MAX_WORDS = 2000


def _definition(name: str) -> re.Pattern[str]:
    return re.compile(
        rf"^\s*(?:async\s+def|def|class)\s+{re.escape(name)}\b|^{re.escape(name)}\s*[:=]",
        re.MULTILINE,
    )


def test_there_are_three_to_five_walkthroughs_reachable_from_the_index() -> None:
    assert 3 <= len(PAGES) <= 5
    index = INDEX.read_text(encoding="utf-8")
    indexed = [page for page in PAGES if f"(walkthroughs/{page.name})" in index]
    linked_from_indexed = {
        target for page in indexed for target in LINK.findall(page.read_text(encoding="utf-8"))
    }
    for page in PAGES:
        assert page in indexed or page.name in linked_from_indexed, page.name


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.stem)
def test_every_relative_link_resolves(page: Path) -> None:
    targets = [
        target
        for target in LINK.findall(page.read_text(encoding="utf-8"))
        if not target.startswith(("http://", "https://", "mailto:"))
    ]
    missing = [target for target in targets if not (page.parent / target).resolve().exists()]
    assert targets
    assert missing == []


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.stem)
def test_every_code_reference_resolves_to_a_file_and_definition(page: Path) -> None:
    references = CODE_REFERENCE.findall(page.read_text(encoding="utf-8"))
    unresolved: list[str] = []
    for path, name in references:
        source = ROOT / path
        if not source.is_file():
            unresolved.append(path)
        elif name and not _definition(name).search(source.read_text(encoding="utf-8")):
            unresolved.append(f"{path}::{name}")
    assert references
    assert unresolved == []


@pytest.mark.parametrize("page", PAGES, ids=lambda page: page.stem)
def test_each_walkthrough_is_short_and_states_its_limits(page: Path) -> None:
    text = page.read_text(encoding="utf-8")
    assert len(text.split()) <= MAX_WORDS
    assert "## Trade-offs and known limitations" in text
    assert "## What I would do next" in text
    assert "## Evidence" in text


def test_the_reference_pattern_rejects_a_missing_symbol(tmp_path: Path) -> None:
    source = tmp_path / "module.py"
    source.write_text("class Present:\n    def method(self) -> None: ...\nVALUE = 1\n")
    text = source.read_text()
    assert _definition("Present").search(text)
    assert _definition("method").search(text)
    assert _definition("VALUE").search(text)
    assert not _definition("Absent").search(text)
    assert not _definition("Pres").search(text)
