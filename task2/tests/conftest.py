from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from reportfixtures import make_report_tar

from gvd_core.config import Settings
from gvd_core.main import create_app
from gvd_core.runner import RunResult, ScanSpec

API_TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {API_TOKEN}"}
FAKE_DOCKER = Path(__file__).parent / "fake_docker.py"
TERMINAL = {"completed", "failed", "cancelled", "timeout"}

Handler = Callable[[ScanSpec, float, asyncio.Event], Awaitable[RunResult]]


class FakeRunner:
    """In-process runner. By default it behaves like a successful scanner in stdout mode."""

    def __init__(self) -> None:
        self.handler: Handler | None = None
        self.specs: list[ScanSpec] = []
        self.killed: list[str] = []

    async def run(self, spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        self.specs.append(spec)
        if self.handler is not None:
            return await self.handler(spec, timeout, stop)
        assert spec.stdout_path is not None
        spec.stdout_path.write_bytes(make_report_tar(spec.job_id))
        return RunResult(exit_code=0)

    async def kill(self, container_name: str) -> None:
        self.killed.append(container_name)


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {"data_dir": tmp_path / "data", "api_token": API_TOKEN, "callback_grace_s": 1}
    values.update(overrides)
    return Settings(**values)  # type: ignore[arg-type]


def fake_docker_cmd() -> tuple[str, ...]:
    return (sys.executable, str(FAKE_DOCKER))


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture
def client_factory(tmp_path: Path, runner: FakeRunner) -> Iterator[Callable[..., TestClient]]:
    clients: list[TestClient] = []

    def factory(**overrides: object) -> TestClient:
        settings = make_settings(tmp_path, **overrides)
        client = TestClient(create_app(settings, runner=runner))
        client.__enter__()
        clients.append(client)
        return client

    yield factory
    for client in reversed(clients):
        client.__exit__(None, None, None)


@pytest.fixture
def client(client_factory: Callable[..., TestClient]) -> TestClient:
    return client_factory()


def wait_status(client: TestClient, job_id: str, statuses: set[str] = TERMINAL, timeout: float = 15) -> dict:
    deadline = time.monotonic() + timeout
    while True:
        body = client.get(f"/api/v1/jobs/{job_id}", headers=AUTH).json()
        if body["status"] in statuses:
            return body
        if time.monotonic() > deadline:
            raise AssertionError(f"job {job_id} stuck in {body['status']}: {body}")
        time.sleep(0.05)


def create_job(client: TestClient, **body: object) -> dict:
    payload = {"repo_url": "https://github.com/org/repo", **body}
    response = client.post("/api/v1/jobs", json=payload, headers=AUTH)
    assert response.status_code == 202, response.text
    return response.json()
