# frappe-app-image

Build engine for a **linux/amd64 container image with the official Frappe framework (version 16 or 15) and
our custom Frappe apps** (ERPNext, upstream or a fork, is one of them when listed). The image is a drop-in for the upstream
`frappe/erpnext` image layout (same bench path, entrypoint and `start.sh`), so the same
Helm chart patterns run it on the k3s cluster **16X**.

| path | what |
|---|---|
| `apps.json` | the apps to build, each pinned to a full commit SHA (frappe first) |
| `Containerfile` | multi-stage build: frappe core → custom apps → runtime on `frappe/base` |
| `image/bench_apps.py` | installs and checks the apps (host: `validate`, `precheck`, `build-args`; build: `core`, `finalize-core`, `fetch-custom`, `custom`) |
| `scripts/build.sh`, `scripts/build-args.sh` | builds from `apps.json` (load / push by digest / OCI tar / core cache) |
| `scripts/smoke-test.sh`, `scripts/smoke_check.py` | static checks on the built image (+ token leak check) |
| `scripts/install-test.sh`, `scripts/new_site.py` | real install: MariaDB + Valkey, new site (Frappe's installer, passwords from the env), `/api/method/ping` |
| `scripts/verify-pushed.sh` | proves the image pushed by digest is the tested image, then tags it |
| `scripts/image-size.py` | compressed size vs `docker.io/frappe/erpnext:v16.35.0` |
| `scripts/report.py` | writes `build/report.json` and the CI step summary |
| `tests/` | unit tests for `image/bench_apps.py` |
| `.github/workflows/build.yml` | CI: build, test, push |
| `chart/` | Helm chart (see [chart/README.md](chart/README.md)) |

## Deploying

See **[chart/README.md](chart/README.md)**.

> **Deploy this image as a NEW Helm release, in its own namespace, with a new site.**
> **NEVER point the existing `frappe` release in namespace `erpnext` at this image.**
> That release's site has ERPNext installed; this image has no ERPNext, so its workers and
> migrations would fail against that site.

## apps.json

```json
[
  {"name": "frappe", "url": "https://github.com/frappe/frappe", "branch": "v16.35.0",
   "commit": "012667b9c4e7f66d5e1ff5858d2e922331d4300a"},
  {"name": "acme_crm", "url": "https://github.com/acme/acme_crm", "branch": "main",
   "commit": "<40-char sha>", "private": true}
]
```

Rules (`python3 image/bench_apps.py validate apps.json`):

- a non-empty list; the **first entry is `frappe`**; no duplicate names;
- `name` is the app's Python module name (`[a-z][a-z0-9_]*`), i.e. the directory holding `hooks.py`;
- `commit` is a **full 40-character lowercase SHA** — the build fetches exactly that
  commit and fails if HEAD differs; `branch` is recorded (it names the local branch
  `bench get-app` clones and goes into `sites/apps.json`), it is never what gets built;
- `branch` matches `[A-Za-z0-9._/-]{1,100}`, with no `..` or `//`, not starting with `-`, `/`
  or `.`, not ending with `/`, `.` or `.lock`;
- `url` is `https://host/owner/repo` (optionally `.git`; letters, digits, `.`, `_`, `-` only):
  **no credentials** (tokens are supplied separately), no port, query, fragment, whitespace or
  control characters. The `frappe` entry must be `https://github.com/frappe/frappe(.git)`;
- `private` (optional) is `true`/`false`; `true` makes the build fail early if no token is configured;
- `apt` / `apt_build` (optional, custom apps only): lists of Debian package names (see below);
- no other keys. Error messages never echo a URL or branch value.

### Extra packages a custom app needs

| Kind | Where to declare it | What the build does |
|---|---|---|
| Python | the app's `pyproject.toml` `[project].dependencies` | bench installs them with the app |
| Python, old style | the app's `requirements.txt` | installed too (bench alone would skip it), with every package Frappe installed held at its version (`uv pip install -c <frozen env>`); option lines (`-r`, `-e`, `--index-url`) are refused. The precheck warns, so move them to `pyproject.toml` |
| Debian, at runtime | `apt` on the app's apps.json entry (Deployer: App Source → *Debian Packages (runtime)*) | installed in the runtime image, e.g. `libmagic1` for python-magic |
| Debian, to compile | `apt_build` (Deployer: *Debian Packages (build only)*) | installed in the build stage only, e.g. `libxml2-dev`; not shipped |
| Node | the app's `package.json` | `bench build` runs yarn; only the runtime closure of `node_modules` is kept |

After the apps are installed the build checks that **every module they import is
installed**. A missing module-level import fails the build with the file and line (for example
`'dns' … student_profile.py:5` → add `dnspython`); a missing import inside a function is
reported as a warning; imports under `try/except ImportError` or `if TYPE_CHECKING` are
treated as optional. Debian package names are validated (`[a-z0-9][a-z0-9+.-]+`, no versions
or options, at most 40 per list).

### Debian security updates

The runtime stage installs Debian updates from **snapshot.debian.org at `DEBIAN_SNAPSHOT`**
(`Containerfile`; the image label `io.frappe.debian.snapshot` records it), together with the
apps' `apt` packages, then removes installers the running image never uses: npm and corepack,
uv, and pip (pip also vendors an old setuptools that scanners flag). The bench CLI, node, yarn
and setuptools stay. Every build with the same timestamp gets the same package versions; bump
`DEBIAN_SNAPSHOT` (e.g. monthly) to take newer fixes. Only that layer is rebuilt.

### Every app's needs are checked at three levels

ERPNext is an app like any other: list it in `apps.json` (the upstream repository or your own
fork) and it is built and installed. An app that needs another app must come after it.

1. **Pre-check (before the build, on the runner)** — `bench_apps.py precheck` fetches every
   custom app at its pinned commit and fails if: `hooks.py` `required_apps` names an app that
   is not listed before it (also `"frappe/erpnext"` style; a non-literal `required_apps` is an
   error — check it by hand), `[tool.bench.frappe-dependencies]` requires an app that is not
   listed before it or a Frappe range that excludes the pinned Frappe, or the app depends on
   or imports `erpnext` while `erpnext` is not listed before it.
2. **In the build** — the `custom` stage repeats the same inspection on the fetched checkout
   (before any of the app's code, e.g. its build backend, runs) and again on what
   `bench get-app` installed, verifies every app's HEAD against its pin, asserts that `apps/` and
   `sites/apps.txt` contain exactly the expected apps, and fails if a custom app removed or
   replaced a Python package Frappe installed.
3. **Final assertions on the image** — `scripts/smoke-test.sh` (`bench version` lists exactly
   our apps; Frappe version matches; `erpnext` is importable only when it was asked for) and
   `scripts/install-test.sh` (`bench --site … list-apps` lists ERPNext exactly when it was
   one of the apps).

### Add or bump a custom app

Resolve the commit yourself; never pin a branch name:

```sh
git ls-remote https://github.com/acme/acme_crm refs/heads/main
# for a tag, prefer the peeled commit (the line ending in ^{}) when there is one:
git ls-remote https://github.com/acme/acme_crm 'refs/tags/v1.4.0' 'refs/tags/v1.4.0^{}'
# private repo (token read from a file and passed in the environment, not as an argument):
GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=http.https://github.com/.extraheader \
GIT_CONFIG_VALUE_0="AUTHORIZATION: basic $(printf 'x-access-token:%s' "$(cat ~/.gh-apps-token)" | base64 -w0)" \
  git ls-remote https://github.com/acme/acme_crm refs/heads/main
```

Put the SHA in `apps.json`, then `python3 image/bench_apps.py validate apps.json` and
`python3 image/bench_apps.py precheck apps.json` (needs `GIT_TOKEN`/`GIT_TOKEN_FILE` for
private apps). Order matters: an app must come after the apps in its `required_apps`.

### Frappe versions

The engine builds **official Frappe version 15 and 16**. The `frappe` entry of `apps.json`
picks the version by its `branch`: a release tag (`v16.35.0`, `v15.130.0`) or a release branch
(`version-16`, `version-15`). Any other frappe branch is refused, because the base image has to
match the framework. Each version builds on upstream's own `frappe/build` and `frappe/base`
images of that version (15: Python 3.11, Node 20; 16: Python 3.14, Node 24), pinned by digest
in `BASES` in `image/bench_apps.py`. Apps must be written for the version they are built with:
ERPNext `v15.x` goes with Frappe 15, ERPNext `v16.x` with Frappe 16.

### Bump Frappe

1. `git ls-remote https://github.com/frappe/frappe 'refs/tags/v16.X.Y' 'refs/tags/v16.X.Y^{}'`
   → set `branch: v16.X.Y` and `commit` on the `frappe` entry (the same for `v15.X.Y`).
2. In `BASES` (`image/bench_apps.py`), update that version's `build` and `base` to
   `frappe/build:vN.X.Y` / `frappe/base:vN.X.Y` **pinned by digest**
   (`docker buildx imagetools inspect …`), and `frappe_docker` to the frappe_docker commit that
   published those images. For version 16 also update the defaults in `Containerfile`.
   Copy `image/bench_apps.py` to the deployer (`internal/precheck/bench_apps.py`).
3. Update the comparison image if wanted (`REFERENCE` in `scripts/image-size.py`).
4. Check custom apps' `[tool.bench.frappe-dependencies]` ranges (the precheck will tell you).

## Private app repositories

The token is used only for `https://github.com/` via a git `extraheader`, and it is given
**only to the `git` processes `bench_apps.py` runs itself** (in that process's environment;
never in `os.environ`, an argument, a layer or a log). Nothing else ever sees it — not bench,
pip/uv, yarn, node, nor an app's build backend or install scripts, any of which could otherwise
read and send it somewhere:

- in the image build the `custom` stage has two `RUN` steps. `fetch-custom` is the only step with
  the BuildKit secret (`--secret id=git_token`) mounted; it runs nothing but the stdlib script
  (`python3 -I -S`) and `git`: `git init` + `git fetch --depth=1 <url> <commit>` +
  checkout + HEAD check, into `/home/frappe/custom-src/<app>`. The next step, `custom`, has
  **no secret mounted** and runs `bench get-app --branch <branch> /home/frappe/custom-src/<app>`
  (bench 5.31.0 clones a local path), `bench build`, etc. with an environment stripped of
  `GIT_TOKEN*`, `GIT_CONFIG_COUNT/KEY_*/VALUE_*/PARAMETERS`, `GH_TOKEN`, `GITHUB_TOKEN`;
- `precheck` on the runner: the token goes only into the `git` subprocesses' environment.

`sites/apps.json` records each app's pinned branch and commit (bench's schema has no URL) and
`apps.lock.json` in the image has the upstream URLs and commits from `apps.json`; the local
checkout path appears in neither (the build checks). When a token is set, the smoke test scans
the image history and the full exported filesystem for the token (raw and base64) and fails if
found (the patterns reach `grep` through a pipe, not as arguments).

In CI the token is given only to the steps that need it: precheck, build/load, the smoke
test's leak check, and push.

**Preferred: a GitHub App** (short-lived installation token, revoked when the job ends):

1. Create a GitHub App with **Repository permissions → Contents: Read-only** (nothing else,
   webhooks off). Install it on the account that owns the private app repos, selecting only
   those repos.
2. In this repo: variable `APPS_GITHUB_APP_ID` = the App ID, secret
   `APPS_GITHUB_APP_PRIVATE_KEY` = the App's private key (PEM). Optional variable
   `APPS_GITHUB_APP_OWNER` if the app repos belong to a different owner than this repo.
3. The workflow mints the token with `actions/create-github-app-token`
   (`permission-contents: read`, scoped to that owner) and uses it as `GIT_TOKEN`.
   That action (v3) marks `app-id` as deprecated in favour of `client-id`; it still works.

**Fallback: fine-grained PAT** in secret `APPS_GIT_TOKEN`, limited to the app repos with
**Repository permissions → Contents: Read-only**, with an expiry. Used only when
`APPS_GITHUB_APP_ID` is not set.

**Why not deploy keys:** the pinned `frappe/build` image has no ssh client, so `git@…` /
`ssh://` URLs cannot be cloned inside the build (and `apps.json` only accepts `https://`).
Deploy keys are also one key per repo, long-lived, and can't be scoped by time.

## Local build

amd64 hosts only: `scripts/build.sh` refuses to build `linux/amd64` under emulation
(hours, flaky); build on an amd64 machine or in CI. (`ALLOW_EMULATION=1` overrides, not recommended.)

```sh
scripts/build.sh                                  # validate + precheck + build, load as frappe-apps-local:<tag>
source build/build.env
scripts/smoke-test.sh "$IMAGE:$TAG"
scripts/install-test.sh "$IMAGE:$TAG"             # writes build/install-test.env (INSTALL_SECONDS)
OUTPUT=oci scripts/build.sh && scripts/image-size.py build/image.oci.tar
python3 -m unittest discover -s tests -v          # unit tests, stdlib only

# private apps:
GIT_TOKEN_FILE=~/.gh-apps-token scripts/build.sh
```

Other knobs: `IMAGE`, `BUILD_N`, `OUTPUT=load|push|oci|cache`, `COMPRESSION=zstd|gzip`,
`CACHE_FROM/CACHE_TO`, `SKIP_PRECHECK=1`, `EXTRA_BUILD_FLAGS` (see the header of `scripts/build.sh`).
`OUTPUT=push` pushes **by digest only** (no tag; needs a `docker-container` buildx builder, the
`docker` driver cannot push by digest) — run `scripts/verify-pushed.sh TESTED PUSHED@DIGEST IMAGE:TAG`
to verify and tag. `OUTPUT=cache` builds only the public Frappe core stages (for `CACHE_TO`).
`build.sh` reads only an allow-list of keys from `bench_apps.py build-args` (`scripts/build-args.sh`;
no `declare`/`eval`; unknown, duplicate or missing keys and control characters are errors).
Don't set `CACHE_TO` for a normal build with private apps: `mode=max` would store their source.

## CI (`.github/workflows/build.yml`)

Runs on pushes to `main` that touch the build inputs, on pull requests (build + test, no
push), and on `workflow_dispatch`. Native `ubuntu-24.04` amd64 runner; all actions pinned by
full commit SHA.

1. **Inputs** — validates `request_id`; decodes `apps_json_b64` (if given) over `apps.json`; validates `apps.json`.
2. **Unit tests** (`tests/`).
3. **Precheck** — the dependency / Frappe-range checks above, on every custom app.
4. **Build + load** — `linux/amd64` with BuildKit pinned by digest
   (`moby/buildkit:v0.35.1@sha256:baf6138e…`, set via `setup-buildx-action` `driver-opts`),
   loaded into the runner's Docker. Cache policy (step "Cache policy"):
   - the GitHub Actions cache (scope `frappe-core-<Frappe version>`) only ever holds the **public Frappe core
     stages**: on pushes / dispatch a separate `OUTPUT=cache` build exports `core-runtime`
     (`mode=max`), and the app build only *reads* it. The custom stage and the final image
     contain private app source and are never exported (pull requests from forks can read the
     default branch's caches, so a cache must never hold anything private);
   - same-repo pull requests: read the core cache, write nothing; **fork pull requests: no cache**.
   - After switching to this policy, delete the old `frappe-apps` scope caches
     (`gh cache list` / `gh cache delete <id>`): they were written with `mode=max` and hold app source.
5. **Smoke tests** — including the token leak check.
6. **Install test** — MariaDB 10.11.19 + Valkey 7.2.14 (same as 16X), the chart's configure
   step, a new site with every custom app through Frappe's installer API
   (`frappe.installer._new_site`, the same options as `bench new-site --db-host mariadb
   --mariadb-user-host-login-scope=% --install-app …`; `scripts/new_site.py` reads the root and
   admin passwords from the environment, so they are on no command line), gunicorn
   `/api/method/ping` = `pong`, socket.io handshake.
7. **Trivy** HIGH/CRITICAL table and CycloneDX **SBOM** — report only, never fails the build.
8. **Push by digest** (not on PRs; on dispatch only if `push` is true) — the same build again
   (from the builder's local cache), pushed to `ghcr.io/<owner>/frappe-apps` **untagged, by
   digest**, with **zstd** layers and reproducible timestamps, so the bits are the tested bits.
9. **Verify, then tag** — the pushed digest's uncompressed layer digests (diff_ids) and config
   digest must equal those of the tested image; only then is the tag created
   (`docker buildx imagetools create -t <image>:<tag> <image>@<digest>`; buildx wraps the single
   manifest in a one-entry index, and the script checks that the tag resolves to exactly the
   verified manifest). If verification fails, no tag exists and the untagged digest is
   unreferenced (GHCR keeps it until you delete it).
10. **Report + summary** — `build/report.json` and the job summary (always, even on failure).

### workflow_dispatch inputs

| input | type | meaning |
|---|---|---|
| `push` | boolean, default `true` | push to GHCR after the tests pass |
| `apps_json_b64` | string, optional | base64 of an `apps.json` that replaces the repo's file for this run (validated) |
| `request_id` | string, optional | `[A-Za-z0-9][A-Za-z0-9._-]{0,63}`; the run is named exactly `build req-<request_id>` |

```sh
gh workflow run build.yml -f request_id=abc123 -f apps_json_b64="$(base64 -w0 apps.json)"
gh run list --workflow build.yml --json databaseId,number,displayTitle,status,conclusion \
  --jq '.[] | select(.displayTitle == "build req-abc123")'
gh run download <databaseId> -n build-report-<number>    # -> report.json
```

Runs with different `request_id`s are in different concurrency groups, so queued requests
don't cancel each other.

### Build report

Artifact name: **`build-report-<run_number>`** (e.g. `build-report-42`), uploaded on every run.
`report.json` is at the root of the artifact, next to `build.env`, `tested.env`,
`verify.json`, `metadata.json`, `install-test.env`, `trivy.txt`, `sbom.cdx.json`.

`report.json` (`schema_version: 1`; any field may be `null` if its step didn't run):

| field | meaning |
|---|---|
| `schema_version` | `1` |
| `request_id` | the dispatch `request_id`, or null |
| `status` | job status when the report was written: `success` / `failure` / `cancelled` |
| `image`, `tag` | e.g. `ghcr.io/acme/frappe-apps`, `v16.35.0-1234567-42` |
| `digest`, `config_digest` | manifest and config digest (of the pushed image when `pushed`) |
| `ref` | `image:tag@digest`, pullable; null unless `pushed` |
| `pushed` | true only if the push by digest, the pushed = tested verification **and** the tagging after it all succeeded |
| `verify` | `{diff_ids_match, config_digest_match, layers, tested_config_digest, pushed_config_digest, passed, pushed_ref, pushed_digest, tagged, tag_ref, tag_digest}` (`tag_digest` is the tag's own digest — a one-entry index around `pushed_digest`) |
| `pushed_digest_ref` | `image@digest` pushed before tagging, or null; set even when verification failed (then `tagged` is false and the digest is not deployable) |
| `tagged` | the tag was created after verification |
| `size` | `{image_ref, image_bytes, image_layers, image_compression, reference, reference_bytes, vs_reference}` — compressed linux/amd64 bytes; `reference` is `docker.io/frappe/erpnext:v16.35.0`; `vs_reference` is a fraction (−0.27 = 27 % smaller); our image is measured only after a push |
| `install_seconds` | time to create a new site with all apps (Frappe's installer, as `bench new-site`) |
| `frappe_version`, `frappe_version_source` | e.g. `16.35.0`, read from the `image` (or from the `apps.json` branch if no image was built) |
| `apps` | `[{name, url, branch, commit, private}]` — never contains tokens |
| `checks` | outcome of each step: `inputs`, `precheck`, `build`, `smoke`, `install`, `push` (`success` / `failure` / `skipped` / `cancelled`) |
| `run` | `{url, id, number, attempt, event, sha, ref}` |
| `generated_at` | UTC timestamp |

Locally: `python3 scripts/report.py write [--size-ref build/image.oci.tar | --no-size]` and
`python3 scripts/report.py summary`.

## Tags

`v16.35.0-<pin7>-<run>`:

- `v16.35.0` — the Frappe branch when it is a release tag (otherwise `frappe-<commit7>`);
- `<pin7>` — `core` for a Frappe-only image; the first 7 characters of the app's commit when
  there is one custom app; with several custom apps, the first 7 hex characters of the SHA-256
  of the canonical `apps.json` (so any pin change gives a new tag);
- `<run>` — the GitHub run number (`local` for local builds).

Deploy by `tag@digest` (the report's `ref`), not by tag alone.

## Size

Compressed linux/amd64 download size (frappe-only image):

| image | size |
|---|---:|
| this image, zstd (as pushed) | **662 MB** (−27 %) |
| this image, gzip | 741 MB |
| `docker.io/frappe/erpnext:v16.35.0` | 905 MB |

Savings come from not shipping ERPNext and pruning `node_modules` to what is referenced at
runtime (socketio's dependencies and `/assets/<app>/node_modules/...` files).

## Layer order

1. `frappe/base:v16.35.0` (pinned by digest) — OS, Python, Node, nginx, wkhtmltopdf;
   then the OS layer: Debian updates from `DEBIAN_SNAPSHOT` plus the apps' `apt` packages;
2. the Frappe bench (`core-runtime`) — env, frappe app, built assets; changes only on a Frappe bump;
3. the custom apps delta — just the apps plus the files they added to `env/`, `assets/`, `sites/`;
   the only layer that changes on a custom-app bump;
4. upstream `entrypoint.sh` / `start.sh` (from frappe_docker at a pinned commit).

`COPY --link` keeps layers independent, so a custom-app bump rebuilds and ships only the custom layer.

### Why the base layers differ from what 16X already has

16X already runs `frappe/erpnext:v16.35.0`, but its nodes will still download our base layers
once. `frappe/base:v16.35.0` was **re-pushed on 2026-09-28**, so its 474 MB layer has a
different digest from the base layer inside `frappe/erpnext:v16.35.0` (which was built from
the earlier push). Layer sharing on the nodes therefore starts with the second build of this
image, not the first.

## Install time

`bench new-site` with a Frappe-only image takes about **28–33 s** (28 s measured locally with
the installer-API path of `scripts/install-test.sh`; CI reports `install_seconds`), so new sites are created by a normal install — no pre-built
"golden" backup/restore job is needed. Revisit that if custom apps make `new-site` slow
(watch `install_seconds` in the build report).
