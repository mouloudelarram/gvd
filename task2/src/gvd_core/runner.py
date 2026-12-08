"""Starts one ephemeral, hardened gvd-scanner container per job through the docker CLI."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .config import SCANNER_PASSTHROUGH_ENV, Settings

log = logging.getLogger("gvd_core.runner")

_CHUNK = 256 * 1024
_KILL_ATTEMPTS = 6
_KILL_WAIT_S = 5.0


@dataclass(frozen=True)
class ScanSpec:
    job_id: str
    repo_url: str
    ref: str | None
    tools: list[str] | None
    container_name: str
    log_path: Path
    stdout_path: Path | None = None  # stdout delivery: the tar.gz stream is written here
    callback_url: str | None = None
    callback_token: str | None = None
    git_token: str | None = None
    git_username: str | None = None


@dataclass(frozen=True)
class RunResult:
    exit_code: int | None
    timed_out: bool = False
    stopped: bool = False
    overflow: bool = False
    error: str | None = None


class Runner(Protocol):
    async def run(self, spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult: ...

    async def kill(self, container_name: str) -> None: ...


class DockerRunner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    def build_command(self, spec: ScanSpec) -> tuple[list[str], dict[str, str]]:
        """Return (argv, env). Secrets only travel through the environment, never through argv."""
        s = self.settings
        env = dict(os.environ)
        argv = [
            *s.docker_cmd,
            "run",
            "--rm",
            "--init",
            "--name",
            spec.container_name,
            "--label",
            "gvd.managed-by=gvd-core",
            "--label",
            f"gvd.job-id={spec.job_id}",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "--pids-limit",
            str(s.container_pids_limit),
            "--memory",
            s.container_memory,
            "--cpus",
            s.container_cpus,
        ]
        if s.docker_network:
            argv += ["--network", s.docker_network]
        argv += ["-e", f"JOB_ID={spec.job_id}"]
        if s.tool_timeout_s:
            argv += ["-e", f"TOOL_TIMEOUT={s.tool_timeout_s}"]
        if s.max_parallel_tools:
            argv += ["-e", f"MAX_PARALLEL={s.max_parallel_tools}"]
        if spec.callback_url:
            argv += ["-e", f"CALLBACK_URL={spec.callback_url}"]
        secrets = {"CALLBACK_TOKEN": spec.callback_token, "GIT_TOKEN": spec.git_token}
        for name, value in secrets.items():
            env.pop(name, None)
            if value:
                env[name] = value
                argv += ["-e", name]
        if spec.git_username:
            argv += ["-e", f"GIT_USERNAME={spec.git_username}"]
        for name in SCANNER_PASSTHROUGH_ENV:
            if os.environ.get(name):
                argv += ["-e", name]

        argv.append(s.scanner_image)
        if spec.stdout_path is not None:
            argv.append("--stdout")
        if spec.ref:
            argv += ["--ref", spec.ref]
        if spec.tools:
            argv += ["--tools", ",".join(spec.tools)]
        argv.append(spec.repo_url)
        return argv, env

    async def run(self, spec: ScanSpec, timeout: float, stop: asyncio.Event) -> RunResult:
        argv, env = self.build_command(spec)
        spec.log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(spec.log_path, "ab") as log_file:
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE if spec.stdout_path is not None else subprocess.DEVNULL,
                    stderr=log_file,
                    env=env,
                )
            except OSError as exc:
                message = f"cannot execute {argv[0]!r}: {exc.strerror or exc}"
                log_file.write(f"[gvd-core] {message}\n".encode())
                return RunResult(exit_code=None, error=message)

            overflow = asyncio.Event()
            waiter = asyncio.create_task(self._pump_and_wait(proc, spec.stdout_path, overflow))
            watchers = {asyncio.create_task(stop.wait()), asyncio.create_task(overflow.wait())}
            timed_out = stopped = False
            try:
                done, _ = await asyncio.wait({waiter, *watchers}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
                if waiter not in done:
                    if overflow.is_set():
                        pass
                    elif stop.is_set():
                        stopped = True
                    else:
                        timed_out = True
                    await self._terminate(proc, spec.container_name)
                exit_code = await waiter
            except asyncio.CancelledError:
                with contextlib.suppress(BaseException):
                    await self._terminate(proc, spec.container_name)
                waiter.cancel()
                raise
            finally:
                for task in watchers:
                    task.cancel()
            return RunResult(exit_code=exit_code, timed_out=timed_out, stopped=stopped, overflow=overflow.is_set())

    async def _pump_and_wait(
        self, proc: asyncio.subprocess.Process, stdout_path: Path | None, overflow: asyncio.Event
    ) -> int:
        if proc.stdout is not None and stdout_path is not None:
            written = 0
            with open(stdout_path, "wb") as out:
                while chunk := await proc.stdout.read(_CHUNK):
                    if overflow.is_set():
                        continue  # keep draining so the process can exit
                    written += len(chunk)
                    if written > self.settings.max_report_bytes:
                        overflow.set()
                        continue
                    out.write(chunk)
        return await proc.wait()

    async def _terminate(self, proc: asyncio.subprocess.Process, container_name: str) -> None:
        # `docker rm -f` stops the container (killing the CLI alone would not). The container may not exist yet
        # right after `docker run` was spawned, hence the retries.
        for _ in range(_KILL_ATTEMPTS):
            if proc.returncode is not None:
                return
            await self.kill(container_name)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), _KILL_WAIT_S)
                return
        with contextlib.suppress(ProcessLookupError):
            proc.kill()
        await proc.wait()

    async def kill(self, container_name: str) -> None:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self.settings.docker_cmd,
                "rm",
                "-f",
                container_name,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            log.warning("cannot remove container %s: %s", container_name, exc)
            return
        try:
            await asyncio.wait_for(proc.wait(), 30)
        except TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            await proc.wait()
