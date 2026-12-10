"""Unit tests for scripts/app_build.py (stdlib only).

  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("app_build", ROOT / "scripts/app_build.py")
app_build = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(app_build)

COMMIT = "b7c5da47f7ada05d0e64fb6bc7cbe554e3d00922"


def b64(spec) -> str:
    return base64.b64encode(json.dumps(spec).encode()).decode()


def good(**change):
    spec = {"name": "shop-api", "url": "https://github.com/acme/shop", "commit": COMMIT,
            "context": "services/api", "dockerfile": "Dockerfile", "private": True}
    spec.update(change)
    return spec


class Inputs(unittest.TestCase):
    def test_good_spec(self):
        os.environ["GITHUB_RUN_NUMBER"] = "7"
        v = app_build.parse_spec(b64(good()), "fd-0123456789ab")
        self.assertEqual(v["APP_OWNER"], "acme")
        self.assertEqual(v["APP_REPO"], "shop")
        self.assertEqual(v["APP_PRIVATE"], "true")
        self.assertEqual(v["TAG"], "shop-api-b7c5da47f7ad-b7")
        self.assertEqual(v["APP_CONTEXT"], "services/api")

    def test_defaults(self):
        v = app_build.parse_spec(b64(good(context="", dockerfile="", private=False, url="https://github.com/acme/shop.git")), "r1")
        self.assertEqual((v["APP_CONTEXT"], v["APP_DOCKERFILE"], v["APP_PRIVATE"], v["APP_URL"]),
                         ("", "Dockerfile", "false", "https://github.com/acme/shop"))

    def test_refused(self):
        for change in (
            {"name": "Shop"}, {"name": "a" * 41}, {"name": "x;rm -rf /"},
            {"url": "http://github.com/acme/shop"}, {"url": "https://token@github.com/acme/shop"},
            {"url": "https://gitlab.com/acme/shop"}, {"url": "https://github.com/acme/shop/tree/main"},
            {"url": "https://github.com/acme/shop --upload-pack=x"},
            {"commit": "main"}, {"commit": COMMIT[:12]}, {"commit": COMMIT.upper()},
            {"context": "../.."}, {"context": "/etc"}, {"context": "a/../b"}, {"context": "-x"}, {"context": "a b"},
            {"dockerfile": "../Dockerfile"}, {"dockerfile": "/etc/passwd"}, {"dockerfile": "--help"},
            {"private": "yes"},
        ):
            with self.assertRaises(app_build.Problem, msg=str(change)):
                app_build.parse_spec(b64(good(**change)), "r1")
        for spec_b64, rid in ((b64(good()), "bad id"), (b64(good()), ""), ("not base64!", "r1"), (b64([1]), "r1")):
            with self.assertRaises(app_build.Problem):
                app_build.parse_spec(spec_b64, rid)


class Paths(unittest.TestCase):
    def test_inside_the_clone(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src"
            (src / "services/api").mkdir(parents=True)
            (src / "services/api/Dockerfile").write_text("FROM scratch\n")
            ctx, df = app_build.resolve_paths(src, "services/api", "Dockerfile")
            self.assertEqual(df, ctx / "Dockerfile")
            self.assertEqual(app_build.resolve_paths(src, "", "services/api/Dockerfile")[0], src.resolve())
            with self.assertRaises(app_build.Problem):
                app_build.resolve_paths(src, "services/web", "Dockerfile")
            with self.assertRaises(app_build.Problem):
                app_build.resolve_paths(src, "services/api", "Containerfile")

    def test_links_out_of_the_clone_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "src"
            outside = Path(d) / "outside"
            src.mkdir()
            outside.mkdir()
            (outside / "Dockerfile").write_text("FROM scratch\n")
            (src / "ctx").symlink_to(outside, target_is_directory=True)
            (src / "Dockerfile").symlink_to(outside / "Dockerfile")
            with self.assertRaises(app_build.Problem):
                app_build.resolve_paths(src, "ctx", "Dockerfile")
            with self.assertRaises(app_build.Problem):
                app_build.resolve_paths(src, "", "Dockerfile")


class Report(unittest.TestCase):
    APP = {"REQUEST_ID": "r1", "APP_NAME": "shop-api", "APP_URL": "https://github.com/acme/shop", "APP_COMMIT": COMMIT,
           "APP_CONTEXT": "services/api", "APP_DOCKERFILE": "Dockerfile", "TAG": "shop-api-b7c5da47f7ad-b7"}
    PUSHED = {"IMAGE": "ghcr.io/plat/app-builds", "DIGEST": "sha256:" + "a" * 64, "TAGGED": "1"}

    def test_pushed(self):
        r = app_build.report({"PUSHED": "true", "REQUEST_ID": "r1", "GITHUB_RUN_ID": "9", "GITHUB_SERVER_URL": "https://github.com",
                              "GITHUB_REPOSITORY": "plat/engine"}, self.APP, self.PUSHED,
                             {"config": {"User": "node", "ExposedPorts": {"5000/tcp": {}}}})
        self.assertTrue(r["pushed"])
        self.assertEqual(r["ref"], "ghcr.io/plat/app-builds:shop-api-b7c5da47f7ad-b7@sha256:" + "a" * 64)
        self.assertEqual(r["apps"], [{"name": "shop-api", "url": "https://github.com/acme/shop", "commit": COMMIT}])
        self.assertEqual(r["image_config"], {"user": "node", "exposed_ports": ["5000/tcp"]})
        self.assertEqual(r["run"]["url"], "https://github.com/plat/engine/actions/runs/9")

    def test_not_pushed_unless_everything_happened(self):
        for env, pushed in (({"PUSHED": "false"}, self.PUSHED), ({"PUSHED": "true"}, {}),
                            ({"PUSHED": "true"}, {**self.PUSHED, "TAGGED": ""})):
            r = app_build.report(env, self.APP, pushed, None)
            self.assertFalse(r["pushed"])
            self.assertIsNone(r["ref"])

    def test_failed_inputs_still_report(self):
        r = app_build.report({"PUSHED": "false", "REQUEST_ID": "r1"}, {}, {}, None)
        self.assertEqual((r["request_id"], r["apps"], r["pushed"]), ("r1", [], False))


if __name__ == "__main__":
    unittest.main()
