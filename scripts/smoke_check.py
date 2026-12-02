"""Runs INSIDE the image (piped to the bench's Python by scripts/smoke-test.sh).

Expects env EXPECTED_APPS="frappe app1 ..." and optionally EXPECTED_FRAPPE_VERSION.
ALLOW_ERPNEXT=1 (test images only) skips the two "ERPNext is absent" checks; every other
check, including "exactly the expected apps", still runs.
"""
import importlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

BENCH = Path("/home/frappe/frappe-bench")
expected = os.environ["EXPECTED_APPS"].split()
failures: list[str] = []


def check(ok: bool, msg: str) -> None:
    print(("PASS " if ok else "FAIL ") + msg, flush=True)
    if not ok:
        failures.append(msg)


os.chdir(BENCH)
check(os.getuid() == 1000 and os.getgid() == 1000, f"runs as uid/gid 1000 (got {os.getuid()}/{os.getgid()})")

# --- apps present, ERPNext absent
on_disk = sorted(p.name for p in (BENCH / "apps").iterdir() if p.is_dir())
apps_txt = [l.strip() for l in (BENCH / "sites/apps.txt").read_text().splitlines() if l.strip()]
apps_json = json.loads((BENCH / "sites/apps.json").read_text())
check(on_disk == sorted(expected), f"apps/ = {on_disk}")
check(apps_txt == expected, f"sites/apps.txt = {apps_txt}")
check(sorted(apps_json) == sorted(expected), f"sites/apps.json lists {sorted(apps_json)}")
if os.environ.get("ALLOW_ERPNEXT", "") == "1":
    print("SKIP ERPNext-absent checks: ALLOW_ERPNEXT=1 (test image)", flush=True)
else:
    check(importlib.util.find_spec("erpnext") is None, "erpnext is not importable")
    check("erpnext" not in on_disk + apps_txt + list(apps_json), "erpnext is not in apps/, apps.txt or apps.json")
lock = json.loads((BENCH / "apps.lock.json").read_text()) if (BENCH / "apps.lock.json").exists() else []
check([a["name"] for a in lock] == expected, "apps.lock.json matches the expected apps")

# --- bench version
out = subprocess.run(["bench", "version", "--format", "json"], capture_output=True, text=True)
try:
    versions = {a["app"]: a["version"] for a in json.loads(out.stdout)}
except (json.JSONDecodeError, KeyError, TypeError):
    versions = {}
    print(out.stdout, out.stderr)
check(sorted(versions) == sorted(expected), f"bench version lists {versions}")
want = os.environ.get("EXPECTED_FRAPPE_VERSION")
if want:
    check(versions.get("frappe") == want, f"frappe version is {versions.get('frappe')} (want {want})")

# --- Python imports
for app in expected:
    try:
        mod = importlib.import_module(app)
        check(True, f"python -c 'import {app}' ({getattr(mod, '__version__', '?')})")
    except Exception as e:  # noqa: BLE001
        check(False, f"import {app}: {e!r}")

# --- assets
assets = BENCH / "sites/assets"
check(assets.is_symlink() and assets.resolve() == (BENCH / "assets").resolve(),
      "entrypoint linked sites/assets -> baked assets")
assets_json = {}
for name in ("assets.json", "assets-rtl.json"):
    data = json.loads((assets / name).read_text())
    assets_json.update(data)
    missing = [v for v in data.values() if not (BENCH / "sites" / v.lstrip("/")).is_file()]
    check(not missing, f"{name}: all {len(data)} bundles exist" + (f"; missing {missing[:5]}" if missing else ""))
for app in expected:
    public = BENCH / "apps" / app / app / "public"
    if not public.is_dir():
        print(f"SKIP {app}: no public/ directory")
        continue
    check((assets / app).exists(), f"/assets/{app} resolves")
    has_bundles = any(p for p in public.rglob("*.bundle.*") if "node_modules" not in p.parts
                      and "dist" not in p.parts)
    if has_bundles:
        built = [v for v in assets_json.values() if v.startswith(f"/assets/{app}/")]
        check(bool(built), f"{app}: {len(built)} built bundles in assets.json")

# --- /assets/<app>/node_modules/... files referenced by app code are present
ref = re.compile(r"assets/([a-z][a-z0-9_]*)/node_modules/((?:@[\w.-]+/)?[\w.-]+(?:/[\w.@+-]+)*/?)")
missing = set()
for app in expected:
    for dirpath, dirnames, files in os.walk(BENCH / "apps" / app):
        dirnames[:] = [d for d in dirnames if d not in {"node_modules", "dist", "tests", "cypress", "__pycache__"}]
        for f in files:
            if f.endswith((".js", ".vue", ".html", ".py", ".ts")):
                for m in ref.finditer(Path(dirpath, f).read_text(errors="ignore")):
                    if not (BENCH / "apps" / m.group(1) / "node_modules" / m.group(2)).exists():
                        missing.add(f"{m.group(1)}/node_modules/{m.group(2)}")
check(not missing, "all /assets/*/node_modules/ references exist"
      + (f"; missing: {sorted(missing)[:10]} (add to FRAPPE_NODE_MODULES_KEEP)" if missing else ""))

# --- socketio's Node dependencies resolve
code = ("for (const m of ['socket.io','@redis/client','cookie']) require.resolve(m);"
        "require('./node_utils'); console.log('ok')")
res = subprocess.run(["node", "-e", code], cwd=BENCH / "apps/frappe", capture_output=True, text=True)
check(res.returncode == 0, "socketio Node dependencies resolve" + ("" if res.returncode == 0 else f": {res.stderr[-300:]}"))

# --- nothing that only belongs in the builder
check(not list((BENCH / "apps").glob("*/.git")), "no .git directories in apps/")
for tool in ("gcc", "cc", "make"):
    check(shutil.which(tool) is None, f"no {tool} in the runtime image")
check(not (Path.home() / ".cache").exists(), "no ~/.cache in the image")

print(f"\n{len(failures)} failure(s)")
sys.exit(1 if failures else 0)
