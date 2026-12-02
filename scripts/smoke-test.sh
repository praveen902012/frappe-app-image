#!/usr/bin/env bash
# Static checks on a built image (no database needed).
#   scripts/smoke-test.sh IMAGE_REF
# If GIT_TOKEN is set, also proves the token is not anywhere in the image or its history.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
ref=${1:?usage: smoke-test.sh IMAGE_REF}

names=$(python3 -c "import json;print(' '.join(a['name'] for a in json.load(open('$root/apps.json'))))")
branch=$(python3 -c "import json;print(json.load(open('$root/apps.json'))[0]['branch'])")
frappe_version=""
[[ "$branch" =~ ^v([0-9]+\.[0-9]+\.[0-9]+)$ ]] && frappe_version=${BASH_REMATCH[1]}

# Test switch (ALLOW_ERPNEXT=1): the image must carry the test label; without the switch it
# must not, and smoke_check.py requires that ERPNext is absent.
allow_erpnext=0
[[ "${ALLOW_ERPNEXT:-}" == 1 ]] && allow_erpnext=1
label=$(docker inspect --format '{{ index .Config.Labels "io.frappe.erpnext" }}' "$ref")
if [[ "$allow_erpnext" == 1 ]]; then
  [[ "$label" == allowed-for-test ]] || { echo "FAIL ALLOW_ERPNEXT=1 but the image has no io.frappe.erpnext=allowed-for-test label" >&2; exit 1; }
  echo "PASS test image: io.frappe.erpnext=$label"
else
  [[ -z "$label" ]] || { echo "FAIL the image is labelled io.frappe.erpnext=$label (a test image); set ALLOW_ERPNEXT=1 to test it" >&2; exit 1; }
fi

# Same restrictions as the Helm chart: uid 1000, no capabilities, no privilege escalation.
docker run --rm -i \
  --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges \
  -e EXPECTED_APPS="$names" -e EXPECTED_FRAPPE_VERSION="$frappe_version" \
  -e ALLOW_ERPNEXT="$allow_erpnext" \
  "$ref" /home/frappe/frappe-bench/env/bin/python - < "$root/scripts/smoke_check.py"

if [[ -n "${GIT_TOKEN:-}" ]]; then
  b64=$(printf 'x-access-token:%s' "$GIT_TOKEN" | base64 -w0)
  # Patterns go to grep through a pipe (printf is a shell builtin), never as arguments,
  # so the token is not in any process's command line.
  patterns() { printf '%s\n%s\n' "$GIT_TOKEN" "$b64"; }
  # grep -c (not -q) reads the whole stream: with -q, grep exits at the first match, the
  # producer dies of SIGPIPE and pipefail turns "found" into "not found". A failing producer
  # still fails the script (set -e); only grep's "no match" status is ignored.
  hits=$(docker history --no-trunc "$ref" | { grep -cF -f <(patterns) || true; })
  if [[ "$hits" != 0 ]]; then
    echo "FAIL token found in image history" >&2; exit 1
  fi
  # The runtime stage only COPYs (never deletes), so its filesystem holds every byte we ship.
  cid=$(docker create "$ref")
  trap 'docker rm -f "$cid" >/dev/null' EXIT
  hits=$(docker export "$cid" | { grep -caF -f <(patterns) || true; })
  if [[ "$hits" != 0 ]]; then
    echo "FAIL token found in the image filesystem" >&2; exit 1
  fi
  echo "PASS git token is not in the image filesystem or history"
fi
