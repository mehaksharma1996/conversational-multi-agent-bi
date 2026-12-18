"""Scripted SQL-gateway fakes (INV-3 S6). Test-only.

Importable without pytest, so the container smoke (#159) can run in the API image.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from packages.investigation.state import InvestigationScope
from src.llm.base import LLMResponse
from src.storage.sqlite_store import SQLiteStore, StoredTable
from tests.investigation_gateway_fakes import ExactAdapter
from tests.test_utils import isolated_database_path

CANARY = "CANARY-row-value-4417"
GOOD_SQL = 'SELECT "quarter", AVG("churned") AS churn_rate FROM "uploaded_data" GROUP BY "quarter"'


def _table(**extra: list[object]) -> StoredTable:
    data: dict[str, list[object]] = {
        "quarter": ["Q1", "Q1", "Q2", "Q2"],
        "segment": ["smb", "ent", "smb", CANARY],
        "churned": [1, 0, 1, 1],
    }
    return SQLiteStore(isolated_database_path("inv_sql")).save_dataframe(pd.DataFrame(data | extra))


@dataclass(eq=False)
class ScriptedSQL(ExactAdapter):
    """The honest exact adapter, answering each call with the next scripted SQL text."""

    script: list[str] = field(default_factory=lambda: [GOOD_SQL])

    def generate_once(self, prompt: str, *, max_output_tokens: int) -> LLMResponse:
        self.text = self.script[min(len(self.prompts), len(self.script) - 1)]
        return super().generate_once(prompt, max_output_tokens=max_output_tokens)


class TableResolverSpy:
    def __init__(self, table: StoredTable | None, error: Exception | None = None) -> None:
        self.table = table
        self.error = error
        self.calls: list[tuple[InvestigationScope, int]] = []

    def resolve(self, scope: InvestigationScope, epoch: int) -> StoredTable | None:
        self.calls.append((scope, epoch))
        if self.error is not None:
            raise self.error
        return self.table
