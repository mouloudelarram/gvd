# GVD – ephemeral scanner container (task 1)

One image, one script. Takes a Git URL, clones it (full history), runs **18 scanners in parallel**,
sends the reports back and exits. Use `--rm` so Docker destroys the container afterwards.

| Category | Tools |
|---|---|
| Secrets | gitleaks, detect-secrets, ggshield*, trufflehog |
| SAST | semgrep, bandit |
| SBOM | syft, cyclonedx-py |
| SCA | osv-scanner, pip-audit, grype |
| IaC / Docker | checkov, trivy config, hadolint |
| Licences | scancode-toolkit, trivy |
| Remediation | git-filter-repo (`--analyze`), BFG (runs on a throw-away copy) |

\* ggshield runs only when `GITGUARDIAN_API_KEY` is set. The status is `skipped` otherwise.
pip-audit only checks `requirements*.txt` in static mode; it does not resolve `pyproject.toml` or fall back to pip,
so repository build code is never executed for dependency resolution. If static mode fails, its status is `skipped`.

## Build

```bash
docker build -t gvd-scanner .
```

## Run (3 delivery modes, can be combined)

```bash
# 1. Stream a tar.gz on stdout (no volume, no permission issues)
docker run --rm gvd-scanner --stdout https://github.com/org/repo > reports.tar.gz

# 2. Shared volume -> ./reports/<JOB_ID>/
docker run --rm -e JOB_ID=42 -v "$PWD/reports:/reports" gvd-scanner https://github.com/org/repo

# 3. HTTP callback to GVD Core (multipart: job_id, summary, reports)
docker run --rm -e JOB_ID=42 -e CALLBACK_URL=http://gvd-core:8000/jobs/42/reports \
  -e CALLBACK_TOKEN=... gvd-scanner https://github.com/org/repo
```

Options: `--ref <branch|tag|sha>`, `--tools gitleaks,semgrep`. For all environment variables, see `--help`
(`GIT_TOKEN`, `TOOL_TIMEOUT`, `MAX_PARALLEL`, `STRICT`, ...). To list the tools, run `--list-tools`.

Hardened run (recommended for GVD Core):
```bash
docker run --rm --init --cap-drop ALL --security-opt no-new-privileges \
  --pids-limit 1024 --memory 6g --cpus 4 gvd-scanner --stdout <url>
```

**Output**: `summary.json` (status, exit code, duration and findings for each tool), `*.sarif` (gitleaks,
semgrep, bandit, osv-scanner, grype, checkov, trivy-config, hadolint), JSON reports (detect-secrets, ggshield,
trufflehog, pip-audit, scancode, trivy), SBOMs (`syft.cdx.json`, `syft.spdx.json`, `cyclonedx-py.cdx.json`),
`git-filter-repo/`, `bfg/` and `logs/<tool>.log`.

**Exit codes**: `0` = done (even when it finds issues), `1` = clone failed, `2` = bad input, `3` = delivery failed,
`4` = a tool failed and `STRICT=1`.

## Test everything

The self-test is built into the image. It creates a deliberately vulnerable Git repository with leaked
tokens, a private key and a large blob in history, vulnerable dependencies, an insecure Dockerfile and Terraform,
and an MIT licence. It scans the repository with **all delivery modes on**, including a local callback server, and
asserts the following:
- every tool's status and that it found something,
- pip-audit does not retry through dependency resolution if static analysis fails,
- the SARIF version, that gitleaks redacts secrets, and the BFG and filter-repo reports,
- the stdout tar, the callback payload and headers, and that the work directory is cleaned,
- that URLs are validated (rejects non-HTTPS URLs and option injection).

```bash
docker build --target test .           # fails the build if any assertion fails
docker run --rm gvd-scanner --selftest # same thing on an already-built image
```

**No Docker on your machine?** Run the same command on any of these:
- **GitHub Codespaces** or **Gitpod**: Docker is preinstalled. Open the repository and run `docker build --target test .`
- **Play with Docker** (labs.play-with-docker.com): upload the 2 files and run the command.
- **CI**: GitLab job `image: docker:27` + `services: [docker:27-dind]` + `script: docker build --target test .`
  (GitHub Actions: `runs-on: ubuntu-latest`, `run: docker build --target test .`).
