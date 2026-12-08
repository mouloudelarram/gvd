from __future__ import annotations

from pathlib import Path

import pytest

from gvd_core.config import ConfigError, Settings

BASE = {"GVD_API_TOKEN": "x" * 20}


def test_defaults() -> None:
    s = Settings.from_env(BASE)
    assert s.delivery == "stdout"
    assert s.docker_cmd == ("docker",)
    assert s.max_concurrent_scans == 2
    assert s.data_dir == Path("data")
    assert s.allowed_git_hosts == frozenset()


def test_full_env() -> None:
    s = Settings.from_env(
        {
            **BASE,
            "GVD_DELIVERY": "Callback",
            "GVD_CALLBACK_BASE_URL": "http://gvd-core:8000/",
            "GVD_DOCKER_NETWORK": "gvd",
            "GVD_ALLOWED_GIT_HOSTS": "GitHub.com, gitlab.example.com,",
            "GVD_CALLBACK_GRACE_SECONDS": "0",
            "GVD_TOOL_TIMEOUT": "900",
        }
    )
    assert s.callback_url("ab" * 16) == f"http://gvd-core:8000/api/v1/jobs/{'ab' * 16}/reports"
    assert s.allowed_git_hosts == {"github.com", "gitlab.example.com"}
    assert s.callback_grace_s == 0
    assert s.tool_timeout_s == 900


def test_production_database_and_queue_urls_are_loaded() -> None:
    settings = Settings.from_env(
        {**BASE, "GVD_DATABASE_URL": "postgresql://gvd@postgres/gvd", "GVD_REDIS_URL": "redis://redis:6379/0"}
    )

    assert settings.database_url == "postgresql://gvd@postgres/gvd"
    assert settings.redis_url == "redis://redis:6379/0"


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "GVD_API_TOKEN is required"),
        ({"GVD_API_TOKEN": "short"}, "at least 16"),
        ({**BASE, "GVD_DELIVERY": "callback"}, "GVD_CALLBACK_BASE_URL is required"),
        ({**BASE, "GVD_DELIVERY": "callback", "GVD_CALLBACK_BASE_URL": "ftp://x"}, "http(s) URL"),
        ({**BASE, "GVD_DELIVERY": "carrier-pigeon"}, "GVD_DELIVERY"),
        ({**BASE, "GVD_MAX_CONCURRENT_SCANS": "0"}, ">= 1"),
        ({**BASE, "GVD_JOB_TIMEOUT": "soon"}, "must be an integer"),
        ({**BASE, "GVD_CONTAINER_MEMORY": "lots"}, "GVD_CONTAINER_MEMORY"),
        ({**BASE, "GVD_CONTAINER_CPUS": "0"}, "GVD_CONTAINER_CPUS"),
        ({**BASE, "GVD_SCANNER_IMAGE": "--privileged"}, "GVD_SCANNER_IMAGE"),
        ({**BASE, "GVD_DOCKER_NETWORK": "host;rm"}, "GVD_DOCKER_NETWORK"),
        ({**BASE, "GVD_ALLOW_UNAUTHENTICATED": "maybe"}, "boolean"),
        ({**BASE, "GVD_ALLOWED_GIT_HOSTS": "evil host"}, "GVD_ALLOWED_GIT_HOSTS"),
        ({**BASE, "GVD_LOG_LEVEL": "loud"}, "GVD_LOG_LEVEL"),
    ],
)
def test_invalid(env: dict[str, str], message: str) -> None:
    with pytest.raises(ConfigError, match=message.replace("(", r"\(").replace(")", r"\)")):
        Settings.from_env(env)


def test_unauthenticated_opt_in() -> None:
    assert Settings.from_env({"GVD_ALLOW_UNAUTHENTICATED": "1"}).api_token is None
