from __future__ import annotations

import base64
import re

import httpx

from gvd_hmi.app import create_app

JOB_ID = "a" * 32
AUTH = "Basic " + base64.b64encode(b"gvd:test-password").decode()


def test_hmi_authenticates_and_renders_core_jobs() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-api-token"
        return httpx.Response(
            200,
            json={
                "items": [
                    {
                        "id": JOB_ID,
                        "repo_url": "https://github.com/org/repo",
                        "ref": "main",
                        "status": "completed",
                        "findings_total": 2,
                        "created_at": "2026-12-08T10:00:00Z",
                    }
                ],
                "total": 1,
                "limit": 50,
                "offset": 0,
            },
        )

    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "HMI_USERNAME": "gvd",
            "HMI_PASSWORD": "test-password",
            "GVD_API_TOKEN": "test-api-token",
            "HTTP_TRANSPORT": httpx.MockTransport(handle),
        }
    )
    client = app.test_client()

    assert client.get("/").status_code == 401
    response = client.get("/", headers={"Authorization": AUTH})

    assert response.status_code == 200
    assert b"https://github.com/org/repo" in response.data
    assert JOB_ID.encode() in response.data


def test_job_page_normalizes_sarif_and_uses_local_assistant() -> None:
    calls: list[str] = []
    assistant_questions: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == f"/api/v1/jobs/{JOB_ID}":
            return httpx.Response(
                200,
                json={
                    "id": JOB_ID,
                    "repo_url": "https://github.com/org/repo",
                    "ref": "main",
                    "status": "completed",
                    "reports_available": True,
                    "findings_total": 1,
                    "tool_results": [],
                },
            )
        if request.url.path == f"/api/v1/jobs/{JOB_ID}/reports/files":
            return httpx.Response(200, json=[{"path": "semgrep.sarif", "size": 20}])
        if request.url.path.endswith("/reports/files/semgrep.sarif"):
            return httpx.Response(200, json={"version": "2.1.0", "runs": []})
        if request.url.path == "/v1/normalize":
            return httpx.Response(
                200,
                json={
                    "findings": [
                        {
                            "id": "finding-1",
                            "tool": "semgrep",
                            "rule_id": "python.security",
                            "severity": "high",
                            "level": "error",
                            "message": "Unsafe operation",
                            "file": "src/app.py",
                            "line": 10,
                            "fingerprint": "finding-1",
                        }
                    ],
                    "errors": [],
                },
            )
        if request.url.path == "/v1/answer":
            assistant_questions.append(request.read().decode())
            return httpx.Response(200, json={"answer": "Fix the unsafe operation first.", "evidence": ["finding-1"]})
        return httpx.Response(404)

    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "HMI_USERNAME": "gvd",
            "HMI_PASSWORD": "test-password",
            "GVD_API_TOKEN": "test-api-token",
            "HTTP_TRANSPORT": httpx.MockTransport(handle),
        }
    )
    client = app.test_client()
    detail = client.get(f"/jobs/{JOB_ID}", headers={"Authorization": AUTH})
    csrf_token = re.search(rb'name="csrf_token" value="([^"]+)"', detail.data)
    assert csrf_token is not None
    assert b"Unsafe operation" in detail.data

    response = client.post(
        f"/jobs/{JOB_ID}/assistant",
        headers={"Authorization": AUTH},
        data={"csrf_token": csrf_token.group(1).decode(), "question": "What should I fix first?"},
    )

    assert response.status_code == 200
    assert b"Fix the unsafe operation first." in response.data
    assert "/v1/answer" in calls
    assert '"question":"What should I fix first?"' in assistant_questions[0]

    summary = client.post(
        f"/jobs/{JOB_ID}/assistant",
        headers={"Authorization": AUTH},
        data={"csrf_token": csrf_token.group(1).decode(), "question": "", "mode": "summary"},
    )

    assert summary.status_code == 200
    assert "Summarize the overall scan risk" in assistant_questions[1]


def test_report_archive_is_proxied_with_attachment_headers() -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path == f"/api/v1/jobs/{JOB_ID}/reports"
        return httpx.Response(200, content=b"report-bytes", headers={"content-type": "application/gzip"})

    app = create_app(
        {
            "TESTING": True,
            "SECRET_KEY": "test-secret",
            "HMI_USERNAME": "gvd",
            "HMI_PASSWORD": "test-password",
            "GVD_API_TOKEN": "test-api-token",
            "HTTP_TRANSPORT": httpx.MockTransport(handle),
        }
    )
    response = app.test_client().get(
        f"/jobs/{JOB_ID}/reports",
        headers={"Authorization": AUTH},
    )

    assert response.status_code == 200
    assert response.data == b"report-bytes"
    assert response.headers["Content-Disposition"] == f'attachment; filename="gvd-{JOB_ID}.tar.gz"'
