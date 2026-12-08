"""Runtime configuration, read once from GVD_* environment variables."""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

GIB = 1024**3

# Global scanner settings forwarded to every scanner container when they are set in GVD Core's environment.
SCANNER_PASSTHROUGH_ENV = (
    "GITGUARDIAN_API_KEY",
    "SEMGREP_CONFIG",
    "BFG_BLOB_SIZE",
    "BFG_DELETE_FILES",
    "CLONE_TIMEOUT",
    "SCANCODE_FILE_TIMEOUT",
)


class ConfigError(ValueError):
    """Invalid configuration."""


def _str(env: Mapping[str, str], name: str, default: str | None = None) -> str | None:
    value = env.get(name, "").strip()
    return value or default


def _int(env: Mapping[str, str], name: str, default: int | None, minimum: int = 1) -> int | None:
    raw = _str(env, name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be an integer (got {raw!r})") from None
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum} (got {value})")
    return value


def _bool(env: Mapping[str, str], name: str, default: bool = False) -> bool:
    raw = _str(env, name)
    if raw is None:
        return default
    lowered = raw.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (got {raw!r})")


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    database_url: str | None = None
    redis_url: str | None = None
    api_token: str | None = None
    allow_unauthenticated: bool = False
    host: str = "0.0.0.0"
    port: int = 8000
    log_level: str = "info"

    scanner_image: str = "gvd-scanner:latest"
    docker_cmd: tuple[str, ...] = ("docker",)
    docker_network: str | None = None
    container_memory: str = "6g"
    container_cpus: str = "4"
    container_pids_limit: int = 1024
    tool_timeout_s: int | None = None
    max_parallel_tools: int | None = None

    delivery: str = "stdout"
    callback_base_url: str | None = None
    callback_grace_s: int = 60

    max_concurrent_scans: int = 2
    max_queued_jobs: int = 1000
    job_timeout_s: int = 7200

    max_report_bytes: int = GIB
    max_extracted_bytes: int = 5 * GIB
    max_report_files: int = 20000

    allowed_git_hosts: frozenset[str] = field(default_factory=frozenset)

    def __post_init__(self) -> None:
        if self.delivery not in {"stdout", "callback"}:
            raise ConfigError("GVD_DELIVERY must be 'stdout' or 'callback'")
        if self.delivery == "callback":
            if not self.callback_base_url:
                raise ConfigError("GVD_CALLBACK_BASE_URL is required when GVD_DELIVERY=callback")
            if not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", self.callback_base_url):
                raise ConfigError("GVD_CALLBACK_BASE_URL must be an http(s) URL without query string")
        if self.api_token is None and not self.allow_unauthenticated:
            raise ConfigError("GVD_API_TOKEN is required (or set GVD_ALLOW_UNAUTHENTICATED=1 for local use)")
        if self.api_token is not None and len(self.api_token) < 16:
            raise ConfigError("GVD_API_TOKEN must be at least 16 characters long")
        if not self.docker_cmd:
            raise ConfigError("GVD_DOCKER_CMD must not be empty")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/:@-]*", self.scanner_image):
            raise ConfigError(f"invalid GVD_SCANNER_IMAGE: {self.scanner_image!r}")
        if self.docker_network is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", self.docker_network):
            raise ConfigError(f"invalid GVD_DOCKER_NETWORK: {self.docker_network!r}")
        if not re.fullmatch(r"\d+[bkmgBKMG]?", self.container_memory):
            raise ConfigError(f"invalid GVD_CONTAINER_MEMORY: {self.container_memory!r} (e.g. 6g)")
        if not re.fullmatch(r"\d+(\.\d+)?", self.container_cpus) or float(self.container_cpus) <= 0:
            raise ConfigError(f"invalid GVD_CONTAINER_CPUS: {self.container_cpus!r} (e.g. 4 or 1.5)")
        if self.log_level not in {"critical", "error", "warning", "info", "debug"}:
            raise ConfigError("GVD_LOG_LEVEL must be one of critical, error, warning, info, debug")
        for host in self.allowed_git_hosts:
            if not re.fullmatch(r"[a-z0-9.-]+", host):
                raise ConfigError(f"invalid host in GVD_ALLOWED_GIT_HOSTS: {host!r}")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "gvd-core.db"

    def callback_url(self, job_id: str) -> str:
        assert self.callback_base_url is not None
        return f"{self.callback_base_url.rstrip('/')}/api/v1/jobs/{job_id}/reports"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> Settings:
        env = os.environ if env is None else env
        docker_cmd = _str(env, "GVD_DOCKER_CMD", "docker")
        hosts = _str(env, "GVD_ALLOWED_GIT_HOSTS", "") or ""
        return cls(
            data_dir=Path(_str(env, "GVD_DATA_DIR", "data") or "data"),
            database_url=_str(env, "GVD_DATABASE_URL"),
            redis_url=_str(env, "GVD_REDIS_URL"),
            api_token=_str(env, "GVD_API_TOKEN"),
            allow_unauthenticated=_bool(env, "GVD_ALLOW_UNAUTHENTICATED"),
            host=_str(env, "GVD_HOST", "0.0.0.0") or "0.0.0.0",
            port=_int(env, "GVD_PORT", 8000) or 8000,
            log_level=(_str(env, "GVD_LOG_LEVEL", "info") or "info").lower(),
            scanner_image=_str(env, "GVD_SCANNER_IMAGE", "gvd-scanner:latest") or "",
            docker_cmd=tuple(shlex.split(docker_cmd or "", posix=os.name != "nt")),
            docker_network=_str(env, "GVD_DOCKER_NETWORK"),
            container_memory=_str(env, "GVD_CONTAINER_MEMORY", "6g") or "",
            container_cpus=_str(env, "GVD_CONTAINER_CPUS", "4") or "",
            container_pids_limit=_int(env, "GVD_CONTAINER_PIDS_LIMIT", 1024) or 1024,
            tool_timeout_s=_int(env, "GVD_TOOL_TIMEOUT", None),
            max_parallel_tools=_int(env, "GVD_MAX_PARALLEL_TOOLS", None),
            delivery=(_str(env, "GVD_DELIVERY", "stdout") or "").lower(),
            callback_base_url=_str(env, "GVD_CALLBACK_BASE_URL"),
            callback_grace_s=_int(env, "GVD_CALLBACK_GRACE_SECONDS", 60, minimum=0) or 0,
            max_concurrent_scans=_int(env, "GVD_MAX_CONCURRENT_SCANS", 2) or 2,
            max_queued_jobs=_int(env, "GVD_MAX_QUEUED_JOBS", 1000) or 1000,
            job_timeout_s=_int(env, "GVD_JOB_TIMEOUT", 7200) or 7200,
            max_report_bytes=_int(env, "GVD_MAX_REPORT_BYTES", GIB) or GIB,
            max_extracted_bytes=_int(env, "GVD_MAX_EXTRACTED_BYTES", 5 * GIB) or 5 * GIB,
            max_report_files=_int(env, "GVD_MAX_REPORT_FILES", 20000) or 20000,
            allowed_git_hosts=frozenset(h.strip().lower() for h in hosts.split(",") if h.strip()),
        )
