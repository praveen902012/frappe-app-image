#!/usr/bin/env python3
"""Helpers for .github/workflows/build-app.yml: an image built from a Dockerfile in someone's
repository, for a custom app of the deployer. Standard library only.

  scripts/app_build.py inputs          # reads SPEC_B64 and REQUEST_ID, writes build/app.env
  scripts/app_build.py paths SRC       # prints CONTEXT=... and DOCKERFILE=... inside the clone
  scripts/app_build.py report          # writes build/report.json

The spec is JSON: {"name", "url", "commit", "context", "dockerfile", "private", "branch"}.
Nothing of it is trusted: every value is checked before it reaches a command line, and the
context and the Dockerfile are resolved inside the clone, so a symbolic link cannot point the
build at the runner's own files.
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
SCHEMA_VERSION = 1

REQUEST_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
NAME = re.compile(r"\A[a-z0-9][a-z0-9_-]{0,39}\Z")
URL = re.compile(r"\Ahttps://github\.com/([A-Za-z0-9][A-Za-z0-9-]{0,38})/([A-Za-z0-9._-]{1,100})\Z")
COMMIT = re.compile(r"\A[0-9a-f]{40}\Z")
PATH = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*\Z")


class Problem(Exception):
    pass


def check_path(what: str, value: object, optional: bool) -> str:
    if value in ("", None) and optional:
        return ""
    if not isinstance(value, str) or len(value) > 200 or not PATH.match(value) or ".." in value:
        raise Problem(f"{what} must be a path inside the repository (letters, digits, . _ - and /)")
    return value


def parse_spec(spec_b64: str, request_id: str) -> dict[str, str]:
    """Validate the inputs and return the values the workflow uses, all strings."""
    if not REQUEST_ID.match(request_id or ""):
        raise Problem("request_id must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
    try:
        spec = json.loads(base64.b64decode(spec_b64 or "", validate=True))
    except (binascii.Error, ValueError) as e:
        raise Problem("spec_b64 is not base64 of a JSON object") from e
    if not isinstance(spec, dict):
        raise Problem("spec_b64 is not base64 of a JSON object")
    name, url, commit = spec.get("name"), spec.get("url"), spec.get("commit")
    if not isinstance(name, str) or not NAME.match(name):
        raise Problem("name: lowercase letters, digits, - and _ (at most 40 characters)")
    if not isinstance(url, str) or not (m := URL.match(url.removesuffix(".git"))):
        raise Problem("url must be https://github.com/<owner>/<repository>")
    if not isinstance(commit, str) or not COMMIT.match(commit):
        raise Problem("commit must be a full 40-character commit id")
    if not isinstance(spec.get("private", False), bool):
        raise Problem("private must be true or false")
    return {
        "REQUEST_ID": request_id,
        "APP_NAME": name,
        "APP_URL": url.removesuffix(".git"),
        "APP_OWNER": m.group(1),
        "APP_REPO": m.group(2),
        "APP_COMMIT": commit,
        "APP_CONTEXT": check_path("context", spec.get("context"), True),
        "APP_DOCKERFILE": check_path("dockerfile", spec.get("dockerfile") or "Dockerfile", False),
        "APP_PRIVATE": "true" if spec.get("private") else "false",
        "TAG": f"{name}-{commit[:12]}-b{os.environ.get('GITHUB_RUN_NUMBER', '0')}",
    }


def resolve_paths(src: Path, context: str, dockerfile: str) -> tuple[Path, Path]:
    """The context folder and the Dockerfile, both proven to lie inside the clone."""
    src = src.resolve(strict=True)
    ctx = (src / context).resolve() if context else src
    if not ctx.is_dir() or not ctx.is_relative_to(src):
        raise Problem(f"the folder {context or '.'} does not exist in the repository at this commit")
    df = (ctx / dockerfile).resolve()
    if not df.is_file() or not df.is_relative_to(src):
        raise Problem(f"there is no file {dockerfile} in {context or 'the repository root'} at this commit")
    return ctx, df


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def report(env: dict[str, str], app: dict[str, str], pushed: dict[str, str], config: dict | None) -> dict:
    """The report the deployer reads (the same schema as the Frappe build's, with what applies)."""
    digest = pushed.get("DIGEST") or None
    image = pushed.get("IMAGE") or None
    tag = app.get("TAG") or None
    ok = env.get("PUSHED") == "true" and bool(digest and image and tag) and pushed.get("TAGGED") == "1"
    server, repo, run_id = env.get("GITHUB_SERVER_URL", ""), env.get("GITHUB_REPOSITORY", ""), env.get("GITHUB_RUN_ID", "")
    cfg = (config or {}).get("config") or (config or {}).get("Config") or {}
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "dockerfile",
        "request_id": env.get("REQUEST_ID") or app.get("REQUEST_ID") or None,
        "image": image,
        "tag": tag,
        "digest": digest,
        "ref": f"{image}:{tag}@{digest}" if ok else None,
        "pushed": ok,
        "status": env.get("JOB_STATUS") or None,
        "apps": [{"name": app["APP_NAME"], "url": app.get("APP_URL"), "commit": app.get("APP_COMMIT")}] if app.get("APP_NAME") else [],
        "source": {"context": app.get("APP_CONTEXT", ""), "dockerfile": app.get("APP_DOCKERFILE", "")},
        # What the image itself declares. A custom app's component must run as a numeric,
        # non-root user and listen on a port above 1023; these two help to fill that in.
        "image_config": {"user": cfg.get("User") or "", "exposed_ports": sorted((cfg.get("ExposedPorts") or {}).keys())},
        "run": {"url": f"{server}/{repo}/actions/runs/{run_id}" if run_id else None,
                "number": env.get("GITHUB_RUN_NUMBER") or None, "attempt": env.get("GITHUB_RUN_ATTEMPT") or None},
    }


def main(argv: list[str]) -> int:
    cmd = argv[1] if len(argv) > 1 else ""
    try:
        if cmd == "inputs":
            values = parse_spec(os.environ.get("SPEC_B64", ""), os.environ.get("REQUEST_ID", ""))
            BUILD.mkdir(exist_ok=True)
            text = "".join(f"{k}={v}\n" for k, v in values.items())
            (BUILD / "app.env").write_text(text)
            for target in ("GITHUB_ENV", "GITHUB_OUTPUT"):
                if os.environ.get(target):
                    with open(os.environ[target], "a") as f:
                        f.write(text if target == "GITHUB_ENV" else "".join(f"{k.lower()}={v}\n" for k, v in values.items()))
            print(text, end="")
        elif cmd == "paths":
            app = read_env(BUILD / "app.env")
            ctx, df = resolve_paths(Path(argv[2]), app.get("APP_CONTEXT", ""), app["APP_DOCKERFILE"])
            print(f"CONTEXT={ctx}\nDOCKERFILE={df}")
        elif cmd == "report":
            BUILD.mkdir(exist_ok=True)
            config = None
            if (BUILD / "image-config.json").is_file():
                try:
                    config = json.loads((BUILD / "image-config.json").read_text())
                except ValueError:
                    config = None
            rep = report(dict(os.environ), read_env(BUILD / "app.env"), read_env(BUILD / "pushed.env"), config)
            (BUILD / "report.json").write_text(json.dumps(rep, indent=2) + "\n")
            print(json.dumps(rep, indent=2))
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except Problem as e:
        print(f"::error::{e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
