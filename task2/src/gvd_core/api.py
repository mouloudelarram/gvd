"""HTTP API."""

from __future__ import annotations

import asyncio
import hmac
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, MutableMapping
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.datastructures import FormData, UploadFile
from starlette.formparsers import MultiPartException
from starlette.requests import Request as StarletteRequest

from .config import Settings
from .db import Database, JobRow
from .scheduler import JobSecrets, Scheduler, hash_token
from .schemas import (
    JOB_ID_PATTERN,
    JobCreate,
    JobDetailOut,
    JobOut,
    JobPage,
    JobStatus,
    ReportFileOut,
    ToolResultOut,
    repo_host,
)
from .storage import MAX_SUMMARY_BYTES, ReportError, Storage

JobId = Annotated[str, PathParam(pattern=JOB_ID_PATTERN)]
_bearer = HTTPBearer(auto_error=False)
_SAFE_TYPES = {
    ".json": "application/json",
    ".sarif": "application/json",
    ".jsonl": "application/x-ndjson",
    ".log": "text/plain; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}
_SAFE_HEADERS = {"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox; default-src 'none'"}


def _settings(request: Request) -> Settings:
    return request.app.state.settings  # type: ignore[no-any-return]


def _db(request: Request) -> Database:
    return request.app.state.db  # type: ignore[no-any-return]


def _storage(request: Request) -> Storage:
    return request.app.state.storage  # type: ignore[no-any-return]


def _scheduler(request: Request) -> Scheduler:
    return request.app.state.scheduler  # type: ignore[no-any-return]


def require_api_token(
    request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> None:
    expected = _settings(request).api_token
    if expected is None:
        return
    if credentials is None or not hmac.compare_digest(credentials.credentials.encode(), expected.encode()):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "invalid or missing API token", headers={"WWW-Authenticate": "Bearer"}
        )


def _get_job(db: Database, job_id: str) -> JobRow:
    job = db.get_job(job_id)
    if job is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return job


def _job_out(job: JobRow) -> dict[str, Any]:
    return {
        "id": job.id,
        "status": job.status,
        "repo_url": job.repo_url,
        "ref": job.ref,
        "tools": job.tools,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "exit_code": job.exit_code,
        "error": job.error,
        "commit": job.commit_sha,
        "totals": job.totals,
        "findings_total": job.findings_total,
        "reports_available": job.report_received_at is not None,
    }


health_router = APIRouter()


@health_router.get("/healthz", tags=["health"])
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


router = APIRouter(prefix="/api/v1", tags=["jobs"])
protected = [Depends(require_api_token)]


@router.post("/jobs", status_code=status.HTTP_202_ACCEPTED, response_model=JobOut, dependencies=protected)
async def create_job(body: JobCreate, request: Request, response: Response) -> dict[str, Any]:
    settings, db = _settings(request), _db(request)
    if settings.allowed_git_hosts and repo_host(body.repo_url) not in settings.allowed_git_hosts:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "repository host is not allowed")
    if db.count_status(JobStatus.QUEUED) >= settings.max_queued_jobs:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, "too many queued jobs, retry later", headers={"Retry-After": "60"}
        )
    job_id = uuid.uuid4().hex
    token = body.git_token.get_secret_value() if body.git_token else None
    db.create_job(job_id, body.repo_url, body.ref, body.tools, body.git_username, token is not None)
    await _scheduler(request).submit(job_id, JobSecrets(git_token=token) if token else None)
    response.headers["Location"] = f"/api/v1/jobs/{job_id}"
    return _job_out(_get_job(db, job_id))


@router.get("/jobs", response_model=JobPage, dependencies=protected)
async def list_jobs(
    request: Request,
    status_filter: Annotated[JobStatus | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    jobs, total = _db(request).list_jobs(status_filter, limit, offset)
    return {"items": [_job_out(j) for j in jobs], "total": total, "limit": limit, "offset": offset}


@router.get("/jobs/{job_id}", response_model=JobDetailOut, dependencies=protected)
async def get_job(job_id: JobId, request: Request) -> dict[str, Any]:
    db = _db(request)
    job = _get_job(db, job_id)
    tools = [ToolResultOut(**t.__dict__) for t in db.tool_results(job_id)]
    return {**_job_out(job), "tool_results": tools}


@router.post(
    "/jobs/{job_id}/cancel", response_model=JobOut, status_code=status.HTTP_202_ACCEPTED, dependencies=protected
)
async def cancel_job(job_id: JobId, request: Request) -> dict[str, Any]:
    db = _db(request)
    _get_job(db, job_id)
    if not await _scheduler(request).cancel(job_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "job is already finished")
    return _job_out(_get_job(db, job_id))


@router.delete("/jobs/{job_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=protected)
async def delete_job(job_id: JobId, request: Request) -> Response:
    db = _db(request)
    job = _get_job(db, job_id)
    if not job.status.terminal or not db.delete_job(job_id):
        raise HTTPException(status.HTTP_409_CONFLICT, "cancel the job before deleting it")
    await asyncio.to_thread(_storage(request).remove, job_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _require_reports(request: Request, job_id: str) -> JobRow:
    job = _get_job(_db(request), job_id)
    if job.report_received_at is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no reports for this job")
    return job


@router.get(
    "/jobs/{job_id}/reports",
    dependencies=protected,
    response_class=FileResponse,
    responses={200: {"content": {"application/gzip": {}}}},
)
async def download_reports(job_id: JobId, request: Request) -> FileResponse:
    _require_reports(request, job_id)
    path = _storage(request).archive_path(job_id)
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "report archive missing")
    return FileResponse(path, media_type="application/gzip", filename=f"gvd-{job_id}.tar.gz")


@router.get("/jobs/{job_id}/reports/files", response_model=list[ReportFileOut], dependencies=protected)
async def list_report_files(job_id: JobId, request: Request) -> list[dict[str, Any]]:
    _require_reports(request, job_id)
    files = await asyncio.to_thread(_storage(request).list_reports, job_id)
    return [{"path": p, "size": s} for p, s in files]


@router.get("/jobs/{job_id}/reports/files/{file_path:path}", dependencies=protected, response_class=FileResponse)
async def get_report_file(job_id: JobId, file_path: str, request: Request) -> FileResponse:
    _require_reports(request, job_id)
    path = _storage(request).resolve_report(job_id, file_path)
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "report file not found")
    media_type = _SAFE_TYPES.get(path.suffix.lower(), "application/octet-stream")
    return FileResponse(path, media_type=media_type, headers=_SAFE_HEADERS)


@router.get("/jobs/{job_id}/summary", dependencies=protected, response_class=FileResponse)
async def get_summary(job_id: JobId, request: Request) -> FileResponse:
    _require_reports(request, job_id)
    path = _storage(request).resolve_report(job_id, "summary.json")
    if path is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "summary.json not found")
    return FileResponse(path, media_type="application/json", headers=_SAFE_HEADERS)


@router.get("/jobs/{job_id}/logs", dependencies=protected, response_class=FileResponse)
async def get_scanner_log(job_id: JobId, request: Request) -> FileResponse:
    _get_job(_db(request), job_id)
    path = _storage(request).log_path(job_id)
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no scanner log for this job")
    return FileResponse(path, media_type="text/plain; charset=utf-8", headers=_SAFE_HEADERS)


# ---------------------------------------------------------------- scanner callback
def _limited_receive(
    receive: Callable[[], Awaitable[MutableMapping[str, Any]]], max_bytes: int
) -> Callable[[], Awaitable[MutableMapping[str, Any]]]:
    received = 0

    async def wrapped() -> MutableMapping[str, Any]:
        nonlocal received
        message = await receive()
        if message["type"] == "http.request":
            received += len(message.get("body", b""))
            if received > max_bytes:
                raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "report upload too large")
        return message

    return wrapped


@asynccontextmanager
async def _form(request: StarletteRequest) -> AsyncIterator[FormData]:
    try:
        form = await request.form(max_files=2, max_fields=4)
    except MultiPartException as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, exc.message) from None
    try:
        yield form
    finally:
        await form.close()


async def _read_upload(value: Any, max_bytes: int) -> bytes | None:
    if isinstance(value, UploadFile):
        data = await value.read(max_bytes + 1)
    elif isinstance(value, str):
        data = value.encode()
    else:
        return None
    if len(data) > max_bytes:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "summary too large")
    return data


@router.post(
    "/jobs/{job_id}/reports",
    summary="Scanner callback (multipart: job_id, summary, reports)",
    description="Called by the gvd-scanner container with its per-job token. Not meant for API clients.",
)
async def receive_reports(job_id: JobId, request: Request) -> dict[str, str]:
    db, settings, storage, scheduler = _db(request), _settings(request), _storage(request), _scheduler(request)
    job = _get_job(db, job_id)
    auth = request.headers.get("authorization", "")
    scheme, _, token = auth.partition(" ")
    if (
        scheme.lower() != "bearer"
        or not token
        or job.callback_token_hash is None
        or not hmac.compare_digest(hash_token(token.strip()), job.callback_token_hash)
    ):
        raise HTTPException(
            status.HTTP_401_UNAUTHORIZED, "invalid callback token", headers={"WWW-Authenticate": "Bearer"}
        )
    if request.headers.get("x-gvd-job-id") != job_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "X-GVD-Job-Id header does not match the job")
    if job.status != JobStatus.RUNNING:
        raise HTTPException(status.HTTP_409_CONFLICT, "job is not running")

    max_body = settings.max_report_bytes + MAX_SUMMARY_BYTES + 1024 * 1024
    content_length = request.headers.get("content-length")
    if content_length is not None and content_length.isdigit() and int(content_length) > max_body:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "report upload too large")

    async with scheduler.lock(job_id):
        current = _get_job(db, job_id)
        if current.report_received_at is not None:
            return {"status": "already_received"}  # idempotent for scanner retries
        limited = StarletteRequest(request.scope, _limited_receive(request.receive, max_body))
        async with _form(limited) as form:
            if form.get("job_id") != job_id:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "job_id field does not match the job")
            reports = form.get("reports")
            if not isinstance(reports, UploadFile):
                raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "missing 'reports' file")
            summary = await _read_upload(form.get("summary"), MAX_SUMMARY_BYTES)
            try:
                await asyncio.to_thread(storage.save_upload, job_id, reports.file)
                parsed, size = await asyncio.to_thread(storage.ingest, job_id, summary)
            except ReportError as exc:
                scheduler.record_ingest_error(job_id, str(exc))
                status_code = (
                    status.HTTP_413_CONTENT_TOO_LARGE
                    if "exceeds" in str(exc)
                    else status.HTTP_422_UNPROCESSABLE_CONTENT
                )
                raise HTTPException(status_code, str(exc)) from None
        if not db.store_report(job_id, parsed.commit, parsed.totals, parsed.findings_total, parsed.tools, size):
            await asyncio.to_thread(storage.remove_reports, job_id)
            raise HTTPException(status.HTTP_409_CONFLICT, "job is not running")
    scheduler.reports_received(job_id)
    return {"status": "accepted"}
