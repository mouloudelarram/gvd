"""SQLite persistence. Every write that changes a job's status is conditional, so concurrent actors
(worker, callback, cancel) can never overwrite a terminal state."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .schemas import JobStatus

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                  TEXT PRIMARY KEY,
    repo_url            TEXT NOT NULL,
    ref                 TEXT,
    tools               TEXT,
    git_username        TEXT,
    has_credentials     INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    started_at          TEXT,
    finished_at         TEXT,
    exit_code           INTEGER,
    error               TEXT,
    container_name      TEXT,
    callback_token_hash TEXT,
    commit_sha          TEXT,
    totals              TEXT,
    findings_total      INTEGER,
    report_received_at  TEXT,
    report_size         INTEGER
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs (status, created_at);
CREATE TABLE IF NOT EXISTS tool_results (
    job_id     TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    category   TEXT,
    status     TEXT NOT NULL,
    exit_code  INTEGER,
    duration_s INTEGER,
    findings   INTEGER,
    reason     TEXT,
    outputs    TEXT NOT NULL DEFAULT '[]',
    position   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, name)
);
"""

ACTIVE = (JobStatus.QUEUED.value, JobStatus.RUNNING.value)


def utcnow() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class JobRow:
    id: str
    repo_url: str
    ref: str | None
    tools: list[str] | None
    git_username: str | None
    has_credentials: bool
    status: JobStatus
    created_at: str
    started_at: str | None
    finished_at: str | None
    exit_code: int | None
    error: str | None
    container_name: str | None
    callback_token_hash: str | None
    commit_sha: str | None
    totals: dict[str, int] | None
    findings_total: int | None
    report_received_at: str | None
    report_size: int | None

    @classmethod
    def from_row(cls, row: Any) -> JobRow:
        data = dict(row)
        data["tools"] = json.loads(data["tools"]) if data["tools"] else None
        data["totals"] = json.loads(data["totals"]) if data["totals"] else None
        data["has_credentials"] = bool(data["has_credentials"])
        data["status"] = JobStatus(data["status"])
        return cls(**data)


@dataclass(frozen=True)
class ToolResult:
    name: str
    category: str | None
    status: str
    exit_code: int | None
    duration_s: int | None
    findings: int | None
    reason: str | None
    outputs: list[str]


class Database:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock: Any = threading.Lock()
        self._conn: Any = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            columns = {row["name"] for row in self._conn.execute("PRAGMA table_info(tool_results)")}
            if "position" not in columns:
                self._conn.execute("ALTER TABLE tool_results ADD COLUMN position INTEGER NOT NULL DEFAULT 0")
                self._conn.execute("UPDATE tool_results SET position = rowid")
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _write(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock, self._conn:
            return int(self._conn.execute(sql, tuple(params)).rowcount)

    def _one(self, sql: str, params: Iterable[Any] = ()) -> Any | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, tuple(params)).fetchone()
            return row

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[Any]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    # ------------------------------------------------------------------ jobs
    def create_job(
        self,
        job_id: str,
        repo_url: str,
        ref: str | None,
        tools: list[str] | None,
        git_username: str | None,
        has_credentials: bool,
    ) -> None:
        self._write(
            "INSERT INTO jobs (id, repo_url, ref, tools, git_username, has_credentials, status, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                job_id,
                repo_url,
                ref,
                json.dumps(tools) if tools else None,
                git_username,
                int(has_credentials),
                JobStatus.QUEUED.value,
                utcnow(),
            ),
        )

    def get_job(self, job_id: str) -> JobRow | None:
        row = self._one("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return JobRow.from_row(row) if row else None

    def list_jobs(self, status: JobStatus | None, limit: int, offset: int) -> tuple[list[JobRow], int]:
        where, params = ("WHERE status = ?", [status.value]) if status else ("", [])
        total_row = self._one(f"SELECT COUNT(*) AS count FROM jobs {where}", params)
        rows = self._all(
            f"SELECT * FROM jobs {where} ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            [*params, limit, offset],
        )
        return [JobRow.from_row(r) for r in rows], int(total_row["count"]) if total_row else 0

    def count_status(self, status: JobStatus) -> int:
        row = self._one("SELECT COUNT(*) AS count FROM jobs WHERE status = ?", (status.value,))
        return int(row["count"]) if row else 0

    def mark_running(self, job_id: str, container_name: str, callback_token_hash: str | None) -> bool:
        return (
            self._write(
                "UPDATE jobs SET status = ?, started_at = ?, container_name = ?, callback_token_hash = ?"
                " WHERE id = ? AND status = ?",
                (
                    JobStatus.RUNNING.value,
                    utcnow(),
                    container_name,
                    callback_token_hash,
                    job_id,
                    JobStatus.QUEUED.value,
                ),
            )
            == 1
        )

    def store_report(
        self,
        job_id: str,
        commit: str | None,
        totals: dict[str, int],
        findings_total: int | None,
        tools: list[ToolResult],
        report_size: int,
    ) -> bool:
        with self._lock, self._conn:
            updated = self._conn.execute(
                "UPDATE jobs SET commit_sha = ?, totals = ?, findings_total = ?, report_received_at = ?,"
                " report_size = ? WHERE id = ? AND status = ? AND report_received_at IS NULL",
                (commit, json.dumps(totals), findings_total, utcnow(), report_size, job_id, JobStatus.RUNNING.value),
            ).rowcount
            if updated != 1:
                return False
            self._conn.executemany(
                "INSERT INTO tool_results (job_id, name, category, status, exit_code, duration_s, findings, reason,"
                " outputs, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        job_id,
                        t.name,
                        t.category,
                        t.status,
                        t.exit_code,
                        t.duration_s,
                        t.findings,
                        t.reason,
                        json.dumps(t.outputs),
                        position,
                    )
                    for position, t in enumerate(tools)
                ],
            )
            return True

    def finish(self, job_id: str, status: JobStatus, exit_code: int | None, error: str | None) -> bool:
        assert status.terminal
        return (
            self._write(
                f"UPDATE jobs SET status = ?, finished_at = ?, exit_code = ?, error = ?, callback_token_hash = NULL"
                f" WHERE id = ? AND status IN {ACTIVE}",
                (status.value, utcnow(), exit_code, error, job_id),
            )
            == 1
        )

    def delete_job(self, job_id: str) -> bool:
        placeholders = ", ".join("?" * len(ACTIVE))
        return self._write(f"DELETE FROM jobs WHERE id = ? AND status NOT IN ({placeholders})", (job_id, *ACTIVE)) == 1

    def tool_results(self, job_id: str) -> list[ToolResult]:
        rows = self._all("SELECT * FROM tool_results WHERE job_id = ? ORDER BY position, name", (job_id,))
        return [
            ToolResult(
                name=r["name"],
                category=r["category"],
                status=r["status"],
                exit_code=r["exit_code"],
                duration_s=r["duration_s"],
                findings=r["findings"],
                reason=r["reason"],
                outputs=json.loads(r["outputs"]),
            )
            for r in rows
        ]

    def recover(self) -> tuple[list[str], list[JobRow]]:
        """On startup: fail jobs left running by a previous process; return their containers and the queued jobs."""
        with self._lock, self._conn:
            containers = [
                r["container_name"]
                for r in self._conn.execute(
                    "SELECT container_name FROM jobs WHERE status = ? AND container_name IS NOT NULL",
                    (JobStatus.RUNNING.value,),
                )
            ]
            self._conn.execute(
                "UPDATE jobs SET status = ?, finished_at = ?, error = ?, callback_token_hash = NULL WHERE status = ?",
                (
                    JobStatus.FAILED.value,
                    utcnow(),
                    "GVD Core restarted while the scan was running",
                    JobStatus.RUNNING.value,
                ),
            )
            queued = self._conn.execute(
                "SELECT * FROM jobs WHERE status = ? ORDER BY created_at, rowid", (JobStatus.QUEUED.value,)
            ).fetchall()
        return containers, [JobRow.from_row(r) for r in queued]


POSTGRES_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id                  TEXT PRIMARY KEY,
    repo_url            TEXT NOT NULL,
    ref                 TEXT,
    tools               TEXT,
    git_username        TEXT,
    has_credentials     INTEGER NOT NULL DEFAULT 0,
    status              TEXT NOT NULL,
    created_at          TEXT NOT NULL,
    started_at          TEXT,
    finished_at         TEXT,
    exit_code           INTEGER,
    error               TEXT,
    container_name      TEXT,
    callback_token_hash TEXT,
    commit_sha           TEXT,
    totals               TEXT,
    findings_total       INTEGER,
    report_received_at   TEXT,
    report_size          INTEGER
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at);
CREATE INDEX IF NOT EXISTS jobs_status_created ON jobs (status, created_at);
CREATE TABLE IF NOT EXISTS tool_results (
    job_id     TEXT NOT NULL REFERENCES jobs (id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    category   TEXT,
    status     TEXT NOT NULL,
    exit_code  INTEGER,
    duration_s INTEGER,
    findings   INTEGER,
    reason     TEXT,
    outputs    TEXT NOT NULL DEFAULT '[]',
    position   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, name)
);
ALTER TABLE tool_results ADD COLUMN IF NOT EXISTS position INTEGER NOT NULL DEFAULT 0;
"""


class PostgresDatabase(Database):
    """PostgreSQL implementation with the same synchronous contract as the SQLite test adapter."""

    def __init__(self, database_url: str) -> None:
        import psycopg
        from psycopg.rows import dict_row

        self._lock = threading.RLock()
        self._conn = psycopg.connect(database_url, row_factory=dict_row, autocommit=True)
        with self._lock:
            for statement in POSTGRES_SCHEMA.split(";"):
                if statement.strip():
                    self._conn.execute(statement)

    @staticmethod
    def _sql(sql: str) -> str:
        return sql.replace("?", "%s")

    def _write(self, sql: str, params: Iterable[Any] = ()) -> int:
        with self._lock, self._conn.transaction():
            cursor = self._conn.execute(self._sql(sql), tuple(params))
            return int(cursor.rowcount)

    def _one(self, sql: str, params: Iterable[Any] = ()) -> Any | None:
        with self._lock:
            row = self._conn.execute(self._sql(sql), tuple(params)).fetchone()
            return row

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[Any]:
        with self._lock:
            return list(self._conn.execute(self._sql(sql), tuple(params)).fetchall())

    def store_report(
        self,
        job_id: str,
        commit: str | None,
        totals: dict[str, int],
        findings_total: int | None,
        tools: list[ToolResult],
        report_size: int,
    ) -> bool:
        with self._lock, self._conn.transaction():
            updated = self._conn.execute(
                self._sql(
                    "UPDATE jobs SET commit_sha = ?, totals = ?, findings_total = ?, report_received_at = ?,"
                    " report_size = ? WHERE id = ? AND status = ? AND report_received_at IS NULL"
                ),
                (
                    commit,
                    json.dumps(totals),
                    findings_total,
                    utcnow(),
                    report_size,
                    job_id,
                    JobStatus.RUNNING.value,
                ),
            ).rowcount
            if updated != 1:
                return False
            self._conn.executemany(
                "INSERT INTO tool_results (job_id, name, category, status, exit_code, duration_s, findings, reason,"
                " outputs, position) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                [
                    (
                        job_id,
                        t.name,
                        t.category,
                        t.status,
                        t.exit_code,
                        t.duration_s,
                        t.findings,
                        t.reason,
                        json.dumps(t.outputs),
                        position,
                    )
                    for position, t in enumerate(tools)
                ],
            )
            return True

    def recover(self) -> tuple[list[str], list[JobRow]]:
        with self._lock, self._conn.transaction():
            containers = [
                row["container_name"]
                for row in self._conn.execute(
                    "SELECT container_name FROM jobs WHERE status = %s AND container_name IS NOT NULL",
                    (JobStatus.RUNNING.value,),
                )
            ]
            self._conn.execute(
                "UPDATE jobs SET status = %s, finished_at = %s, error = %s, callback_token_hash = NULL"
                " WHERE status = %s",
                (
                    JobStatus.FAILED.value,
                    utcnow(),
                    "GVD Core restarted while the scan was running",
                    JobStatus.RUNNING.value,
                ),
            )
            queued = self._conn.execute(
                "SELECT * FROM jobs WHERE status = %s ORDER BY created_at, id",
                (JobStatus.QUEUED.value,),
            ).fetchall()
            return containers, [JobRow.from_row(row) for row in queued]
