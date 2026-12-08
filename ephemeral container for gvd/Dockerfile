# syntax=docker/dockerfile:1.7
# GVD ephemeral scanner image
#   build : docker build -t gvd-scanner .
#   test  : docker build --target test .        (builds a vulnerable repo, scans it, asserts everything)
#   run   : docker run --rm gvd-scanner --stdout https://github.com/org/repo > reports.tar.gz
FROM python:3.11-slim-bookworm AS runtime

ARG TARGETARCH=amd64
ARG GITLEAKS_VERSION=8.21.2
ARG TRUFFLEHOG_VERSION=3.88.0
ARG SYFT_VERSION=1.18.1
ARG GRYPE_VERSION=0.86.1
ARG TRIVY_VERSION=0.58.1
ARG OSV_SCANNER_VERSION=1.9.2
ARG HADOLINT_VERSION=2.12.0
ARG BFG_VERSION=1.14.0

ENV PYTHONDONTWRITEBYTECODE=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    UV_TOOL_DIR=/opt/tools UV_TOOL_BIN_DIR=/usr/local/bin UV_PYTHON=/usr/local/bin/python3 \
    UV_PYTHON_DOWNLOADS=never UV_NO_CACHE=1 \
    TRIVY_CACHE_DIR=/opt/cache/trivy GRYPE_DB_CACHE_DIR=/opt/cache/grype \
    GRYPE_CHECK_FOR_APP_UPDATE=false SYFT_CHECK_FOR_APP_UPDATE=false \
    SEMGREP_SEND_METRICS=off SEMGREP_ENABLE_VERSION_CHECK=0 \
    HOME=/home/gvd

RUN mkdir -p /usr/share/man/man1 \
 && apt-get update \
 && apt-get install -y --no-install-recommends \
      git curl ca-certificates jq tini default-jre-headless \
      libgomp1 libpopt0 libxml2 libxslt1.1 bzip2 xz-utils file \
 && rm -rf /var/lib/apt/lists/* \
 && git config --system --add safe.directory '*'

# Go / Haskell / Java single binaries
RUN set -eux; \
    case "$TARGETARCH" in \
      amd64) A=amd64; GL=x64;   TV=64bit; HL=x86_64 ;; \
      arm64) A=arm64; GL=arm64; TV=ARM64; HL=arm64 ;; \
      *) echo "unsupported arch $TARGETARCH"; exit 1 ;; \
    esac; \
    gh=https://github.com; \
    curl -fsSL "$gh/gitleaks/gitleaks/releases/download/v${GITLEAKS_VERSION}/gitleaks_${GITLEAKS_VERSION}_linux_${GL}.tar.gz" | tar -xz -C /usr/local/bin gitleaks; \
    curl -fsSL "$gh/trufflesecurity/trufflehog/releases/download/v${TRUFFLEHOG_VERSION}/trufflehog_${TRUFFLEHOG_VERSION}_linux_${A}.tar.gz" | tar -xz -C /usr/local/bin trufflehog; \
    curl -fsSL "$gh/anchore/syft/releases/download/v${SYFT_VERSION}/syft_${SYFT_VERSION}_linux_${A}.tar.gz" | tar -xz -C /usr/local/bin syft; \
    curl -fsSL "$gh/anchore/grype/releases/download/v${GRYPE_VERSION}/grype_${GRYPE_VERSION}_linux_${A}.tar.gz" | tar -xz -C /usr/local/bin grype; \
    curl -fsSL "$gh/aquasecurity/trivy/releases/download/v${TRIVY_VERSION}/trivy_${TRIVY_VERSION}_Linux-${TV}.tar.gz" | tar -xz -C /usr/local/bin trivy; \
    curl -fsSL -o /usr/local/bin/osv-scanner "$gh/google/osv-scanner/releases/download/v${OSV_SCANNER_VERSION}/osv-scanner_linux_${A}"; \
    curl -fsSL -o /usr/local/bin/hadolint "$gh/hadolint/hadolint/releases/download/v${HADOLINT_VERSION}/hadolint-Linux-${HL}"; \
    mkdir -p /opt/bfg; \
    curl -fsSL -o /opt/bfg/bfg.jar "https://repo1.maven.org/maven2/com/madgag/bfg/${BFG_VERSION}/bfg-${BFG_VERSION}.jar"; \
    chmod 755 /usr/local/bin/gitleaks /usr/local/bin/trufflehog /usr/local/bin/syft /usr/local/bin/grype \
              /usr/local/bin/trivy /usr/local/bin/osv-scanner /usr/local/bin/hadolint

# Python tools, each in its own isolated venv (avoids dependency conflicts between semgrep/checkov/scancode...)
RUN set -eux; \
    pip install "uv>=0.5,<1"; \
    for t in "semgrep>=1.90,<2" "bandit[sarif]>=1.7.8,<2" "detect-secrets>=1.5,<2" "ggshield>=1.30,<2" \
             "pip-audit>=2.7,<3" "cyclonedx-bom>=4,<8" "checkov>=3.2,<4" "scancode-toolkit>=32.2,<33" \
             "git-filter-repo>=2.38"; do \
      uv tool install "$t"; \
    done

# Warm up vulnerability DBs / license index so each ephemeral run starts fast
RUN set -eux; \
    mkdir -p /opt/cache/trivy /opt/cache/grype /tmp/empty; \
    trivy image --download-db-only --no-progress; \
    trivy config --quiet /tmp/empty || true; \
    grype db update; \
    scancode-reindex-licenses || true; \
    chmod -R a+rwX /opt/cache; chmod -R a+rX /opt/tools; rm -rf /tmp/empty

RUN useradd -m -u 10001 -s /bin/bash gvd \
 && mkdir -p /reports /work && chmod 1777 /reports /work
COPY scan.sh /usr/local/bin/gvd-scan
RUN sed -i 's/\r$//' /usr/local/bin/gvd-scan && chmod 755 /usr/local/bin/gvd-scan

USER gvd
WORKDIR /work
LABEL org.opencontainers.image.title="gvd-scanner" \
      org.opencontainers.image.description="GVD ephemeral repository scanner (secrets, SAST, SBOM, SCA, IaC, licences, remediation)"
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/gvd-scan"]
CMD ["--help"]

# `docker build --target test .` -> full end-to-end self-test (fails the build on any regression)
FROM runtime AS test
RUN gvd-scan --selftest

FROM runtime
