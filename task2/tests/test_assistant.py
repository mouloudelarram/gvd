from __future__ import annotations

import json

import httpx
from fastapi.testclient import TestClient

from gvd_assistant.app import create_app, retrieve_findings
from gvd_normalizer.app import Finding


def _finding(finding_id: str, message: str, severity: str = "low") -> Finding:
    return Finding(
        id=finding_id,
        tool="semgrep",
        rule_id="test.rule",
        severity=severity,
        level="warning",
        message=message,
        file="src/app.py",
        line=8,
        fingerprint=finding_id,
    )


def test_retrieval_prefers_question_matches_then_severity() -> None:
    findings = [
        _finding("secret", "Hard-coded API token exposed", "high"),
        _finding("dependency", "Outdated library version", "critical"),
        _finding("style", "Prefer a clearer variable name", "info"),
    ]

    selected = retrieve_findings("Where is the API token?", findings, limit=2)

    assert [item.id for item in selected] == ["secret", "dependency"]


def test_assistant_sends_retrieved_evidence_to_ollama() -> None:
    received: list[dict] = []

    async def ollama_handler(request: httpx.Request) -> httpx.Response:
        received.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "The token is exposed [secret]."}})

    client = TestClient(
        create_app(
            ollama_url="http://ollama:11434",
            model="test-model",
            transport=httpx.MockTransport(ollama_handler),
        )
    )
    response = client.post(
        "/v1/answer",
        json={
            "question": "Where is the API token?",
            "findings": [_finding("secret", "Hard-coded API token exposed").model_dump()],
        },
    )

    assert response.status_code == 200
    assert response.json()["evidence"] == ["secret"]
    assert "secret" in received[0]["messages"][1]["content"]
