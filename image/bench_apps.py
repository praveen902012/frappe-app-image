#!/usr/bin/env python3
"""Install pinned Frappe apps into the image's bench, and check them.

Runs in two places:
  * on the host / CI runner, before the build:   validate, precheck, build-args
  * inside the image build (frappe/build image): core, finalize-core, fetch-custom, custom
    (fetch-custom runs only git, with the token; custom runs bench, without it)
  * as root in the build, for Debian packages from a dated snapshot: os-build (custom
    stage, apps' build-only packages), os-runtime (runtime stage: security updates, apps'
    runtime packages, then removes npm/corepack, uv and pip)

Extra packages a custom app needs:
  * Python: the app's pyproject.toml [project].dependencies (bench installs them). An
    old-style requirements.txt is installed too, with every package Frappe installed held
    at its version. After install, every module the apps import must be importable.
  * Debian: apps.json "apt" (runtime) and "apt_build" (build only) lists per app.
  * Node: the app's package.json; bench build runs yarn, and only the runtime closure of
    node_modules is kept.

Only the Python standard library is used, so it runs on any Python >= 3.11.
Secrets: a GitHub token is read from a file (BuildKit secret or GIT_TOKEN_FILE)
or from $GIT_TOKEN on the host. It is given only to the `git` processes this script
runs itself, through GIT_CONFIG_* variables in that process's environment: never on a
command line, never printed, never written to disk, never put in os.environ. bench,
pip/uv, yarn, node and the apps' build backends run with an environment that has no
token and no GIT_CONFIG_* at all (see tool_env), and in the image build they run in a
RUN step that has no secret mounted (fetch-custom clones, custom installs).
"""

from __future__ import annotations

import ast
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None

BENCH = Path(os.environ.get("BENCH_PATH", "/home/frappe/frappe-bench"))
DELTA = Path(os.environ.get("DELTA_PATH", "/home/frappe/delta"))
# Custom app checkouts made by `fetch-custom` (the only step that sees the token) for `custom`.
SRC = Path(os.environ.get("CUSTOM_SRC_PATH", "/home/frappe/custom-src"))
# Always used with fullmatch(): "$" alone would accept a trailing newline.
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]*$")
# https://host/path[/more](.git): no credentials, port, query, fragment, whitespace or control chars.
URL_RE = re.compile(r"^https://[A-Za-z0-9.-]+(/[A-Za-z0-9._-]+)+(\.git)?$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]{1,100}$")
FRAPPE_URLS = {"https://github.com/frappe/frappe", "https://github.com/frappe/frappe.git"}
# The official Frappe versions this engine builds, each on upstream's own images of that
# version (frappe_docker), pinned by digest. "frappe_docker" is the commit the entrypoint
# scripts are taken from. Bump a version's three values together.
#   15: Python 3.11, Node 20    16: Python 3.14, Node 24
BASES = {
    "15": {
        "build": "docker.io/frappe/build:v15.130.0@sha256:63bed232a22991265865756dadcd38357e32aaed0ac0de01fe70e0d9a910cf35",
        "base": "docker.io/frappe/base:v15.130.0@sha256:76ead5f13d5e1d3b1e242d6423c74bb1b35d3e3acf0bad0002831d10ffbc6fad",
        "frappe_docker": "d2593e8384f725f615e70d0ba236112512c181bb",
    },
    "16": {
        "build": "docker.io/frappe/build:v16.35.0@sha256:1287daac854c11a0f422809e9d46f6e183609f98f6a80c81972a94b25c0c06ec",
        "base": "docker.io/frappe/base:v16.35.0@sha256:e22739dbdcf1d2267711e369bc65cdd5f8ca15e4f474fe883cc9f1905cb4b023",
        "frappe_docker": "51a27404fa88cfa7e1bd50403c3267961daf9aee",
    },
}
FRAPPE_BRANCH_RE = re.compile(r"^(?:v(\d+)\.\d+\.\d+|version-(\d+))$")
# Debian package names (policy: lowercase, digits, + - .; at least 2 chars). No versions,
# no options: versions come from the dated snapshot (DEBIAN_SNAPSHOT).
APT_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{1,62}$")
APT_KEYS = ("apt", "apt_build")
APT_MAX = 40
SNAPSHOT_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z$")
# Never passed to anything but our own git: they can carry the token (extraheader).
SECRET_ENV_RE = re.compile(r"^(GIT_TOKEN.*|GIT_CONFIG_COUNT|GIT_CONFIG_KEY_\d+|GIT_CONFIG_VALUE_\d+"
                           r"|GIT_CONFIG_PARAMETERS|GH_TOKEN|GITHUB_TOKEN)$")


class BuildError(SystemExit):
    def __init__(self, msg: str):
        super().__init__(f"\nERROR: {msg}\n")


# --------------------------------------------------------------------------- helpers


def log(msg: str) -> None:
    print(f"[bench_apps] {msg}", flush=True)


def run(cmd: list[str], cwd: Path | None = None, capture: bool = False,
        env: dict[str, str] | None = None) -> str:
    """Run a command. Without `env` it gets tool_env(): no token, no GIT_CONFIG_*.
    Commands never contain secrets (only git() adds the token, in its environment)."""
    log("+ " + " ".join(cmd))
    res = subprocess.run(cmd, cwd=cwd, text=True, check=False, env=tool_env() if env is None else env,
                         stdout=subprocess.PIPE if capture else None)
    if res.returncode != 0:
        raise BuildError(f"command failed ({res.returncode}): {' '.join(cmd)}")
    return (res.stdout or "").strip()


def read_token() -> str:
    path = Path(os.environ.get("GIT_TOKEN_FILE", "/run/secrets/git_token"))
    if path.is_file():
        tok = path.read_text().strip()
        if tok:
            return tok
    return os.environ.get("GIT_TOKEN", "").strip()


_TOKEN = ""  # set by configure_git_auth(); only git_env() reads it


def configure_git_auth() -> None:
    """Read the token once, for git_env(). os.environ is not changed, except that $GIT_TOKEN
    is removed from it, so nothing started later can inherit the token by accident."""
    global _TOKEN
    _TOKEN = read_token()
    os.environ.pop("GIT_TOKEN", None)
    if _TOKEN:
        log("git: using a token for https://github.com/ (value not shown; given to git only)")


def tool_env() -> dict[str, str]:
    """Environment for everything except our own git: bench, pip/uv, yarn, node, build backends."""
    env = {k: v for k, v in os.environ.items() if not SECRET_ENV_RE.match(k)}
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git_env() -> dict[str, str]:
    """Environment for git processes we run: the caller's git config (GIT_CONFIG_*) plus,
    if a token is configured, an extraheader for https://github.com/ only."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_TOKEN")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if _TOKEN:
        basic = base64.b64encode(f"x-access-token:{_TOKEN}".encode()).decode()
        n = int(env.get("GIT_CONFIG_COUNT", "0") or "0")
        env[f"GIT_CONFIG_KEY_{n}"] = "http.https://github.com/.extraheader"
        env[f"GIT_CONFIG_VALUE_{n}"] = f"AUTHORIZATION: basic {basic}"
        env["GIT_CONFIG_COUNT"] = str(n + 1)
    return env


def frappe_version_from_source(text: str) -> str:
    m = re.search(r"""^__version__\s*=\s*["']([^"']+)["']""", text, re.M)
    if not m:
        raise BuildError("cannot find __version__ in frappe/__init__.py")
    return m.group(1)


# --------------------------------------------------------------------------- apps.json


def frappe_major(branch: str) -> str | None:
    """The supported Frappe version a frappe branch belongs to ("15", "16"), or None. Only
    upstream's release tags (v15.130.0) and release branches (version-15) are built: the base
    image has to match the framework."""
    m = FRAPPE_BRANCH_RE.fullmatch(branch) if isinstance(branch, str) else None
    major = (m.group(1) or m.group(2)) if m else None
    return major if major in BASES else None


def supported_frappe() -> str:
    return " or ".join(f"v{m}.x.y / version-{m}" for m in sorted(BASES))


def branch_ok(branch: str) -> bool:
    return bool(BRANCH_RE.fullmatch(branch)) and ".." not in branch and "//" not in branch \
        and not branch.startswith(("-", "/", ".")) and not branch.endswith(("/", ".", ".lock"))


def validate_entry(app, where: str) -> list[str]:
    """Problems with one apps.json entry. Messages never echo url/branch values (a pasted
    token could be in them)."""
    if not isinstance(app, dict):
        return [f"{where}: must be an object"]
    errors = []
    for key in ("name", "url", "branch", "commit"):
        if not isinstance(app.get(key), str) or not app[key].strip():
            errors.append(f"{where}: '{key}' is required")
    def text(key):
        return app.get(key) if isinstance(app.get(key), str) else ""
    name, url, branch, commit = text("name"), text("url"), text("branch"), text("commit")
    if name and not NAME_RE.fullmatch(name):
        errors.append(f"{where}: name must be a Python package name ([a-z][a-z0-9_]*)")
    if commit and not SHA_RE.fullmatch(commit):
        errors.append(f"{where}: commit must be a full 40-character lowercase SHA")
    if url and not url.startswith("https://"):
        errors.append(f"{where}: url must be https:// (tokens are sent to https://github.com/ only)")
    if "@" in url.split("//", 1)[-1].split("/", 1)[0]:
        errors.append(f"{where}: url must not contain credentials")
    elif url.startswith("https://") and not URL_RE.fullmatch(url):
        errors.append(f"{where}: url must look like https://host/owner/repo(.git) "
                      "(letters, digits, . _ - only; no port, query, spaces or control characters)")
    if branch and not branch_ok(branch):
        errors.append(f"{where}: branch must match [A-Za-z0-9._/-]{{1,100}}, without '..', '//', "
                      "a leading '-', '/' or '.', or a trailing '/', '.' or '.lock'")
    if "private" in app and not isinstance(app["private"], bool):
        errors.append(f"{where}: private must be true or false")
    for key in APT_KEYS:
        if key not in app:
            continue
        pkgs = app[key]
        if not isinstance(pkgs, list) or not all(isinstance(p, str) for p in pkgs):
            errors.append(f"{where}: {key} must be a list of Debian package names")
            continue
        bad = [i for i, p in enumerate(pkgs) if not APT_RE.fullmatch(p)]
        if bad:
            errors.append(f"{where}: {key}[{bad[0]}] is not a Debian package name "
                          "([a-z0-9][a-z0-9+.-]+, no version or options)")
        if len(pkgs) > APT_MAX:
            errors.append(f"{where}: {key} lists more than {APT_MAX} packages")
        if len(set(pkgs)) != len(pkgs):
            errors.append(f"{where}: {key} has duplicates")
    extra = set(app) - {"name", "url", "branch", "commit", "private", *APT_KEYS}
    if extra:
        errors.append(f"{where}: unknown keys {sorted(extra)}")
    return errors


def validate_apps(apps) -> list[dict]:
    if not isinstance(apps, list) or not apps:
        raise BuildError("apps.json must be a non-empty JSON list")
    errors, seen = [], set()
    for i, app in enumerate(apps):
        where = f"apps.json[{i}]"
        errors += validate_entry(app, where)
        name = app.get("name") if isinstance(app, dict) and isinstance(app.get("name"), str) else ""
        if name and name in seen:
            errors.append(f"{where}: duplicate app '{name}'")
        seen.add(name)
    if isinstance(apps[0], dict):
        if any(k in apps[0] for k in APT_KEYS):
            errors.append("apps.json[0]: frappe's system packages come from the base image; "
                          "put apt/apt_build on the custom app that needs them")
        if apps[0].get("name") != "frappe":
            errors.append("the first entry must be frappe")
        elif apps[0].get("url") not in FRAPPE_URLS:
            errors.append("apps.json[0]: the frappe url must be https://github.com/frappe/frappe(.git)")
        elif isinstance(apps[0].get("branch"), str) and branch_ok(apps[0]["branch"]) \
                and not frappe_major(apps[0]["branch"]):
            errors.append("apps.json[0]: the frappe branch must be an official release tag or release "
                          f"branch of a supported version: {supported_frappe()}")
    if errors:
        raise BuildError("invalid apps.json:\n  " + "\n  ".join(errors))
    return apps


def load_lock(path: str | Path) -> list[dict]:
    try:
        apps = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError) as e:
        raise BuildError(f"cannot read {path}: {e}")
    return validate_apps(apps)


def custom_pins_from_env() -> list[dict]:
    """CUSTOM_APPS (build arg) re-validated inside the build: the same rules as apps.json."""
    try:
        apps = json.loads(os.environ.get("CUSTOM_APPS", "[]") or "[]")
    except json.JSONDecodeError as e:
        raise BuildError(f"CUSTOM_APPS is not valid JSON: {e}")
    if not isinstance(apps, list):
        raise BuildError("CUSTOM_APPS must be a JSON list")
    if any(isinstance(a, dict) and a.get("name") == "frappe" for a in apps):
        raise BuildError("CUSTOM_APPS must not contain frappe")
    frappe_stub = {"name": "frappe", "url": "https://github.com/frappe/frappe", "branch": "version-16", "commit": "0" * 40}
    validate_apps([frappe_stub, *apps])
    return apps


# --------------------------------------------------------------------------- app inspection


def _literal_strings(node: ast.AST) -> list[str] | None:
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        out = []
        for elt in node.elts:
            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                out.append(elt.value)
            else:
                return None
        return out
    return None


def required_apps_from_hooks(source: str, where: str) -> list[str]:
    tree = ast.parse(source, filename=where)
    found: list[str] = []
    for node in ast.walk(tree):
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = node.targets, node.value
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)):
            targets, value = [node.target], node.value
        if any(isinstance(t, ast.Name) and t.id == "required_apps" for t in targets):
            values = _literal_strings(value) if value is not None else None
            if values is None:
                raise BuildError(f"{where}: required_apps is not a literal list; check it by hand")
            found += values
    # Entries may be "erpnext" or "frappe/erpnext" style repo references.
    return [v.rstrip("/").removesuffix(".git").rsplit("/", 1)[-1] for v in found]


def _req_name(req: str) -> str:
    req = req.strip()
    m = re.match(r"^([A-Za-z0-9][A-Za-z0-9._-]*)", req)
    name = m.group(1) if m else req
    return re.sub(r"[-_.]+", "-", name).lower()


def python_requirements(app_dir: Path) -> tuple[list[str], dict]:
    reqs: list[str] = []
    frappe_deps: dict = {}
    pyproject = app_dir / "pyproject.toml"
    if pyproject.is_file() and tomllib:
        data = tomllib.loads(pyproject.read_text())
        reqs += data.get("project", {}).get("dependencies", []) or []
        frappe_deps = data.get("tool", {}).get("bench", {}).get("frappe-dependencies", {}) or {}
    for name in ("requirements.txt",):
        f = app_dir / name
        if f.is_file():
            reqs += [l for l in f.read_text().splitlines() if l.strip() and not l.lstrip().startswith(("#", "-"))]
    return reqs, frappe_deps


def inspect_app(app_dir: Path, name: str, frappe_version: str, known: set[str]) -> None:
    """Fail if the app needs an app that is not listed before it in apps.json, or a different
    Frappe. ERPNext is an app like any other: an app that requires it, depends on it or imports
    it is fine when "erpnext" comes before it in apps.json."""
    problems: list[str] = []
    hooks = app_dir / name / "hooks.py"
    if not hooks.is_file():
        raise BuildError(f"{name}: {hooks.relative_to(app_dir)} not found (is 'name' the app's module name?)")
    required = required_apps_from_hooks(hooks.read_text(), f"{name}/hooks.py")
    for req in required:
        if req not in ("frappe", name) and req not in known:
            problems.append(f"hooks.py requires app '{req}', which is not listed before it in apps.json")

    reqs, frappe_deps = python_requirements(app_dir)
    for dep_app, spec in frappe_deps.items():
        if dep_app == "frappe":
            ok = spec_allows(spec, frappe_version)
            if ok is False:
                problems.append(f"needs frappe {spec}, but the image pins frappe {frappe_version}")
            elif ok is None:
                log(f"{name}: cannot evaluate frappe spec '{spec}' here (no 'packaging'); checked again in the build")
        elif dep_app != name and dep_app not in known:
            problems.append(f"[tool.bench.frappe-dependencies] requires app '{dep_app}', "
                            "which is not listed before it in apps.json")

    # ERPNext is not on PyPI under that name and is the app most often needed without being
    # declared, so a dependency on it or an import of it is checked against apps.json as well.
    if name != "erpnext" and "erpnext" not in known:
        for r in reqs:
            if _req_name(r) == "erpnext" or "/erpnext" in r.lower():
                problems.append(f"Python dependency on ERPNext ({r.strip()}), but erpnext is not listed before it in apps.json")
        importers = []
        pat = re.compile(r"^\s*(from\s+erpnext[\s.]|import\s+erpnext\b)", re.M)
        for py in (app_dir / name).rglob("*.py"):
            try:
                if pat.search(py.read_text(errors="ignore")):
                    importers.append(str(py.relative_to(app_dir)))
            except OSError:
                pass
        if importers:
            shown = ", ".join(importers[:5]) + (" ..." if len(importers) > 5 else "")
            problems.append(f"Python code imports erpnext ({len(importers)} file(s): {shown}), "
                            "but erpnext is not listed before it in apps.json")

    if problems:
        raise BuildError(
            f"custom app '{name}' cannot work in this image:\n  - "
            + "\n  - ".join(problems))
    log(f"{name}: OK (required_apps={required or '[]'})")


def spec_allows(spec: str, version: str):
    try:
        from packaging.specifiers import SpecifierSet
        from packaging.version import Version
    except ModuleNotFoundError:
        return None
    return SpecifierSet(spec).contains(Version(version), prereleases=True)


# --------------------------------------------------------------------------- extra packages


def legacy_requirements(app_dir: Path) -> list[str]:
    """Requirement lines of the app's old-style requirements.txt (bench reads only
    pyproject.toml). Option lines (-r, -e, --index-url, ...) are refused: they could pull
    from other indexes or files; such needs belong in pyproject.toml."""
    f = app_dir / "requirements.txt"
    if not f.is_file():
        return []
    reqs = []
    for n, raw in enumerate(f.read_text().splitlines(), 1):
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("-"):
            raise BuildError(f"{app_dir.name}/requirements.txt line {n}: options are not supported; "
                             "declare the dependency in pyproject.toml [project].dependencies")
        reqs.append(line)
    return reqs


def pyproject_dependency_names(app_dir: Path) -> set[str]:
    f = app_dir / "pyproject.toml"
    if not (f.is_file() and tomllib):
        return set()
    deps = tomllib.loads(f.read_text()).get("project", {}).get("dependencies", []) or []
    return {_req_name(d) for d in deps}


def report_extra_packages(app_dir: Path, pin: dict) -> None:
    """Log what the build will add for this app beyond its pyproject dependencies."""
    name = pin["name"]
    only_legacy = sorted({_req_name(r) for r in legacy_requirements(app_dir)}
                         - pyproject_dependency_names(app_dir))
    if only_legacy:
        log(f"{name}: WARNING requirements.txt lists {', '.join(only_legacy)}, which pyproject.toml "
            "does not; the build installs them, but bench alone would not. Move them to "
            "[project].dependencies")
    for key, what in (("apt", "Debian packages (runtime)"), ("apt_build", "Debian packages (build only)")):
        if pin.get(key):
            log(f"{name}: {what}: {' '.join(pin[key])}")


def frozen_constraints(path: Path) -> Path:
    """Constraints pinning every package already in the bench env (Frappe's resolved set), so
    an app's requirements.txt can add packages but never change one Frappe installed."""
    out = run(["uv", "pip", "freeze", "--python", str(BENCH / "env/bin/python")], cwd=BENCH, capture=True)
    lines = [l for l in out.splitlines() if l and not l.startswith(("-e", "#")) and " @ " not in l]
    path.write_text("\n".join(lines) + "\n")
    return path


def install_legacy_requirements(app_dir: Path, name: str, constraints: Path, apps: set[str]) -> None:
    # Bench apps (frappe, other custom apps) are installed from their checkouts, never PyPI.
    reqs = [r for r in legacy_requirements(app_dir) if _req_name(r) not in {a.replace("_", "-") for a in apps}]
    if not reqs:
        return
    if not constraints.is_file():
        # Taken before the first requirements.txt install: Frappe's set plus what earlier
        # apps' pyproject dependencies added.
        frozen_constraints(constraints)
    req_file = constraints.parent / f"{name}-requirements.txt"
    req_file.write_text("\n".join(reqs) + "\n")
    log(f"{name}: installing requirements.txt ({len(reqs)} line(s)) with Frappe's packages held")
    try:
        run(["uv", "pip", "install", "--python", str(BENCH / "env/bin/python"),
             "-r", str(req_file), "-c", str(constraints)], cwd=BENCH)
    except BuildError:
        raise BuildError(f"{name}: requirements.txt cannot be installed without changing a package "
                         "Frappe pins (or a package does not exist); see the resolver output above") from None


def _guarded_by_import_error(handlers: list[ast.ExceptHandler]) -> bool:
    names = set()
    for h in handlers:
        if h.type is None:
            return True
        for t in (h.type.elts if isinstance(h.type, ast.Tuple) else [h.type]):
            if isinstance(t, ast.Name):
                names.add(t.id)
            elif isinstance(t, ast.Attribute):
                names.add(t.attr)
    return bool(names & {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"})


def collect_imports(source: str) -> list[tuple[str, int, bool]]:
    """(top-level module, line, module_level) for each absolute import that is not optional:
    not inside try/except ImportError and not under `if TYPE_CHECKING`."""
    tree = ast.parse(source)
    found: list[tuple[str, int, bool]] = []

    def visit(node: ast.AST, in_func: bool) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, ast.Try) and _guarded_by_import_error(child.handlers):
                for part in (child.orelse, child.finalbody):
                    for stmt in part:
                        visit_stmt(stmt, in_func)
                for h in child.handlers:
                    visit(h, in_func)
                continue
            if isinstance(child, ast.If):
                test = ast.unparse(child.test)
                if "TYPE_CHECKING" in test:
                    for stmt in child.orelse:
                        visit_stmt(stmt, in_func)
                    continue
            visit_stmt(child, in_func)

    def visit_stmt(node: ast.AST, in_func: bool) -> None:
        if isinstance(node, ast.Import):
            for a in node.names:
                found.append((a.name.split(".")[0], node.lineno, not in_func))
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                found.append((node.module.split(".")[0], node.lineno, not in_func))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
            visit(node, True)
        else:
            visit(node, in_func)

    visit(tree, False)
    return found


def check_imports(app_dir: Path, name: str, local: set[str]) -> None:
    """Every module the app imports must be installed in the bench env. Runs on the env's
    Python, after the app and its dependencies are installed. find_spec on a top-level name
    locates it without importing (running) it."""
    import importlib.util
    skip = set(sys.stdlib_module_names) | local | {"__future__"}
    skip |= {p.name for p in app_dir.iterdir() if (p / "__init__.py").is_file()}
    missing: dict[str, list[str]] = {}
    nested: dict[str, list[str]] = {}
    for py in sorted((app_dir / name).rglob("*.py")):
        if "node_modules" in py.parts:
            continue
        try:
            imports = collect_imports(py.read_text(errors="ignore"))
        except SyntaxError as e:
            raise BuildError(f"{name}: {py.relative_to(app_dir)} line {e.lineno}: syntax error") from None
        # Test files may import dev-only packages (not installed in production): warn only.
        is_test = "tests" in py.parts or py.name.startswith("test_") or py.name.endswith("_test.py")
        for mod, line, module_level in imports:
            if mod in skip or importlib.util.find_spec(mod) is not None:
                continue
            # A script-style import of a module next to the file (its folder on sys.path).
            if (py.parent / f"{mod}.py").is_file() or (py.parent / mod / "__init__.py").is_file():
                continue
            where = f"{py.relative_to(app_dir)}:{line}"
            (missing if module_level and not is_test else nested).setdefault(mod, []).append(where)
    for mod, places in nested.items():
        log(f"{name}: WARNING imports '{mod}' in a function or a test ({places[0]}"
            f"{' +%d more' % (len(places) - 1) if len(places) > 1 else ''}), and it is not installed")
    if missing:
        lines = [f"'{m}' (first at {p[0]}{', +%d more' % (len(p) - 1) if len(p) > 1 else ''})"
                 for m, p in sorted(missing.items())]
        raise BuildError(
            f"{name} imports modules that are not installed:\n  - " + "\n  - ".join(lines) +
            "\nAdd the package that provides each one to the app's pyproject.toml "
            "[project].dependencies (e.g. 'dns' comes from dnspython). If it needs a system "
            "library, list that Debian package under 'apt' for this app.")
    log(f"{name}: imports OK")


# --------------------------------------------------------------------------- git


def git(app_dir: Path, *args: str, capture: bool = False) -> str:
    # The only commands that get git_env() (the token, if one is configured).
    return run(["git", "-C", str(app_dir), *args], capture=capture, env=git_env())


def verify_head(app_dir: Path, pin: dict) -> None:
    head = git(app_dir, "rev-parse", "HEAD", capture=True)
    if head != pin["commit"]:
        raise BuildError(f"{pin['name']}: HEAD {head} != pinned {pin['commit']}")
    log(f"{pin['name']}: HEAD verified = {head}")


def ensure_commit(app_dir: Path, pin: dict) -> bool:
    """Make app_dir's HEAD the pinned commit. Returns True if a checkout was needed."""
    head = git(app_dir, "rev-parse", "HEAD", capture=True)
    changed = False
    if head != pin["commit"]:
        log(f"{pin['name']}: {pin['branch']} is at {head[:12]}, fetching pinned {pin['commit'][:12]}")
        remote = git(app_dir, "remote", capture=True).split()[0]
        git(app_dir, "fetch", "--depth=1", "--no-tags", remote, pin["commit"])
        git(app_dir, "checkout", "--quiet", "--detach", "FETCH_HEAD")
        changed = True
    verify_head(app_dir, pin)
    return changed


def fetch_at_commit(url: str, commit: str, dest: Path) -> None:
    dest.mkdir(parents=True)
    git(dest, "init", "--quiet")
    git(dest, "fetch", "--quiet", "--depth=1", "--filter=blob:none", url, commit)
    git(dest, "checkout", "--quiet", "--detach", "FETCH_HEAD")
    head = git(dest, "rev-parse", "HEAD", capture=True)
    if head != commit:
        raise BuildError(f"{url}: fetched {head}, expected {commit}")


def fetch_source(pin: dict, dest: Path) -> None:
    """Full checkout of the pinned commit, on a local branch named like the pin's branch (what
    `bench get-app --branch` clones from it). No remote is configured: nothing to leak."""
    dest.mkdir(parents=True)
    git(dest, "init", "--quiet")
    git(dest, "fetch", "--quiet", "--depth=1", "--no-tags", pin["url"], pin["commit"])
    git(dest, "checkout", "--quiet", "-B", pin["branch"], "FETCH_HEAD")
    verify_head(dest, pin)


def strip_git(apps_dir: Path) -> None:
    for d in apps_dir.glob("*/.git"):
        shutil.rmtree(d) if d.is_dir() else d.unlink()


# --------------------------------------------------------------------------- bench checks


def bench_frappe_version() -> str:
    return frappe_version_from_source((BENCH / "apps/frappe/frappe/__init__.py").read_text())


def order_apps_txt(expected: list[str]) -> None:
    """bench get-app rewrites sites/apps.txt from the directory listing, which has no fixed
    order. Put it in apps.json order. Only the order changes: if the names differ, the file is
    left alone and assert_bench_apps reports it."""
    path = BENCH / "sites/apps.txt"
    current = [l.strip() for l in path.read_text().splitlines() if l.strip()]
    if current != expected and sorted(current) == sorted(expected):
        log(f"sites/apps.txt: reordered {current} -> {expected} (apps.json order)")
        path.write_text("\n".join(expected) + "\n")


def assert_bench_apps(expected: list[str]) -> None:
    on_disk = sorted(p.name for p in (BENCH / "apps").iterdir() if p.is_dir())
    apps_txt = [l.strip() for l in (BENCH / "sites/apps.txt").read_text().splitlines() if l.strip()]
    if on_disk != sorted(expected):
        raise BuildError(f"apps/ contains {on_disk}, expected {sorted(expected)}")
    if apps_txt != expected:
        raise BuildError(f"sites/apps.txt is {apps_txt}, expected {expected}")
    log(f"apps verified: {expected}")


# --------------------------------------------------------------------------- node_modules pruning

ASSET_REF = re.compile(r"assets/([a-z][a-z0-9_]*)/node_modules/((?:@[\w.-]+/)?[\w.-]+)((?:/[\w.@+-]+)*/?)")
REQUIRE = re.compile(r"""(?:require\(\s*|from\s+|import\s+)['"]([^'"./][^'"]*)['"]""")
SOURCE_EXT = {".js", ".mjs", ".cjs", ".ts", ".vue", ".html", ".py", ".jinja", ".jinja2", ".md"}
SKIP_DIRS = {"node_modules", ".git", "dist", "__pycache__", "tests", "cypress"}


def iter_sources(root: Path):
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            if Path(f).suffix in SOURCE_EXT:
                yield Path(dirpath) / f


def node_builtins() -> set[str]:
    out = subprocess.run(["node", "-p", "require('module').builtinModules.join('\\n')"],
                         text=True, capture_output=True, check=True, env=tool_env()).stdout
    return set(out.split())


def pkg_name(spec: str) -> str:
    parts = spec.split("/")
    return "/".join(parts[:2]) if spec.startswith("@") else parts[0]


def asset_references(bench: Path) -> dict[str, list[tuple[str, str]]]:
    """app -> [(package, full path after node_modules/)] referenced as /assets/<app>/node_modules/..."""
    refs: dict[str, list[tuple[str, str]]] = {}
    for app in (bench / "apps").iterdir():
        for f in iter_sources(app):
            for m in ASSET_REF.finditer(f.read_text(errors="ignore")):
                refs.setdefault(m.group(1), []).append((m.group(2), m.group(2) + m.group(3)))
    return refs


def runtime_requires(app_dir: Path, builtins: set[str]) -> set[str]:
    """Bare packages required by frappe's Node runtime (socketio)."""
    files = [app_dir / "socketio.js", app_dir / "node_utils.js"]
    files += [p for p in (app_dir / "realtime").rglob("*.js") if "node_modules" not in p.parts] \
        if (app_dir / "realtime").is_dir() else []
    pkgs = set()
    for f in files:
        if f.is_file():
            for m in REQUIRE.finditer(f.read_text()):
                spec = m.group(1)
                if spec.startswith("node:") or pkg_name(spec) in builtins:
                    continue
                pkgs.add(pkg_name(spec))
    return pkgs


def dependency_closure(nm: Path, roots: set[str]) -> set[str]:
    """Top-level packages of `nm` that `roots` need at runtime. Dependencies are resolved the
    way Node does: from the package's own node_modules upwards. A package nested under a kept
    package stays with it, and its own dependencies are followed too (they often resolve to
    the top level)."""
    keep: set[str] = set()
    seen: set[Path] = set()
    todo: list[Path] = []
    for name in roots:
        if not (nm / name).is_dir():
            raise BuildError(f"node package '{name}' is needed at runtime but missing from {nm}")
        todo.append(nm / name)
    while todo:
        pdir = todo.pop()
        if pdir in seen:
            continue
        seen.add(pdir)
        rel = pdir.relative_to(nm).parts
        top = "/".join(rel[:2]) if rel[0].startswith("@") else rel[0]
        keep.add(top)
        try:
            meta = json.loads((pdir / "package.json").read_text())
        except (OSError, json.JSONDecodeError):
            continue
        deps = {**meta.get("dependencies", {}), **meta.get("optionalDependencies", {}),
                **meta.get("peerDependencies", {})}
        for dep in deps:
            found = None
            for base in (pdir, *pdir.parents):
                if base == nm:
                    found = nm / dep if (nm / dep).is_dir() else None
                    break
                if (base / "node_modules" / dep).is_dir():
                    found = base / "node_modules" / dep
                    break
            if found is not None:
                todo.append(found)
            elif dep in meta.get("dependencies", {}):
                name = "/".join(pdir.relative_to(nm).parts)
                raise BuildError(f"'{name}' needs '{dep}', which is not installed")
    return keep


def du(path: Path) -> int:
    total = 0
    for dirpath, _, files in os.walk(path):
        for f in files:
            fp = os.path.join(dirpath, f)
            if not os.path.islink(fp):
                total += os.path.getsize(fp)
    return total


def prune_node_modules(app: str, extra_keep: set[str] = frozenset()) -> None:
    app_dir = BENCH / "apps" / app
    nm = app_dir / "node_modules"
    if not nm.is_dir():
        return
    refs = asset_references(BENCH).get(app, [])
    roots = {pkg for pkg, _ in refs} | set(extra_keep)
    if app == "frappe":
        roots |= runtime_requires(app_dir, node_builtins())
    keep = dependency_closure(nm, roots)
    before = du(nm)
    if not keep:
        shutil.rmtree(nm)
        log(f"{app}: node_modules removed ({before / 1e6:.0f} MB), nothing needed at runtime")
        return
    removed = 0
    for entry in list(nm.iterdir()):
        if entry.name.startswith("@") and entry.is_dir():
            for sub in list(entry.iterdir()):
                if f"{entry.name}/{sub.name}" not in keep:
                    shutil.rmtree(sub) if sub.is_dir() and not sub.is_symlink() else sub.unlink()
                    removed += 1
            if not any(entry.iterdir()):
                entry.rmdir()
        elif entry.name not in keep:
            shutil.rmtree(entry) if entry.is_dir() and not entry.is_symlink() else entry.unlink()
            removed += 1
    for _, full in refs:
        if "{" not in full and not (nm / full).exists():
            raise BuildError(f"{app}: /assets/{app}/node_modules/{full} is referenced but missing after pruning")
    log(f"{app}: node_modules {before / 1e6:.0f} MB -> {du(nm) / 1e6:.0f} MB; "
        f"kept {len(keep)} packages, removed {removed}; runtime roots: {sorted(roots)}")


# --------------------------------------------------------------------------- snapshots / delta


def snapshot(paths: list[Path]) -> dict[str, tuple]:
    snap: dict[str, tuple] = {}
    for root in paths:
        if root.is_file() or root.is_symlink():
            items = [root]
        elif root.is_dir():
            items = []
            for dirpath, dirnames, files in os.walk(root):
                for n in dirnames:
                    if os.path.islink(os.path.join(dirpath, n)):
                        items.append(Path(dirpath) / n)
                items += [Path(dirpath) / f for f in files]
        else:
            continue
        for p in items:
            rel = str(p.relative_to(BENCH))
            if p.is_symlink():
                snap[rel] = ("link", os.readlink(p))
            else:
                h = hashlib.sha256(p.read_bytes()).hexdigest()
                snap[rel] = ("file", h, p.stat().st_mode & 0o7777)
    return snap


def copy_into_delta(rel: str, dest_rel: str | None = None) -> None:
    src, dst = BENCH / rel, DELTA / (dest_rel or rel)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        if dst.is_symlink() or dst.exists():
            dst.unlink()
        os.symlink(os.readlink(src), dst)
    elif src.is_dir():
        shutil.copytree(src, dst, symlinks=True, dirs_exist_ok=True)
    else:
        shutil.copy2(src, dst)


# --------------------------------------------------------------------------- commands


def cmd_core() -> None:
    pin = {k: os.environ[f"FRAPPE_{k.upper()}"] for k in ("url", "branch", "commit")}
    pin["name"] = "frappe"
    # Frappe is public: no token in this stage (none is mounted, and none is read).
    run(["bench", "init", "--frappe-path", pin["url"], "--frappe-branch", pin["branch"],
         "--no-procfile", "--no-backups", "--skip-redis-config-generation", "--skip-assets",
         "--verbose", str(BENCH)], cwd=BENCH.parent)
    if ensure_commit(BENCH / "apps/frappe", pin):
        run(["bench", "setup", "requirements", "frappe"], cwd=BENCH)
    # FRAPPE_DOCKER_BUILD=1 (set in the Containerfile) skips the Redis cache update.
    run(["bench", "build", "--apps", "frappe"], cwd=BENCH)
    (BENCH / "sites/common_site_config.json").write_text("{}\n")
    assert_bench_apps(["frappe"])
    strip_git(BENCH / "apps")
    log(f"core done: frappe {bench_frappe_version()} at {pin['commit']}")


def remove_paths(paths) -> list[str]:
    gone = []
    for p in paths:
        p = Path(p)
        if p.is_symlink() or p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p)
        else:
            continue
        gone.append(str(p))
    return gone


def pip_paths(site_packages: Path, bin_dir: Path) -> list[Path]:
    return [site_packages / "pip", *site_packages.glob("pip-*.dist-info"), *bin_dir.glob("pip"),
            *bin_dir.glob("pip3"), *bin_dir.glob("pip3.*")]


def cmd_finalize_core() -> None:
    """Runtime copy of the core bench: prune node_modules, bake assets outside sites/,
    drop pip from the bench env (installers are build-time only; pip also vendors an old
    setuptools that scanners flag)."""
    extra = {p.strip() for p in os.environ.get("FRAPPE_NODE_MODULES_KEEP", "").split(",") if p.strip()}
    prune_node_modules("frappe", extra)
    for sp in (BENCH / "env/lib").glob("python3*/site-packages"):
        gone = remove_paths(pip_paths(sp, BENCH / "env/bin"))
        log(f"bench env: removed {len(gone)} pip path(s)")
    assets = BENCH / "sites/assets"
    shutil.copytree(assets, BENCH / "assets", symlinks=True)
    shutil.rmtree(assets)
    for cache in BENCH.parent.glob(".cache"):
        shutil.rmtree(cache, ignore_errors=True)


# ----------------------------------------------------------------- Debian packages (root)

DEBIAN_SOURCES = Path("/etc/apt/sources.list.d/debian.sources")
NODE_VERSIONS = Path("/home/frappe/.nvm/versions/node")


def env_packages(var: str) -> list[str]:
    pkgs = os.environ.get(var, "").split()
    bad = [p for p in pkgs if not APT_RE.fullmatch(p)]
    if bad:
        raise BuildError(f"{var}: not a Debian package name: {bad[0]!r}")
    return sorted(set(pkgs))


def snapshot_sources(ts: str) -> str:
    """deb822 sources for snapshot.debian.org at `ts`: every build with the same timestamp
    gets the same package versions. Signatures are still checked with Debian's keyring."""
    osr = dict(l.split("=", 1) for l in Path("/etc/os-release").read_text().splitlines() if "=" in l)
    code = osr.get("VERSION_CODENAME", "").strip('"')
    if not re.fullmatch(r"[a-z]+", code):
        raise BuildError("cannot read the Debian codename from /etc/os-release")
    common = ("Components: main\nSigned-By: /usr/share/keyrings/debian-archive-keyring.gpg\n"
              "Check-Valid-Until: no\n")
    return (f"Types: deb\nURIs: http://snapshot.debian.org/archive/debian/{ts}\n"
            f"Suites: {code} {code}-updates\n{common}\n"
            f"Types: deb\nURIs: http://snapshot.debian.org/archive/debian-security/{ts}\n"
            f"Suites: {code}-security\n{common}")


def apt(*args: str) -> None:
    env = tool_env()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    run(["apt-get", "-o", "Acquire::Retries=5", "-o", "Acquire::http::Timeout=60",
         "-o", "Dpkg::Options::=--force-confold", "-o", "Dpkg::Options::=--force-confdef", *args], env=env)


def with_snapshot(fn) -> None:
    ts = os.environ.get("DEBIAN_SNAPSHOT", "")
    if not SNAPSHOT_RE.fullmatch(ts):
        raise BuildError("DEBIAN_SNAPSHOT must look like 20261202T000000Z")
    original = DEBIAN_SOURCES.read_bytes() if DEBIAN_SOURCES.is_file() else None
    DEBIAN_SOURCES.parent.mkdir(parents=True, exist_ok=True)
    DEBIAN_SOURCES.write_text(snapshot_sources(ts))
    try:
        apt("update")
        fn()
    finally:
        if original is None:
            DEBIAN_SOURCES.unlink(missing_ok=True)
        else:
            DEBIAN_SOURCES.write_bytes(original)
        apt("clean")
        remove_paths([*Path("/var/lib/apt/lists").glob("*"), Path("/var/log/apt"),
                      *Path("/var/log").glob("dpkg.log*"), *Path("/var/log").glob("alternatives.log*"),
                      *Path("/var/cache/debconf").glob("*-old"), *Path("/var/lib/dpkg").glob("*-old")])
        log(f"Debian packages from snapshot {ts}")


def cmd_os_build() -> None:
    """Custom stage, as root: Debian packages that custom apps need only to build (headers,
    tools). They are not copied to the runtime image."""
    pkgs = env_packages("APT_BUILD_PACKAGES")
    if not pkgs:
        log("no build-only Debian packages requested")
        return
    with_snapshot(lambda: apt("install", "-y", "--no-install-recommends", *pkgs))


# What nginx writes at start (its config from the template, its pid, logs and temp files).
NGINX_PATHS = ("/etc/nginx/conf.d", "/etc/nginx/nginx.conf", "/etc/nginx/snippets", "/var/log/nginx",
               "/var/lib/nginx", "/run/nginx.pid")
RUN_UID = RUN_GID = 1000


def own_nginx_paths(paths=NGINX_PATHS, chown=os.chown) -> None:
    """The charts run every container as 1000:1000. Upstream's newer base images give these
    paths to group 0 instead (for platforms that run with a random uid in group 0), so nginx
    could not write its config. Give them to 1000:1000, as the older base images did."""
    changed = 0
    for top in paths:
        top = Path(top)
        if not top.exists() and not top.is_symlink():
            continue
        for p in (top, *(top.rglob("*") if top.is_dir() and not top.is_symlink() else ())):
            st = p.lstat()
            if (st.st_uid, st.st_gid) != (RUN_UID, RUN_GID):
                chown(p, RUN_UID, RUN_GID, follow_symlinks=False)
                changed += 1
    log(f"nginx paths owned by {RUN_UID}:{RUN_GID} ({changed} changed)")


def cmd_os_runtime() -> None:
    """Runtime stage, as root: Debian security updates and the custom apps' runtime Debian
    packages, from a dated snapshot; then remove installers the running image never uses
    (npm/corepack, uv, pip). The bench CLI and setuptools stay: bench uses them."""
    pkgs = env_packages("APT_PACKAGES")

    def work():
        # --with-new-pkgs: an update that needs a new dependency (chromium does) is applied;
        # nothing is ever removed.
        apt("upgrade", "-y", "--with-new-pkgs")
        if pkgs:
            apt("install", "-y", "--no-install-recommends", *pkgs)

    with_snapshot(work)
    own_nginx_paths()
    import sysconfig
    site = Path(sysconfig.get_paths()["purelib"])
    gone = remove_paths([*pip_paths(site, Path("/usr/local/bin")), site / "uv",
                         *site.glob("uv-*.dist-info"), Path("/usr/local/bin/uv"), Path("/usr/local/bin/uvx")])
    for node in NODE_VERSIONS.glob("v*"):
        gone += remove_paths([node / "lib/node_modules/npm", node / "lib/node_modules/corepack",
                              *(node / "bin" / b for b in ("npm", "npx", "corepack", "pnpm", "pnpx"))])
    log(f"removed {len(gone)} installer path(s): npm, corepack, uv, pip")
    if pkgs:
        log(f"installed Debian packages: {' '.join(pkgs)}")


def cmd_fetch_custom() -> None:
    """Build step 1 (the only one with the token secret mounted): run nothing but git.
    Checks out every custom app at its pinned commit into SRC/<name>."""
    apps = custom_pins_from_env()
    configure_git_auth()
    if any(a.get("private") for a in apps) and not _TOKEN:
        raise BuildError("apps.json has private apps but no token was given (secret id=git_token)")
    if SRC.exists():
        shutil.rmtree(SRC)
    SRC.mkdir(parents=True)
    for pin in apps:
        fetch_source(pin, SRC / pin["name"])
    log(f"fetched {len(apps)} custom app(s) into {SRC}")


def record_resolution(apps: list[dict]) -> None:
    """sites/apps.json: the pinned branch and commit for each custom app (bench's own schema;
    it has no URL field), never the local checkout path."""
    path = BENCH / "sites/apps.json"
    states = json.loads(path.read_text())
    for pin in apps:
        state = states.get(pin["name"])
        if state is None:
            raise BuildError(f"sites/apps.json has no entry for {pin['name']}")
        state["resolution"] = {"commit_hash": pin["commit"], "branch": pin["branch"]}
    text = json.dumps(states, indent=4)
    if str(SRC) in text:
        raise BuildError(f"sites/apps.json mentions the local checkout path {SRC}")
    path.write_text(text)


def cmd_custom() -> None:
    """Build step 2 (no secret mounted): bench get-app from the local checkouts of step 1.
    bench/pip/uv/yarn/build backends get tool_env(): no token, no GIT_CONFIG_*."""
    apps = custom_pins_from_env()
    lock = os.environ.get("APPS_LOCK", "")
    frappe_version = bench_frappe_version()
    tracked = [BENCH / "env", BENCH / "sites/assets", BENCH / "sites/apps.txt", BENCH / "sites/apps.json"]
    before = snapshot(tracked)
    work = Path(tempfile.mkdtemp(prefix="bench-apps-"))
    constraints = work / "frappe-constraints.txt"
    # Frappe's resolved packages, frozen before the first app. bench get-app installs each app's
    # pyproject dependencies with these versions held (uv reads UV_CONSTRAINT), so an app with a
    # loose dependency cannot upgrade a package Frappe pins.
    held = work / "frappe-held.txt"
    expected, known = ["frappe"], {"frappe"}
    for pin in apps:
        name, src = pin["name"], SRC / pin["name"]
        if not (src / ".git").is_dir():
            raise BuildError(f"{src} is missing: run 'bench_apps.py fetch-custom' first")
        verify_head(src, pin)
        # Inspect before any of the app's code (build backend, yarn scripts) runs.
        inspect_app(src, name, frappe_version, known)
        if not held.is_file():
            frozen_constraints(held)
        try:
            run(["bench", "get-app", "--branch", pin["branch"], "--skip-assets", str(src)], cwd=BENCH,
                env={**tool_env(), "UV_CONSTRAINT": str(held)})
        except BuildError as e:
            raise BuildError(f"{e}\n{name}: its dependencies are installed with Frappe's package versions "
                             "held; if the resolver output above reports a conflict, align the app's "
                             "pins with frappe's") from None
        app_dir = BENCH / "apps" / name
        if not app_dir.is_dir():
            raise BuildError(f"bench get-app {src} did not create apps/{name}; fix 'name' in apps.json")
        verify_head(app_dir, pin)
        inspect_app(app_dir, name, frappe_version, known)
        report_extra_packages(app_dir, pin)
        install_legacy_requirements(app_dir, name, constraints, known | {name})
        expected.append(name)
        known.add(name)
    for name in expected[1:]:
        # After every app is installed: an app may import a module another app provides.
        check_imports(BENCH / "apps" / name, name, set(expected))
    shutil.rmtree(work, ignore_errors=True)
    order_apps_txt(expected)
    if apps:
        record_resolution(apps)
        run(["bench", "build", "--apps", ",".join(expected[1:])], cwd=BENCH)
    assert_bench_apps(expected)
    strip_git(BENCH / "apps")
    if SRC.exists():
        shutil.rmtree(SRC)
    for name in expected[1:]:
        prune_node_modules(name)

    after = snapshot(tracked)
    gone = sorted(k for k in before if k not in after and k.startswith("env/"))
    if gone:
        raise BuildError("custom apps removed/upgraded packages that Frappe installed; that would leave "
                         "two versions in the image. Align the app's pins with frappe's. Removed:\n  "
                         + "\n  ".join(gone[:30]))
    if DELTA.exists():
        shutil.rmtree(DELTA)
    DELTA.mkdir(parents=True)
    changed_files = [k for k, v in after.items() if before.get(k) != v]
    for rel in changed_files:
        # sites/assets lives at <bench>/assets in the final image (upstream layout).
        dest = "assets/" + rel.removeprefix("sites/assets/") if rel.startswith("sites/assets/") else rel
        copy_into_delta(rel, dest)
    for name in expected[1:]:
        copy_into_delta(f"apps/{name}")
    if lock:
        # Upstream URLs and commits from apps.json (validated on the host), not local paths.
        (DELTA / "apps.lock.json").write_text(json.dumps(json.loads(lock), indent=2) + "\n")
    log(f"custom layer: apps {expected[1:] or 'none'}, {len(changed_files)} changed bench files, "
        f"{du(DELTA) / 1e6:.1f} MB")


def cmd_validate(path: str) -> None:
    apps = load_lock(path)
    log(f"apps.json OK: {', '.join(a['name'] for a in apps)}")


def cmd_precheck(path: str) -> None:
    """Before building: fetch each custom app at its pinned commit and inspect it."""
    apps = load_lock(path)
    configure_git_auth()
    with tempfile.TemporaryDirectory() as tmp:
        frappe = apps[0]
        fdir = Path(tmp) / "frappe"
        fetch_at_commit(frappe["url"], frappe["commit"], fdir)
        version = frappe_version_from_source((fdir / "frappe/__init__.py").read_text())
        log(f"frappe {version} at {frappe['commit'][:12]}")
        if version.split(".")[0] != frappe_major(frappe["branch"]):
            raise BuildError(f"the frappe commit is version {version}, not the version its branch names; "
                             "the image would be built on the wrong base")
        known = {"frappe"}
        if len(apps) == 1:
            log("WARNING: no custom apps in apps.json; the image will contain Frappe only")
        for pin in apps[1:]:
            d = Path(tmp) / pin["name"]
            fetch_at_commit(pin["url"], pin["commit"], d)
            inspect_app(d, pin["name"], version, known)
            report_extra_packages(d, pin)
            known.add(pin["name"])
    log("precheck passed")


def cmd_build_args(path: str) -> None:
    """Print KEY=VALUE lines used by scripts/build.sh and CI."""
    apps = load_lock(path)
    frappe, custom = apps[0], apps[1:]
    lock = json.dumps(apps, separators=(",", ":"), sort_keys=True)
    pin7 = custom[0]["commit"][:7] if len(custom) == 1 else \
        ("core" if not custom else hashlib.sha256(lock.encode()).hexdigest()[:7])
    major = frappe_major(frappe["branch"])
    out = {
        "FRAPPE_MAJOR": major, "BUILD_IMAGE": BASES[major]["build"], "BASE_IMAGE": BASES[major]["base"],
        "FRAPPE_DOCKER_COMMIT": BASES[major]["frappe_docker"],
        "FRAPPE_URL": frappe["url"], "FRAPPE_BRANCH": frappe["branch"], "FRAPPE_COMMIT": frappe["commit"],
        "CUSTOM_APPS": json.dumps(custom, separators=(",", ":"), sort_keys=True),
        "APPS_LOCK": lock,
        "APP_NAMES": " ".join(a["name"] for a in apps),
        "PIN7": pin7,
        "HAS_PRIVATE": "1" if any(a.get("private") for a in custom) else "0",
        # Union over the custom apps, sorted: the runtime OS layer is rebuilt only when it changes.
        "APT_PACKAGES": " ".join(sorted({p for a in custom for p in a.get("apt", [])})),
        "APT_BUILD_PACKAGES": " ".join(sorted({p for a in custom for p in a.get("apt_build", [])})),
    }
    for k, v in out.items():
        if any(c in v for c in "\r\n\0"):
            raise BuildError(f"build-args: {k} would span several lines")
        print(f"{k}={v}")


def main(argv: list[str]) -> None:
    cmds = {"core": cmd_core, "finalize-core": cmd_finalize_core, "fetch-custom": cmd_fetch_custom,
            "custom": cmd_custom, "os-build": cmd_os_build, "os-runtime": cmd_os_runtime}
    host_cmds = {"validate": cmd_validate, "precheck": cmd_precheck, "build-args": cmd_build_args}
    if len(argv) >= 2 and argv[1] in cmds:
        cmds[argv[1]]()
    elif len(argv) == 3 and argv[1] in host_cmds:
        host_cmds[argv[1]](argv[2])
    else:
        raise SystemExit(f"usage: {argv[0]} core|finalize-core|fetch-custom|custom|os-build|os-runtime | "
                         "validate|precheck|build-args APPS_JSON")


if __name__ == "__main__":
    main(sys.argv)
