"""The ALLOW_ERPNEXT test switch of image/bench_apps.py, in both states (stdlib only).

Off (unset, or anything but "1"): ERPNext is refused exactly as before; the tests in
test_bench_apps.py cover every refusal. On: erpnext and apps that require it are accepted,
and every other rule still applies.
"""
from __future__ import annotations

import os
import subprocess
import sys
from unittest import mock

import test_bench_apps as t

bench_apps = t.bench_apps
ERPNEXT = {"name": "erpnext", "url": "https://github.com/frappe/erpnext", "branch": "version-16",
           "commit": t.SHA_A}
HRMS = {"name": "hrms", "url": "https://github.com/frappe/hrms", "branch": "version-16", "commit": t.SHA_B}
HRMS_PYPROJECT = """
    [project]
    name = "hrms"
    [tool.bench.frappe-dependencies]
    frappe = ">=16.0.0,<17.0.0"
    erpnext = ">=16.0.0,<17.0.0"
"""


def switch(value: str | None):
    """Run with ALLOW_ERPNEXT set to value, or unset for None."""
    env = {k: v for k, v in os.environ.items() if k != "ALLOW_ERPNEXT"}
    if value is not None:
        env["ALLOW_ERPNEXT"] = value
    return mock.patch.dict(os.environ, env, clear=True)


class SwitchTest(t.TempDirCase):
    def test_off_by_default_and_only_1_turns_it_on(self):
        for value, want in ((None, False), ("", False), ("0", False), ("true", False), ("yes", False),
                            (" 1", False), ("1", True)):
            with self.subTest(value=value), switch(value):
                self.assertIs(bench_apps.allow_erpnext(), want)
                self.assertEqual(bench_apps.forbidden_apps(), set() if want else {"erpnext"})


class LoadLockSwitchTest(t.TempDirCase):
    def write(self, apps):
        p = self.tmp / "apps.json"
        p.write_text(t.json.dumps(apps))
        return p

    def test_off_refuses_erpnext_and_hrms_after_it(self):
        for value in (None, "0", "true"):
            with self.subTest(value=value), switch(value):
                self.assertBuildError(bench_apps.load_lock, self.write([t.FRAPPE, ERPNEXT, HRMS]),
                                      contains="ERPNext is not allowed")

    def test_on_accepts_erpnext_and_hrms(self):
        with switch("1"):
            apps = bench_apps.load_lock(self.write([t.FRAPPE, ERPNEXT, HRMS]))
        self.assertEqual([a["name"] for a in apps], ["frappe", "erpnext", "hrms"])

    def test_on_keeps_every_other_rule(self):
        with switch("1"):
            bad_sha = {**ERPNEXT, "commit": "abc"}
            self.assertBuildError(bench_apps.load_lock, self.write([t.FRAPPE, bad_sha]), contains="40-character")
            http = {**ERPNEXT, "url": "http://github.com/frappe/erpnext"}
            self.assertBuildError(bench_apps.load_lock, self.write([t.FRAPPE, http]), contains="https://")
            self.assertBuildError(bench_apps.load_lock, self.write([ERPNEXT, t.FRAPPE]), contains="frappe")

    def test_custom_apps_build_arg_is_checked_with_the_same_switch(self):
        custom = t.json.dumps([ERPNEXT, HRMS])
        with switch(None), mock.patch.dict(os.environ, {"CUSTOM_APPS": custom}):
            self.assertBuildError(bench_apps.custom_pins_from_env, contains="ERPNext is not allowed")
        with switch("1"), mock.patch.dict(os.environ, {"CUSTOM_APPS": custom}):
            self.assertEqual([a["name"] for a in bench_apps.custom_pins_from_env()], ["erpnext", "hrms"])

    def test_the_switch_is_not_read_from_apps_json(self):
        with switch(None):
            for extra in ({"allow_erpnext": True}, {"ALLOW_ERPNEXT": "1"}):
                self.assertBuildError(bench_apps.load_lock, self.write([t.FRAPPE, {**ERPNEXT, **extra}]),
                                      contains="ERPNext is not allowed")


class InspectAppSwitchTest(t.TempDirCase):
    """Apps that need ERPNext: refused when off, accepted when on if erpnext comes first."""

    make_app = t.InspectAppTest.make_app
    inspect = t.InspectAppTest.inspect

    def hrms_like(self):
        return self.make_app(name="hrms", hooks='required_apps = ["frappe/erpnext"]\n', pyproject=HRMS_PYPROJECT,
                             files={"api.py": "import erpnext\nfrom erpnext.accounts import utils\n"})

    def test_app_requiring_erpnext_off(self):
        d = self.hrms_like()
        with switch(None):
            msg = self.assertBuildError(self.inspect, d, contains="cannot work in an image without ERPNext")
        for part in ("required_apps contains 'erpnext'", "frappe-dependencies] requires erpnext",
                     "Python code imports erpnext"):
            self.assertIn(part, msg)

    def test_app_requiring_erpnext_on(self):
        d = self.hrms_like()
        with switch("1"):
            self.inspect(d, known=frozenset({"frappe", "erpnext"}))

    def test_on_erpnext_must_still_be_listed_before_the_app(self):
        d = self.hrms_like()
        with switch("1"):
            msg = self.assertBuildError(self.inspect, d, contains="requires app 'erpnext'")
        self.assertIn("not listed before it in apps.json", msg)

    def test_on_frappe_range_is_still_checked(self):
        if not t.HAS_PACKAGING:
            self.skipTest("needs 'packaging'")
        d = self.make_app(name="hrms", hooks='required_apps = ["erpnext"]\n', pyproject="""
            [project]
            name = "hrms"
            [tool.bench.frappe-dependencies]
            frappe = ">=16.60.0,<17.0.0"
            erpnext = ">=16.50.0,<17.0.0"
        """)
        with switch("1"):
            self.assertBuildError(self.inspect, d, contains="needs frappe >=16.60.0")

    def test_on_erpnext_itself_passes(self):
        d = self.make_app(name="erpnext", hooks='app_name = "erpnext"\nrequired_apps = ["frappe/frappe"]\n',
                          files={"setup/utils.py": "import erpnext\n"})
        with switch("1"):
            self.inspect(d)


class BenchAppsSwitchTest(t.TempDirCase):
    """The check on the finished bench (apps/ and sites/apps.txt) inside the image build."""

    def bench(self, names):
        bench = self.tmp / "bench"
        for n in names:
            (bench / "apps" / n).mkdir(parents=True)
        (bench / "sites").mkdir()
        (bench / "sites/apps.txt").write_text("\n".join(names) + "\n")
        return mock.patch.object(bench_apps, "BENCH", bench)

    def test_off_refuses_erpnext_in_the_bench(self):
        with switch(None), self.bench(["frappe", "erpnext", "hrms"]):
            self.assertBuildError(bench_apps.assert_bench_apps, ["frappe", "erpnext", "hrms"],
                                  contains="forbidden app(s) ['erpnext']")

    def test_on_accepts_erpnext_but_still_compares_with_apps_json(self):
        with switch("1"), self.bench(["frappe", "erpnext", "hrms"]):
            bench_apps.assert_bench_apps(["frappe", "erpnext", "hrms"])
            self.assertBuildError(bench_apps.assert_bench_apps, ["frappe", "hrms"], contains="expected")


class CommandLineSwitchTest(t.TempDirCase):
    """The real entry point, as scripts/build.sh and the workflow call it."""

    def run_cli(self, command: str, value: str | None):
        p = self.tmp / "apps.json"
        p.write_text(t.json.dumps([t.FRAPPE, ERPNEXT, HRMS]))
        env = {k: v for k, v in os.environ.items() if k != "ALLOW_ERPNEXT"}
        if value is not None:
            env["ALLOW_ERPNEXT"] = value
        return subprocess.run([sys.executable, str(t.ROOT / "image/bench_apps.py"), command, str(p)],
                              capture_output=True, text=True, env=env)

    def test_validate(self):
        off = self.run_cli("validate", None)
        self.assertNotEqual(off.returncode, 0)
        self.assertIn("ERPNext is not allowed", off.stdout + off.stderr)
        on = self.run_cli("validate", "1")
        self.assertEqual(on.returncode, 0, on.stdout + on.stderr)

    def test_build_args(self):
        self.assertNotEqual(self.run_cli("build-args", "0").returncode, 0)
        on = self.run_cli("build-args", "1")
        self.assertEqual(on.returncode, 0, on.stdout + on.stderr)
        self.assertIn("APP_NAMES=frappe erpnext hrms", on.stdout.splitlines())


if __name__ == "__main__":
    t.unittest.main()
