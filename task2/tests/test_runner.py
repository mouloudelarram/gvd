from __future__ import annotations

import asyncio
import json
import os
import tarfile
import time
from pathlib import Path

import pytest
from conftest import fake_docker_cmd, make_settings

from gvd_core.runner import DockerRunner, ScanSpec

JOB = "c" * 32
NAME = f"gvd-job-{JOB}"


@pytest.fixture
def state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "docker-state"
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(path))
    return path


def spec(tmp_path: Path, **overrides: object) -> ScanSpec:
    values: dict[str, object] = {
        "job_id": JOB,
        "repo_url": "https://github.com/org/repo",
        "ref": None,
        "tools": None,
        "container_name": NAME,
        "log_path": tmp_path / "job" / "scanner.log",
        "stdout_path": tmp_path / "out.tar.gz",
    }
    values.update(overrides)
    return ScanSpec(**values)  # type: ignore[arg-type]


def run(runner: DockerRunner, s: ScanSpec, timeout: float = 30, stop: asyncio.Event | None = None):
    async def go():
        return await runner.run(s, timeout, stop or asyncio.Event())

    return asyncio.run(go())


def test_command_is_hardened_and_keeps_secrets_out_of_argv(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GITGUARDIAN_API_KEY", "gg-secret")
    monkeypatch.setenv("GIT_TOKEN", "inherited-should-not-leak")
    monkeypatch.delenv("SEMGREP_CONFIG", raising=False)
    settings = make_settings(tmp_path, docker_network="gvd", tool_timeout_s=900, max_parallel_tools=3)
    s = spec(
        tmp_path,
        ref="main",
        tools=["gitleaks", "semgrep"],
        callback_url="http://core/cb",
        callback_token="cb-secret",
        git_token="git-secret",
        git_username="oauth2",
        stdout_path=None,
    )
    argv, env = DockerRunner(settings).build_command(s)

    joined = " ".join(argv)
    for secret in ("cb-secret", "git-secret", "gg-secret"):
        assert secret not in joined
    assert argv[:4] == ["docker", "run", "--rm", "--init"]
    for pair in (
        ["--cap-drop", "ALL"],
        ["--security-opt", "no-new-privileges"],
        ["--pids-limit", "1024"],
        ["--memory", "6g"],
        ["--cpus", "4"],
        ["--network", "gvd"],
        ["--name", NAME],
    ):
        assert any(argv[i : i + 2] == pair for i in range(len(argv))), pair
    for item in (
        f"JOB_ID={JOB}",
        "TOOL_TIMEOUT=900",
        "MAX_PARALLEL=3",
        "CALLBACK_URL=http://core/cb",
        "CALLBACK_TOKEN",
        "GIT_TOKEN",
        "GIT_USERNAME=oauth2",
        "GITGUARDIAN_API_KEY",
    ):
        assert item in argv, item
    assert "SEMGREP_CONFIG" not in argv
    image = argv.index("gvd-scanner:latest")
    assert argv[image + 1 :] == ["--ref", "main", "--tools", "gitleaks,semgrep", "https://github.com/org/repo"]
    assert env["CALLBACK_TOKEN"] == "cb-secret" and env["GIT_TOKEN"] == "git-secret"


def test_inherited_secrets_are_not_forwarded(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("GIT_TOKEN", "inherited")
    monkeypatch.setenv("CALLBACK_TOKEN", "inherited")
    argv, env = DockerRunner(make_settings(tmp_path)).build_command(spec(tmp_path))
    assert "GIT_TOKEN" not in env and "CALLBACK_TOKEN" not in env
    assert "GIT_TOKEN" not in argv and "CALLBACK_TOKEN" not in argv
    assert argv[-2:] == ["--stdout", "https://github.com/org/repo"]


def test_stdout_delivery_with_real_subprocess(tmp_path: Path, state: Path) -> None:
    runner = DockerRunner(make_settings(tmp_path, docker_cmd=fake_docker_cmd()))
    result = run(runner, spec(tmp_path, git_token="git-secret"))
    assert (result.exit_code, result.timed_out, result.stopped, result.overflow) == (0, False, False, False)
    with tarfile.open(tmp_path / "out.tar.gz") as tar:
        assert "./summary.json" in tar.getnames()
    recorded = json.loads((state / f"{NAME}.json").read_text())
    assert recorded["env"]["GIT_TOKEN"] == "git-secret"  # reached the "container" through the environment
    assert "git-secret" not in " ".join(recorded["argv"])
    assert "scanning https://github.com/org/repo" in (tmp_path / "job" / "scanner.log").read_text()


def test_exit_code_and_log(tmp_path: Path, state: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SCAN_MODE", "exit:1")
    result = run(DockerRunner(make_settings(tmp_path, docker_cmd=fake_docker_cmd())), spec(tmp_path))
    assert result.exit_code == 1 and not result.timed_out
    assert "fake scanner failing" in (tmp_path / "job" / "scanner.log").read_text()


def test_timeout_kills_container(tmp_path: Path, state: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SCAN_MODE", "sleep")
    started = time.monotonic()
    result = run(DockerRunner(make_settings(tmp_path, docker_cmd=fake_docker_cmd())), spec(tmp_path), timeout=1)
    assert result.timed_out and result.exit_code == 137
    assert (state / f"{NAME}.killed").exists()
    assert time.monotonic() - started < 20


def test_stop_event_kills_container(tmp_path: Path, state: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SCAN_MODE", "sleep")
    runner = DockerRunner(make_settings(tmp_path, docker_cmd=fake_docker_cmd()))

    async def go():
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.5, stop.set)
        return await runner.run(spec(tmp_path), 60, stop)

    result = asyncio.run(go())
    assert result.stopped and not result.timed_out and result.exit_code == 137


def test_task_cancellation_kills_container(tmp_path: Path, state: Path, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_SCAN_MODE", "sleep")
    runner = DockerRunner(make_settings(tmp_path, docker_cmd=fake_docker_cmd()))

    async def go():
        task = asyncio.create_task(runner.run(spec(tmp_path), 60, asyncio.Event()))
        await asyncio.sleep(0.5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert (state / f"{NAME}.killed").exists()


def test_stdout_overflow(tmp_path: Path, state: Path) -> None:
    runner = DockerRunner(make_settings(tmp_path, docker_cmd=fake_docker_cmd(), max_report_bytes=10))
    result = run(runner, spec(tmp_path))
    assert result.overflow
    assert (tmp_path / "out.tar.gz").stat().st_size <= 10


def test_missing_docker_binary(tmp_path: Path) -> None:
    runner = DockerRunner(make_settings(tmp_path, docker_cmd=(str(tmp_path / "no-such-docker"),)))
    result = run(runner, spec(tmp_path))
    assert result.exit_code is None and result.error and "cannot execute" in result.error
    assert "cannot execute" in (tmp_path / "job" / "scanner.log").read_text()

    async def kill():
        await runner.kill(NAME)  # must not raise

    asyncio.run(kill())


def test_environment_is_not_mutated(tmp_path: Path) -> None:
    before = dict(os.environ)
    DockerRunner(make_settings(tmp_path)).build_command(spec(tmp_path, git_token="x", callback_token="y"))
    assert dict(os.environ) == before
