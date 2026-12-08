"""On-disk report storage: safe tar.gz extraction and summary.json parsing."""

from __future__ import annotations

import json
import os
import re
import shutil
import tarfile
import uuid
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from .db import ToolResult

MAX_SUMMARY_BYTES = 16 * 1024 * 1024
_CHUNK = 1024 * 1024
_COMMIT_RE = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_NON_FINDING_CATEGORIES = {"sbom"}  # SBOM "findings" are component counts, not issues


class ReportError(Exception):
    """The delivered report is invalid or exceeds a limit."""


@dataclass(frozen=True)
class Limits:
    max_archive_bytes: int
    max_extracted_bytes: int
    max_files: int


@dataclass(frozen=True)
class ParsedSummary:
    commit: str | None
    totals: dict[str, int]
    findings_total: int | None
    tools: list[ToolResult]


def _opt_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _opt_str(value: object, max_len: int) -> str | None:
    return value[:max_len] if isinstance(value, str) and value else None


def parse_summary(data: bytes, job_id: str) -> ParsedSummary:
    try:
        raw = json.loads(data)
    except (ValueError, UnicodeDecodeError):
        raise ReportError("summary.json is not valid JSON") from None
    if not isinstance(raw, dict):
        raise ReportError("summary.json must be a JSON object")
    if raw.get("job_id") != job_id:
        raise ReportError("summary.json job_id does not match the job")
    tools_raw = raw.get("tools")
    if not isinstance(tools_raw, list):
        raise ReportError("summary.json has no 'tools' list")

    tools: list[ToolResult] = []
    seen: set[str] = set()
    for item in tools_raw:
        if not isinstance(item, dict):
            continue
        name = _opt_str(item.get("name"), 100)
        if name is None or name in seen:
            continue
        seen.add(name)
        outputs = item.get("outputs")
        tools.append(
            ToolResult(
                name=name,
                category=_opt_str(item.get("category"), 50),
                status=_opt_str(item.get("status"), 30) or "unknown",
                exit_code=_opt_int(item.get("exit_code")),
                duration_s=_opt_int(item.get("duration_s")),
                findings=_opt_int(item.get("findings")),
                reason=_opt_str(item.get("reason"), 4000),
                outputs=[o for o in outputs if isinstance(o, str)][:100] if isinstance(outputs, list) else [],
            )
        )

    totals: dict[str, int] = {}
    for tool in tools:
        totals[tool.status] = totals.get(tool.status, 0) + 1
    counted = [t.findings for t in tools if t.findings is not None and t.category not in _NON_FINDING_CATEGORIES]
    repo = raw.get("repository")
    commit = repo.get("commit") if isinstance(repo, dict) else None
    return ParsedSummary(
        commit=commit if isinstance(commit, str) and _COMMIT_RE.fullmatch(commit) else None,
        totals=totals,
        findings_total=sum(counted) if counted else None,
        tools=tools,
    )


def _safe_parts(name: str) -> list[str]:
    if "\\" in name or "\x00" in name or name.startswith("/"):
        raise ReportError(f"unsafe path in archive: {name!r}")
    parts = [p for p in PurePosixPath(name).parts if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ReportError(f"unsafe path in archive: {name!r}")
    return parts


def safe_extract(archive: Path, dest: Path, limits: Limits) -> None:
    """Extract a tar.gz into ``dest`` (replaced atomically). Only regular files and directories are accepted."""
    tmp = dest.with_name(f"{dest.name}.tmp-{uuid.uuid4().hex}")
    tmp.mkdir(parents=True)
    try:
        total = count = 0
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                count += 1
                if count > limits.max_files:
                    raise ReportError(f"archive has more than {limits.max_files} entries")
                parts = _safe_parts(member.name)
                if not parts:
                    continue
                target = tmp.joinpath(*parts)
                if member.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                if not member.isreg():
                    raise ReportError(f"unsupported entry type in archive: {member.name!r}")
                total += member.size
                if total > limits.max_extracted_bytes:
                    raise ReportError(f"archive expands beyond {limits.max_extracted_bytes} bytes")
                target.parent.mkdir(parents=True, exist_ok=True)
                source = tar.extractfile(member)
                if source is None:
                    raise ReportError(f"cannot read {member.name!r}")
                with source, open(target, "wb") as out:
                    shutil.copyfileobj(source, out, _CHUNK)
        if dest.exists():
            shutil.rmtree(dest)
        tmp.rename(dest)
    except ReportError:
        shutil.rmtree(tmp, ignore_errors=True)
        raise
    except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
        shutil.rmtree(tmp, ignore_errors=True)
        raise ReportError(f"invalid report archive: {exc}") from None
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        raise


class Storage:
    def __init__(self, root: Path, limits: Limits) -> None:
        self.root = root
        self.limits = limits
        (root / "jobs").mkdir(parents=True, exist_ok=True)

    def job_dir(self, job_id: str) -> Path:
        return self.root / "jobs" / job_id

    def archive_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "reports.tar.gz"

    def reports_dir(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "reports"

    def log_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "scanner.log"

    def incoming_path(self, job_id: str) -> Path:
        return self.job_dir(job_id) / "incoming.tar.gz.part"

    def prepare(self, job_id: str) -> None:
        self.job_dir(job_id).mkdir(parents=True, exist_ok=True)
        self.incoming_path(job_id).unlink(missing_ok=True)

    def remove(self, job_id: str) -> None:
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)

    def remove_reports(self, job_id: str) -> None:
        self.archive_path(job_id).unlink(missing_ok=True)
        shutil.rmtree(self.reports_dir(job_id), ignore_errors=True)

    def discard_incoming(self, job_id: str) -> None:
        self.incoming_path(job_id).unlink(missing_ok=True)

    def save_upload(self, job_id: str, source: BinaryIO) -> int:
        """Copy an uploaded archive to the incoming file, enforcing the size limit."""
        dest = self.incoming_path(job_id)
        dest.parent.mkdir(parents=True, exist_ok=True)
        size = 0
        try:
            with open(dest, "wb") as out:
                while chunk := source.read(_CHUNK):
                    size += len(chunk)
                    if size > self.limits.max_archive_bytes:
                        raise ReportError(f"report archive exceeds {self.limits.max_archive_bytes} bytes")
                    out.write(chunk)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        return size

    def ingest(self, job_id: str, fallback_summary: bytes | None = None) -> tuple[ParsedSummary, int]:
        """Validate + extract the incoming archive, then promote it to reports.tar.gz."""
        incoming = self.incoming_path(job_id)
        try:
            size = incoming.stat().st_size
            if size == 0:
                raise ReportError("report archive is empty")
            if size > self.limits.max_archive_bytes:
                raise ReportError(f"report archive exceeds {self.limits.max_archive_bytes} bytes")
            reports = self.reports_dir(job_id)
            safe_extract(incoming, reports, self.limits)
            summary_file = reports / "summary.json"
            if summary_file.is_file():
                if summary_file.stat().st_size > MAX_SUMMARY_BYTES:
                    raise ReportError("summary.json is too large")
                data = summary_file.read_bytes()
            elif fallback_summary is not None:
                data = fallback_summary
            else:
                raise ReportError("archive does not contain summary.json")
            parsed = parse_summary(data, job_id)
            os.replace(incoming, self.archive_path(job_id))
            return parsed, size
        except FileNotFoundError:
            raise ReportError("no report archive received") from None
        except BaseException:
            incoming.unlink(missing_ok=True)
            shutil.rmtree(self.reports_dir(job_id), ignore_errors=True)
            raise

    def list_reports(self, job_id: str) -> list[tuple[str, int]]:
        base = self.reports_dir(job_id)
        if not base.is_dir():
            return []
        return sorted((p.relative_to(base).as_posix(), p.stat().st_size) for p in base.rglob("*") if p.is_file())

    def resolve_report(self, job_id: str, relative: str) -> Path | None:
        base = self.reports_dir(job_id).resolve()
        try:
            parts = _safe_parts(relative)
        except ReportError:
            return None
        if not parts:
            return None
        candidate = base.joinpath(*parts).resolve()
        if not candidate.is_relative_to(base) or not candidate.is_file():
            return None
        return candidate
