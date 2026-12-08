"""Full stack: real uvicorn server + real DockerRunner + fake docker CLI that behaves like gvd-scan."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn
from conftest import AUTH, TERMINAL, fake_docker_cmd, make_settings
from fastapi import HTTPException

from gvd_core.api import _limited_receive
from gvd_core.main import create_app


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[str]:
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(tmp_path / "docker-state"))
    monkeypatch.setenv("FAKE_SCAN_MODE", getattr(request, "param", "ok"))
    port = free_port()
    base = f"http://127.0.0.1:{port}"
    settings = make_settings(
        tmp_path,
        docker_cmd=fake_docker_cmd(),
        delivery="callback",
        callback_base_url=base,
        callback_grace_s=5,
        job_timeout_s=60,
    )
    config = uvicorn.Config(create_app(settings), host="127.0.0.1", port=port, log_level="warning")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not srv.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    yield base
    srv.should_exit = True
    thread.join(20)


def wait(base: str, job_id: str) -> dict:
    deadline = time.monotonic() + 60
    while True:
        job = httpx.get(f"{base}/api/v1/jobs/{job_id}", headers=AUTH).json()
        if job["status"] in TERMINAL:
            return job
        assert time.monotonic() < deadline, job
        time.sleep(0.1)


def test_callback_round_trip(server: str, tmp_path: Path) -> None:
    response = httpx.post(
        f"{server}/api/v1/jobs",
        headers=AUTH,
        json={"repo_url": "https://github.com/org/repo", "ref": "main", "git_token": "ghp-secret-value"},
    )
    assert response.status_code == 202
    job_id = response.json()["id"]
    job = wait(server, job_id)
    assert job["status"] == "completed", job
    assert job["exit_code"] == 0 and job["reports_available"]
    assert {t["name"] for t in job["tool_results"]} == {"gitleaks", "syft", "ggshield", "semgrep"}

    recorded = json.loads((tmp_path / "docker-state" / f"gvd-job-{job_id}.json").read_text())
    assert recorded["env"]["GIT_TOKEN"] == "ghp-secret-value"
    assert recorded["env"]["CALLBACK_URL"] == f"{server}/api/v1/jobs/{job_id}/reports"
    assert "ghp-secret-value" not in " ".join(recorded["argv"])
    assert recorded["scanner_args"] == ["--ref", "main", "https://github.com/org/repo"]

    files = httpx.get(f"{server}/api/v1/jobs/{job_id}/reports/files", headers=AUTH).json()
    assert "summary.json" in {f["path"] for f in files}
    log = httpx.get(f"{server}/api/v1/jobs/{job_id}/logs", headers=AUTH).text
    assert "scanning https://github.com/org/repo" in log


@pytest.mark.parametrize("server", ["exit:1"], indirect=True)
def test_clone_failure_round_trip(server: str) -> None:
    job_id = httpx.post(f"{server}/api/v1/jobs", headers=AUTH, json={"repo_url": "https://h/r"}).json()["id"]
    job = wait(server, job_id)
    assert job["status"] == "failed" and job["exit_code"] == 1 and "clone failed" in job["error"]


@pytest.mark.parametrize("server", ["garbage"], indirect=True)
def test_garbage_callback_round_trip(server: str) -> None:
    job_id = httpx.post(f"{server}/api/v1/jobs", headers=AUTH, json={"repo_url": "https://h/r"}).json()["id"]
    job = wait(server, job_id)
    assert job["status"] == "failed" and job["exit_code"] == 3 and "invalid report archive" in job["error"]


@pytest.mark.parametrize("server", ["sleep"], indirect=True)
def test_cancel_round_trip(server: str, tmp_path: Path) -> None:
    job_id = httpx.post(f"{server}/api/v1/jobs", headers=AUTH, json={"repo_url": "https://h/r"}).json()["id"]
    state = tmp_path / "docker-state" / f"gvd-job-{job_id}.json"
    deadline = time.monotonic() + 30
    while not state.exists():
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert httpx.post(f"{server}/api/v1/jobs/{job_id}/cancel", headers=AUTH).status_code == 202
    job = wait(server, job_id)
    assert job["status"] == "cancelled" and job["exit_code"] == 137
    assert (tmp_path / "docker-state" / f"gvd-job-{job_id}.killed").exists()


def test_limited_receive() -> None:
    messages = [
        {"type": "http.request", "body": b"x" * 6, "more_body": True},
        {"type": "http.request", "body": b"x" * 6, "more_body": False},
    ]

    async def receive() -> dict:
        return messages.pop(0)

    async def go() -> None:
        limited = _limited_receive(receive, 10)
        assert (await limited())["body"] == b"x" * 6
        with pytest.raises(HTTPException) as exc:
            await limited()
        assert exc.value.status_code == 413

    asyncio.run(go())
