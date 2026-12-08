"""Job queue and lifecycle: queued -> running -> completed | failed | cancelled | timeout."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import secrets
from dataclasses import dataclass

from .config import Settings
from .db import Database, JobRow
from .queue import JobQueue, MemoryJobQueue
from .runner import Runner, RunResult, ScanSpec
from .schemas import JobStatus
from .storage import ReportError, Storage

log = logging.getLogger("gvd_core.scheduler")

# Exit codes of gvd-scan (see the scanner README) and of `docker run`.
EXIT_MESSAGES = {
    1: "repository clone failed (check the URL, ref and credentials)",
    2: "the scanner rejected its input",
    3: "the scanner could not deliver its reports",
    4: "one or more tools failed (STRICT mode)",
    125: "docker could not start the scanner container (is the image available?)",
    126: "the scanner entrypoint could not be executed",
    127: "the scanner entrypoint was not found",
    137: "the scanner container was killed (out of memory?)",
    143: "the scanner container was terminated",
}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def container_name(job_id: str) -> str:
    return f"gvd-job-{job_id}"


@dataclass(frozen=True)
class JobSecrets:
    git_token: str | None


class Scheduler:
    def __init__(
        self, settings: Settings, db: Database, storage: Storage, runner: Runner, queue: JobQueue | None = None
    ) -> None:
        self.settings = settings
        self.db = db
        self.storage = storage
        self.runner = runner
        self._queue = queue or MemoryJobQueue()
        self._workers: list[asyncio.Task[None]] = []
        self._secrets: dict[str, JobSecrets] = {}
        self._stop_events: dict[str, asyncio.Event] = {}
        self._report_events: dict[str, asyncio.Event] = {}
        self._ingest_errors: dict[str, str] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        stale_containers, queued = self.db.recover()
        for name in stale_containers:
            log.warning("removing container %s left by a previous GVD Core process", name)
            await self.runner.kill(name)
        requeue: list[str] = []
        for job in queued:
            if job.has_credentials:
                self.db.finish(job.id, JobStatus.FAILED, None, "credentials were lost when GVD Core restarted")
            else:
                requeue.append(job.id)
        await self._queue.reset(requeue)
        self._workers = [
            asyncio.create_task(self._worker(i), name=f"gvd-worker-{i}")
            for i in range(self.settings.max_concurrent_scans)
        ]
        log.info("scheduler started: %d workers, %d jobs re-queued", len(self._workers), len(requeue))

    async def stop(self) -> None:
        for worker in self._workers:
            worker.cancel()
        await asyncio.gather(*self._workers, return_exceptions=True)
        self._workers = []
        await self._queue.close()

    # ------------------------------------------------------------------ API helpers
    async def submit(self, job_id: str, job_secrets: JobSecrets | None) -> None:
        if job_secrets is not None:
            self._secrets[job_id] = job_secrets
        try:
            await self._queue.enqueue(job_id)
        except BaseException:
            self._secrets.pop(job_id, None)
            raise

    def lock(self, job_id: str) -> asyncio.Lock:
        return self._locks.setdefault(job_id, asyncio.Lock())

    def reports_received(self, job_id: str) -> None:
        self._ingest_errors.pop(job_id, None)
        event = self._report_events.get(job_id)
        if event is not None:
            event.set()

    def record_ingest_error(self, job_id: str, message: str) -> None:
        if job_id in self._report_events:
            self._ingest_errors[job_id] = message

    async def cancel(self, job_id: str) -> bool:
        """Cancel a queued or running job. Returns False when the job is already finished."""
        job = self.db.get_job(job_id)
        if job is None:
            return False
        if job.status == JobStatus.QUEUED and self.db.finish(job_id, JobStatus.CANCELLED, None, "cancelled by user"):
            self._secrets.pop(job_id, None)
            return True
        job = self.db.get_job(job_id)
        if job is None or job.status != JobStatus.RUNNING:
            return False
        stop = self._stop_events.get(job_id)
        if stop is not None:
            stop.set()
            return True
        # Running in the DB but not owned by this process (should not happen after recovery): finish it directly.
        if job.container_name:
            await self.runner.kill(job.container_name)
        return self.db.finish(job_id, JobStatus.CANCELLED, None, "cancelled by user")

    # ------------------------------------------------------------------ worker
    async def _worker(self, index: int) -> None:
        while True:
            job_id = await self._queue.dequeue()
            try:
                await self._process(job_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("job %s: unexpected error", job_id)
                self.db.finish(job_id, JobStatus.FAILED, None, "internal error in GVD Core (see server logs)")
            finally:
                await self._queue.task_done(job_id)
                self._cleanup(job_id)

    def _cleanup(self, job_id: str) -> None:
        self._secrets.pop(job_id, None)
        self._stop_events.pop(job_id, None)
        self._report_events.pop(job_id, None)
        self._ingest_errors.pop(job_id, None)
        lock = self._locks.get(job_id)
        if lock is not None and not lock.locked():
            self._locks.pop(job_id, None)

    async def _process(self, job_id: str) -> None:
        job = self.db.get_job(job_id)
        if job is None or job.status != JobStatus.QUEUED:
            return
        job_secrets = self._secrets.pop(job_id, None)
        if job.has_credentials and job_secrets is None:
            self.db.finish(job_id, JobStatus.FAILED, None, "credentials are no longer available")
            return

        s = self.settings
        callback = s.delivery == "callback"
        token = secrets.token_urlsafe(32) if callback else None
        name = container_name(job_id)
        await asyncio.to_thread(self.storage.prepare, job_id)
        stop = self._stop_events[job_id] = asyncio.Event()
        reports_event = self._report_events[job_id] = asyncio.Event()
        if not self.db.mark_running(job_id, name, hash_token(token) if token else None):
            return  # cancelled meanwhile
        log.info("job %s: starting scan of %s", job_id, job.repo_url)

        spec = ScanSpec(
            job_id=job_id,
            repo_url=job.repo_url,
            ref=job.ref,
            tools=job.tools,
            container_name=name,
            log_path=self.storage.log_path(job_id),
            stdout_path=None if callback else self.storage.incoming_path(job_id),
            callback_url=s.callback_url(job_id) if callback else None,
            callback_token=token,
            git_token=job_secrets.git_token if job_secrets else None,
            git_username=job.git_username,
        )
        try:
            result = await self.runner.run(spec, s.job_timeout_s, stop)
        except asyncio.CancelledError:
            self.db.finish(job_id, JobStatus.FAILED, None, "GVD Core shut down while the scan was running")
            raise

        clean_exit = not (result.timed_out or result.stopped or result.overflow) and result.error is None
        ingest_error: str | None = None
        if not callback and clean_exit:
            ingest_error = await self._ingest_stdout(job_id)
        elif not callback:
            await asyncio.to_thread(self.storage.discard_incoming, job_id)
        elif clean_exit and result.exit_code in (0, 4) and not reports_event.is_set():
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(reports_event.wait(), s.callback_grace_s)
        if callback:
            ingest_error = self._ingest_errors.get(job_id)

        current = self.db.get_job(job_id)
        if current is None:
            return
        status, error = self._outcome(current, result, ingest_error)
        if self.db.finish(job_id, status, result.exit_code, error):
            log.info("job %s: %s (exit=%s)%s", job_id, status.value, result.exit_code, f": {error}" if error else "")

    async def _ingest_stdout(self, job_id: str) -> str | None:
        incoming = self.storage.incoming_path(job_id)
        if not incoming.exists() or incoming.stat().st_size == 0:
            incoming.unlink(missing_ok=True)
            return None
        async with self.lock(job_id):
            try:
                parsed, size = await asyncio.to_thread(self.storage.ingest, job_id)
            except ReportError as exc:
                return str(exc)
            self.db.store_report(job_id, parsed.commit, parsed.totals, parsed.findings_total, parsed.tools, size)
        return None

    def _outcome(self, job: JobRow, result: RunResult, ingest_error: str | None) -> tuple[JobStatus, str | None]:
        if result.stopped:
            return JobStatus.CANCELLED, "cancelled by user"
        if result.timed_out:
            return JobStatus.TIMEOUT, f"scan exceeded the {self.settings.job_timeout_s}s job timeout"
        if result.overflow:
            return JobStatus.FAILED, f"report stream exceeded {self.settings.max_report_bytes} bytes"
        rc = result.exit_code
        if job.report_received_at is not None:
            if rc in (0, None):
                return JobStatus.COMPLETED, None
            return JobStatus.COMPLETED, f"{EXIT_MESSAGES.get(rc, f'scanner exited with code {rc}')} (reports received)"
        if result.error:
            return JobStatus.FAILED, result.error
        if ingest_error:
            return JobStatus.FAILED, f"invalid reports: {ingest_error}"
        if rc in (0, 4):
            return JobStatus.FAILED, "the scanner exited without delivering reports"
        return JobStatus.FAILED, EXIT_MESSAGES.get(rc, f"scanner exited with code {rc}") if rc is not None else (
            "scanner exited abnormally"
        )
