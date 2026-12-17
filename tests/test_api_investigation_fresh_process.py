"""The scripted INV-12 approval journey over HTTP across fresh server processes."""

from __future__ import annotations

import socket
import subprocess
import sys
import sysconfig
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx

from scripts.offline_execution import offline_environment
from tests.e2e.investigation_app import CHECKPOINT_ADAPTER_LOG, MODEL_CALL_LOG
from tests.test_api_investigations import (
    _approve,
    _approve_wave,
    _create,
    _proposal_over_http,
    _status,
    _until,
)


@contextmanager
def _serve(data: Path) -> Iterator[httpx.Client]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    executable = sys.executable
    overrides = {"E2E_DATA_DIR": str(data)}
    creationflags = 0
    if sys.platform == "win32":
        creationflags = subprocess.CREATE_NO_WINDOW
        # Start the interpreter directly so terminating it also stops the API. The Windows
        # virtual environment executable can be a launcher for a separate Python process.
        executable = str(Path(sys.base_prefix) / "python.exe")
        overrides["PYTHONPATH"] = sysconfig.get_path("purelib")
    log = data / "api-process.log"
    with (
        log.open("w", encoding="utf-8") as output,
        subprocess.Popen(
            [
                executable,
                "-m",
                "uvicorn",
                "--factory",
                "tests.e2e.investigation_app:build_checkpoint_app",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
            ],
            cwd=data,
            env=offline_environment(isolated_cwd=data, overrides=overrides),
            stdout=output,
            stderr=subprocess.STDOUT,
            creationflags=creationflags,
        ) as server,
        httpx.Client(base_url=f"http://127.0.0.1:{port}", trust_env=False, timeout=10) as client,
    ):
        try:
            deadline = time.monotonic() + 45
            while server.poll() is None and time.monotonic() < deadline:
                try:
                    ready = client.get("/health/ready", timeout=1).is_success
                except httpx.TransportError:
                    ready = False
                if ready:
                    yield client
                    return
                time.sleep(0.1)
            tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-12:]
            raise AssertionError("Checkpoint API failed to become ready.\n" + "\n".join(tail))
        finally:
            if server.poll() is None:
                server.terminate()
                try:
                    server.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait(timeout=10)
            with socket.socket() as probe:
                probe.settimeout(2)
                assert probe.connect_ex(("127.0.0.1", port)) != 0, "API still listening after stop"


def test_plan_pause_survives_process_restart_and_requires_exactly_one_fresh_decision(
    tmp_path: Path,
) -> None:
    calls = tmp_path / CHECKPOINT_ADAPTER_LOG
    with _serve(tmp_path) as client:
        _, conversation, message = _proposal_over_http(client)
        started = _create(client, conversation, message)
        assert started.status_code == 202
        identifier = started.json()["id"]
        route = f"/api/v1/investigations/{identifier}"
        paused = _until(client, identifier, _status("awaiting_plan_approval", "failed"))
        assert paused["status"] == "awaiting_plan_approval"
        assert calls.read_text(encoding="utf-8").splitlines() == ["plan"]
    with _serve(tmp_path) as client:
        restored = client.get(route).json()
        assert restored["status"] == "awaiting_plan_approval"
        assert restored["proposal"] == paused["proposal"]
        assert restored["plan_digest"] == paused["plan_digest"]
        assert restored["job_id"] is None and restored["sql_wave"] is None
        assert calls.read_text(encoding="utf-8").splitlines() == ["plan"]
        approved = _approve(client, restored)
        assert approved.is_success, approved.text
        assert _approve(client, restored).status_code == 409
        wave = _until(client, identifier, _status("awaiting_sql_approval", "failed"))
        assert wave["status"] == "awaiting_sql_approval"
        assert _approve_wave(client, identifier).status_code == 202
        completed = _until(client, identifier, _status("completed", "completed_partial", "failed"))
        assert completed["status"] == "completed", completed
        assert completed["report"]["investigation_status"] == "completed"
    with _serve(tmp_path) as client:
        archived = client.get(route).json()
        assert archived["status"] == "completed" and archived["report"] == completed["report"]
        assert _approve(client, restored).status_code == 409
    assert calls.read_text(encoding="utf-8").splitlines() == ["plan", "execute"]
    assert not (tmp_path / MODEL_CALL_LOG).exists()
