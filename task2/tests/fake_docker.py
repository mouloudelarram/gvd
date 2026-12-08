"""Stand-in for the docker CLI used by the tests.

``run`` parses the exact command line built by GVD Core and emulates gvd-scan: it streams the tar.gz on stdout
(``--stdout``) or POSTs the multipart callback, like ``curl -F`` does. ``rm -f NAME`` creates a marker that makes a
sleeping fake container exit with 137, which is what docker does.
Behaviour is selected with FAKE_SCAN_MODE: ok (default) | sleep | exit:N | garbage.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from reportfixtures import make_report_tar

VALUE_OPTS = {
    "--name",
    "--label",
    "--cap-drop",
    "--security-opt",
    "--pids-limit",
    "--memory",
    "--cpus",
    "--network",
    "-e",
}
FLAG_OPTS = {"--rm", "--init"}


def state_dir() -> Path:
    path = Path(os.environ["FAKE_DOCKER_STATE"])
    path.mkdir(parents=True, exist_ok=True)
    return path


def parse_run(args: list[str]) -> tuple[dict[str, list[str]], str, list[str]]:
    opts: dict[str, list[str]] = {}
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in FLAG_OPTS:
            opts.setdefault(arg, []).append("")
            i += 1
        elif arg in VALUE_OPTS:
            opts.setdefault(arg, []).append(args[i + 1])
            i += 2
        elif arg.startswith("-"):
            raise SystemExit(f"fake docker: unknown option {arg}")
        else:
            return opts, arg, args[i + 1 :]
    raise SystemExit("fake docker: no image")


def container_env(opts: dict[str, list[str]]) -> dict[str, str]:
    env = {}
    for item in opts.get("-e", []):
        name, sep, value = item.partition("=")
        env[name] = value if sep else os.environ.get(name, "")
    return env


def post_callback(url: str, token: str, job_id: str, summary: bytes, archive: bytes) -> None:
    boundary = uuid.uuid4().hex
    parts = []
    for name, filename, ctype, data in (
        ("job_id", None, None, job_id.encode()),
        ("summary", "summary.json", "application/json", summary),
        ("reports", f"{job_id}.tar.gz", "application/gzip", archive),
    ):
        disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename else "")
        head = f"--{boundary}\r\nContent-Disposition: {disposition}\r\n"
        if ctype:
            head += f"Content-Type: {ctype}\r\n"
        parts.append(head.encode() + b"\r\n" + data + b"\r\n")
    body = b"".join(parts) + f"--{boundary}--\r\n".encode()
    request = urllib.request.Request(url, data=body, method="POST")
    request.add_header("Content-Type", f"multipart/form-data; boundary={boundary}")
    request.add_header("Authorization", f"Bearer {token}")
    request.add_header("X-GVD-Job-Id", job_id)
    urllib.request.urlopen(request, timeout=30).read()


def main(argv: list[str]) -> int:
    if not argv:
        return 2
    command, args = argv[0], argv[1:]
    state = state_dir()
    if command == "rm":
        (state / f"{args[-1]}.killed").write_text("killed")
        return 0
    if command != "run":
        return 2
    opts, image, scanner_args = parse_run(args)
    name = opts["--name"][0]
    env = container_env(opts)
    (state / f"{name}.json").write_text(
        json.dumps(
            {
                "argv": argv,
                "image": image,
                "scanner_args": scanner_args,
                "env": env,
                "opts": opts,
            }
        )
    )

    mode = os.environ.get("FAKE_SCAN_MODE", "ok")
    if mode == "sleep":
        marker = state / f"{name}.killed"
        for _ in range(600):
            if marker.exists():
                return 137
            time.sleep(0.05)
        return 0
    if mode.startswith("exit:"):
        print("fake scanner failing", file=sys.stderr)
        return int(mode.split(":", 1)[1])

    job_id = env["JOB_ID"]
    archive = b"not a tarball" if mode == "garbage" else make_report_tar(job_id)
    print(f"[gvd] job {job_id}: scanning {scanner_args[-1]}", file=sys.stderr)
    if "--stdout" in scanner_args:
        sys.stdout.buffer.write(archive)
        sys.stdout.buffer.flush()
    if env.get("CALLBACK_URL"):
        summary = json.dumps({"job_id": job_id}).encode()
        try:
            post_callback(env["CALLBACK_URL"], env.get("CALLBACK_TOKEN", ""), job_id, summary, archive)
        except Exception as exc:
            print(f"callback delivery FAILED: {exc}", file=sys.stderr)
            return 3
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
