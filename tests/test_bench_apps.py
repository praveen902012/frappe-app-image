"""Unit tests for image/bench_apps.py (stdlib only).

  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("bench_apps", ROOT / "image/bench_apps.py")
bench_apps = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bench_apps)

try:
    import packaging  # noqa: F401
    HAS_PACKAGING = True
except ModuleNotFoundError:
    HAS_PACKAGING = False

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_F = "012667b9c4e7f66d5e1ff5858d2e922331d4300a"
FRAPPE = {"name": "frappe", "url": "https://github.com/frappe/frappe", "branch": "v16.35.0", "commit": SHA_F}


def app(name: str, commit: str = SHA_A, **kw) -> dict:
    return {"name": name, "url": f"https://github.com/acme/{name}", "branch": "main", "commit": commit, **kw}


class TempDirCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self._quiet = contextlib.redirect_stdout(io.StringIO())
        self._quiet.__enter__()

    def tearDown(self):
        self._quiet.__exit__(None, None, None)
        self._tmp.cleanup()

    def assertBuildError(self, fn, *args, contains: str):
        with self.assertRaises(SystemExit) as cm:
            fn(*args)
        self.assertIsInstance(cm.exception, bench_apps.BuildError)
        self.assertIn(contains, str(cm.exception.code))
        return str(cm.exception.code)


# --------------------------------------------------------------------------- load_lock


class LoadLockTest(TempDirCase):
    def write(self, apps) -> Path:
        p = self.tmp / "apps.json"
        p.write_text(json.dumps(apps))
        return p

    def test_valid(self):
        apps = [FRAPPE, app("acme_crm", private=True)]
        self.assertEqual(bench_apps.load_lock(self.write(apps)), apps)

    def test_frappe_only_is_valid(self):
        self.assertEqual(len(bench_apps.load_lock(self.write([FRAPPE]))), 1)

    def test_erpnext_is_an_app_like_any_other(self):
        # By name, and from any repository (a fork, the upstream one).
        for url in ("https://github.com/acme/erpnext", "https://github.com/frappe/erpnext.git"):
            with self.subTest(url=url):
                apps = [FRAPPE, {**app("erpnext"), "url": url}]
                self.assertEqual(bench_apps.load_lock(self.write(apps)), apps)

    def test_bad_sha(self):
        for commit in ("abc1234", "A" * 40, "g" * 40, "a" * 41, "v1.0.0"):
            with self.subTest(commit=commit):
                self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, app("x_app", commit)]),
                                      contains="full 40-character lowercase SHA")

    def test_non_https(self):
        for url in ("http://github.com/acme/x_app", "git@github.com:acme/x_app.git", "ssh://github.com/acme/x"):
            with self.subTest(url=url):
                bad = {**app("x_app"), "url": url}
                self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, bad]), contains="must be https://")

    def test_credentials_in_url(self):
        for url in ("https://user:ghp_secret@github.com/acme/x_app", "https://x-access-token@github.com/acme/x"):
            with self.subTest(url=url):
                bad = {**app("x_app"), "url": url}
                msg = self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, bad]),
                                            contains="must not contain credentials")
                self.assertNotIn("ghp_secret", msg)

    def test_frappe_not_first(self):
        self.assertBuildError(bench_apps.load_lock, self.write([app("x_app"), FRAPPE]),
                              contains="first entry must be frappe")

    def test_duplicates(self):
        self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, app("x_app"), app("x_app", SHA_B)]),
                              contains="duplicate app 'x_app'")

    def test_missing_key_unknown_key_and_bad_name(self):
        a = app("x_app")
        del a["branch"]
        self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, a]), contains="'branch' is required")
        self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, app("x_app", token="t")]),
                              contains="unknown keys")
        self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, app("X-App")]),
                              contains="Python package name")

    def test_not_a_list(self):
        self.assertBuildError(bench_apps.load_lock, self.write({}), contains="non-empty JSON list")
        self.assertBuildError(bench_apps.load_lock, self.write([]), contains="non-empty JSON list")
        (self.tmp / "broken.json").write_text("[")
        self.assertBuildError(bench_apps.load_lock, self.tmp / "broken.json", contains="cannot read")


# --------------------------------------------------------------------------- required_apps


class RequiredAppsTest(unittest.TestCase):
    def test_literal_list(self):
        self.assertEqual(bench_apps.required_apps_from_hooks('required_apps = ["frappe", "hrms"]\n', "h"),
                         ["frappe", "hrms"])

    def test_tuple_and_annotated(self):
        self.assertEqual(bench_apps.required_apps_from_hooks('required_apps: list = ("payments",)\n', "h"),
                         ["payments"])

    def test_repo_form(self):
        src = 'required_apps = ["frappe/erpnext", "https://github.com/acme/crm_app.git"]\n'
        self.assertEqual(bench_apps.required_apps_from_hooks(src, "h"), ["erpnext", "crm_app"])

    def test_absent(self):
        self.assertEqual(bench_apps.required_apps_from_hooks('app_name = "x"\n', "h"), [])

    def test_non_literal_is_an_error(self):
        for src in ('required_apps = get_apps()\n', 'required_apps = ["frappe", NAME]\n',
                    'base = []\nrequired_apps = base + ["x"]\n'):
            with self.subTest(src=src), self.assertRaises(SystemExit) as cm:
                bench_apps.required_apps_from_hooks(src, "x/hooks.py")
            self.assertIn("not a literal list", str(cm.exception.code))


# --------------------------------------------------------------------------- inspect_app


class InspectAppTest(TempDirCase):
    def make_app(self, name="acme_app", hooks='app_name = "acme_app"\n', pyproject=None, files=None) -> Path:
        d = self.tmp / name
        (d / name).mkdir(parents=True)
        (d / name / "__init__.py").write_text('__version__ = "1.0.0"\n')
        (d / name / "hooks.py").write_text(hooks)
        if pyproject is not None:
            (d / "pyproject.toml").write_text(textwrap.dedent(pyproject))
        for rel, text in (files or {}).items():
            p = d / name / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        return d

    def inspect(self, d: Path, version="16.35.0", known=frozenset({"frappe"})):
        bench_apps.inspect_app(d, d.name, version, set(known))

    def test_clean_app_passes(self):
        d = self.make_app(hooks='required_apps = ["frappe"]\n', pyproject="""
            [project]
            name = "acme_app"
            dependencies = ["requests~=2.32"]
            [tool.bench.frappe-dependencies]
            frappe = ">=16.0.0,<17.0.0"
            """, files={"api.py": "import frappe\nfrom frappe import _\n# erpnext is not used here\n"})
        self.inspect(d)

    def test_missing_hooks(self):
        d = self.make_app()
        (d / d.name / "hooks.py").unlink()
        self.assertBuildError(self.inspect, d, contains="hooks.py not found")

    def test_erpnext_in_required_apps(self):
        for hooks in ('required_apps = ["erpnext"]\n', 'required_apps = ["frappe/erpnext"]\n'):
            with self.subTest(hooks=hooks):
                d = self.make_app(name=f"a{abs(hash(hooks))}", hooks=hooks)
                self.assertBuildError(self.inspect, d, contains="requires app 'erpnext'")
                self.inspect(d, known={"frappe", "erpnext"})

    def test_unknown_required_app(self):
        d = self.make_app(hooks='required_apps = ["hrms"]\n')
        self.assertBuildError(self.inspect, d, contains="requires app 'hrms'")
        self.inspect(d, known={"frappe", "hrms"})

    def test_erpnext_in_pyproject_dependencies(self):
        d = self.make_app(pyproject="""
            [project]
            name = "acme_app"
            dependencies = ["ERPNext>=16"]
            """)
        self.assertBuildError(self.inspect, d, contains="Python dependency on ERPNext")
        self.inspect(d, known={"frappe", "erpnext"})

    def test_erpnext_in_frappe_dependencies(self):
        d = self.make_app(pyproject="""
            [project]
            name = "acme_app"
            [tool.bench.frappe-dependencies]
            erpnext = ">=16.0.0"
            """)
        self.assertBuildError(self.inspect, d, contains="frappe-dependencies] requires app 'erpnext'")
        self.inspect(d, known={"frappe", "erpnext"})

    def test_erpnext_in_requirements_txt(self):
        d = self.make_app()
        (d / "requirements.txt").write_text("# deps\nerpnext @ git+https://github.com/frappe/erpnext\n")
        self.assertBuildError(self.inspect, d, contains="Python dependency on ERPNext")
        self.inspect(d, known={"frappe", "erpnext"})

    def test_import_erpnext_in_code(self):
        for code in ("import erpnext\n", "from erpnext.accounts import utils\n",
                     "def f():\n    from erpnext import get_default_company\n"):
            with self.subTest(code=code):
                d = self.make_app(name=f"a{abs(hash(code))}", files={"overrides/x.py": code})
                self.assertBuildError(self.inspect, d, contains="Python code imports erpnext")
                self.inspect(d, known={"frappe", "erpnext"})

    def test_erpnext_itself_passes(self):
        # ERPNext imports itself and needs nothing but Frappe.
        d = self.make_app(name="erpnext", hooks='required_apps = ["frappe/frappe"]\n',
                          files={"accounts/x.py": "import erpnext\nfrom erpnext.accounts import utils\n"})
        self.inspect(d)

    def test_erpnext_mentioned_but_not_imported(self):
        d = self.make_app(files={"x.py": 'NOTE = "works without erpnext"\nimport erpnext_helpers_x\n'})
        # "import erpnext_helpers_x" is a different module (word boundary).
        self.inspect(d)

    @unittest.skipUnless(HAS_PACKAGING, "packaging is not importable")
    def test_frappe_spec_mismatch(self):
        d = self.make_app(pyproject="""
            [project]
            name = "acme_app"
            [tool.bench.frappe-dependencies]
            frappe = ">=17.0.0,<18.0.0"
            """)
        self.assertBuildError(self.inspect, d, contains="needs frappe >=17.0.0,<18.0.0, but the image pins frappe 16.35.0")

    @unittest.skipUnless(HAS_PACKAGING, "packaging is not importable")
    def test_frappe_spec_match_and_prerelease(self):
        d = self.make_app(pyproject="""
            [project]
            name = "acme_app"
            [tool.bench.frappe-dependencies]
            frappe = ">=16.0.0-dev,<17.0.0"
            """)
        self.inspect(d)

    def test_spec_allows_without_packaging_returns_none_or_bool(self):
        result = bench_apps.spec_allows(">=16,<17", "16.35.0")
        self.assertIn(result, (None, True) if not HAS_PACKAGING else (True,))


# --------------------------------------------------------------------------- build-args


class BuildArgsTest(TempDirCase):
    def build_args(self, apps) -> dict[str, str]:
        p = self.tmp / "apps.json"
        p.write_text(json.dumps(apps))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bench_apps.cmd_build_args(str(p))
        return dict(line.split("=", 1) for line in buf.getvalue().splitlines())

    def test_frappe_only(self):
        out = self.build_args([FRAPPE])
        self.assertEqual(out["PIN7"], "core")
        self.assertEqual(out["CUSTOM_APPS"], "[]")
        self.assertEqual(out["APP_NAMES"], "frappe")
        self.assertEqual(out["HAS_PRIVATE"], "0")
        self.assertEqual((out["FRAPPE_URL"], out["FRAPPE_BRANCH"], out["FRAPPE_COMMIT"]),
                         (FRAPPE["url"], FRAPPE["branch"], FRAPPE["commit"]))

    def test_one_custom_app_uses_its_commit(self):
        out = self.build_args([FRAPPE, app("acme_app", "1234567" + "0" * 33)])
        self.assertEqual(out["PIN7"], "1234567")
        self.assertEqual(json.loads(out["CUSTOM_APPS"])[0]["name"], "acme_app")
        self.assertEqual(out["APP_NAMES"], "frappe acme_app")

    def test_several_apps_hash_the_lock(self):
        apps = [FRAPPE, app("acme_a", SHA_A), app("acme_b", SHA_B, private=True)]
        out = self.build_args(apps)
        lock = json.dumps(apps, separators=(",", ":"), sort_keys=True)
        self.assertEqual(out["PIN7"], hashlib.sha256(lock.encode()).hexdigest()[:7])
        self.assertEqual(out["APPS_LOCK"], lock)
        self.assertEqual(out["HAS_PRIVATE"], "1")
        # Any pin change changes PIN7 (and so the tag).
        out2 = self.build_args([FRAPPE, app("acme_a", SHA_A), app("acme_b", "c" * 40, private=True)])
        self.assertNotEqual(out["PIN7"], out2["PIN7"])

    def test_values_are_single_line(self):
        out = self.build_args([FRAPPE, app("acme_a"), app("acme_b", SHA_B)])
        self.assertEqual(set(out), {"FRAPPE_MAJOR", "BUILD_IMAGE", "BASE_IMAGE", "FRAPPE_DOCKER_COMMIT", "FRAPPE_URL", "FRAPPE_BRANCH", "FRAPPE_COMMIT", "CUSTOM_APPS",
                                    "APPS_LOCK", "APP_NAMES", "PIN7", "HAS_PRIVATE",
                                    "APT_PACKAGES", "APT_BUILD_PACKAGES"})

    def test_invalid_apps_json_is_rejected(self):
        bad = {**app("acme_crm"), "url": "http://github.com/acme/acme_crm"}
        self.assertBuildError(self.build_args, [FRAPPE, bad], contains="url must be https://")


# --------------------------------------------------------------------------- url / branch validation


class ValidationRegexTest(TempDirCase):
    def write(self, apps) -> Path:
        p = self.tmp / "apps.json"
        p.write_text(json.dumps(apps))
        return p

    def test_good_urls_and_branches(self):
        for url in ("https://github.com/acme/acme_crm", "https://github.com/acme/secret-app.git",
                    "https://gitlab.example.com/group/sub/app_x", "https://fixtures.invalid/x_app"):
            for branch in ("main", "version-16", "v1.4.0", "release/2026.12", "feature/a_b-c"):
                with self.subTest(url=url, branch=branch):
                    bench_apps.load_lock(self.write([FRAPPE, {**app("x_app"), "url": url, "branch": branch}]))

    def test_bad_urls(self):
        for url in ("https://github.com/acme/x app", "https://github.com/acme/x\tapp", "https://github.com/acme/x\napp",
                    "https://github.com:443/acme/x", "https://github.com/acme/x?ref=main", "https://github.com/acme/x#frag",
                    "https://github.com", "https://github.com/", "https://github.com/acme/x/", "https://github.com/acme/%2e%2e",
                    "https://github.com/acme/x\x00", "https://gi_thub.com/acme/x", " https://github.com/acme/x"):
            with self.subTest(url=url):
                msg = self.assertBuildError(bench_apps.load_lock,
                                            self.write([FRAPPE, {**app("x_app"), "url": url}]), contains="url must")
                self.assertNotIn(url.strip(), msg)  # values are never echoed

    def test_bad_branches(self):
        for branch in ("-main", "--upload-pack=x", "main..x", "a//b", "/main", "main/", "main.", "x.lock", ".hidden",
                       "main branch", "main\n", "ma\tin", "ma\x1bin", "a" * 101, "ref~1", "ref^", "a:b", "*", "a@{1}"):
            with self.subTest(branch=branch):
                msg = self.assertBuildError(bench_apps.load_lock,
                                            self.write([FRAPPE, {**app("x_app"), "branch": branch}]),
                                            contains="branch must match")
                self.assertNotIn(branch, msg.split("invalid apps.json", 1)[1].replace("[A-Za-z0-9._/-]", ""))

    def test_frappe_url_must_be_upstream(self):
        for url in ("https://github.com/acme/frappe", "https://github.com/frappe/frappe-fork",
                    "https://gitlab.com/frappe/frappe"):
            with self.subTest(url=url):
                self.assertBuildError(bench_apps.load_lock, self.write([{**FRAPPE, "url": url}]),
                                      contains="frappe url must be https://github.com/frappe/frappe")
        bench_apps.load_lock(self.write([{**FRAPPE, "url": "https://github.com/frappe/frappe.git"}]))

    def test_non_string_values_and_private(self):
        self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, {**app("x_app"), "name": ["x"]}]),
                              contains="'name' is required")
        self.assertBuildError(bench_apps.load_lock, self.write([FRAPPE, app("x_app", private="yes")]),
                              contains="private must be true or false")

    def test_custom_apps_build_arg_is_revalidated(self):
        with mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps([{**app("x_app"), "branch": "-x"}])}):
            self.assertBuildError(bench_apps.custom_pins_from_env, contains="branch must match")
        with mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps([FRAPPE])}):
            self.assertBuildError(bench_apps.custom_pins_from_env, contains="must not contain frappe")
        with mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps([app("x_app")])}):
            self.assertEqual(bench_apps.custom_pins_from_env(), [app("x_app")])


# --------------------------------------------------------------------------- token isolation

TOKEN = "ghs_FAKE0123456789abcdef"
TOKEN_B64 = base64.b64encode(f"x-access-token:{TOKEN}".encode()).decode()


class FakeProcs:
    """Stands in for subprocess.run: records (argv, env) and fakes git/bench/node."""

    def __init__(self, bench: Path, commits: dict[str, str]):
        self.calls: list[tuple[list[str], dict]] = []
        self.bench, self.commits = bench, commits

    def __call__(self, cmd, cwd=None, env=None, **kw):
        assert env is not None, f"subprocess without an explicit env: {cmd}"
        self.calls.append((list(cmd), dict(env)))
        out = ""
        if cmd[0] == "git":
            d = Path(cmd[2])
            if cmd[3] == "init":
                (d / ".git").mkdir(parents=True, exist_ok=True)
            elif cmd[3] == "rev-parse":
                out = self.commits[d.name] + "\n"
        elif cmd[:2] == ["bench", "get-app"]:
            src = Path(cmd[-1])
            dst = self.bench / "apps" / src.name
            shutil.copytree(src, dst)
            (self.bench / "sites/apps.txt").write_text(
                (self.bench / "sites/apps.txt").read_text().rstrip("\n") + f"\n{src.name}")
            states = json.loads((self.bench / "sites/apps.json").read_text())
            # What bench writes: branch + `git rev-parse <branch>`; the test pretends it is stale.
            states[src.name] = {"is_repo": True, "resolution": {"commit_hash": "stale", "branch": "x"},
                                "required": [], "idx": len(states) + 1, "version": "1.0.0"}
            (self.bench / "sites/apps.json").write_text(json.dumps(states))
            (self.bench / "env/lib").mkdir(parents=True, exist_ok=True)
            (self.bench / f"env/lib/{src.name}.pth").write_text(str(dst) + "\n")
        elif cmd[0] == "node":
            out = "fs\npath\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")

    def non_git(self):
        return [(c, e) for c, e in self.calls if c[0] != "git"]


class TokenIsolationTest(TempDirCase):
    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {
            "GIT_TOKEN": TOKEN, "GIT_TOKEN_FILE": str(self.tmp / "no-such-file"),
            # caller's own git config (e.g. the control app's insteadOf fixtures) must reach git
            "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "url.file:///x/.insteadOf",
            "GIT_CONFIG_VALUE_0": "https://fixtures.invalid/", "GITHUB_TOKEN": "other-secret"})
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(setattr, bench_apps, "_TOKEN", "")

    def assertNoToken(self, env: dict, what: str):
        leaked = [k for k in env if bench_apps.SECRET_ENV_RE.match(k)]
        leaked += [k for k, v in env.items() if TOKEN in v or TOKEN_B64 in v or "other-secret" in v]
        self.assertEqual(leaked, [], f"{what} got {leaked}")

    def test_configure_git_auth_leaves_os_environ_alone(self):
        before = {k: v for k, v in os.environ.items() if k != "GIT_TOKEN"}
        bench_apps.configure_git_auth()
        self.assertEqual(dict(os.environ), before)  # nothing added; GIT_TOKEN removed
        self.assertEqual(bench_apps._TOKEN, TOKEN)

    def test_git_env_appends_header_after_callers_config(self):
        bench_apps.configure_git_auth()
        env = bench_apps.git_env()
        self.assertEqual(env["GIT_CONFIG_COUNT"], "2")
        self.assertEqual(env["GIT_CONFIG_KEY_0"], "url.file:///x/.insteadOf")
        self.assertEqual(env["GIT_CONFIG_KEY_1"], "http.https://github.com/.extraheader")
        self.assertEqual(env["GIT_CONFIG_VALUE_1"], f"AUTHORIZATION: basic {TOKEN_B64}")
        self.assertNotIn("GIT_TOKEN", env)
        self.assertNoToken(bench_apps.tool_env(), "tool_env")

    def test_run_defaults_to_tool_env_and_git_gets_token(self):
        bench_apps.configure_git_auth()
        fake = FakeProcs(self.tmp, {"repo": SHA_A})
        with mock.patch.object(bench_apps.subprocess, "run", fake):
            bench_apps.run(["bench", "build", "--apps", "x"])
            bench_apps.run(["yarn", "install"])
            bench_apps.node_builtins()
            bench_apps.git(self.tmp / "repo", "fetch", "https://github.com/acme/x", SHA_A)
        for cmd, env in fake.non_git():
            self.assertNoToken(env, cmd[0])
        git_envs = [e for c, e in fake.calls if c[0] == "git"]
        self.assertEqual(len(git_envs), 1)
        self.assertIn(TOKEN_B64, git_envs[0]["GIT_CONFIG_VALUE_1"])
        for cmd, _ in fake.calls:  # never on a command line
            self.assertFalse(any(TOKEN in a or TOKEN_B64 in a for a in cmd), cmd)

    def make_bench(self) -> Path:
        bench = self.tmp / "bench"
        (bench / "apps/frappe/frappe").mkdir(parents=True)
        (bench / "apps/frappe/frappe/__init__.py").write_text('__version__ = "16.35.0"\n')
        (bench / "sites").mkdir()
        (bench / "sites/apps.txt").write_text("frappe")
        (bench / "sites/apps.json").write_text(json.dumps({"frappe": {"resolution": {}, "idx": 1}}))
        (bench / "env").mkdir()
        return bench

    def test_fetch_custom_then_custom(self):
        """The build's two steps: only git ever sees the token; bench get-app gets the local
        checkout; sites/apps.json and apps.lock.json carry the pins, not the local path."""
        bench, src, delta = self.make_bench(), self.tmp / "src", self.tmp / "delta"
        pins = [app("acme_a", SHA_A, private=True), app("acme_b", SHA_B)]
        lock = json.dumps([FRAPPE, *pins])
        fake = FakeProcs(bench, {"acme_a": SHA_A, "acme_b": SHA_B})

        def fake_git(*args, **kw):  # git init/fetch/checkout create the app's files
            res = fake(*args, **kw)
            cmd = args[0]
            if cmd[0] == "git" and cmd[3] == "checkout":
                d = Path(cmd[2])
                (d / d.name).mkdir(exist_ok=True)
                hooks = 'required_apps = ["frappe", "acme_a"]\n' if d.name == "acme_b" else ""
                (d / d.name / "hooks.py").write_text(hooks)
            return res

        with mock.patch.multiple(bench_apps, BENCH=bench, SRC=src, DELTA=delta), \
                mock.patch.object(bench_apps.subprocess, "run", fake_git), \
                mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps(pins), "APPS_LOCK": lock}):
            bench_apps.cmd_fetch_custom()
            self.assertEqual(sorted(p.name for p in src.iterdir()), ["acme_a", "acme_b"])
            bench_apps.cmd_custom()

        git_calls = [c for c, _ in fake.calls if c[0] == "git"]
        fetches = [c for c in git_calls if c[3] == "fetch"]
        self.assertEqual([c[-2:] for c in fetches], [[p["url"], p["commit"]] for p in pins])
        self.assertIn(["checkout", "--quiet", "-B", "main", "FETCH_HEAD"], [c[3:] for c in git_calls])
        get_apps = [c for c, _ in fake.non_git() if c[:2] == ["bench", "get-app"]]
        self.assertEqual(get_apps, [["bench", "get-app", "--branch", "main", "--skip-assets", str(src / p["name"])]
                                    for p in pins])
        # Frappe's packages are frozen once, before the first app, and held for every get-app.
        freezes = [i for i, (c, _) in enumerate(fake.non_git()) if c[:3] == ["uv", "pip", "freeze"]]
        first_get_app = [c for c, _ in fake.non_git()].index(get_apps[0])
        self.assertEqual(len(freezes), 1)
        self.assertLess(freezes[0], first_get_app)
        held = {env.get("UV_CONSTRAINT") for c, env in fake.non_git() if c[:2] == ["bench", "get-app"]}
        self.assertEqual(len(held), 1)
        self.assertTrue(held.pop().endswith("frappe-held.txt"))
        self.assertTrue(fake.non_git())
        for cmd, env in fake.non_git():
            self.assertNoToken(env, " ".join(cmd[:2]))
        self.assertFalse(src.exists(), "local checkouts are removed")
        states = json.loads((delta / "sites/apps.json").read_text())
        self.assertEqual(states["acme_a"]["resolution"], {"commit_hash": SHA_A, "branch": "main"})
        self.assertEqual(states["acme_b"]["resolution"], {"commit_hash": SHA_B, "branch": "main"})
        self.assertNotIn(str(src), (delta / "sites/apps.json").read_text())
        self.assertEqual(json.loads((delta / "apps.lock.json").read_text()), [FRAPPE, *pins])
        self.assertEqual((delta / "sites/apps.txt").read_text().split(), ["frappe", "acme_a", "acme_b"])

    def test_fetch_custom_requires_token_for_private_apps(self):
        os.environ.pop("GIT_TOKEN")
        with mock.patch.multiple(bench_apps, SRC=self.tmp / "src"), \
                mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps([app("acme_a", private=True)])}):
            self.assertBuildError(bench_apps.cmd_fetch_custom, contains="no token was given")

    def test_custom_refuses_without_fetched_checkout(self):
        bench = self.make_bench()
        with mock.patch.multiple(bench_apps, BENCH=bench, SRC=self.tmp / "src", DELTA=self.tmp / "delta"), \
                mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps([app("acme_a")])}):
            self.assertBuildError(bench_apps.cmd_custom, contains="run 'bench_apps.py fetch-custom' first")

    def test_custom_rejects_wrong_head(self):
        bench, src = self.make_bench(), self.tmp / "src"
        (src / "acme_a/.git").mkdir(parents=True)
        fake = FakeProcs(bench, {"acme_a": SHA_B})
        with mock.patch.multiple(bench_apps, BENCH=bench, SRC=src, DELTA=self.tmp / "delta"), \
                mock.patch.object(bench_apps.subprocess, "run", fake), \
                mock.patch.dict(os.environ, {"CUSTOM_APPS": json.dumps([app("acme_a", SHA_A)])}):
            self.assertBuildError(bench_apps.cmd_custom, contains=f"HEAD {SHA_B} != pinned {SHA_A}")
        self.assertEqual([c for c, _ in fake.non_git()], [], "nothing but git ran")


# --------------------------------------------------------------------------- extra packages


class AptKeysTest(TempDirCase):
    def errors(self, entry, where="x"):
        return bench_apps.validate_entry(entry, where)

    def test_good(self):
        self.assertEqual(self.errors(app("a_app", apt=["libmagic1", "poppler-utils", "libstdc++6"],
                                         apt_build=["libmagic-dev"])), [])

    def test_bad(self):
        cases = {"not a list": "libmagic1", "version": ["libmagic1=5"], "option": ["-oFoo"],
                 "upper": ["LibMagic"], "space": ["a b"], "dup": ["aa", "aa"],
                 "too many": [f"p{i:02d}" for i in range(41)], "non-str": [1]}
        for what, value in cases.items():
            with self.subTest(what):
                self.assertTrue(self.errors(app("a_app", apt=value)), what)

    def test_not_on_frappe(self):
        p = self.tmp / "apps.json"
        p.write_text(json.dumps([{**FRAPPE, "apt": ["x1"]}, app("a_app")]))
        self.assertBuildError(bench_apps.load_lock, p, contains="frappe's system packages")

    def test_build_args_union_sorted(self):
        p = self.tmp / "apps.json"
        p.write_text(json.dumps([FRAPPE, app("a_app", apt=["zz1", "aa1"], apt_build=["dev1"]),
                                 app("b_app", SHA_B, apt=["aa1", "mm1"])]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bench_apps.cmd_build_args(str(p))
        out = dict(line.split("=", 1) for line in buf.getvalue().splitlines())
        self.assertEqual(out["APT_PACKAGES"], "aa1 mm1 zz1")
        self.assertEqual(out["APT_BUILD_PACKAGES"], "dev1")

    def test_env_packages(self):
        with mock.patch.dict(os.environ, {"APT_PACKAGES": "b1 a1 b1"}):
            self.assertEqual(bench_apps.env_packages("APT_PACKAGES"), ["a1", "b1"])
        with mock.patch.dict(os.environ, {"APT_PACKAGES": "a1 -y"}):
            self.assertBuildError(bench_apps.env_packages, "APT_PACKAGES", contains="not a Debian package")

    def test_snapshot_sources(self):
        with mock.patch.object(bench_apps.Path, "read_text", return_value='ID=debian\nVERSION_CODENAME=bookworm\n'):
            text = bench_apps.snapshot_sources("20261202T000000Z")
        self.assertIn("http://snapshot.debian.org/archive/debian/20261202T000000Z", text)
        self.assertIn("http://snapshot.debian.org/archive/debian-security/20261202T000000Z", text)
        self.assertIn("Suites: bookworm bookworm-updates", text)
        self.assertIn("Suites: bookworm-security", text)
        self.assertIn("Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg", text)
        self.assertTrue(bench_apps.SNAPSHOT_RE.fullmatch("20261202T000000Z"))
        self.assertFalse(bench_apps.SNAPSHOT_RE.fullmatch("20261202T000000Z\n"))

    def test_remove_paths(self):
        sp, b = self.tmp / "site", self.tmp / "bin"
        (sp / "pip").mkdir(parents=True)
        (sp / "pip-26.3.dist-info").mkdir()
        (sp / "pipx").mkdir()
        b.mkdir()
        for n in ("pip", "pip3", "pip3.14", "python3"):
            (b / n).write_text("")
        gone = bench_apps.remove_paths(bench_apps.pip_paths(sp, b))
        self.assertEqual(len(gone), 5)
        self.assertTrue((sp / "pipx").exists() and (b / "python3").exists())


class LegacyRequirementsTest(TempDirCase):
    def test_lines(self):
        (self.tmp / "requirements.txt").write_text("# c\ndnspython\n\nrequests>=2  # why\n")
        self.assertEqual(bench_apps.legacy_requirements(self.tmp), ["dnspython", "requests>=2"])

    def test_options_refused(self):
        for line in ("-r other.txt", "--extra-index-url https://x", "-e git+https://x"):
            with self.subTest(line):
                (self.tmp / "requirements.txt").write_text(line + "\n")
                self.assertBuildError(bench_apps.legacy_requirements, self.tmp, contains="options are not supported")

    def test_missing_file(self):
        self.assertEqual(bench_apps.legacy_requirements(self.tmp), [])

    def test_report_warns_about_requirements_only(self):
        (self.tmp / "requirements.txt").write_text("dnspython\nfrappe\n")
        (self.tmp / "pyproject.toml").write_text('[project]\nname="x"\ndependencies=["frappe"]\n')
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bench_apps.report_extra_packages(self.tmp, {"name": "x", "apt": ["libmagic1"]})
        self.assertIn("requirements.txt lists dnspython", buf.getvalue())
        self.assertIn("Debian packages (runtime): libmagic1", buf.getvalue())


class ImportCheckTest(TempDirCase):
    SRC = textwrap.dedent("""
        import os, json
        import dns.resolver
        from frappe import _
        from . import utils
        from .x import y
        try:
            import magic
        except ImportError:
            magic = None
        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            import boto3
        class K:
            import yaml
        def f():
            import pandas
            return lambda: __import__("x")
    """)

    def test_collect(self):
        got = {(m, lvl) for m, _, lvl in bench_apps.collect_imports(self.SRC)}
        self.assertEqual(got, {("os", True), ("json", True), ("dns", True), ("frappe", True),
                               ("typing", True), ("yaml", True), ("pandas", False)})

    def make_app(self, name="acme_app", src=SRC):
        d = self.tmp / name
        (d / name / "doctype").mkdir(parents=True)
        (d / name / "__init__.py").write_text("")
        (d / name / "doctype" / "thing.py").write_text(src)
        return d

    def test_missing_module_level_fails(self):
        d = self.make_app(src="import os\nimport surely_not_installed_xyz.sub\nfrom acme_app import x\n")
        msg = self.assertBuildError(bench_apps.check_imports, d, "acme_app", {"frappe", "acme_app"},
                                    contains="surely_not_installed_xyz")
        self.assertIn("acme_app/doctype/thing.py:2", msg)
        self.assertIn("pyproject.toml", msg)

    def test_nested_missing_only_warns(self):
        d = self.make_app(src="def f():\n    import surely_not_installed_xyz\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bench_apps.check_imports(d, "acme_app", {"frappe", "acme_app"})
        self.assertIn("WARNING imports 'surely_not_installed_xyz' in a function or a test", buf.getvalue())

    def test_sibling_and_test_files(self):
        d = self.make_app(src="import os\n")
        t = d / "acme_app" / "tests"
        t.mkdir()
        (t / "_loader.py").write_text("")
        (t / "test_x.py").write_text("import _loader\nimport pytest_only_xyz\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bench_apps.check_imports(d, "acme_app", {"frappe", "acme_app"})
        self.assertNotIn("_loader", buf.getvalue())
        self.assertIn("WARNING imports 'pytest_only_xyz'", buf.getvalue())

    def test_other_bench_app_and_optional_ok(self):
        d = self.make_app(src="import other_app.api\nimport frappe\ntry:\n    import nope_xyz\nexcept Exception:\n    pass\n")
        bench_apps.check_imports(d, "acme_app", {"frappe", "acme_app", "other_app"})

    def test_syntax_error_reported(self):
        d = self.make_app(src="def (:\n")
        self.assertBuildError(bench_apps.check_imports, d, "acme_app", {"frappe"}, contains="syntax error")


# --------------------------------------------------------------------------- scripts/build-args.sh


class BuildArgsShellTest(TempDirCase):
    GOOD = {"FRAPPE_MAJOR": "16", "BUILD_IMAGE": bench_apps.BASES["16"]["build"],
            "BASE_IMAGE": bench_apps.BASES["16"]["base"],
            "FRAPPE_DOCKER_COMMIT": bench_apps.BASES["16"]["frappe_docker"],
            "FRAPPE_URL": "https://github.com/frappe/frappe", "FRAPPE_BRANCH": "v16.35.0", "FRAPPE_COMMIT": SHA_F,
            "CUSTOM_APPS": '[{"a":"b c"}]', "APPS_LOCK": "[]", "APP_NAMES": "frappe x_app", "PIN7": "core",
            "HAS_PRIVATE": "0", "APT_PACKAGES": "libmagic1 poppler-utils", "APT_BUILD_PACKAGES": ""}

    def load(self, text: str) -> subprocess.CompletedProcess:
        script = ('set -euo pipefail; source "$1"; load_build_args <<<"$2"; '
                  'for k in "${BUILD_ARG_KEYS[@]}"; do printf "%s=%s\\n" "$k" "${!k}"; done; '
                  'declare -p PWNED 2>/dev/null && echo PWNED-SET || true')
        return subprocess.run(["bash", "-c", script, "bash", str(ROOT / "scripts/build-args.sh"), text],
                              capture_output=True, text=True)

    def lines(self, d: dict) -> str:
        return "\n".join(f"{k}={v}" for k, v in d.items())

    def test_real_build_args_output(self):
        p = self.tmp / "apps.json"
        p.write_text(json.dumps([FRAPPE, app("acme_a"), app("acme_b", SHA_B, private=True)]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            bench_apps.cmd_build_args(str(p))
        res = self.load(buf.getvalue())
        self.assertEqual(res.returncode, 0, res.stderr)
        parsed = dict(line.split("=", 1) for line in buf.getvalue().splitlines())
        self.assertEqual(res.stdout.strip(), "\n".join(f"{k}={parsed[k]}" for k in self.GOOD))

    def test_values_are_literal(self):
        good = {**self.GOOD, "APP_NAMES": "$(touch /tmp/x) `id` ${PATH} 'q' \"d\""}
        res = self.load(self.lines(good))
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("APP_NAMES=$(touch /tmp/x) `id` ${PATH} 'q' \"d\"", res.stdout)

    def test_rejections(self):
        cases = {
            "unknown key": self.lines({**self.GOOD, "PWNED": "1"}),
            "PATH override": self.lines({**self.GOOD, "PATH": "/tmp"}),
            "declare-style key": self.lines(self.GOOD) + "\n-a X=1",
            "duplicate": self.lines(self.GOOD) + "\nPIN7=core",
            "missing": self.lines({k: v for k, v in self.GOOD.items() if k != "APPS_LOCK"}),
            "not key=value": self.lines(self.GOOD) + "\njunk",
            "newline in a value": self.lines({**self.GOOD, "APP_NAMES": "frappe\nPWNED=1"}),
            "carriage return": self.lines({**self.GOOD, "APP_NAMES": "frappe\rx"}),
            "escape char": self.lines({**self.GOOD, "APP_NAMES": "frappe\x1b[2J"}),
            "bad commit": self.lines({**self.GOOD, "FRAPPE_COMMIT": "main"}),
            "base image without a digest": self.lines({**self.GOOD, "BASE_IMAGE": "docker.io/frappe/base:v16.35.0"}),
            "base image from elsewhere": self.lines({**self.GOOD, "BUILD_IMAGE": "docker.io/evil/build:v16.35.0@sha256:" + "0" * 64}),
            "bad frappe_docker commit": self.lines({**self.GOOD, "FRAPPE_DOCKER_COMMIT": "main"}),
            "bad pin7": self.lines({**self.GOOD, "PIN7": "x;y"}),
            "bad has_private": self.lines({**self.GOOD, "HAS_PRIVATE": "yes"}),
            "bad branch": self.lines({**self.GOOD, "FRAPPE_BRANCH": "v1 x"}),
            "apt option": self.lines({**self.GOOD, "APT_PACKAGES": "-o APT::x=1"}),
            "apt version": self.lines({**self.GOOD, "APT_PACKAGES": "libmagic1=1:5.44"}),
            "apt shell": self.lines({**self.GOOD, "APT_BUILD_PACKAGES": "a;id"}),
            "apt double space": self.lines({**self.GOOD, "APT_PACKAGES": "aa  bb"}),
        }
        for what, text in cases.items():
            with self.subTest(what):
                res = self.load(text)
                self.assertNotEqual(res.returncode, 0, f"{what}: accepted\n{res.stdout}")
                self.assertNotIn("PWNED-SET", res.stdout)

    def test_build_sh_has_no_declare_or_eval_of_build_args(self):
        text = "\n".join(line.split("#", 1)[0] for line in (ROOT / "scripts/build.sh").read_text().splitlines()
                         if not line.lstrip().startswith("#"))
        self.assertNotIn("declare ", text)
        self.assertNotIn("eval ", text)
        self.assertIn("load_build_args", text)


# --------------------------------------------------------------------------- report.py: pushed only after tagging


class ReportPushedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("report", ROOT / "scripts/report.py")
        cls.report = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.report)

    def test_is_pushed(self):
        ok = {"passed": True, "tagged": True}
        self.assertTrue(self.report.is_pushed(True, ok))
        self.assertFalse(self.report.is_pushed(False, ok))
        self.assertFalse(self.report.is_pushed(True, {"passed": True, "tagged": False}))
        self.assertFalse(self.report.is_pushed(True, {"passed": False, "tagged": True}))
        self.assertFalse(self.report.is_pushed(True, {"passed": True}))
        self.assertFalse(self.report.is_pushed(True, None))


class OrderAppsTxtTest(TempDirCase):
    """bench writes sites/apps.txt in directory order; the engine restores apps.json order."""

    def bench(self, on_disk, apps_txt):
        bench = self.tmp / "bench"
        for n in on_disk:
            (bench / "apps" / n).mkdir(parents=True)
        (bench / "sites").mkdir()
        (bench / "sites/apps.txt").write_text("\n".join(apps_txt) + "\n")
        return bench

    def test_reorders_to_apps_json_order(self):
        bench = self.bench(["frappe", "app_a", "app_b"], ["frappe", "app_b", "app_a"])
        with mock.patch.object(bench_apps, "BENCH", bench):
            bench_apps.order_apps_txt(["frappe", "app_a", "app_b"])
            bench_apps.assert_bench_apps(["frappe", "app_a", "app_b"])
        self.assertEqual((bench / "sites/apps.txt").read_text(), "frappe\napp_a\napp_b\n")

    def test_different_names_are_left_for_the_check(self):
        bench = self.bench(["frappe", "app_a", "other"], ["frappe", "other", "app_a"])
        with mock.patch.object(bench_apps, "BENCH", bench):
            bench_apps.order_apps_txt(["frappe", "app_a", "app_b"])
            self.assertEqual((bench / "sites/apps.txt").read_text(), "frappe\nother\napp_a\n")
            self.assertBuildError(bench_apps.assert_bench_apps, ["frappe", "app_a", "app_b"], contains="expected")



class FrappeVersions(LoadLockTest):
    def test_supported_versions_and_their_base_images(self):
        for branch, major in (("v16.35.0", "16"), ("version-16", "16"), ("v15.130.0", "15"), ("version-15", "15")):
            with self.subTest(branch=branch):
                self.assertEqual(bench_apps.frappe_major(branch), major)
                frappe = {**FRAPPE, "branch": branch}
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    bench_apps.cmd_build_args(self.write([frappe, app("x_app")]))
                args = dict(l.split("=", 1) for l in out.getvalue().splitlines())
                self.assertEqual(args["FRAPPE_MAJOR"], major)
                self.assertIn(f"/frappe/build:v{major}.", args["BUILD_IMAGE"])
                self.assertIn(f"/frappe/base:v{major}.", args["BASE_IMAGE"])
                self.assertRegex(args["BUILD_IMAGE"], r"@sha256:[0-9a-f]{64}$")
                self.assertRegex(args["BASE_IMAGE"], r"@sha256:[0-9a-f]{64}$")
                self.assertRegex(args["FRAPPE_DOCKER_COMMIT"], r"^[0-9a-f]{40}$")

    def test_other_frappe_branches_are_refused(self):
        for branch in ("develop", "main", "v14.99.0", "version-14", "v17.0.0", "v16.35", "v16.35.0-beta", "version-16-hotfix"):
            with self.subTest(branch=branch):
                self.assertIsNone(bench_apps.frappe_major(branch))
                self.assertBuildError(bench_apps.load_lock, self.write([{**FRAPPE, "branch": branch}]),
                                      contains="supported version")


class DependencyClosureTest(TempDirCase):
    def pkg(self, rel: str, **deps) -> None:
        d = self.tmp / "node_modules" / rel
        d.mkdir(parents=True)
        (d / "package.json").write_text(json.dumps({"dependencies": deps}))

    def test_a_nested_package_keeps_what_it_needs_from_the_top_level(self):
        # superagent -> qs -> side-channel-map, whose nested get-intrinsic needs the top-level
        # es-object-atoms (Frappe 15's realtime server).
        self.pkg("superagent", qs="*")
        self.pkg("qs", **{"side-channel-map": "*"})
        self.pkg("side-channel-map", **{"get-intrinsic": "*"})
        self.pkg("side-channel-map/node_modules/get-intrinsic", **{"es-object-atoms": "*", "@scope/x": "*"})
        self.pkg("get-intrinsic")
        self.pkg("es-object-atoms")
        self.pkg("@scope/x", leaf="*")
        self.pkg("leaf")
        self.pkg("unused")
        keep = bench_apps.dependency_closure(self.tmp / "node_modules", {"superagent"})
        self.assertEqual(keep, {"superagent", "qs", "side-channel-map", "es-object-atoms", "@scope/x", "leaf"})

    def test_a_missing_dependency_fails(self):
        self.pkg("a", b="*")
        self.assertBuildError(bench_apps.dependency_closure, self.tmp / "node_modules", {"a"}, contains="not installed")
        self.assertBuildError(bench_apps.dependency_closure, self.tmp / "node_modules", {"zzz"}, contains="missing")


class NginxPathsTest(TempDirCase):
    def test_paths_not_owned_by_the_runtime_user_are_changed(self):
        d = self.tmp / "conf.d"
        d.mkdir()
        (d / "a.conf").write_text("x")
        (self.tmp / "nginx.pid").write_text("")
        calls = []
        with mock.patch.object(bench_apps, "RUN_UID", os.getuid() + 1), \
                mock.patch.object(bench_apps, "RUN_GID", os.getgid()):
            bench_apps.own_nginx_paths((str(d), str(self.tmp / "nginx.pid"), str(self.tmp / "missing")),
                                       chown=lambda p, u, g, follow_symlinks: calls.append((Path(p).name, u, g)))
        self.assertEqual(sorted(c[0] for c in calls), ["a.conf", "conf.d", "nginx.pid"])
        self.assertTrue(all(c[1:] == (os.getuid() + 1, os.getgid()) for c in calls))

    def test_paths_already_owned_are_left_alone(self):
        d = self.tmp / "conf.d"
        d.mkdir()
        calls = []
        with mock.patch.object(bench_apps, "RUN_UID", os.getuid()), \
                mock.patch.object(bench_apps, "RUN_GID", d.stat().st_gid):
            bench_apps.own_nginx_paths((str(d),), chown=lambda *a, **k: calls.append(a))
        self.assertEqual(calls, [])

if __name__ == "__main__":
    unittest.main()
