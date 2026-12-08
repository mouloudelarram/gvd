# syntax=docker/dockerfile:1.7
# GVD Core image
#   build : docker build -t gvd-core .
#   test  : docker build --target test .      (lint + type check + full test suite)
FROM docker:27-cli AS dockercli

FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.19 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_PYTHON=/usr/local/bin/python3 \
    UV_PROJECT_ENVIRONMENT=/opt/venv
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM build AS test
COPY tests ./tests
RUN uv sync --frozen --no-editable --extra hmi --extra assistant \
 && uv run --no-sync ruff check . \
 && uv run --no-sync ruff format --check . \
 && uv run --no-sync mypy --strict src \
 && uv run --no-sync pytest -W error

FROM python:3.12-slim-bookworm AS runtime
# Static docker CLI: GVD Core drives the host daemon through the mounted /var/run/docker.sock.
COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker
COPY --from=build /opt/venv /opt/venv
RUN useradd -m -u 10002 -s /usr/sbin/nologin gvdcore \
 && mkdir -p /data && chown gvdcore:gvdcore /data
ENV PATH=/opt/venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    GVD_DATA_DIR=/data GVD_HOST=0.0.0.0 GVD_PORT=8000
USER gvdcore
WORKDIR /data
VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=4)"]
LABEL org.opencontainers.image.title="gvd-core" \
      org.opencontainers.image.description="GVD Core: orchestrates ephemeral gvd-scanner containers and serves their reports"
ENTRYPOINT ["gvd-core"]
