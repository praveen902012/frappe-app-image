#!/usr/bin/env python3
"""Compressed (download) size of linux/amd64 images, compared with a reference image.

  scripts/image-size.py ghcr.io/OWNER/frappe-apps:TAG@sha256:...      # registry refs
  scripts/image-size.py build/image.oci.tar                           # OCI tar from OUTPUT=oci
  scripts/image-size.py --json REF...                                 # same data as JSON
  REFERENCE=docker.io/frappe/erpnext:v16.35.0 (default) is always included for comparison.

Registry refs are read with `docker buildx imagetools inspect --raw` (uses your docker login).
Prints a Markdown table (also handy for $GITHUB_STEP_SUMMARY). scripts/report.py uses measure().
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import time

REFERENCE = os.environ.get("REFERENCE", "docker.io/frappe/erpnext:v16.35.0")
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json",
               "application/vnd.docker.distribution.manifest.list.v2+json")


class SizeError(Exception):
    pass


def raw(ref: str) -> dict:
    for attempt in range(5):  # Docker Hub answers 429 to bursts of anonymous HEADs
        res = subprocess.run(["docker", "buildx", "imagetools", "inspect", "--raw", ref],
                             capture_output=True, text=True)
        if res.returncode == 0:
            return json.loads(res.stdout)
        if "429" not in res.stderr or attempt == 4:
            raise SizeError(f"cannot inspect {ref}: {res.stderr.strip()}")
        time.sleep(10 * (attempt + 1))
    raise SizeError(f"cannot inspect {ref}")


def registry_layers(ref: str) -> list[dict]:
    m = raw(ref)
    if m.get("mediaType") in INDEX_TYPES or "manifests" in m:
        amd = [d for d in m["manifests"] if d.get("platform", {}).get("architecture") == "amd64"
               and d.get("platform", {}).get("os") == "linux"]
        if not amd:
            raise SizeError(f"{ref} has no linux/amd64 image")
        repo = ref.split("@")[0].rsplit(":", 1)[0] if "@" in ref else ref.rsplit(":", 1)[0]
        m = raw(f"{repo}@{amd[0]['digest']}")
    return m["layers"]


def oci_tar_layers(path: str) -> list[dict]:
    with tarfile.open(path) as tar:
        def blob(desc):
            return json.load(tar.extractfile("blobs/sha256/" + desc["digest"].split(":")[1]))
        index = json.load(tar.extractfile("index.json"))
        m = blob(index["manifests"][0])
        if "manifests" in m:
            m = blob(m["manifests"][0])
        return m["layers"]


def describe(ref: str) -> dict:
    """{ref, compressed_bytes, layers, compression} for one image (registry ref or OCI tar)."""
    layers = oci_tar_layers(ref) if ref.endswith(".tar") else registry_layers(ref)
    kinds = sorted({l["mediaType"].rsplit(".", 1)[-1].replace("tar+", "") for l in layers})
    return {"ref": ref, "compressed_bytes": sum(l["size"] for l in layers),
            "layers": len(layers), "compression": "/".join(kinds)}


def measure(refs: list[str], reference: str | None = REFERENCE) -> list[dict]:
    """Describe each ref and the reference (last, with "reference": true).

    The single source of truth for both the CLI table and build/report.json.
    A ref that cannot be inspected gets "error" instead of numbers.
    """
    rows = []
    for r in list(refs) + ([reference] if reference else []):
        try:
            row = describe(r)
        except (SizeError, OSError, KeyError, ValueError, tarfile.TarError) as e:
            row = {"ref": r, "compressed_bytes": None, "layers": None, "compression": None,
                   "error": str(e)}
        row["reference"] = bool(reference) and r == reference
        rows.append(row)
    ref_size = rows[-1]["compressed_bytes"] if reference else None
    for row in rows:
        size = row["compressed_bytes"]
        row["vs_reference"] = (round((size - ref_size) / ref_size, 4)
                               if size is not None and ref_size and not row["reference"] else None)
    return rows


def markdown_table(rows: list[dict]) -> str:
    out = ["| image (linux/amd64) | compressed | layers | compression | vs reference |",
           "|---|---:|---:|---|---:|"]
    for r in rows:
        if r["compressed_bytes"] is None:
            out.append(f"| `{r['ref']}` | n/a | | | {r.get('error', '')[:80]} |")
            continue
        pct = "reference" if r["reference"] else (
            f"{r['vs_reference']:+.0%}" if r["vs_reference"] is not None else "n/a")
        out.append(f"| `{r['ref']}` | {r['compressed_bytes'] / 1e6:,.0f} MB | {r['layers']} "
                   f"| {r['compression']} | {pct} |")
    return "\n".join(out)


def main(argv: list[str]) -> int:
    as_json = "--json" in argv
    refs = [a for a in argv if a != "--json"]
    rows = measure(refs)
    print(json.dumps(rows, indent=2) if as_json else markdown_table(rows))
    return 1 if any(r["compressed_bytes"] is None for r in rows) else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
