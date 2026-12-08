from __future__ import annotations

from fastapi.testclient import TestClient

from gvd_normalizer.app import app, normalize_sarif


def test_normalize_sarif_maps_severity_location_and_fingerprint() -> None:
    report = {
        "version": "2.1.0",
        "runs": [
            {
                "tool": {
                    "driver": {
                        "name": "semgrep",
                        "rules": [{"id": "python.lang.security", "properties": {"security-severity": "8.2"}}],
                    }
                },
                "results": [
                    {
                        "ruleId": "python.lang.security",
                        "level": "warning",
                        "message": {"text": "Unsafe operation"},
                        "locations": [
                            {
                                "physicalLocation": {
                                    "artifactLocation": {"uri": "src/app.py"},
                                    "region": {"startLine": 12},
                                }
                            }
                        ],
                        "partialFingerprints": {"primaryLocationLineHash": "stable-id"},
                    }
                ],
            }
        ],
    }

    [finding] = normalize_sarif("semgrep.sarif", report)

    assert finding.tool == "semgrep"
    assert finding.rule_id == "python.lang.security"
    assert finding.severity == "high"
    assert (finding.file, finding.line) == ("src/app.py", 12)
    assert finding.fingerprint == "stable-id"


def test_normalizer_endpoint_isolates_invalid_report_errors() -> None:
    client = TestClient(app)

    response = client.post(
        "/v1/normalize",
        json={
            "reports": [
                {"path": "broken.sarif", "content": {"version": "1.0", "runs": []}},
                {"path": "valid.sarif", "content": {"version": "2.1.0", "runs": []}},
            ]
        },
    )

    assert response.status_code == 200
    assert response.json() == {
        "findings": [],
        "errors": [{"path": "broken.sarif", "error": "expected SARIF version 2.1.0"}],
        "total": 0,
    }
