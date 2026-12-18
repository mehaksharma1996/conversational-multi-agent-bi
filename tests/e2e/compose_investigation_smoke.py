"""DEP-1 (#159) container smoke: one scripted investigation through nginx and the API image.

Runs inside the API container started with ``compose.e2e-investigation.yaml`` (test-only), so the
journey crosses nginx, the production API code and the real investigation boundaries, with the
scripted bounded adapters of ``tests/e2e/investigation_app.py`` in place of a model provider:

    python -m tests.e2e.compose_investigation_smoke --base-url http://web:8080

What it proves: the containerised investigation path works end to end and its approval boundaries
hold. What it cannot prove: that any production model is supported (PROD-1, #198) or that routing
should be on by default (it stays off outside this overlay). Any failed check exits non-zero.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import httpx

from tests.e2e.investigation_app import MODEL_CALL_LOG
from tests.investigation_api_client import (
    _approve,
    _approve_wave,
    _create,
    _proposal_over_http,
    _status,
    _until,
)

PAUSE_PROBE_SECONDS = 2.0


def _still(client: httpx.Client, identifier: str, status: str) -> dict[str, object]:
    """The investigation stays at ``status``: nothing advances it without a decision."""
    time.sleep(PAUSE_PROBE_SECONDS)
    body: dict[str, object] = client.get(f"/api/v1/investigations/{identifier}").json()
    assert body["status"] == status, f"advanced without a decision: {body['status']}"
    return body


def approved_journey(client: httpx.Client) -> None:
    _, conversation, message = _proposal_over_http(client)
    started = _create(client, conversation, message, key="dep1-approve")
    assert started.status_code == 202, started.text
    identifier = started.json()["id"]

    paused = _until(client, identifier, _status("awaiting_plan_approval", "failed"))
    assert paused["status"] == "awaiting_plan_approval", paused
    assert paused["proposal"] is not None and paused["sql_wave"] is None
    paused = _still(client, identifier, "awaiting_plan_approval")
    stale = _approve(client, paused, plan_digest="0" * 64)
    assert stale.status_code == 409, f"a stale plan digest was accepted: {stale.status_code}"

    approved = _approve(client, paused)
    assert approved.is_success, approved.text
    assert _approve(client, paused).status_code == 409, "a second plan decision was accepted"

    wave = _until(client, identifier, _status("awaiting_sql_approval", "failed"))
    assert wave["status"] == "awaiting_sql_approval", wave
    _still(client, identifier, "awaiting_sql_approval")
    assert _approve_wave(client, identifier).status_code == 202

    done = _until(client, identifier, _status("completed", "completed_partial", "failed"))
    assert done["status"] == "completed", done
    report = done["report"]
    assert report is not None and report["investigation_status"] == "completed", report


def rejected_journey(client: httpx.Client) -> None:
    _, conversation, message = _proposal_over_http(client)
    started = _create(client, conversation, message, key="dep1-reject")
    assert started.status_code == 202, started.text
    identifier = started.json()["id"]
    paused = _until(client, identifier, _status("awaiting_plan_approval", "failed"))
    assert paused["status"] == "awaiting_plan_approval", paused

    rejected = _approve(client, paused, decision="reject")
    assert rejected.is_success, rejected.text
    stopped = _still(client, identifier, "plan_rejected")
    assert stopped["sql_wave"] is None and stopped["report"] is None, stopped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--base-url", default="http://web:8080")
    args = parser.parse_args(argv)
    data = Path(os.environ["E2E_DATA_DIR"])
    with httpx.Client(base_url=args.base_url, trust_env=False, timeout=30) as client:
        ready = client.get("/health/ready")
        assert ready.is_success, f"the stack is not ready: {ready.status_code}"
        approved_journey(client)
        print("PASS approved investigation: plan and SQL approvals, one report")
        rejected_journey(client)
        print("PASS rejected investigation: no SQL wave, no report")
    assert not (data / MODEL_CALL_LOG).exists(), "the ordinary model was called"
    print("PASS no model provider call")
    return 0


if __name__ == "__main__":
    sys.exit(main())
