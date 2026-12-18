"""Investigation journeys over plain HTTP, shared by the API tests and the smoke. Test-only.

Importable without pytest, so the container smoke (#159) can run in the API image.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from httpx import Client

from tests.test_utils import thread_stacks

QUESTION = "Why did customer churn increase last quarter?"
CSV = (
    b"transaction_date,amount,merchant,customer_id,quarter,segment,churned\n"
    b"2026-01-01,10,Shop A,C-1,Q1,smb,1\n"
    b"2026-01-02,75,Shop B,C-2,Q1,ent,0\n"
    b"2026-04-01,20,Shop A,C-3,Q2,smb,1\n"
    b"2026-04-02,30,Shop C,C-4,Q2,ent,1\n"
)


def _proposal_over_http(client: Client, *, workspace_id: str | None = None) -> tuple[str, str, str]:
    """A workspace, conversation, and INV-9 proposal message over a confirmed churn table."""
    if workspace_id is None:
        workspace_id = client.post("/api/v1/workspaces").json()["id"]
    upload = client.post(
        f"/api/v1/workspaces/{workspace_id}/tabular-uploads",
        files={"file": ("churn.csv", CSV, "text/csv")},
    )
    dataset_id = client.post(
        f"/api/v1/tabular-uploads/{upload.json()['id']}/dataset", json={}
    ).json()["id"]
    mapping = {
        "amount": "amount",
        "date": "transaction_date",
        "customer_id": "customer_id",
        "merchant": "merchant",
        "location": None,
        "label": None,
    }
    assert client.put(f"/api/v1/datasets/{dataset_id}/schema-mapping", json=mapping).is_success
    consent_path = f"/api/v1/workspaces/{workspace_id}/consent"
    notice = client.get(consent_path).json()["notice"]
    consent = client.put(
        consent_path,
        json={
            "accepted": True,
            "notice_version": notice["version"],
            "notice_digest": notice["digest"],
        },
    )
    assert consent.is_success, consent.text
    conversation_id = client.post(
        f"/api/v1/workspaces/{workspace_id}/conversations", json={"dataset_id": dataset_id}
    ).json()["id"]
    message = client.post(
        f"/api/v1/conversations/{conversation_id}/messages", json={"question": QUESTION}
    )
    assert message.status_code == 201 and message.json()["route"] == "investigation", message.text
    return workspace_id, conversation_id, message.json()["id"]


def _create(client: Client, conversation_id: str, message_id: str, key: str = "k1") -> Any:
    return client.post(
        f"/api/v1/conversations/{conversation_id}/investigations",
        json={"message_id": message_id},
        headers={"Idempotency-Key": key},
    )


def _until(client: Client, investigation_id: str, done: Callable[[dict[str, Any]], bool]) -> Any:
    deadline = time.monotonic() + 60  # generous: a cold first job imports models
    while True:
        body = client.get(f"/api/v1/investigations/{investigation_id}").json()
        if done(body):
            return body
        if time.monotonic() > deadline:
            raise AssertionError(_stalled(client, body))
        time.sleep(0.05)


def _stalled(client: Client, body: dict[str, Any]) -> str:
    """Why a wait timed out: the record, its linked job, and every thread's stack."""
    job = None
    if body.get("job_id"):
        job = client.get(f"/api/v1/jobs/{body['job_id']}").json()
    return f"investigation {body.get('status')!r} timed out; job={job}\n{thread_stacks()}"


def _status(*statuses: str) -> Callable[[dict[str, Any]], bool]:
    return lambda body: body.get("status") in statuses


def _approve(client: Client, body: dict[str, Any], **overrides: Any) -> Any:
    decision = {
        "decision": "approve",
        "plan_digest": body["plan_digest"],
        "authority_epoch": body["authority_epoch"],
    }
    return client.post(
        f"/api/v1/investigations/{body['id']}/plan-decision", json=decision | overrides
    )


def _approve_wave(client: Client, investigation_id: str, choice: str = "approve") -> Any:
    wave = client.get(f"/api/v1/investigations/{investigation_id}/sql-wave").json()
    items = [
        {"task_id": item["task_id"], "sql_fingerprint": item["sql_fingerprint"], "decision": choice}
        for item in wave["items"]
    ]
    return client.post(
        f"/api/v1/investigations/{investigation_id}/sql-wave",
        json={"wave_id": wave["wave_id"], "wave_digest": wave["wave_digest"], "items": items},
    )
