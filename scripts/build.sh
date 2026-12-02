#!/usr/bin/env bash
# Build the Frappe + custom apps image for linux/amd64 from apps.json.
#
#   scripts/build.sh                      # build and load into the local Docker (for tests)
#   OUTPUT=push IMAGE=ghcr.io/OWNER/frappe-apps BUILD_N=42 scripts/build.sh
#
# Environment:
#   IMAGE          image repository (default: frappe-apps-local)
#   BUILD_N        build number in the tag (default: local)
#   OUTPUT         load (default) | push | oci (writes build/image.oci.tar, for size checks)
#                  | cache (builds only the public Frappe core stages, for CACHE_TO; no token used)
#                  push = push BY DIGEST only, no tag: scripts/verify-pushed.sh checks the pushed
#                  image against the tested one and only then creates the tag.
#   COMPRESSION    layer compression for push/oci: zstd (default) or gzip
#   GIT_TOKEN      token for private app repos (or GIT_TOKEN_FILE=path). Passed as a BuildKit secret.
#   CACHE_FROM / CACHE_TO   e.g. type=gha,scope=frappe-core  /  type=gha,mode=max,scope=frappe-core
#                  CACHE_TO with OUTPUT=load|push|oci and private apps would store their source in
#                  the cache (mode=max keeps the custom stage); CI exports only OUTPUT=cache.
#   SKIP_PRECHECK=1         skip the pre-build app check (it still runs inside the build)
#   EXTRA_BUILD_FLAGS       extra flags for docker buildx build (word-split)
#   ALLOW_ERPNEXT=1         TEST SWITCH, off by default. Accepts erpnext and apps that require it,
#                  labels the image io.frappe.erpnext="allowed-for-test", tags it
#                  test-<apps>-<pin>, and refuses to use an image repository named frappe-apps.
#
# Writes build/build.env (IMAGE, TAG, REF, DIGEST, CONFIG_DIGEST[, PUSHED_BY_DIGEST]) and
# build/metadata.json. For OUTPUT=push, REF is IMAGE@DIGEST (the tag does not exist yet).
set -euo pipefail

root=$(cd "$(dirname "$0")/.." && pwd)
cd "$root"

IMAGE=${IMAGE:-frappe-apps-local}
BUILD_N=${BUILD_N:-local}
OUTPUT=${OUTPUT:-load}
COMPRESSION=${COMPRESSION:-zstd}

if [[ "$(uname -m)" != x86_64 && "${ALLOW_EMULATION:-0}" != 1 ]]; then
  echo "Refusing to build linux/amd64 under emulation on $(uname -m) (hours, flaky)." >&2
  echo "Build in CI (GitHub Actions) or on an amd64 host. ALLOW_EMULATION=1 overrides." >&2
  exit 1
fi

# Test switch: exactly "1" turns it on; anything else is off (and is passed on as off).
if [[ "${ALLOW_ERPNEXT:-}" == 1 ]]; then
  export ALLOW_ERPNEXT=1
  if [[ "${IMAGE##*/}" == frappe-apps ]]; then
    echo "ALLOW_ERPNEXT=1: a test image must not go to the frappe-apps repository; use frappe-apps-test." >&2
    exit 1
  fi
  echo "ALLOW_ERPNEXT=1: building a TEST image that may contain ERPNext" >&2
else
  export ALLOW_ERPNEXT=0
fi

python3 image/bench_apps.py validate apps.json
# Only the allow-listed KEY=VALUE pairs are read (no declare/eval of the output).
# shellcheck source=scripts/build-args.sh
source scripts/build-args.sh
build_args=$(python3 image/bench_apps.py build-args apps.json)
load_build_args <<<"$build_args"

secret_flags=()
if [[ "$OUTPUT" == cache ]]; then
  :  # the core stages never see the token
elif [[ -n "${GIT_TOKEN_FILE:-}" ]]; then
  secret_flags=(--secret "id=git_token,src=$GIT_TOKEN_FILE")
elif [[ -n "${GIT_TOKEN:-}" ]]; then
  secret_flags=(--secret "id=git_token,env=GIT_TOKEN")
elif [[ "$HAS_PRIVATE" == 1 ]]; then
  echo "apps.json has private apps: set GIT_TOKEN or GIT_TOKEN_FILE." >&2
  exit 1
fi

if [[ "${SKIP_PRECHECK:-0}" != 1 && "$OUTPUT" != cache ]]; then
  python3 image/bench_apps.py precheck apps.json
fi

if [[ "$FRAPPE_BRANCH" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  prefix=$FRAPPE_BRANCH
else
  prefix="frappe-${FRAPPE_COMMIT:0:7}"
fi
TAG="${prefix}-${PIN7}-${BUILD_N}"
test_flags=()
if [[ "$ALLOW_ERPNEXT" == 1 ]]; then
  # e.g. test-erpnext-hrms-1a2b3c4: clearly not a normal build.
  names=${APP_NAMES#frappe}
  names=${names# }
  TAG="test-${names// /-}-${PIN7}"
  test_flags=(--build-arg ALLOW_ERPNEXT=1 --label io.frappe.erpnext=allowed-for-test)
fi

# Reproducible timestamps: the same inputs give the same image config and layers,
# so the image pushed after the tests is bit-for-bit the image that was tested.
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct 2>/dev/null || echo 0)
export SOURCE_DATE_EPOCH

mkdir -p build
target=()
case "$OUTPUT" in
  load) out="type=docker,name=$IMAGE:$TAG,rewrite-timestamp=true" ;;
  # By digest only: no tag exists until verify-pushed.sh has compared it with the tested image.
  push) out="type=image,name=$IMAGE,push-by-digest=true,name-canonical=true,push=true,oci-mediatypes=true,compression=$COMPRESSION,force-compression=true,rewrite-timestamp=true" ;;
  oci)  out="type=oci,dest=build/image.oci.tar,name=$IMAGE:$TAG,compression=$COMPRESSION,force-compression=true,rewrite-timestamp=true" ;;
  cache) out="type=cacheonly"; target=(--target core-runtime) ;;
  *) echo "OUTPUT must be load, push, oci or cache" >&2; exit 1 ;;
esac

cache_flags=()
[[ -n "${CACHE_FROM:-}" ]] && cache_flags+=(--cache-from "$CACHE_FROM")
[[ -n "${CACHE_TO:-}" ]] && cache_flags+=(--cache-to "$CACHE_TO")
# shellcheck disable=SC2206
extra=(${EXTRA_BUILD_FLAGS:-})

echo "Building $IMAGE:$TAG (apps: $APP_NAMES; output: $OUTPUT)"
docker buildx build \
  --platform linux/amd64 \
  --file Containerfile \
  "${target[@]}" \
  --build-arg "FRAPPE_URL=$FRAPPE_URL" \
  --build-arg "FRAPPE_BRANCH=$FRAPPE_BRANCH" \
  --build-arg "FRAPPE_COMMIT=$FRAPPE_COMMIT" \
  --build-arg "CUSTOM_APPS=$CUSTOM_APPS" \
  --build-arg "APPS_LOCK=$APPS_LOCK" \
  --build-arg "APP_NAMES=$APP_NAMES" \
  --build-arg "APT_PACKAGES=$APT_PACKAGES" \
  --build-arg "APT_BUILD_PACKAGES=$APT_BUILD_PACKAGES" \
  --build-arg "IMAGE_SOURCE=${IMAGE_SOURCE:-}" \
  --build-arg "SOURCE_DATE_EPOCH=$SOURCE_DATE_EPOCH" \
  "${test_flags[@]}" \
  "${secret_flags[@]}" \
  "${cache_flags[@]}" \
  "${extra[@]}" \
  --provenance=false \
  --metadata-file build/metadata.json \
  --output "$out" \
  .

if [[ "$OUTPUT" == cache ]]; then echo "core stages built (cache only)"; exit 0; fi

meta() { python3 -c "import json,sys;print(json.load(open('build/metadata.json')).get(sys.argv[1],''))" "$1"; }
DIGEST=$(meta containerimage.digest)
CONFIG_DIGEST=$(meta containerimage.config.digest)
if [[ "$OUTPUT" == push ]]; then
  [[ "$DIGEST" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "push: no digest in build/metadata.json" >&2; exit 1; }
  ref="$IMAGE@$DIGEST"
else
  ref="$IMAGE:$TAG${DIGEST:+@$DIGEST}"
fi
cat > build/build.env <<EOF
IMAGE=$IMAGE
TAG=$TAG
DIGEST=$DIGEST
CONFIG_DIGEST=$CONFIG_DIGEST
REF=$ref
EOF
if [[ "$OUTPUT" == push ]]; then echo "PUSHED_BY_DIGEST=1" >> build/build.env; fi
cat build/build.env
