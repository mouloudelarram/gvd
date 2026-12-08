from __future__ import annotations

import pytest
from pydantic import ValidationError

from gvd_core.schemas import KNOWN_TOOLS, JobCreate, repo_host


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/org/repo",
        "https://github.com/org/repo.git",
        "https://gitlab.example.com:8443/group/sub/repo",
        "https://host/a_b~c-d.e",
    ],
)
def test_valid_urls(url: str) -> None:
    assert JobCreate(repo_url=url).repo_url == url


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/org/repo",
        "ssh://git@github.com/org/repo",
        "file:///etc/passwd",
        "https://github.com/org/repo\n",
        "https://github.com/org/repo --upload-pack=touch",
        "--upload-pack=touch /tmp/pwn",
        "https://user:pass@github.com/org/repo",
        "https://github.com/org/repo?x=1",
        "https://github.com",
        "https://github.com/../etc",
        "https://github.com//org",
    ],
)
def test_invalid_urls(url: str) -> None:
    with pytest.raises(ValidationError):
        JobCreate(repo_url=url)


@pytest.mark.parametrize("ref", ["main", "v1.2.3", "feature/x", "0123abcd"])
def test_valid_refs(ref: str) -> None:
    assert JobCreate(repo_url="https://h/r", ref=ref).ref == ref


@pytest.mark.parametrize("ref", ["-x", "--upload-pack=x", "a b", "main\n", "a;b", ""])
def test_invalid_refs(ref: str) -> None:
    with pytest.raises(ValidationError):
        JobCreate(repo_url="https://h/r", ref=ref)


def test_tools_are_deduplicated_and_ordered() -> None:
    job = JobCreate(repo_url="https://h/r", tools=["semgrep", "gitleaks", "semgrep"])
    assert job.tools == ["gitleaks", "semgrep"]


@pytest.mark.parametrize("tools", [[], ["nmap"], ["gitleaks", "rm -rf"]])
def test_invalid_tools(tools: list[str]) -> None:
    with pytest.raises(ValidationError):
        JobCreate(repo_url="https://h/r", tools=tools)


def test_known_tools_match_scanner() -> None:
    assert len(KNOWN_TOOLS) == 18 and len(set(KNOWN_TOOLS)) == 18


def test_extra_fields_rejected() -> None:
    with pytest.raises(ValidationError):
        JobCreate(repo_url="https://h/r", privileged=True)  # type: ignore[call-arg]


@pytest.mark.parametrize("token", ["", "with space", "new\nline", "x" * 4097])
def test_invalid_git_token(token: str) -> None:
    with pytest.raises(ValidationError):
        JobCreate(repo_url="https://h/r", git_token=token)  # type: ignore[arg-type]


def test_git_token_is_secret() -> None:
    job = JobCreate(repo_url="https://h/r", git_token="glpat-secret")  # type: ignore[arg-type]
    assert "glpat-secret" not in repr(job) and "glpat-secret" not in job.model_dump_json()


@pytest.mark.parametrize("user", ["a b", "x" * 129, "user:pw"])
def test_invalid_username(user: str) -> None:
    with pytest.raises(ValidationError):
        JobCreate(repo_url="https://h/r", git_username=user)


def test_repo_host() -> None:
    assert repo_host("https://GitLab.Example.com:8443/g/r") == "gitlab.example.com"
