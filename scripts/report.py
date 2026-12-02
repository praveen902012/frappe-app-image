#!/usr/bin/env python3
"""Machine-readable build report (build/report.json) and the CI step summary.

  scripts/report.py write [--size-ref REF_OR_OCI_TAR] [--no-size]   # writes build/report.json
  scripts/report.py summary                                          # Markdown from build/report.json

Inputs (all optional; missing ones become null in the report):
  build/build.env         IMAGE, TAG, DIGEST, CONFIG_DIGEST, REF of the last build (the push, if any;
                          a push is by digest only, PUSHED_BY_DIGEST=1, REF=IMAGE@DIGEST)
  build/tested.env        same, saved from the tested (loaded) build before the push
  build/install-test.env  INSTALL_SECONDS
  build/verify.json       written by scripts/verify-pushed.sh (passed = pushed == tested; tagged = the
                          tag was created after that check)
  apps.json               the apps that were built (never contains credentials; validated)
  env: REQUEST_ID, PUSHED=true|false, JOB_STATUS, OUTCOME_<STEP>=success|failure|skipped|cancelled,
       GITHUB_SERVER_URL, GITHUB_REPOSITORY, GITHUB_RUN_ID, GITHUB_RUN_NUMBER, GITHUB_RUN_ATTEMPT,
       GITHUB_EVENT_NAME, GITHUB_SHA, GITHUB_REF

Sizes: with PUSHED=true the pushed ref is measured in the registry; --size-ref measures another
ref or an OCI tar instead (local use); the reference image (REFERENCE, default
docker.io/frappe/erpnext:v16.35.0) is always measured unless --no-size.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILD = ROOT / "build"
REPORT = BUILD / "report.json"
SCHEMA_VERSION = 1
CHECK_STEPS = ("inputs", "precheck", "build", "smoke", "install", "push")


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


image_size = _load("image_size", ROOT / "scripts/image-size.py")
bench_apps = _load("bench_apps", ROOT / "image/bench_apps.py")


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if path.is_file():
        for line in path.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


def read_json(path: Path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def frappe_version(image_ref: str | None, apps: list[dict]) -> tuple[str | None, str | None]:
    """(version, source): frappe.__version__ from the built image, else a vX.Y.Z branch name."""
    if image_ref:
        res = subprocess.run(
            ["docker", "run", "--rm", "--network", "none", "--entrypoint", "cat", image_ref,
             "/home/frappe/frappe-bench/apps/frappe/frappe/__init__.py"],
            capture_output=True, text=True)
        if res.returncode == 0:
            m = re.search(r"""^__version__\s*=\s*["']([^"']+)["']""", res.stdout, re.M)
            if m:
                return m.group(1), "image"
    branch = apps[0].get("branch", "") if apps else ""
    m = re.fullmatch(r"v(\d+\.\d+\.\d+)", branch)
    return (m.group(1), "apps.json") if m else (None, None)


def app_entries() -> list[dict]:
    try:
        apps = bench_apps.load_lock(ROOT / "apps.json")  # rejects URLs with credentials
    except SystemExit:
        return []
    return [{"name": a["name"], "url": a["url"], "branch": a["branch"], "commit": a["commit"],
             "private": bool(a.get("private", False))} for a in apps]


def run_info() -> dict:
    env = os.environ
    server, repo, run_id = env.get("GITHUB_SERVER_URL"), env.get("GITHUB_REPOSITORY"), env.get("GITHUB_RUN_ID")
    url = f"{server}/{repo}/actions/runs/{run_id}" if server and repo and run_id else None
    if url and env.get("GITHUB_RUN_ATTEMPT"):
        url += f"/attempts/{env['GITHUB_RUN_ATTEMPT']}"
    as_int = lambda v: int(v) if v and v.isdigit() else v or None  # noqa: E731
    return {"url": url, "id": as_int(run_id), "number": as_int(env.get("GITHUB_RUN_NUMBER")),
            "attempt": as_int(env.get("GITHUB_RUN_ATTEMPT")), "event": env.get("GITHUB_EVENT_NAME"),
            "sha": env.get("GITHUB_SHA"), "ref": env.get("GITHUB_REF")}


def sizes(size_ref: str | None, measure: bool) -> dict:
    out = {"image_ref": size_ref, "image_bytes": None, "image_layers": None, "image_compression": None,
           "reference": image_size.REFERENCE, "reference_bytes": None, "vs_reference": None}
    if not measure:
        return out
    rows = image_size.measure([size_ref] if size_ref else [])
    ref_row = rows[-1]
    out["reference_bytes"] = ref_row["compressed_bytes"]
    if size_ref:
        mine = rows[0]
        out.update(image_bytes=mine["compressed_bytes"], image_layers=mine["layers"],
                   image_compression=mine["compression"],
                   vs_reference=mine["vs_reference"])
    errors = [r["error"] for r in rows if r.get("error")]
    if errors:
        out["errors"] = errors
    return out


def is_pushed(push_step_ok: bool, verify) -> bool:
    """Pushed = the push step succeeded AND the digest was verified against the tested image
    AND the tag was created after that (the tag never exists for an unverified image)."""
    return (push_step_ok and isinstance(verify, dict)
            and verify.get("passed") is True and verify.get("tagged") is True)


def build_report(size_ref: str | None, measure_sizes: bool) -> dict:
    final = read_env(BUILD / "build.env")
    tested = read_env(BUILD / "tested.env") or final
    verify = read_json(BUILD / "verify.json")
    pushed = is_pushed(os.environ.get("PUSHED", "false").lower() == "true", verify)
    info = final if pushed else tested
    by_digest = final.get("PUSHED_BY_DIGEST") == "1" and final.get("IMAGE") and final.get("DIGEST")
    ref = f"{info['IMAGE']}:{info['TAG']}@{info['DIGEST']}" \
        if pushed and info.get("IMAGE") and info.get("TAG") and info.get("DIGEST") else None
    apps = app_entries()
    install = read_env(BUILD / "install-test.env").get("INSTALL_SECONDS")
    tested_ref = f"{tested['IMAGE']}:{tested['TAG']}" if tested.get("IMAGE") and tested.get("TAG") else None
    if pushed and not size_ref:
        size_ref = ref
    request_id = os.environ.get("REQUEST_ID") or None
    version, version_source = frappe_version(tested_ref, apps)
    return {
        "schema_version": SCHEMA_VERSION,
        "request_id": request_id,
        "status": os.environ.get("JOB_STATUS") or None,
        "image": info.get("IMAGE") or None,
        "tag": info.get("TAG") or None,
        "digest": info.get("DIGEST") or None,
        "config_digest": info.get("CONFIG_DIGEST") or None,
        "ref": ref,
        "pushed": pushed,
        "verify": verify,
        # Added in place (schema_version stays 1): the digest pushed before tagging, if any (it can
        # exist untagged when verification failed), and whether the tag was created.
        "pushed_digest_ref": f"{final['IMAGE']}@{final['DIGEST']}" if by_digest else None,
        "tagged": bool(isinstance(verify, dict) and verify.get("tagged") is True),
        "size": sizes(size_ref, measure_sizes),
        "install_seconds": int(install) if install and install.isdigit() else None,
        "frappe_version": version,
        "frappe_version_source": version_source,
        "apps": apps,
        "checks": {s: os.environ.get(f"OUTCOME_{s.upper()}") or None for s in CHECK_STEPS},
        "run": run_info(),
        "generated_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat(),
    }


def summary(rep: dict) -> str:
    lines = ["## Image"]
    if rep["pushed"] and rep["ref"]:
        lines += [f"Pushed: `{rep['ref']}`", "", "Helm values (chart/values.yaml):", "", "```yaml",
                  "erpnext:", "  image:", f"    repository: {rep['image']}",
                  f"    tag: {rep['tag']}@{rep['digest']}", "```"]
        v = rep.get("verify") or {}
        if v:
            lines += ["", f"Pushed = tested: diff_ids {'match' if v.get('diff_ids_match') else 'DIFFER'}"
                      + ("" if v.get("config_digest_match") is None else
                         f", config digest {'matches' if v['config_digest_match'] else 'DIFFERS'}")]
    elif rep.get("pushed_digest_ref"):
        lines.append(f"Pushed by digest `{rep['pushed_digest_ref']}` but NOT tagged: the pushed image was "
                     "not verified as the tested image (see `verify`). Not deployable.")
    elif rep["tag"]:
        lines.append(f"Built and tested `{rep['image']}:{rep['tag']}` (not pushed).")
    else:
        lines.append("No image was built.")
    if rep["request_id"]:
        lines += ["", f"Request: `{rep['request_id']}`"]
    lines += ["", "Apps: `" + ", ".join(f"{a['name']}@{a['commit'][:7]}" for a in rep["apps"]) + "`",
              "", f"Frappe {rep['frappe_version'] or 'n/a'}; bench new-site (all apps): "
              f"**{rep['install_seconds'] if rep['install_seconds'] is not None else 'n/a'} s**",
              "", "Checks: " + ", ".join(f"{k}={v}" for k, v in rep["checks"].items() if v), "",
              "## Size (compressed, linux/amd64)"]
    s = rep["size"]
    rows = []
    if s["image_ref"]:
        rows.append({"ref": s["image_ref"], "compressed_bytes": s["image_bytes"], "layers": s["image_layers"],
                     "compression": s["image_compression"], "reference": False,
                     "vs_reference": s["vs_reference"], "error": "not measured"})
    if s["reference_bytes"] is not None:
        rows.append({"ref": s["reference"], "compressed_bytes": s["reference_bytes"], "layers": "",
                     "compression": "", "reference": True, "vs_reference": None})
    lines.append(image_size.markdown_table(rows) if rows else "Measured after push only.")
    return "\n".join(lines) + "\n"


def main(argv: list[str]) -> int:
    if not argv or argv[0] not in ("write", "summary"):
        print(__doc__, file=sys.stderr)
        return 2
    if argv[0] == "summary":
        rep = read_json(REPORT)
        if rep is None:
            print("No build/report.json.")
            return 0
        print(summary(rep), end="")
        return 0
    size_ref, measure_sizes, args = None, True, argv[1:]
    while args:
        a = args.pop(0)
        if a == "--no-size":
            measure_sizes = False
        elif a == "--size-ref" and args:
            size_ref = args.pop(0)
        else:
            print(f"unknown argument {a}", file=sys.stderr)
            return 2
    BUILD.mkdir(exist_ok=True)
    rep = build_report(size_ref, measure_sizes)
    REPORT.write_text(json.dumps(rep, indent=2) + "\n")
    print(f"wrote {REPORT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
