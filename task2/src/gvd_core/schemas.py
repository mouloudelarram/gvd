"""API request/response models and input validation (mirrors the scanner's own checks)."""

from __future__ import annotations

import re
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

# Must stay in sync with TOOLS_ALL in the scanner's scan.sh.
KNOWN_TOOLS: tuple[str, ...] = (
    "gitleaks",
    "detect-secrets",
    "ggshield",
    "trufflehog",
    "semgrep",
    "bandit",
    "syft",
    "cyclonedx-py",
    "osv-scanner",
    "pip-audit",
    "grype",
    "checkov",
    "trivy-config",
    "hadolint",
    "scancode",
    "trivy",
    "git-filter-repo",
    "bfg",
)

# Same rules as validate_url / ref checks in scan.sh. re.fullmatch is used (``$`` would accept a trailing newline).
REPO_URL_RE = re.compile(r"https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._~/-]+")
REF_RE = re.compile(r"[A-Za-z0-9._/-]+")
GIT_USERNAME_RE = re.compile(r"[A-Za-z0-9._@-]{1,128}")
JOB_ID_PATTERN = r"^[0-9a-f]{32}$"


def repo_host(url: str) -> str:
    return url[len("https://") :].split("/", 1)[0].split(":", 1)[0].lower()


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMEOUT = "timeout"

    @property
    def terminal(self) -> bool:
        return self not in {JobStatus.QUEUED, JobStatus.RUNNING}


class JobCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    repo_url: str = Field(max_length=2048, examples=["https://github.com/org/repo"])
    ref: str | None = Field(default=None, max_length=255, description="branch, tag or commit SHA")
    tools: list[str] | None = Field(default=None, description="subset of tools to run (default: all)")
    git_token: SecretStr | None = Field(default=None, description="token for private repositories (never stored)")
    git_username: str | None = Field(default=None, description="default x-access-token (GitLab: oauth2)")

    @field_validator("repo_url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not REPO_URL_RE.fullmatch(value) or "/../" in f"{value}/" or "//" in value[len("https://") :]:
            raise ValueError("repo_url must look like https://host[:port]/path (letters, digits, . _ ~ / - only)")
        return value

    @field_validator("ref")
    @classmethod
    def _check_ref(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not REF_RE.fullmatch(value) or value.startswith("-"):
            raise ValueError("ref may only contain letters, digits, . _ / - and must not start with '-'")
        return value

    @field_validator("tools")
    @classmethod
    def _check_tools(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("tools must not be empty (omit it to run every tool)")
        unknown = sorted(set(value) - set(KNOWN_TOOLS))
        if unknown:
            raise ValueError(f"unknown tools: {', '.join(unknown)}")
        return [t for t in KNOWN_TOOLS if t in value]  # dedupe, canonical order

    @field_validator("git_token")
    @classmethod
    def _check_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        if not raw or len(raw) > 4096 or any(ord(c) < 0x21 or ord(c) == 0x7F for c in raw):
            raise ValueError("git_token must be 1-4096 printable characters without spaces")
        return value

    @field_validator("git_username")
    @classmethod
    def _check_username(cls, value: str | None) -> str | None:
        if value is not None and not GIT_USERNAME_RE.fullmatch(value):
            raise ValueError("git_username may only contain letters, digits, . _ @ - (max 128)")
        return value


class ToolResultOut(BaseModel):
    name: str
    category: str | None
    status: str
    exit_code: int | None
    duration_s: int | None
    findings: int | None
    reason: str | None
    outputs: list[str]


class JobOut(BaseModel):
    id: str
    status: JobStatus
    repo_url: str
    ref: str | None
    tools: list[str] | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    exit_code: int | None
    error: str | None
    commit: str | None
    totals: dict[str, int] | None
    findings_total: int | None
    reports_available: bool


class JobDetailOut(JobOut):
    tool_results: list[ToolResultOut]


class JobPage(BaseModel):
    items: list[JobOut]
    total: int
    limit: int
    offset: int


class ReportFileOut(BaseModel):
    path: str
    size: int
