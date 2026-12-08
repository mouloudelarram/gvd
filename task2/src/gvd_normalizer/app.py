"""Convert SARIF reports into a stable, UI-friendly finding format."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import FastAPI, HTTPException, status
from pydantic import BaseModel, Field

MAX_REQUEST_BYTES = 50 * 1024 * 1024
MAX_FINDINGS = 20_000


class SarifError(ValueError):
    """A SARIF document is not a supported SARIF report."""


class ReportInput(BaseModel):
    path: str = Field(min_length=1, max_length=500)
    content: dict[str, Any]


class NormalizeRequest(BaseModel):
    reports: list[ReportInput] = Field(max_length=100)


class Finding(BaseModel):
    id: str
    tool: str
    rule_id: str
    severity: str
    level: str
    message: str
    file: str | None
    line: int | None
    fingerprint: str


def _text(value: object, max_length: int = 4000) -> str:
    if isinstance(value, str):
        return value[:max_length]
    if isinstance(value, dict):
        text = value.get("text") or value.get("markdown")
        if isinstance(text, str):
            return text[:max_length]
    return ""


def _severity(level: str, properties: object) -> str:
    if isinstance(properties, dict):
        raw = properties.get("security-severity")
        if isinstance(raw, (str, int, float)) and not isinstance(raw, bool):
            try:
                score = float(raw)
            except ValueError:
                score = -1
        else:
            score = -1
        if score >= 9:
            return "critical"
        if score >= 7:
            return "high"
        if score >= 4:
            return "medium"
        if score > 0:
            return "low"
    return {"error": "high", "warning": "medium", "note": "low", "none": "info"}.get(level, "unknown")


def normalize_sarif(path: str, document: dict[str, Any]) -> list[Finding]:
    if document.get("version") != "2.1.0":
        raise SarifError("expected SARIF version 2.1.0")
    runs = document.get("runs")
    if not isinstance(runs, list):
        raise SarifError("SARIF document has no runs array")

    findings: list[Finding] = []
    for run in runs:
        if not isinstance(run, dict):
            continue
        tool_info = run.get("tool")
        driver = tool_info.get("driver") if isinstance(tool_info, dict) else None
        tool_name = _text(driver.get("name"), 100) if isinstance(driver, dict) else ""
        tool_name = tool_name or path.rsplit("/", 1)[-1].removesuffix(".sarif")[:100]
        rules = driver.get("rules", []) if isinstance(driver, dict) else []
        rule_by_id = (
            {rule["id"]: rule for rule in rules if isinstance(rule, dict) and isinstance(rule.get("id"), str)}
            if isinstance(rules, list)
            else {}
        )
        results = run.get("results", [])
        if not isinstance(results, list):
            continue

        for result in results:
            if not isinstance(result, dict):
                continue
            rule_id = _text(result.get("ruleId"), 300) or "unknown"
            rule = rule_by_id.get(rule_id, {})
            level = _text(result.get("level"), 30)
            if not level and isinstance(rule, dict):
                configuration = rule.get("defaultConfiguration")
                level = _text(configuration.get("level"), 30) if isinstance(configuration, dict) else ""
            level = level or "warning"
            message = _text(result.get("message")) or "(no message)"
            file_path: str | None = None
            line: int | None = None
            locations = result.get("locations")
            if isinstance(locations, list) and locations and isinstance(locations[0], dict):
                physical = locations[0].get("physicalLocation")
                if isinstance(physical, dict):
                    artifact = physical.get("artifactLocation")
                    region = physical.get("region")
                    if isinstance(artifact, dict) and isinstance(artifact.get("uri"), str):
                        file_path = artifact["uri"][:2000]
                    if isinstance(region, dict) and isinstance(region.get("startLine"), int):
                        line = max(region["startLine"], 1)

            fingerprints = result.get("partialFingerprints") or result.get("fingerprints")
            fingerprint = ""
            if isinstance(fingerprints, dict):
                fingerprint = next(
                    (value for _, value in sorted(fingerprints.items()) if isinstance(value, str) and value), ""
                )
            if not fingerprint:
                stable = "\0".join((path, tool_name, rule_id, file_path or "", str(line or ""), message))
                fingerprint = hashlib.sha256(stable.encode()).hexdigest()

            finding_id = hashlib.sha256(f"{tool_name}\0{fingerprint}".encode()).hexdigest()
            findings.append(
                Finding(
                    id=finding_id,
                    tool=tool_name,
                    rule_id=rule_id,
                    severity=_severity(level, rule.get("properties") if isinstance(rule, dict) else None),
                    level=level,
                    message=message,
                    file=file_path,
                    line=line,
                    fingerprint=fingerprint,
                )
            )
            if len(findings) > MAX_FINDINGS:
                raise SarifError(f"report exceeds {MAX_FINDINGS} findings")
    return findings


def create_app() -> FastAPI:
    app = FastAPI(title="GVD SARIF Normalizer", version="1.0.0")

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/normalize")
    async def normalize(body: NormalizeRequest) -> dict[str, Any]:
        request_size = len(json.dumps(body.model_dump(), separators=(",", ":")).encode())
        if request_size > MAX_REQUEST_BYTES:
            raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "SARIF request exceeds the size limit")
        findings: list[Finding] = []
        errors: list[dict[str, str]] = []
        for report in body.reports:
            try:
                findings.extend(normalize_sarif(report.path, report.content))
            except SarifError as exc:
                errors.append({"path": report.path, "error": str(exc)})
            if len(findings) > MAX_FINDINGS:
                raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, "request contains too many findings")
        return {
            "findings": [item.model_dump() for item in findings],
            "errors": errors,
            "total": len(findings),
        }

    return app


app = create_app()
