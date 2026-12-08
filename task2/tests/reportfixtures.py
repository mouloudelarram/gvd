"""Builds report archives shaped exactly like the ones produced by gvd-scan (tar -czf ... -C "$R" .)."""

from __future__ import annotations

import io
import json
import tarfile

COMMIT = "0123456789abcdef0123456789abcdef01234567"

DEFAULT_TOOLS = [
    {
        "name": "gitleaks",
        "category": "secrets",
        "status": "ok",
        "exit_code": 0,
        "duration_s": 2,
        "findings": 3,
        "outputs": ["gitleaks.sarif"],
        "log": "logs/gitleaks.log",
    },
    {
        "name": "syft",
        "category": "sbom",
        "status": "ok",
        "exit_code": 0,
        "duration_s": 4,
        "findings": 42,
        "outputs": ["syft.cdx.json", "syft.spdx.json"],
        "log": "logs/syft.log",
    },
    {
        "name": "ggshield",
        "category": "secrets",
        "status": "skipped",
        "exit_code": 0,
        "duration_s": 0,
        "findings": None,
        "outputs": [],
        "log": "logs/ggshield.log",
        "reason": "GITGUARDIAN_API_KEY not set",
    },
    {
        "name": "semgrep",
        "category": "sast",
        "status": "error",
        "exit_code": 2,
        "duration_s": 9,
        "findings": None,
        "outputs": [],
        "log": "logs/semgrep.log",
        "reason": "boom",
    },
]


def summary_for(job_id: str, tools: list[dict] | None = None) -> dict:
    tools = DEFAULT_TOOLS if tools is None else tools
    return {
        "scanner_version": "1.0.0",
        "job_id": job_id,
        "repository": {"url": "https://example.com/org/repo", "ref": "", "commit": COMMIT},
        "started_at": "2026-12-08T10:00:00Z",
        "finished_at": "2026-12-08T10:01:00Z",
        "duration_s": 60,
        "totals": {},
        "tools": tools,
    }


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def make_report_tar(
    job_id: str, summary: dict | None = None, extra: dict[str, bytes] | None = None, include_summary: bool = True
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        root = tarfile.TarInfo(".")
        root.type = tarfile.DIRTYPE
        tar.addfile(root)
        if include_summary:
            _add(tar, "./summary.json", json.dumps(summary or summary_for(job_id)).encode())
        _add(tar, "./gitleaks.sarif", b'{"version":"2.1.0","runs":[]}')
        _add(tar, "./logs/gitleaks.log", b"gitleaks ok\n")
        for name, data in (extra or {}).items():
            _add(tar, name, data)
    return buf.getvalue()
