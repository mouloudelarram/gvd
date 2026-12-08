from __future__ import annotations

import asyncio
import io
import json
import tarfile
import threading
from pathlib import Path

import pytest
from conftest import AUTH, FakeRunner, create_job, make_settings, wait_status
from fastapi.testclient import TestClient
from reportfixtures import COMMIT, make_report_tar, summary_for

from gvd_core.db import Database
from gvd_core.runner import RunResult, ScanSpec


# ------------------------------------------------------------------ auth / health / validation
def test_healthz_without_auth(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}


@pytest.mark.parametrize(
    "headers", [{}, {"Authorization": "Bearer wrong-token-xxxxxxxx"}, {"Authorization": "Basic x"}]
)
def test_api_requires_token(client: TestClient, headers: dict[str, str]) -> None:
    for method, path in [("get", "/api/v1/jobs"), ("post", "/api/v1/jobs"), ("get", f"/api/v1/jobs/{'a' * 32}")]:
        response = client.request(method, path, headers=headers, json={"repo_url": "https://h/r"})
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


def test_unauthenticated_mode(client_factory, runner: FakeRunner) -> None:
    client = client_factory(api_token=None, allow_unauthenticated=True)
    assert client.get("/api/v1/jobs").status_code == 200


def test_create_job_validation(client: TestClient, runner: FakeRunner) -> None:
    for body in [
        {"repo_url": "http://h/r"},
        {"repo_url": "https://h/r", "ref": "--x"},
        {"repo_url": "https://h/r", "tools": ["nope"]},
        {"repo_url": "https://h/r", "extra": 1},
        {},
    ]:
        assert client.post("/api/v1/jobs", json=body, headers=AUTH).status_code == 422, body
    assert runner.specs == []


def test_allowed_hosts(client_factory) -> None:
    client = client_factory(allowed_git_hosts=frozenset({"github.com"}))
    assert create_job(client)["status"] in {"queued", "running", "completed"}
    response = client.post("/api/v1/jobs", json={"repo_url": "https://evil.com/r"}, headers=AUTH)
    assert response.status_code == 422 and "not allowed" in response.text


@pytest.mark.parametrize("bad_id", ["x" * 32, "A" * 32, "a" * 31, "..%2F..%2Fetc"])
def test_invalid_job_id(client: TestClient, bad_id: str) -> None:
    assert client.get(f"/api/v1/jobs/{bad_id}", headers=AUTH).status_code in {404, 422}


def test_unknown_job(client: TestClient) -> None:
    job = "f" * 32
    for method, path in [
        ("get", ""),
        ("post", "/cancel"),
        ("delete", ""),
        ("get", "/reports"),
        ("get", "/logs"),
        ("get", "/summary"),
        ("get", "/reports/files"),
    ]:
        assert client.request(method, f"/api/v1/jobs/{job}{path}", headers=AUTH).status_code == 404, path


# ------------------------------------------------------------------ stdout delivery
def test_stdout_flow_end_to_end(client: TestClient, runner: FakeRunner) -> None:
    created = create_job(client, ref="main", tools=["semgrep", "gitleaks"])
    assert created["tools"] == ["gitleaks", "semgrep"]
    job = wait_status(client, created["id"])
    assert job["status"] == "completed", job
    assert job["error"] is None and job["exit_code"] == 0
    assert job["commit"] == COMMIT
    assert job["totals"] == {"ok": 2, "skipped": 1, "error": 1}
    assert job["findings_total"] == 3 and job["reports_available"] is True
    assert job["started_at"] and job["finished_at"]
    assert [t["name"] for t in job["tool_results"]] == ["gitleaks", "syft", "ggshield", "semgrep"]
    assert job["tool_results"][3]["reason"] == "boom"

    spec = runner.specs[0]
    assert (spec.ref, spec.tools, spec.callback_url, spec.callback_token) == (
        "main",
        ["gitleaks", "semgrep"],
        None,
        None,
    )
    assert spec.container_name == f"gvd-job-{created['id']}"

    base = f"/api/v1/jobs/{created['id']}"
    archive = client.get(f"{base}/reports", headers=AUTH)
    assert archive.status_code == 200 and archive.headers["content-type"] == "application/gzip"
    with tarfile.open(fileobj=io.BytesIO(archive.content)) as tar:
        assert "./summary.json" in tar.getnames()

    files = client.get(f"{base}/reports/files", headers=AUTH).json()
    assert {f["path"] for f in files} == {"summary.json", "gitleaks.sarif", "logs/gitleaks.log"}
    sarif = client.get(f"{base}/reports/files/gitleaks.sarif", headers=AUTH)
    assert sarif.json()["version"] == "2.1.0"
    assert sarif.headers["x-content-type-options"] == "nosniff"
    assert client.get(f"{base}/reports/files/logs/gitleaks.log", headers=AUTH).text == "gitleaks ok\n"
    assert client.get(f"{base}/summary", headers=AUTH).json()["job_id"] == created["id"]
    for bad in ["../scanner.log", "..%2Fscanner.log", "logs/../../reports.tar.gz", "nope.json"]:
        assert client.get(f"{base}/reports/files/{bad}", headers=AUTH).status_code == 404, bad


def test_scanner_failure_is_reported(client: TestClient, runner: FakeRunner) -> None:
    async def fail(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        spec.log_path.write_text("[gvd] FATAL: clone failed\n")
        return RunResult(exit_code=1)

    runner.handler = fail
    job = wait_status(client, create_job(client)["id"])
    assert (job["status"], job["exit_code"]) == ("failed", 1)
    assert "clone failed" in job["error"] and job["reports_available"] is False
    assert client.get(f"/api/v1/jobs/{job['id']}/reports", headers=AUTH).status_code == 404
    assert "FATAL" in client.get(f"/api/v1/jobs/{job['id']}/logs", headers=AUTH).text


@pytest.mark.parametrize(
    ("result", "status", "message"),
    [
        (RunResult(exit_code=0), "failed", "without delivering reports"),
        (RunResult(exit_code=125), "failed", "docker could not start"),
        (RunResult(exit_code=99), "failed", "exited with code 99"),
        (RunResult(exit_code=None, error="cannot execute 'docker'"), "failed", "cannot execute"),
        (RunResult(exit_code=137, timed_out=True), "timeout", "job timeout"),
        (RunResult(exit_code=137, overflow=True), "failed", "report stream exceeded"),
    ],
)
def test_outcomes(client: TestClient, runner: FakeRunner, result: RunResult, status: str, message: str) -> None:
    async def handler(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        return result

    runner.handler = handler
    job = wait_status(client, create_job(client)["id"])
    assert job["status"] == status and message in job["error"], job


def test_invalid_stdout_archive(client: TestClient, runner: FakeRunner) -> None:
    async def garbage(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        assert spec.stdout_path is not None
        spec.stdout_path.write_bytes(make_report_tar("0" * 32))  # summary for another job
        return RunResult(exit_code=0)

    runner.handler = garbage
    job = wait_status(client, create_job(client)["id"])
    assert job["status"] == "failed" and "invalid reports" in job["error"] and "does not match" in job["error"]


def test_strict_exit_with_reports_is_completed(client: TestClient, runner: FakeRunner) -> None:
    async def strict(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        assert spec.stdout_path is not None
        spec.stdout_path.write_bytes(make_report_tar(spec.job_id))
        return RunResult(exit_code=4)

    runner.handler = strict
    job = wait_status(client, create_job(client)["id"])
    assert job["status"] == "completed" and "STRICT" in job["error"]


def test_runner_exception_marks_job_failed(client: TestClient, runner: FakeRunner) -> None:
    async def explode(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        raise RuntimeError("kaboom")

    runner.handler = explode
    job = wait_status(client, create_job(client)["id"])
    assert job["status"] == "failed" and "internal error" in job["error"]
    assert wait_status(client, create_job(client)["id"])["status"] == "failed"  # worker survived


# ------------------------------------------------------------------ concurrency, cancel, delete, list
def blocking_runner(runner: FakeRunner) -> tuple[threading.Event, threading.Event]:
    started, release = threading.Event(), threading.Event()

    async def handler(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        started.set()
        while not release.is_set():
            if stop.is_set():
                return RunResult(exit_code=137, stopped=True)
            await asyncio.sleep(0.02)
        assert spec.stdout_path is not None
        spec.stdout_path.write_bytes(make_report_tar(spec.job_id))
        return RunResult(exit_code=0)

    runner.handler = handler
    return started, release


def test_concurrency_limit_and_queue(client_factory, runner: FakeRunner) -> None:
    client = client_factory(max_concurrent_scans=1)
    started, release = blocking_runner(runner)
    first = create_job(client)
    assert started.wait(10)
    second = create_job(client)
    assert wait_status(client, first["id"], {"running"})["status"] == "running"
    assert client.get(f"/api/v1/jobs/{second['id']}", headers=AUTH).json()["status"] == "queued"
    release.set()
    assert wait_status(client, first["id"])["status"] == "completed"
    assert wait_status(client, second["id"])["status"] == "completed"


def test_queue_limit(client_factory, runner: FakeRunner) -> None:
    client = client_factory(max_concurrent_scans=1, max_queued_jobs=1)
    started, release = blocking_runner(runner)
    create_job(client)
    assert started.wait(10)
    create_job(client)
    response = client.post("/api/v1/jobs", json={"repo_url": "https://h/r"}, headers=AUTH)
    assert response.status_code == 429 and response.headers["retry-after"] == "60"
    release.set()


def test_cancel_queued_and_running(client_factory, runner: FakeRunner) -> None:
    client = client_factory(max_concurrent_scans=1)
    started, _release = blocking_runner(runner)
    running = create_job(client)
    assert started.wait(10)
    queued = create_job(client)

    response = client.post(f"/api/v1/jobs/{queued['id']}/cancel", headers=AUTH)
    assert response.status_code == 202 and response.json()["status"] == "cancelled"
    assert client.post(f"/api/v1/jobs/{running['id']}/cancel", headers=AUTH).status_code == 202
    job = wait_status(client, running["id"])
    assert job["status"] == "cancelled" and job["error"] == "cancelled by user"
    assert client.post(f"/api/v1/jobs/{running['id']}/cancel", headers=AUTH).status_code == 409
    assert len(runner.specs) == 1  # the cancelled queued job never started


def test_delete(client_factory, runner: FakeRunner, tmp_path: Path) -> None:
    client = client_factory(max_concurrent_scans=1)
    started, release = blocking_runner(runner)
    job = create_job(client)
    assert started.wait(10)
    assert client.delete(f"/api/v1/jobs/{job['id']}", headers=AUTH).status_code == 409
    release.set()
    wait_status(client, job["id"])
    job_dir = tmp_path / "data" / "jobs" / job["id"]
    assert job_dir.is_dir()
    assert client.delete(f"/api/v1/jobs/{job['id']}", headers=AUTH).status_code == 204
    assert client.get(f"/api/v1/jobs/{job['id']}", headers=AUTH).status_code == 404
    assert not job_dir.exists()


def test_list_pagination_and_filter(client: TestClient, runner: FakeRunner) -> None:
    ids = [create_job(client)["id"] for _ in range(5)]
    for job_id in ids:
        wait_status(client, job_id)
    page = client.get("/api/v1/jobs?limit=2&offset=1", headers=AUTH).json()
    assert page["total"] == 5 and page["limit"] == 2 and page["offset"] == 1
    assert [j["id"] for j in page["items"]] == list(reversed(ids))[1:3]
    assert client.get("/api/v1/jobs?status=completed", headers=AUTH).json()["total"] == 5
    assert client.get("/api/v1/jobs?status=failed", headers=AUTH).json()["total"] == 0
    assert client.get("/api/v1/jobs?status=bogus", headers=AUTH).status_code == 422
    assert client.get("/api/v1/jobs?limit=0", headers=AUTH).status_code == 422


def test_git_token_is_passed_but_never_stored(client: TestClient, runner: FakeRunner, tmp_path: Path) -> None:
    job = create_job(client, git_token="glpat-supersecret", git_username="oauth2")
    wait_status(client, job["id"])
    assert runner.specs[0].git_token == "glpat-supersecret" and runner.specs[0].git_username == "oauth2"
    assert "glpat-supersecret" not in json.dumps(client.get(f"/api/v1/jobs/{job['id']}", headers=AUTH).json())
    for path in (tmp_path / "data").glob("gvd-core.db*"):
        assert b"glpat-supersecret" not in path.read_bytes()


# ------------------------------------------------------------------ callback delivery
def callback_client(client_factory, runner: FakeRunner):
    client = client_factory(delivery="callback", callback_base_url="http://testserver")
    started, release = threading.Event(), threading.Event()

    async def handler(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        started.set()
        await asyncio.to_thread(release.wait, 10)
        return RunResult(exit_code=0)

    runner.handler = handler
    return client, started, release


def post_reports(client: TestClient, job_id: str, token: str, archive: bytes | None = None, **overrides):
    headers = {"Authorization": f"Bearer {token}", "X-GVD-Job-Id": job_id, **overrides.pop("headers", {})}
    data = {"job_id": overrides.pop("form_job_id", job_id)}
    files = {
        "summary": ("summary.json", json.dumps(summary_for(job_id)), "application/json"),
        "reports": (
            f"{job_id}.tar.gz",
            archive if archive is not None else make_report_tar(job_id),
            "application/gzip",
        ),
    }
    return client.post(f"/api/v1/jobs/{job_id}/reports", headers=headers, data=data, files=files)


def test_callback_flow(client_factory, runner: FakeRunner) -> None:
    client, started, release = callback_client(client_factory, runner)
    job_id = create_job(client)["id"]
    assert started.wait(10)
    spec = runner.specs[0]
    assert spec.stdout_path is None and spec.callback_url == f"http://testserver/api/v1/jobs/{job_id}/reports"
    token = spec.callback_token
    assert token and len(token) >= 40

    assert post_reports(client, job_id, "wrong").status_code == 401
    assert post_reports(client, job_id, "").status_code == 401
    assert post_reports(client, job_id, token, headers={"X-GVD-Job-Id": "other"}).status_code == 400
    assert post_reports(client, job_id, token, form_job_id="other").status_code == 400
    bad = post_reports(client, job_id, token, archive=b"garbage")
    assert bad.status_code == 422 and "invalid report archive" in bad.json()["detail"]

    ok = post_reports(client, job_id, token)
    assert ok.status_code == 200 and ok.json() == {"status": "accepted"}
    assert post_reports(client, job_id, token).json() == {"status": "already_received"}  # curl retry

    release.set()
    job = wait_status(client, job_id)
    assert job["status"] == "completed" and job["error"] is None and job["commit"] == COMMIT
    assert post_reports(client, job_id, token).status_code == 401  # token revoked once finished


def test_callback_missing_reports_fails_after_grace(client_factory, runner: FakeRunner) -> None:
    client, started, release = callback_client(client_factory, runner)
    job_id = create_job(client)["id"]
    assert started.wait(10)
    post_reports(client, job_id, runner.specs[0].callback_token or "", archive=b"garbage")
    release.set()
    job = wait_status(client, job_id)
    assert job["status"] == "failed" and "invalid report archive" in job["error"]


def test_callback_too_large(client_factory, runner: FakeRunner) -> None:
    client = client_factory(delivery="callback", callback_base_url="http://testserver", max_report_bytes=100)
    started, release = threading.Event(), threading.Event()

    async def handler(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        started.set()
        await asyncio.to_thread(release.wait, 10)
        return RunResult(exit_code=0)

    runner.handler = handler
    job_id = create_job(client)["id"]
    assert started.wait(10)
    token = runner.specs[0].callback_token or ""
    response = post_reports(client, job_id, token, archive=b"z" * 5000)
    assert response.status_code == 413
    release.set()
    assert wait_status(client, job_id)["status"] == "failed"


def test_callback_rejected_for_stdout_jobs(client: TestClient, runner: FakeRunner) -> None:
    job_id = create_job(client)["id"]
    wait_status(client, job_id)
    assert post_reports(client, job_id, "anything").status_code == 401


# ------------------------------------------------------------------ restart recovery
def test_recovery_on_startup(tmp_path: Path, runner: FakeRunner) -> None:
    settings = make_settings(tmp_path)
    settings.data_dir.mkdir(parents=True)
    db = Database(settings.db_path)
    db.create_job("1" * 32, "https://h/r", None, None, None, False)
    db.mark_running("1" * 32, "gvd-job-" + "1" * 32, None)
    db.create_job("2" * 32, "https://h/r", None, None, None, False)
    db.create_job("3" * 32, "https://h/r", None, None, None, True)
    db.close()

    from gvd_core.main import create_app

    with TestClient(create_app(settings, runner=runner)) as client:
        stale = wait_status(client, "1" * 32)
        assert stale["status"] == "failed" and "restarted" in stale["error"]
        assert "gvd-job-" + "1" * 32 in runner.killed
        assert wait_status(client, "2" * 32)["status"] == "completed"
        lost = wait_status(client, "3" * 32)
        assert lost["status"] == "failed" and "credentials" in lost["error"]


def test_shutdown_marks_running_job_failed(tmp_path: Path, runner: FakeRunner) -> None:
    from gvd_core.main import create_app

    started = threading.Event()

    async def hang(spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        started.set()
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    runner.handler = hang
    settings = make_settings(tmp_path)
    with TestClient(create_app(settings, runner=runner)) as client:
        job_id = create_job(client)["id"]
        assert started.wait(10)
    db = Database(settings.db_path)
    job = db.get_job(job_id)
    db.close()
    assert job is not None and job.status == "failed" and "shut down" in (job.error or "")
