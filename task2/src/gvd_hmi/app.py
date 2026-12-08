"""Authenticated Flask interface that calls the internal GVD services."""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
from collections.abc import Iterator
from typing import Any
from urllib.parse import quote

import httpx
from flask import (
    Flask,
    Response,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    stream_with_context,
    url_for,
)
from flask.typing import ResponseReturnValue

from gvd_core.schemas import KNOWN_TOOLS

JOB_ID_RE = re.compile(r"[0-9a-f]{32}")
MAX_SARIF_BYTES = 10 * 1024 * 1024
MAX_SARIF_TOTAL_BYTES = 40 * 1024 * 1024
MAX_NORMALIZER_REQUEST_BYTES = 45 * 1024 * 1024
SUMMARY_QUESTION = (
    "Summarize the overall scan risk, prioritize the three most important findings, and recommend next steps. "
    "Cite finding IDs and file locations."
)


class ServiceError(RuntimeError):
    """An internal GVD service could not complete the requested operation."""


def create_app(test_config: dict[str, object] | None = None) -> Flask:
    app = Flask(__name__, template_folder="templates", static_folder="static")
    app.config.from_mapping(
        SECRET_KEY=os.getenv("GVD_HMI_SECRET_KEY"),
        HMI_USERNAME=os.getenv("GVD_HMI_USERNAME"),
        HMI_PASSWORD=os.getenv("GVD_HMI_PASSWORD"),
        GVD_API_TOKEN=os.getenv("GVD_API_TOKEN"),
        CORE_API_URL=os.getenv("GVD_CORE_API_URL", "http://gvd-core:8000/api/v1").rstrip("/"),
        NORMALIZER_URL=os.getenv("GVD_NORMALIZER_URL", "http://normalizer:8100").rstrip("/"),
        ASSISTANT_URL=os.getenv("GVD_ASSISTANT_URL", "http://assistant:8200").rstrip("/"),
        HTTP_TRANSPORT=None,
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("GVD_COOKIE_SECURE", "0").lower() in {"1", "true", "yes"},
    )
    if test_config:
        app.config.update(test_config)
    if not all(app.config.get(key) for key in ("SECRET_KEY", "HMI_USERNAME", "HMI_PASSWORD", "GVD_API_TOKEN")):
        raise RuntimeError("configure the HMI secret key, username, password and GVD API token")

    @app.before_request
    def protect_hmi() -> Response | None:
        if request.endpoint == "healthz" or request.endpoint == "static":
            return None
        credentials = request.authorization
        username = credentials.username if credentials else ""
        password = credentials.password if credentials else ""
        expected_username = str(app.config["HMI_USERNAME"])
        expected_password = str(app.config["HMI_PASSWORD"])
        username_matches = hmac.compare_digest(username or "", expected_username)
        password_matches = hmac.compare_digest(password or "", expected_password)
        if not (username_matches and password_matches):
            return Response(
                "Authentication required",
                status=401,
                headers={"WWW-Authenticate": 'Basic realm="GVD HMI"'},
            )
        if "csrf_token" not in session:
            session["csrf_token"] = secrets.token_urlsafe(32)
        if request.method == "POST":
            supplied = request.form.get("csrf_token", "")
            if not hmac.compare_digest(supplied, str(session["csrf_token"])):
                abort(400, "invalid CSRF token")
        return None

    def service_request(
        method: str,
        url: str,
        *,
        core: bool = False,
        params: dict[str, str | int] | None = None,
        json_body: object | None = None,
    ) -> httpx.Response:
        headers: dict[str, str] = {}
        if core:
            headers["Authorization"] = f"Bearer {app.config['GVD_API_TOKEN']}"
        try:
            with httpx.Client(timeout=httpx.Timeout(30), transport=app.config["HTTP_TRANSPORT"]) as client:
                response = client.request(method, url, headers=headers, params=params, json=json_body)
                response.raise_for_status()
                return response
        except httpx.HTTPStatusError as exc:
            detail = ""
            try:
                body = exc.response.json()
                detail = body.get("detail", "") if isinstance(body, dict) else ""
            except ValueError:
                detail = ""
            message = str(detail)[:400] if detail else f"HTTP {exc.response.status_code}"
            raise ServiceError(f"GVD service returned {message}") from None
        except httpx.HTTPError as exc:
            raise ServiceError(f"GVD service is unavailable: {exc}") from None

    def response_json(response: httpx.Response, service: str) -> Any:
        try:
            return response.json()
        except ValueError:
            raise ServiceError(f"{service} returned invalid JSON") from None

    def core_json(path: str, *, params: dict[str, str | int] | None = None) -> Any:
        response = service_request("GET", f"{app.config['CORE_API_URL']}{path}", core=True, params=params)
        return response_json(response, "GVD Core")

    def stream_core_response(path: str, *, download_name: str | None = None) -> Response:
        client = httpx.Client(timeout=httpx.Timeout(30), transport=app.config["HTTP_TRANSPORT"])
        headers = {"Authorization": f"Bearer {app.config['GVD_API_TOKEN']}"}
        try:
            upstream = client.send(
                client.build_request("GET", f"{app.config['CORE_API_URL']}{path}", headers=headers),
                stream=True,
            )
            upstream.raise_for_status()
        except httpx.HTTPStatusError as exc:
            client.close()
            raise ServiceError(f"GVD Core returned HTTP {exc.response.status_code}") from None
        except httpx.HTTPError as exc:
            client.close()
            raise ServiceError(f"GVD Core is unavailable: {exc}") from None

        response_headers = {
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        }
        if "content-length" in upstream.headers:
            response_headers["Content-Length"] = upstream.headers["content-length"]
        if download_name:
            response_headers["Content-Disposition"] = f'attachment; filename="{download_name}"'

        def body() -> Iterator[bytes]:
            try:
                yield from upstream.iter_bytes()
            except httpx.HTTPError:
                app.logger.exception("streaming a report from GVD Core failed")
                raise
            finally:
                upstream.close()
                client.close()

        response = Response(
            stream_with_context(body()),
            content_type=upstream.headers.get("content-type", "application/octet-stream"),
            headers=response_headers,
            direct_passthrough=True,
        )
        response.call_on_close(upstream.close)
        response.call_on_close(client.close)
        return response

    def normalize_job(job_id: str) -> dict[str, object]:
        listed = core_json(f"/jobs/{job_id}/reports/files")
        file_items = listed if isinstance(listed, list) else []
        sarif_items = [
            item
            for item in file_items
            if isinstance(item, dict) and str(item.get("path", "")).lower().endswith(".sarif")
        ]
        reports: list[dict[str, object]] = []
        total_bytes = 0
        errors: list[str] = []
        for item in sarif_items:
            path = str(item["path"])
            file_size = item.get("size")
            if not isinstance(file_size, int) or file_size < 0:
                errors.append(f"{path}: missing report size metadata")
                continue
            if file_size > MAX_SARIF_BYTES:
                errors.append(f"{path}: SARIF data exceeds the HMI normalization limit")
                continue
            if total_bytes + file_size > MAX_SARIF_TOTAL_BYTES:
                errors.append("SARIF data exceeds the HMI total normalization limit")
                break
            encoded_path = quote(path, safe="/")
            response = service_request(
                "GET", f"{app.config['CORE_API_URL']}/jobs/{job_id}/reports/files/{encoded_path}", core=True
            )
            total_bytes += len(response.content)
            if len(response.content) > MAX_SARIF_BYTES or total_bytes > MAX_SARIF_TOTAL_BYTES:
                errors.append(f"{path}: SARIF data exceeds the HMI normalization limit")
                break
            try:
                document = response_json(response, path)
            except ServiceError as exc:
                errors.append(str(exc))
                continue
            if isinstance(document, dict):
                candidate: dict[str, object] = {"path": path, "content": document}
                candidate_payload = {"reports": [*reports, candidate]}
                encoded_size = len(json.dumps(candidate_payload, separators=(",", ":")).encode())
                if encoded_size > MAX_NORMALIZER_REQUEST_BYTES:
                    errors.append(f"{path}: combined SARIF request exceeds the normalizer limit")
                    continue
                reports.append(candidate)
            else:
                errors.append(f"{path}: expected a JSON object")
        if not reports:
            return {"findings": [], "errors": errors, "notes": [], "total": 0}
        response = service_request(
            "POST",
            f"{app.config['NORMALIZER_URL']}/v1/normalize",
            json_body={"reports": reports},
        )
        payload = response_json(response, "Normalizer")
        if not isinstance(payload, dict):
            raise ServiceError("Normalizer returned an invalid response")
        findings = payload.get("findings")
        if not isinstance(findings, list):
            raise ServiceError("Normalizer returned an invalid findings list")
        service_errors = payload.get("errors", [])
        if not isinstance(service_errors, list):
            raise ServiceError("Normalizer returned an invalid errors list")
        total = payload.get("total", len(findings))
        if not isinstance(total, int) or total < len(findings):
            total = len(findings)
        notes: list[str] = []
        if len(findings) > 500:
            notes.append(f"Showing the first 500 of {total} findings; the assistant uses these shown findings.")
        return {
            "findings": findings[:500],
            "errors": [*errors, *service_errors],
            "notes": notes,
            "total": total,
        }

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/")
    def index() -> ResponseReturnValue:
        try:
            page = core_json("/jobs", params={"limit": 50, "offset": 0})
        except ServiceError as exc:
            return render_template("error.html", message=str(exc)), 503
        if not isinstance(page, dict):
            return render_template("error.html", message="GVD Core returned an invalid response"), 502
        return render_template("index.html", page=page, csrf_token=session["csrf_token"])

    @app.get("/jobs/new")
    def new_job() -> ResponseReturnValue:
        return render_template("new_job.html", tools=KNOWN_TOOLS, csrf_token=session["csrf_token"])

    @app.post("/jobs")
    def create_job() -> ResponseReturnValue:
        payload: dict[str, object] = {
            "repo_url": request.form.get("repo_url", "").strip(),
            "tools": request.form.getlist("tools"),
        }
        ref = request.form.get("ref", "").strip()
        git_token = request.form.get("git_token", "")
        git_username = request.form.get("git_username", "").strip()
        if ref:
            payload["ref"] = ref
        if git_token:
            payload["git_token"] = git_token
        if git_username:
            payload["git_username"] = git_username
        if not payload["tools"]:
            payload.pop("tools")
        try:
            response = service_request("POST", f"{app.config['CORE_API_URL']}/jobs", core=True, json_body=payload)
            job = response_json(response, "GVD Core")
            job_id = job.get("id") if isinstance(job, dict) else None
            if not isinstance(job_id, str) or not JOB_ID_RE.fullmatch(job_id):
                raise ServiceError("GVD Core returned an invalid job response")
            flash(f"Scan queued: {job_id}", "success")
            return redirect(url_for("job_detail", job_id=job_id))
        except ServiceError as exc:
            return render_template(
                "new_job.html", tools=KNOWN_TOOLS, csrf_token=session["csrf_token"], error=str(exc)
            ), 502

    @app.get("/jobs/<job_id>")
    def job_detail(job_id: str) -> ResponseReturnValue:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        try:
            job = core_json(f"/jobs/{job_id}")
            if not isinstance(job, dict):
                raise ServiceError("GVD Core returned an invalid job response")
            normalized = (
                normalize_job(job_id)
                if job.get("reports_available")
                else {"findings": [], "errors": [], "notes": [], "total": 0}
            )
        except ServiceError as exc:
            return render_template("error.html", message=str(exc)), 502
        return render_template(
            "job_detail.html",
            job=job,
            findings=normalized["findings"],
            normalization_errors=normalized["errors"],
            normalization_notes=normalized["notes"],
            normalized_total=normalized["total"],
            csrf_token=session["csrf_token"],
        )

    @app.post("/jobs/<job_id>/cancel")
    def cancel_job(job_id: str) -> ResponseReturnValue:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        try:
            service_request("POST", f"{app.config['CORE_API_URL']}/jobs/{job_id}/cancel", core=True)
            flash("Scan cancellation requested.", "success")
            return redirect(url_for("job_detail", job_id=job_id))
        except ServiceError as exc:
            return render_template("error.html", message=str(exc)), 502

    @app.post("/jobs/<job_id>/delete")
    def delete_job(job_id: str) -> ResponseReturnValue:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        try:
            service_request("DELETE", f"{app.config['CORE_API_URL']}/jobs/{job_id}", core=True)
            flash("Scan and reports deleted.", "success")
            return redirect(url_for("index"))
        except ServiceError as exc:
            return render_template("error.html", message=str(exc)), 502

    @app.post("/jobs/<job_id>/assistant")
    def ask_assistant(job_id: str) -> ResponseReturnValue:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        question = (
            SUMMARY_QUESTION
            if request.form.get("mode") == "summary"
            else request.form.get("question", "").strip()
        )
        if len(question) < 3 or len(question) > 2000:
            flash("Enter a question between 3 and 2000 characters.", "error")
            return redirect(url_for("job_detail", job_id=job_id))
        try:
            job = core_json(f"/jobs/{job_id}")
            if not isinstance(job, dict):
                raise ServiceError("GVD Core returned an invalid job response")
            if not job.get("reports_available"):
                flash("The scan has no reports yet.", "error")
                return redirect(url_for("job_detail", job_id=job_id))
            normalized = normalize_job(job_id)
            response = service_request(
                "POST",
                f"{app.config['ASSISTANT_URL']}/v1/answer",
                json_body={"question": question, "findings": normalized["findings"]},
            )
            result = response_json(response, "Assistant")
            if not isinstance(result, dict):
                raise ServiceError("Assistant returned an invalid response")
            return render_template(
                "job_detail.html",
                job=job,
                findings=normalized["findings"],
                normalization_errors=normalized["errors"],
                normalization_notes=normalized["notes"],
                normalized_total=normalized["total"],
                answer=result.get("answer"),
                evidence=result.get("evidence", []),
                question=question,
                csrf_token=session["csrf_token"],
            )
        except ServiceError as exc:
            return render_template("error.html", message=str(exc)), 502

    @app.get("/jobs/<job_id>/files/<path:relative>")
    def report_file(job_id: str, relative: str) -> Response:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        if relative.startswith("/") or "\\" in relative or ".." in relative.split("/"):
            abort(404)
        encoded_path = quote(relative, safe="/")
        return stream_core_response(f"/jobs/{job_id}/reports/files/{encoded_path}")

    @app.get("/jobs/<job_id>/reports")
    def report_archive(job_id: str) -> Response:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        return stream_core_response(f"/jobs/{job_id}/reports", download_name=f"gvd-{job_id}.tar.gz")

    @app.get("/jobs/<job_id>/logs")
    def scanner_log(job_id: str) -> Response:
        if not JOB_ID_RE.fullmatch(job_id):
            abort(404)
        return stream_core_response(f"/jobs/{job_id}/logs", download_name=f"gvd-{job_id}.log")

    @app.errorhandler(ServiceError)
    def service_error(exc: ServiceError) -> ResponseReturnValue:
        return render_template("error.html", message=str(exc)), 502

    return app


if __name__ == "__main__":
    create_app().run(host="0.0.0.0", port=8080)
