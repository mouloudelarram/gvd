# GVD — repository security scanner

GVD is a service-based application for scanning Git repositories and reviewing normalized findings.

```text
Browser ──► Nginx ──► Flask HMI ──► FastAPI GVD Core ──► PostgreSQL
                           │                 │                 ▲
                           ├── SARIF Normalizer                │
                           └── Ollama Assistant ──► Ollama     │
                                             └──► Redis queue ─┘
                                                   │
                                      ephemeral hardened scanner
```

The scanner image is built from `../ephemeral container for gvd`. GVD Core starts one disposable,
resource-limited scanner container per job. The Flask HMI keeps the Core API token server-side and requires
HTTP Basic authentication. The Compose stack uses local Ollama and keyword-based retrieval over normalized
findings; it does not configure a hosted model provider.

## Features

- Independently runnable and testable Flask HMI, FastAPI SARIF normalizer, FastAPI Ollama assistant, and GVD Core.
- PostgreSQL-backed job and tool-result persistence and a durable Redis FIFO for scan jobs in the Compose stack.
- Nginx routes the browser HMI and authenticated Core API without exposing internal service ports.
- The HMI creates, lists, monitors, cancels and deletes scans; displays tool results and normalized findings; and
  provides report downloads and evidence-grounded questions for the local assistant.
- Job API: create, list (pagination, status filter), detail with per-tool results, cancel, delete.
- Queue with a concurrency limit (`GVD_MAX_CONCURRENT_SCANS`), back-pressure (`429` when `GVD_MAX_QUEUED_JOBS` is
  reached), a global job timeout and an exit-code → error mapping for every scanner/docker exit code.
- Scanner containers are always run with `--rm --init --cap-drop ALL --security-opt no-new-privileges`, plus pid,
  memory and CPU limits. Cancellation and timeout use `docker rm -f`, which really stops the container.
- Two delivery modes, both supported by the scanner:
  - `stdout` (default): GVD Core reads `reports.tar.gz` from the container's stdout. No networking is needed.
  - `callback`: the scanner POSTs `job_id`, `summary` and `reports` to `/api/v1/jobs/{id}/reports` with a
    **random per-job token**. Only its SHA-256 is stored, and the token is revoked when the job ends.
- Secrets never appear in the command line. `GIT_TOKEN` and `CALLBACK_TOKEN` are passed to the docker CLI through its
  environment (`-e NAME`). Git tokens are kept in memory only and are never written to the database.
- Reports are extracted safely. Only regular files and directories are accepted. Absolute paths, `..`, symlinks,
  hard links and devices are rejected. Limits apply to the compressed size, the extracted size and the number of
  entries. Extraction goes to a temporary directory followed by an atomic rename.
- `summary.json` is validated (its `job_id` must match) and normalised into a `tool_results` table, with status
  totals, the commit SHA and a findings total. SBOM component counts are excluded from the findings total.
- SARIF is normalized on demand by a separate service. Normalized findings are rendered by the HMI from retained
  scanner reports; they are not currently stored as database rows.
- Restart recovery: jobs left running by a crashed process are marked `failed` and their containers are removed.
  Queued jobs are re-queued, except jobs whose git token was lost, which are failed explicitly.
- Every status change is a conditional SQL update. A cancel, a callback and a timeout can never overwrite a
  terminal state.

## API

All `/api/v1` endpoints require `Authorization: Bearer $GVD_API_TOKEN`, except the scanner callback, which uses the
per-job token. OpenAPI docs are served at `/docs`.

| Method | Path | Description |
|---|---|---|
| GET | `/healthz` | liveness (no auth) |
| POST | `/api/v1/jobs` | `{"repo_url", "ref"?, "tools"?, "git_token"?, "git_username"?}` → `202` + job |
| GET | `/api/v1/jobs?status=&limit=&offset=` | paginated list, newest first |
| GET | `/api/v1/jobs/{id}` | job + `tool_results` |
| POST | `/api/v1/jobs/{id}/cancel` | cancel a queued or running job (`409` if finished) |
| DELETE | `/api/v1/jobs/{id}` | delete a finished job and its files (`409` if active) |
| GET | `/api/v1/jobs/{id}/summary` | the scanner's `summary.json` |
| GET | `/api/v1/jobs/{id}/reports` | full `reports.tar.gz` |
| GET | `/api/v1/jobs/{id}/reports/files` | list of report files |
| GET | `/api/v1/jobs/{id}/reports/files/{path}` | a single report (SARIF, JSON, SBOM, log…) |
| GET | `/api/v1/jobs/{id}/logs` | scanner stderr log |
| POST | `/api/v1/jobs/{id}/reports` | **scanner callback** (multipart, per-job bearer token) |

Statuses: `queued → running → completed | failed | cancelled | timeout`. `completed` means reports were received.
A tool that found issues is still a success. `error` explains every other outcome. For example, exit `1` means the
clone failed and `125` means docker could not start the container.

```bash
TOKEN=change-me-to-a-long-random-value
curl -s -X POST localhost:8000/api/v1/jobs -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
     -d '{"repo_url":"https://github.com/org/repo","ref":"main","tools":["gitleaks","semgrep"]}'
curl -s localhost:8000/api/v1/jobs/<id> -H "Authorization: Bearer $TOKEN"
curl -s localhost:8000/api/v1/jobs/<id>/reports/files/gitleaks.sarif -H "Authorization: Bearer $TOKEN"
```

## Configuration (environment)

| Variable | Default | Description |
|---|---|---|
| `GVD_API_TOKEN` | — (required) | API bearer token, ≥ 16 chars |
| `GVD_ALLOW_UNAUTHENTICATED` | `0` | `1` disables API auth (local use only) |
| `GVD_DATA_DIR` | `data` | SQLite DB (local fallback) + reports (`jobs/<id>/…`) |
| `GVD_DATABASE_URL` | unset | PostgreSQL connection URL; Compose sets this for production |
| `GVD_REDIS_URL` | unset | Redis connection URL; Compose sets this for the durable scan queue |
| `GVD_HOST` / `GVD_PORT` / `GVD_LOG_LEVEL` | `0.0.0.0` / `8000` / `info` | HTTP server |
| `GVD_SCANNER_IMAGE` | `gvd-scanner:latest` | scanner image (task 1) |
| `GVD_DOCKER_CMD` | `docker` | docker CLI command |
| `GVD_DOCKER_NETWORK` | — | network for scanner containers (needed for callback) |
| `GVD_CONTAINER_MEMORY` / `_CPUS` / `_PIDS_LIMIT` | `6g` / `4` / `1024` | container limits |
| `GVD_TOOL_TIMEOUT` / `GVD_MAX_PARALLEL_TOOLS` | scanner defaults | forwarded as `TOOL_TIMEOUT` / `MAX_PARALLEL` |
| `GVD_DELIVERY` | `stdout` | `stdout` or `callback` |
| `GVD_CALLBACK_BASE_URL` | — | URL of GVD Core as seen from the scanner, e.g. `http://gvd-core:8000` |
| `GVD_CALLBACK_GRACE_SECONDS` | `60` | wait for a late callback after a clean exit |
| `GVD_MAX_CONCURRENT_SCANS` | `2` | parallel scanner containers |
| `GVD_MAX_QUEUED_JOBS` | `1000` | queued jobs before `429` |
| `GVD_JOB_TIMEOUT` | `7200` | seconds before a scan is killed (`timeout`) |
| `GVD_MAX_REPORT_BYTES` / `GVD_MAX_EXTRACTED_BYTES` / `GVD_MAX_REPORT_FILES` | 1 GiB / 5 GiB / 20000 | report limits |
| `GVD_ALLOWED_GIT_HOSTS` | — (all) | comma-separated allowlist, e.g. `github.com,gitlab.example.com` |
| `GVD_HMI_SECRET_KEY` | — (required by HMI) | Flask session signing key |
| `GVD_HMI_USERNAME` / `GVD_HMI_PASSWORD` | — (required by HMI) | Basic-auth credentials for the browser UI |
| `GVD_OLLAMA_URL` / `GVD_OLLAMA_MODEL` | `http://ollama:11434` / `llama3.2:3b` | Local Ollama endpoint and chat model |
| `GVD_COOKIE_SECURE` | `0` | Set to `1` when the HMI is served over HTTPS |

`GITGUARDIAN_API_KEY`, `SEMGREP_CONFIG`, `BFG_BLOB_SIZE`, `BFG_DELETE_FILES`, `CLONE_TIMEOUT` and
`SCANCODE_FILE_TIMEOUT` are forwarded to the scanner when they are set in GVD Core's environment.

## Run the full stack

The Compose deployment targets a Linux Docker host with Docker Engine and access to `/var/run/docker.sock`.
On Windows, use a Linux/WSL2 Docker Engine that exposes the socket to the environment running Compose.

1. Copy `.env.example` to `.env`. Replace all sample secrets with unique random values. Set `DOCKER_GID` to the
   group ID that can access `/var/run/docker.sock` (`stat -c %g /var/run/docker.sock` on Linux).
2. Build the disposable scanner image, then start the services:

   ```sh
   docker compose --profile build build scanner-image
   docker compose up -d --build
   ```

3. Compose downloads the configured local Ollama model on first startup; this may take several minutes and several
   gigabytes of disk space. Open `http://localhost:8080` and sign in with `GVD_HMI_USERNAME` and
   `GVD_HMI_PASSWORD`.

PostgreSQL and Redis are private to the Compose network. Only Nginx publishes a host port, bound to loopback by
default. Set `GVD_HTTP_PORT` to change it. For a remotely accessible deployment, terminate TLS at a trusted reverse
proxy, set `GVD_COOKIE_SECURE=1`, and do not expose the HTTP listener directly.

Run one GVD Core replica: its scanner runner and transient private-repository credentials are owned by that process.
Redis preserves queued public-repository jobs across restarts, but it does not make the current in-process scanner
worker safe to scale horizontally. A queued job with a private Git token is failed explicitly if Core restarts.

Local Core development can omit `GVD_DATABASE_URL` and `GVD_REDIS_URL`; it then uses SQLite and an in-process queue.
This fallback is for development and tests, not multi-instance deployment.

> **Security note:** mounting `/var/run/docker.sock` gives GVD Core root-equivalent access to the host. Restrict
> access to the UI and API, use a repository host allowlist, keep secrets out of source control, and consider a
> socket proxy or rootless Docker daemon. Do not use the example credentials as-is.

## Tests

```bash
uv sync --extra hmi --extra assistant
uv run python -m pytest        # Core/API, runner, normalizer, assistant and Flask HMI tests
uv run ruff check . && uv run ruff format --check .
uv run mypy --strict src
docker build --target test .   # same checks inside the Core image
```

The tests replace the docker CLI with `tests/fake_docker.py`. It parses the exact `docker run` command line that GVD
Core builds and behaves like the scanner: it produces a `summary.json`, streams the tar on stdout or POSTs the
multipart callback, and can sleep until it is killed or exit with a given code. This covers the command line, the
secrets in the environment, both delivery modes, timeout and cancel through `docker rm -f`, and a full HTTP round trip
against a real uvicorn server. SARIF parsing, Ollama requests, and HMI-to-service calls have isolated tests using
fixtures and HTTP mocks; running the full Compose stack additionally requires Docker and the local Ollama model.
