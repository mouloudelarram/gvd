#!/usr/bin/env bash
# GVD ephemeral scanner: clone a git repository, run every scanner in parallel,
# deliver the reports (volume / stdout tar.gz / HTTP callback) and exit.
# The container is meant to be started with `docker run --rm` so it is destroyed afterwards.
set -uo pipefail

VERSION="1.0.0"
exec 3>&1 1>&2 # fd 3 = real stdout, reserved for the tar.gz stream; everything else goes to stderr

log() { printf '[gvd %(%H:%M:%S)T] %s\n' -1 "$*" >&2; }
die() { log "FATAL: $*"; exit "${2:-1}"; }

# name:category (categories follow the GVD architecture frames)
TOOLS_ALL=(
  gitleaks:secrets detect-secrets:secrets ggshield:secrets trufflehog:secrets
  semgrep:sast bandit:sast
  syft:sbom cyclonedx-py:sbom
  osv-scanner:sca pip-audit:sca grype:sca
  checkov:iac trivy-config:iac hadolint:iac
  scancode:license trivy:license
  git-filter-repo:remediation bfg:remediation
)

usage() {
  cat >&2 <<EOF
GVD ephemeral scanner v$VERSION

Usage:
  gvd-scan [--ref REF] [--tools a,b,c] [--stdout] <git-url>
  gvd-scan --selftest       build a vulnerable fixture repo, scan it, assert every tool & delivery mode
  gvd-scan --list-tools

Environment:
  JOB_ID            report folder name (default: timestamp)       REPORT_DIR      default /reports
  GIT_TOKEN         token for private repos                       GIT_USERNAME    default x-access-token (GitLab: oauth2)
  CALLBACK_URL      POST multipart (summary + reports.tar.gz)     CALLBACK_TOKEN  sent as "Authorization: Bearer"
  REPORT_STDOUT=1   stream reports.tar.gz on stdout (same as --stdout)
  TOOLS             comma list of tools (default: all)            MAX_PARALLEL    default nproc
  TOOL_TIMEOUT      seconds per tool (default 1800)               CLONE_TIMEOUT   default 600
  GITGUARDIAN_API_KEY  enables ggshield                           SEMGREP_CONFIG  default p/default
  BFG_BLOB_SIZE     default 10M                                   BFG_DELETE_FILES  glob of files BFG would purge
  STRICT=1          exit 4 if any tool errored                    ALLOW_LOCAL=1   accept file:// URLs (tests)
EOF
  exit "${1:-2}"
}

# ---------------------------------------------------------------- tool helpers (run in `bash -c`)
skip() { echo "$*" >"$META/$TOOL.skipped"; log "$TOOL skipped: $*"; exit 0; }
need() { local f; for f; do [[ -s $f ]] || { log "$TOOL: missing output $f"; return 1; }; done; }
# accept CODES cmd...  -> treat the listed exit codes (e.g. "findings found") as success
accept() { local codes=$1 rc; shift; "$@"; rc=$?; [[ ",$codes," == *",$rc,"* ]] && return 0; return "$rc"; }
files_named() { find "$SRC" -path "$SRC/.git" -prune -o -type f \( "$@" \) -print; }
shallowest() { files_named -name "$1" | awk -F/ '{print NF" "$0}' | sort -n | awk 'NR==1{sub(/^[0-9]+ /,""); print}'; }

t_gitleaks() {
  gitleaks git --no-banner --redact --exit-code 0 --report-format sarif --report-path "$R/gitleaks.sarif" "$SRC" &&
    need "$R/gitleaks.sarif"
}
t_detect_secrets() {
  cd "$SRC" && detect-secrets scan --all-files --exclude-files '^\.git/' >"$R/detect-secrets.json" &&
    need "$R/detect-secrets.json"
}
t_ggshield() {
  [[ -n ${GITGUARDIAN_API_KEY:-} ]] || skip "GITGUARDIAN_API_KEY not set"
  accept 0,1 ggshield secret scan repo --json "$SRC" >"$R/ggshield.json" && need "$R/ggshield.json"
}
t_trufflehog() { trufflehog git "file://$SRC" --json --no-update >"$R/trufflehog.jsonl"; }
t_semgrep() {
  accept 0,1 semgrep scan --config "${SEMGREP_CONFIG:-p/default}" --metrics=off --disable-version-check --quiet \
    --jobs "$NPROC" --timeout 60 --sarif --output "$R/semgrep.sarif" "$SRC" && need "$R/semgrep.sarif"
}
t_bandit() {
  accept 0,1 bandit -r "$SRC" -q -x "$SRC/.git" -f sarif -o "$R/bandit.sarif" && need "$R/bandit.sarif"
}
t_syft() {
  syft scan "dir:$SRC" -q -o "cyclonedx-json=$R/syft.cdx.json" -o "spdx-json=$R/syft.spdx.json" &&
    need "$R/syft.cdx.json"
}
t_cyclonedx_py() {
  local f out="$R/cyclonedx-py.cdx.json" args=(--of JSON -o "$out")
  if f=$(shallowest poetry.lock) && [[ -n $f ]]; then cyclonedx-py poetry "${args[@]}" "$(dirname "$f")"
  elif f=$(shallowest Pipfile.lock) && [[ -n $f ]]; then cyclonedx-py pipenv "${args[@]}" "$(dirname "$f")"
  elif f=$(shallowest 'requirements*.txt') && [[ -n $f ]]; then cyclonedx-py requirements "${args[@]}" "$f"
  else skip "no Python manifest (poetry.lock, Pipfile.lock, requirements*.txt)"; fi && need "$out"
}
t_osv_scanner() {
  # 128 = no package manifest found
  accept 0,1,128 osv-scanner --recursive --format sarif --output "$R/osv-scanner.sarif" "$SRC"
}
t_pip_audit() {
  local out="$R/pip-audit.json" args=() f
  local common=(--progress-spinner off -f json -o "$out")
  mapfile -t reqs < <(files_named -name 'requirements*.txt')
  for f in "${reqs[@]}"; do args+=(-r "$f"); done
  if ((${#args[@]})); then
    if accept 0,1 pip-audit "${common[@]}" --disable-pip --no-deps "${args[@]}" && need "$out"; then
      return 0
    fi
    skip "static requirements audit failed; dependency resolution is disabled"
  elif [[ -f $SRC/pyproject.toml ]]; then
    skip "pyproject dependency resolution is disabled to avoid executing repository build code"
  else
    skip "no requirements*.txt or pyproject.toml"
  fi
}
t_grype() { grype "dir:$SRC" -q -o sarif --file "$R/grype.sarif" && need "$R/grype.sarif"; }
t_checkov() {
  local d="$WORK/checkov" f
  mkdir -p "$d"
  checkov -d "$SRC" --quiet --compact --soft-fail --skip-download -o sarif --output-file-path "$d" || return
  f=$(find "$d" -name '*.sarif' | head -n1)
  [[ -n $f ]] || skip "no IaC file detected"
  mv "$f" "$R/checkov.sarif"
}
t_trivy_config() {
  trivy config --quiet --format sarif --output "$R/trivy-config.sarif" "$SRC" && need "$R/trivy-config.sarif"
}
t_hadolint() {
  mapfile -t files < <(files_named -name Dockerfile -o -name 'Dockerfile.*' -o -name '*.Dockerfile' \
    -o -name '*.dockerfile' -o -name Containerfile)
  ((${#files[@]})) || skip "no Dockerfile found"
  hadolint --no-fail -f sarif "${files[@]}" >"$R/hadolint.sarif" && need "$R/hadolint.sarif"
}
t_scancode() {
  scancode -clpi --quiet -n "$NPROC" --timeout "${SCANCODE_FILE_TIMEOUT:-120}" \
    --ignore '.git' --ignore '*/.git/*' --json-pp "$R/scancode.json" "$SRC" && need "$R/scancode.json"
}
t_trivy() {
  trivy fs --quiet --scanners vuln,secret,license --license-full --format json --output "$R/trivy.json" "$SRC" &&
    need "$R/trivy.json"
}
t_git_filter_repo() {
  local d="$WORK/filter-repo.git"
  cp -a "$MIRROR" "$d" && git -C "$d" filter-repo --analyze || return
  mkdir -p "$R/git-filter-repo" && cp -a "$(git -C "$d" rev-parse --absolute-git-dir)/filter-repo/analysis/." "$R/git-filter-repo/"
}
t_bfg() {
  # Runs on a throw-away copy: the report shows what a BFG cleanup would purge from history.
  local d="$WORK/bfg.git" o="$R/bfg" glob=${BFG_DELETE_FILES:-}
  [[ -n $glob ]] || glob='{id_rsa,id_dsa,id_ecdsa,id_ed25519,*.pem,*.key,*.p12,*.pfx,*.jks,.env}'
  cp -a "$MIRROR" "$d" && mkdir -p "$o" || return
  java -jar /opt/bfg/bfg.jar --no-blob-protection --strip-blobs-bigger-than "${BFG_BLOB_SIZE:-10M}" \
    --delete-files "$glob" "$d" >"$o/bfg-output.txt" 2>&1 || { cat "$o/bfg-output.txt"; return 1; }
  [[ ! -d $d.bfg-report ]] || cp -a "$d.bfg-report/." "$o/report/"
}

# ---------------------------------------------------------------- orchestration
count_findings() { # best-effort quick count; the SARIF normalizer (GVD step 3) does the real work
  local name=$1 f
  case $name in
    syft) f="$R/syft.cdx.json"; [[ -s $f ]] && jq '.components // [] | length' "$f" ;;
    cyclonedx-py) f="$R/cyclonedx-py.cdx.json"; [[ -s $f ]] && jq '.components // [] | length' "$f" ;;
    trufflehog) f="$R/trufflehog.jsonl"; [[ -f $f ]] && grep -c '^{' "$f" ;;
    detect-secrets) f="$R/detect-secrets.json"; [[ -s $f ]] && jq '[.results[] | length] | add // 0' "$f" ;;
    pip-audit) f="$R/pip-audit.json"; [[ -s $f ]] && jq '[.dependencies[]?.vulns[]?] | length' "$f" ;;
    trivy) f="$R/trivy.json"; [[ -s $f ]] && jq '[.Results[]? | (.Vulnerabilities // []), (.Secrets // []), (.Licenses // []) | length] | add // 0' "$f" ;;
    scancode) f="$R/scancode.json"; [[ -s $f ]] && jq '[.files[]? | select((.detected_license_expression // "") != "")] | length' "$f" ;;
    ggshield) f="$R/ggshield.json"; [[ -s $f ]] && jq '.total_incidents // ([.. | objects | select(has("incidents")) | .incidents[]?] | length)' "$f" ;;
    *) f="$R/$name.sarif"; [[ -s $f ]] && jq '[.runs[]?.results[]?] | length' "$f" ;;
  esac 2>/dev/null || echo null
}

run_tool() {
  local name=$1 category=$2 start rc status reason="" outputs findings
  start=$(date +%s)
  log "▶ $name"
  TOOL=$name timeout --kill-after=30 "$TOOL_TIMEOUT" bash -c "t_${name//-/_}" >"$R/logs/$name.log" 2>&1
  rc=$?
  if [[ -f $META/$name.skipped ]]; then status=skipped; reason=$(<"$META/$name.skipped")
  elif ((rc == 124 || rc == 137)); then status=timeout
  elif ((rc == 0)); then status=ok
  else status=error; reason=$(tail -n 5 "$R/logs/$name.log"); fi
  outputs=$(cd "$R" && find . -maxdepth 1 \( -name "$name.*" -o -name "$name" \) -printf '%P\n' | jq -R . | jq -sc .)
  findings=$(count_findings "$name" | tail -n1); [[ $findings =~ ^[0-9]+$ ]] || findings=null
  jq -n --arg n "$name" --arg c "$category" --arg s "$status" --arg r "$reason" --argjson rc "$rc" \
    --argjson d "$(($(date +%s) - start))" --argjson o "$outputs" --argjson f "$findings" \
    '{name:$n, category:$c, status:$s, exit_code:$rc, duration_s:$d, findings:$f, outputs:$o, log:("logs/"+$n+".log")} + (if $r=="" then {} else {reason:$r} end)' \
    >"$META/$name.json"
  log "■ $name: $status (rc=$rc, findings=$findings, $(($(date +%s) - start))s)"
}

validate_url() {
  [[ $1 =~ ^https://[A-Za-z0-9.-]+(:[0-9]+)?/[A-Za-z0-9._~/-]+$ ]] && return 0
  [[ ${ALLOW_LOCAL:-0} == 1 && $1 =~ ^file:///[A-Za-z0-9._/-]+$ ]] && return 0
  return 1
}

deliver() {
  local tgz="$WORK/reports.tar.gz" rc=0 auth=()
  tar -czf "$tgz" -C "$R" . || die "cannot package reports" 3
  if [[ ${REPORT_STDOUT:-0} == 1 ]]; then cat "$tgz" >&3 || rc=3; log "reports streamed to stdout"; fi
  if [[ -n ${CALLBACK_URL:-} ]]; then
    [[ -z ${CALLBACK_TOKEN:-} ]] || auth=(-H "Authorization: Bearer $CALLBACK_TOKEN")
    if curl -fsS --retry 5 --retry-all-errors --retry-delay 3 --max-time 600 "${auth[@]}" \
      -H "X-GVD-Job-Id: $JOB_ID" -F "job_id=$JOB_ID" \
      -F "summary=@$R/summary.json;type=application/json" \
      -F "reports=@$tgz;type=application/gzip;filename=$JOB_ID.tar.gz" \
      "$CALLBACK_URL" -o /dev/null; then log "reports POSTed to callback"
    else log "callback delivery FAILED"; rc=3; fi
  fi
  log "reports available in $R"
  return "$rc"
}

scan() {
  local url="" ref="${GIT_REF:-}" tools_csv="${TOOLS:-}"
  while (($#)); do
    case $1 in
      --ref) ref=${2:-}; shift 2 ;;
      --tools) tools_csv=${2:-}; shift 2 ;;
      --stdout) REPORT_STDOUT=1; shift ;;
      -h | --help) usage 0 ;;
      -*) log "unknown option $1"; usage ;;
      *) url=$1; shift ;;
    esac
  done
  [[ -n $url ]] || usage
  validate_url "$url" || die "invalid repository URL (https://host/path only): $url" 2
  [[ -z $ref || $ref =~ ^[A-Za-z0-9._/-]+$ ]] || die "invalid ref: $ref" 2
  [[ $ref != -* ]] || die "invalid ref: $ref" 2

  JOB_ID=${JOB_ID:-$(date -u +%Y%m%dT%H%M%SZ)-$RANDOM}
  [[ $JOB_ID =~ ^[A-Za-z0-9._-]+$ ]] || die "invalid JOB_ID" 2
  [[ -w ${HOME:-/nonexistent} ]] || export HOME=$(mktemp -d)
  export NPROC=$(nproc) TOOL_TIMEOUT=${TOOL_TIMEOUT:-1800}
  export WORK=$(mktemp -d "${WORK_DIR:-/work}/job.XXXXXX") || die "cannot create work dir"
  export R="${REPORT_DIR:-/reports}/$JOB_ID" META="$WORK/meta" SRC="$WORK/src" MIRROR="$WORK/mirror.git"
  export SCANCODE_TEMP=${SCANCODE_TEMP:-$WORK/scancode-tmp}
  trap 'rm -rf "$WORK"' EXIT
  trap 'log "interrupted"; kill $(jobs -p) 2>/dev/null; exit 143' TERM INT
  mkdir -p "$R/logs" "$META" "$SCANCODE_TEMP" || die "cannot write to $R"

  # Select tools
  local -a selected=()
  local entry t
  for entry in "${TOOLS_ALL[@]}"; do
    t=${entry%%:*}
    [[ -z $tools_csv || ",$tools_csv," == *",$t,"* ]] && selected+=("$entry")
  done
  ((${#selected[@]})) || die "no tool selected (see --list-tools)" 2

  local started=$(date -u +%FT%TZ) t0=$(date +%s)
  log "job $JOB_ID: cloning $url ${ref:+(ref $ref)}"
  local -a auth=()
  if [[ -n ${GIT_TOKEN:-} ]]; then
    auth=(-c "http.extraHeader=Authorization: Basic $(printf '%s:%s' "${GIT_USERNAME:-x-access-token}" "$GIT_TOKEN" | base64 -w0)")
  fi
  GIT_TERMINAL_PROMPT=0 timeout "${CLONE_TIMEOUT:-600}" git "${auth[@]}" clone --bare --quiet -- "$url" "$MIRROR" ||
    die "clone failed"
  git clone --quiet -- "$MIRROR" "$SRC" || die "local checkout failed"
  if [[ -n $ref ]]; then git -C "$SRC" checkout --quiet "$ref" -- 2>/dev/null || git -C "$SRC" checkout --quiet "$ref" || die "ref not found: $ref"; fi
  local commit=$(git -C "$SRC" rev-parse HEAD)
  log "cloned $commit ($(du -sh "$MIRROR" | cut -f1)), running ${#selected[@]} tools, max ${MAX_PARALLEL:-$NPROC} in parallel"

  export -f log skip need accept files_named shallowest $(compgen -A function t_)
  local max=${MAX_PARALLEL:-$NPROC}
  for entry in "${selected[@]}"; do
    while (($(jobs -rp | wc -l) >= max)); do wait -n; done
    run_tool "${entry%%:*}" "${entry#*:}" &
  done
  wait

  local files=()
  for entry in "${selected[@]}"; do files+=("$META/${entry%%:*}.json"); done
  jq -s --arg v "$VERSION" --arg job "$JOB_ID" --arg url "$url" --arg ref "$ref" --arg commit "$commit" \
    --arg started "$started" --arg finished "$(date -u +%FT%TZ)" --argjson d "$(($(date +%s) - t0))" \
    '{scanner_version:$v, job_id:$job, repository:{url:$url, ref:$ref, commit:$commit},
      started_at:$started, finished_at:$finished, duration_s:$d,
      totals:(group_by(.status) | map({key:.[0].status, value:length}) | from_entries),
      tools:.}' "${files[@]}" >"$R/summary.json" || die "cannot build summary"
  log "summary: $(jq -c .totals "$R/summary.json")"

  deliver || exit 3
  if [[ ${STRICT:-0} == 1 ]] && jq -e '.tools | any(.status == "error" or .status == "timeout")' "$R/summary.json" >/dev/null; then
    exit 4
  fi
  exit 0
}

# ---------------------------------------------------------------- self-test
rand() { python3 -c 'import secrets,sys; print("".join(secrets.choice(sys.argv[1]) for _ in range(int(sys.argv[2]))))' "$1" "$2"; }

selftest() {
  local st=/tmp/gvd-selftest port=8765 fx pass=0 fail=0
  rm -rf "$st"; mkdir -p "$st/fixture" "$st/reports"; fx=$st/fixture
  log "selftest: building vulnerable fixture repository"
  local A=ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789
  cat >"$fx/app.py" <<'EOF'
# SPDX-License-Identifier: GPL-3.0-only
import hashlib, pickle, subprocess, yaml

PASSWORD = "SuperSecretPassw0rd!"

def run(cmd):
    return subprocess.call(cmd, shell=True)

def load(data):
    return pickle.loads(data)

def cfg(text):
    return yaml.load(text)

def digest(value):
    return hashlib.md5(value.encode()).hexdigest()

def calc(expr):
    return eval(expr)
EOF
  printf 'django==2.2.0\nrequests==2.19.0\npyyaml==5.3\n' >"$fx/requirements.txt"
  printf 'GITHUB_TOKEN=ghp_%s\nAWS_ACCESS_KEY_ID=AKIA%s\nAWS_SECRET_ACCESS_KEY=%s\n' \
    "$(rand "$A" 36)" "$(rand ABCDEFGHIJKLMNOPQRSTUVWXYZ234567 16)" "$(rand "$A" 40)" >"$fx/config.env"
  cat >"$fx/Dockerfile" <<'EOF'
FROM ubuntu:latest
RUN apt-get update && apt-get install -y curl
ADD http://example.com/app.tar.gz /opt/
USER root
CMD python app.py
EOF
  cat >"$fx/main.tf" <<'EOF'
resource "aws_s3_bucket" "data" {
  bucket = "gvd-selftest-public"
  acl    = "public-read"
}

resource "aws_security_group" "open" {
  name = "open"
  ingress {
    from_port   = 22
    to_port     = 22
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}
EOF
  cat >"$fx/LICENSE" <<'EOF'
MIT License

Copyright (c) 2026 GVD selftest

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
EOF
  # History-only secrets / big blob: committed then deleted (for gitleaks, trufflehog, BFG, filter-repo)
  python3 - "$fx" <<'EOF'
import base64, os, sys
d = sys.argv[1]
body = base64.encodebytes(os.urandom(900)).decode()
open(f"{d}/id_rsa", "w").write(f"-----BEGIN RSA PRIVATE KEY-----\n{body}-----END RSA PRIVATE KEY-----\n")
open(f"{d}/big.bin", "wb").write(os.urandom(300 * 1024))
EOF
  local g=(git -C "$fx" -c user.name=gvd -c user.email=gvd@selftest.local -c commit.gpgsign=false)
  "${g[@]}" init -q -b main && "${g[@]}" add -A && "${g[@]}" commit -qm "initial import" &&
    "${g[@]}" rm -q id_rsa big.bin && "${g[@]}" commit -qm "remove key and blob" || die "fixture creation failed"

  log "selftest: starting callback receiver on 127.0.0.1:$port"
  python3 - "$port" "$st" <<'EOF' &
import http.server, sys
port, out = int(sys.argv[1]), sys.argv[2]
class H(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        open(f"{out}/callback.body", "wb").write(body)
        open(f"{out}/callback.headers", "w").write(str(self.headers))
        self.send_response(200); self.end_headers(); self.wfile.write(b"ok")
    def log_message(self, *a): pass
http.server.HTTPServer(("127.0.0.1", port), H).handle_request()
EOF
  local srv=$!
  sleep 1

  log "selftest: scanning fixture (all delivery modes enabled)"
  JOB_ID=selftest REPORT_DIR="$st/reports" ALLOW_LOCAL=1 REPORT_STDOUT=1 BFG_BLOB_SIZE=100K \
    CALLBACK_URL="http://127.0.0.1:$port/" CALLBACK_TOKEN=selftest-token \
    "$0" "file://$fx" >"$st/stdout.tar.gz"
  local scan_rc=$?
  kill "$srv" 2>/dev/null
  local R="$st/reports/selftest" S="$st/reports/selftest/summary.json"

  check() { local d=$1; shift; if "$@" >/dev/null 2>&1; then log "  PASS  $d"; pass=$((pass + 1)); else log "  FAIL  $d"; fail=$((fail + 1)); fi; }
  status_is() { jq -e --arg n "$1" --arg s "$2" '.tools[] | select(.name==$n) | .status == $s' "$S"; }
  findings_gt0() { jq -e --arg n "$1" '.tools[] | select(.name==$n) | (.findings // 0) > 0' "$S"; }

  local audit_test="$st/pip-audit-static" audit_calls="$st/pip-audit.calls" audit_rc
  mkdir -p "$audit_test/bin" "$audit_test/src" "$audit_test/report" "$audit_test/meta"
  printf 'Django\n' >"$audit_test/src/requirements.txt"
  cat >"$audit_test/bin/pip-audit" <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >>"$PIP_AUDIT_CALLS"
exit 2
EOF
  chmod +x "$audit_test/bin/pip-audit"
  export -f log skip need accept files_named shallowest t_pip_audit
  PIP_AUDIT_CALLS="$audit_calls" SRC="$audit_test/src" R="$audit_test/report" META="$audit_test/meta" \
    TOOL=pip-audit PATH="$audit_test/bin:$PATH" bash -c 't_pip_audit'
  audit_rc=$?
  check "pip-audit does not resolve dependencies after static audit fails" test "$audit_rc" -eq 0
  check "pip-audit is invoked only once after static audit failure" test "$(wc -l <"$audit_calls")" -eq 1
  check "pip-audit marks unsafe fallback as skipped" \
    grep -Fxq "static requirements audit failed; dependency resolution is disabled" "$audit_test/meta/pip-audit.skipped"

  log "selftest: assertions"
  check "scan exit code is 0 (got $scan_rc)" test "$scan_rc" -eq 0
  check "summary.json is valid JSON" jq -e '.tools | length == 18' "$S"
  check "summary records the commit" jq -e '.repository.commit | test("^[0-9a-f]{40}$")' "$S"
  local entry t expected
  for entry in "${TOOLS_ALL[@]}"; do
    t=${entry%%:*}; expected=ok
    [[ $t == ggshield && -z ${GITGUARDIAN_API_KEY:-} ]] && expected=skipped
    check "$t status = $expected" status_is "$t" "$expected"
  done
  for t in gitleaks detect-secrets trufflehog semgrep bandit osv-scanner pip-audit grype checkov trivy-config hadolint trivy scancode; do
    check "$t reports findings on the fixture" findings_gt0 "$t"
  done
  [[ -n ${GITGUARDIAN_API_KEY:-} ]] && check "ggshield reports findings" findings_gt0 ggshield
  check "syft SBOM has components" findings_gt0 syft
  check "cyclonedx-py SBOM has components" findings_gt0 cyclonedx-py
  check "SARIF files are SARIF 2.1.0" bash -c "for f in '$R'/*.sarif; do jq -e '.version==\"2.1.0\"' \"\$f\" || exit 1; done"
  check "gitleaks finds the deleted private key in history" grep -q 'private-key' "$R/gitleaks.sarif"
  check "git-filter-repo analysis produced" test -s "$R/git-filter-repo/path-all-sizes.txt"
  check "bfg would purge big.bin and id_rsa" bash -c "grep -rq big.bin '$R/bfg' && grep -rq id_rsa '$R/bfg'"
  check "gitleaks report is redacted" bash -c "! grep -q 'ghp_[A-Za-z0-9]\{36\}' '$R/gitleaks.sarif'"
  check "delivery: stdout tar.gz contains summary.json" bash -c "tar -tzf '$st/stdout.tar.gz' | grep -q 'summary.json'"
  check "delivery: callback received reports + summary" bash -c "grep -aq 'name=\"reports\"' '$st/callback.body' && grep -aq 'name=\"summary\"' '$st/callback.body'"
  check "delivery: callback got bearer token + job id" bash -c "grep -qi 'Bearer selftest-token' '$st/callback.headers' && grep -qi 'X-GVD-Job-Id: selftest' '$st/callback.headers'"
  check "workdir cleaned after scan" bash -c "! ls -d ${WORK_DIR:-/work}/job.* 2>/dev/null | grep -q ."
  check "rejects non-https URL" bash -c "! '$0' 'ssh://evil/x' 2>/dev/null"
  check "rejects option injection in URL" bash -c "! '$0' -- '--upload-pack=touch /tmp/pwn' 2>/dev/null"

  log "selftest: $pass passed, $fail failed"
  ((fail == 0)) || { log "summary:"; jq . "$S" >&2; exit 1; }
}

case ${1:-} in
  --selftest) selftest ;;
  --list-tools) printf '%s\n' "${TOOLS_ALL[@]}" | tr ':' '\t' >&3 ;;
  --version) echo "$VERSION" >&3 ;;
  "" | -h | --help) usage 0 ;;
  *) scan "$@" ;;
esac
