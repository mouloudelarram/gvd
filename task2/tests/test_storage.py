from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path

import pytest
from reportfixtures import COMMIT, make_report_tar, summary_for

from gvd_core.storage import Limits, ReportError, Storage, parse_summary, safe_extract

JOB = "a" * 32
LIMITS = Limits(max_archive_bytes=10_000_000, max_extracted_bytes=10_000_000, max_files=100)


def tar_with(build) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        build(tar)
    return buf.getvalue()


def add_file(tar: tarfile.TarFile, name: str, data: bytes = b"x") -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    tar.addfile(info, io.BytesIO(data))


def write(tmp_path: Path, data: bytes) -> Path:
    path = tmp_path / "in.tar.gz"
    path.write_bytes(data)
    return path


# ------------------------------------------------------------------ parse_summary
def test_parse_summary() -> None:
    parsed = parse_summary(json.dumps(summary_for(JOB)).encode(), JOB)
    assert parsed.commit == COMMIT
    assert parsed.totals == {"ok": 2, "skipped": 1, "error": 1}
    assert parsed.findings_total == 3  # syft (sbom) components are not findings
    assert [t.name for t in parsed.tools] == ["gitleaks", "syft", "ggshield", "semgrep"]
    assert parsed.tools[2].reason == "GITGUARDIAN_API_KEY not set"
    assert parsed.tools[1].outputs == ["syft.cdx.json", "syft.spdx.json"]


def test_parse_summary_is_lenient_with_tool_entries() -> None:
    tools = [
        "garbage",
        {"name": "x", "status": "ok", "findings": True, "exit_code": "0", "outputs": "nope"},
        {"name": "x", "status": "error"},
        {"status": "ok"},
    ]
    parsed = parse_summary(json.dumps(summary_for(JOB, tools)).encode(), JOB)
    assert len(parsed.tools) == 1
    tool = parsed.tools[0]
    assert (tool.findings, tool.exit_code, tool.outputs, tool.category) == (None, None, [], None)
    assert parsed.findings_total is None


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (b"{", "not valid JSON"),
        (b"\xff\xfe", "not valid JSON"),
        (b"[]", "JSON object"),
        (json.dumps(summary_for("b" * 32)).encode(), "does not match"),
        (json.dumps({"job_id": JOB}).encode(), "'tools'"),
    ],
)
def test_parse_summary_errors(data: bytes, message: str) -> None:
    with pytest.raises(ReportError, match=message):
        parse_summary(data, JOB)


def test_parse_summary_rejects_bad_commit() -> None:
    summary = summary_for(JOB)
    summary["repository"]["commit"] = "; rm -rf /"
    assert parse_summary(json.dumps(summary).encode(), JOB).commit is None


# ------------------------------------------------------------------ safe_extract
def test_extract_ok(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    safe_extract(write(tmp_path, make_report_tar(JOB)), dest, LIMITS)
    assert json.loads((dest / "summary.json").read_text())["job_id"] == JOB
    assert (dest / "logs" / "gitleaks.log").read_text() == "gitleaks ok\n"
    assert not list(tmp_path.glob("out.tmp-*"))


def test_extract_replaces_previous_content(tmp_path: Path) -> None:
    dest = tmp_path / "out"
    dest.mkdir()
    (dest / "stale.txt").write_text("old")
    safe_extract(write(tmp_path, make_report_tar(JOB)), dest, LIMITS)
    assert not (dest / "stale.txt").exists()


@pytest.mark.parametrize("name", ["../evil", "/etc/evil", "a/../../evil", "a\\..\\evil", "./x/../../evil"])
def test_extract_rejects_traversal(tmp_path: Path, name: str) -> None:
    dest = tmp_path / "out"
    with pytest.raises(ReportError, match="unsafe path"):
        safe_extract(write(tmp_path, tar_with(lambda t: add_file(t, name))), dest, LIMITS)
    assert not dest.exists()
    assert not (tmp_path / "evil").exists()
    assert not list(tmp_path.glob("out.tmp-*"))


@pytest.mark.parametrize("kind", [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.FIFOTYPE, tarfile.CHRTYPE])
def test_extract_rejects_links_and_devices(tmp_path: Path, kind: bytes) -> None:
    def build(tar: tarfile.TarFile) -> None:
        info = tarfile.TarInfo("link")
        info.type = kind
        info.linkname = "/etc/passwd"
        tar.addfile(info)

    with pytest.raises(ReportError, match="unsupported entry type"):
        safe_extract(write(tmp_path, tar_with(build)), tmp_path / "out", LIMITS)


def test_extract_limits(tmp_path: Path) -> None:
    archive = write(tmp_path, tar_with(lambda t: [add_file(t, f"f{i}", b"y" * 100) for i in range(5)]))
    with pytest.raises(ReportError, match="more than 3 entries"):
        safe_extract(archive, tmp_path / "a", Limits(10**9, 10**9, 3))
    with pytest.raises(ReportError, match="expands beyond"):
        safe_extract(archive, tmp_path / "b", Limits(10**9, 250, 100))
    safe_extract(archive, tmp_path / "c", Limits(10**9, 500, 5))


@pytest.mark.parametrize("data", [b"", b"not a tar", b"\x1f\x8b\x08\x00garbage"])
def test_extract_rejects_garbage(tmp_path: Path, data: bytes) -> None:
    with pytest.raises(ReportError, match="invalid report archive"):
        safe_extract(write(tmp_path, data), tmp_path / "out", LIMITS)
    assert not list(tmp_path.glob("out*"))


# ------------------------------------------------------------------ Storage
def storage(tmp_path: Path, limits: Limits = LIMITS) -> Storage:
    s = Storage(tmp_path / "data", limits)
    s.prepare(JOB)
    return s


def test_upload_and_ingest(tmp_path: Path) -> None:
    s = storage(tmp_path)
    data = make_report_tar(JOB)
    assert s.save_upload(JOB, io.BytesIO(data)) == len(data)
    parsed, size = s.ingest(JOB)
    assert size == len(data) and parsed.commit == COMMIT
    assert s.archive_path(JOB).read_bytes() == data
    assert not s.incoming_path(JOB).exists()
    assert ("summary.json", len(json.dumps(summary_for(JOB)))) in s.list_reports(JOB)


def test_upload_too_large(tmp_path: Path) -> None:
    s = storage(tmp_path, Limits(100, 10**6, 10))
    with pytest.raises(ReportError, match="exceeds 100 bytes"):
        s.save_upload(JOB, io.BytesIO(b"z" * 101))
    assert not s.incoming_path(JOB).exists()


def test_ingest_uses_fallback_summary(tmp_path: Path) -> None:
    s = storage(tmp_path)
    s.incoming_path(JOB).write_bytes(make_report_tar(JOB, include_summary=False))
    parsed, _ = s.ingest(JOB, fallback_summary=json.dumps(summary_for(JOB)).encode())
    assert parsed.totals["ok"] == 2


def test_ingest_failure_cleans_up(tmp_path: Path) -> None:
    s = storage(tmp_path)
    s.incoming_path(JOB).write_bytes(make_report_tar(JOB, include_summary=False))
    with pytest.raises(ReportError, match=r"does not contain summary\.json"):
        s.ingest(JOB)
    assert not s.incoming_path(JOB).exists()
    assert not s.reports_dir(JOB).exists()
    assert not s.archive_path(JOB).exists()


def test_ingest_without_archive(tmp_path: Path) -> None:
    with pytest.raises(ReportError, match="no report archive"):
        storage(tmp_path).ingest(JOB)


def test_ingest_empty_archive(tmp_path: Path) -> None:
    s = storage(tmp_path)
    s.incoming_path(JOB).write_bytes(b"")
    with pytest.raises(ReportError, match="empty"):
        s.ingest(JOB)


def test_resolve_report(tmp_path: Path) -> None:
    s = storage(tmp_path)
    s.incoming_path(JOB).write_bytes(make_report_tar(JOB))
    s.ingest(JOB)
    (s.job_dir(JOB) / "secret.txt").write_text("nope")
    assert s.resolve_report(JOB, "logs/gitleaks.log") is not None
    for bad in ["../secret.txt", "logs/../../secret.txt", "/etc/passwd", "", "logs", "missing.json", "a\\b"]:
        assert s.resolve_report(JOB, bad) is None, bad
