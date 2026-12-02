#!/usr/bin/env bash
# Runs the chart's rendered site-bootstrap Job script (the real container command, env and args)
# in Docker against pinned MariaDB + Valkey, with Pod-Security-like settings, and checks that no
# password appears on any process command line while it runs.
#   chart/tests/bootstrap-docker.sh IMAGE_REF [app ...]     (needs docker, helm, yq; no network)
set -euo pipefail
chart=$(cd "$(dirname "$0")/.." && pwd)
helm=${HELM:-helm}
ref=${1:?usage: bootstrap-docker.sh IMAGE_REF [app ...]}; shift
MARIADB_IMAGE=${MARIADB_IMAGE:-docker.io/library/mariadb:10.11.19@sha256:e5fe75b2b9de0eb9f6f9a4d9c97272fb3a7480e389ccd487a786bab2a12cc0d7}
VALKEY_IMAGE=${VALKEY_IMAGE:-docker.io/valkey/valkey:7.2.14@sha256:ef0f9fb533b1f06fb7aba6478d758ca1c077d49e2bcb2b4365a4ea7f50b6d42e}
SITE=${SITE:-boot.example.com}
run_id=frappe-bt-$$
net=$run_id vol=$run_id-sites
db_pw=$(openssl rand -hex 16)
admin_pw=$(openssl rand -hex 16)
out=$(mktemp -d)
cleanup() {
  docker rm -f "$run_id-db" "$run_id-redis" "$run_id-boot" >/dev/null 2>&1 || true
  docker volume rm "$vol" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rm -rf "$out"
}
trap cleanup EXIT

apps=$(IFS=,; echo "$*")
digest=$(printf '0%.0s' $(seq 64))
"$helm" template frappe-apps "$chart" -n frappe-apps --set "site.name=$SITE" \
  --set erpnext.image.repository=ghcr.io/example/frappe-apps --set "erpnext.image.tag=ci@sha256:$digest" \
  --set site.bootstrap.enabled=true ${apps:+--set "site.bootstrap.installApps={$apps}"} \
  --show-only templates/site-bootstrap-job.yaml > "$out/job.yaml"
c='.spec.template.spec.containers[0]'
yq -r "$c.command[2]" "$out/job.yaml" > "$out/script.sh"
cmd0=$(yq -r "$c.command[3]" "$out/job.yaml")
mapfile -t args < <(yq -r "$c.args[]" "$out/job.yaml")
new_site_py=$(yq -r "$c.env[] | select(.name == \"NEW_SITE_PY\") | .value" "$out/job.yaml")
grep -q 'password' <(yq -r "$c.command[], $c.args[]" "$out/job.yaml" | grep -v '^#' | grep -i -- '--.*password') \
  && { echo "FAIL: a password option is on the command line"; exit 1; } || echo "ok   no password option in command/args"

docker network create --internal "$net" >/dev/null
docker volume create "$vol" >/dev/null
docker run --rm --network none --user 0 --mount "type=volume,src=$vol,dst=/s,volume-nocopy" --entrypoint chown "$ref" 1000:1000 /s
docker run -d --name "$run_id-db" --network "$net" --network-alias db -e MARIADB_ROOT_PASSWORD="$db_pw" "$MARIADB_IMAGE" \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci \
  --skip-character-set-client-handshake --skip-innodb-read-only-compressed >/dev/null
docker run -d --name "$run_id-redis" --network "$net" --network-alias redis "$VALKEY_IMAGE" >/dev/null
for _ in $(seq 60); do docker exec "$run_id-db" healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 && break; sleep 2; done

app=(docker run --network "$net" --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges
     --mount "type=volume,src=$vol,dst=/home/frappe/frappe-bench/sites,volume-nocopy")
# configure (as the chart's configure Job)
"${app[@]}" --rm "$ref" bash -ec '
  ls -1 apps > sites/apps.txt
  echo "{}" > sites/common_site_config.json
  bench set-config -gp db_port 3306; bench set-config -g db_host db
  bench set-config -g redis_cache redis://redis:6379; bench set-config -g redis_queue redis://redis:6379
  bench set-config -g redis_socketio redis://redis:6379; bench set-config -gp socketio_port 9000' >/dev/null

run_boot() {
  "${app[@]}" --name "$run_id-boot" -v "$out/script.sh:/bootstrap.sh:ro" --entrypoint bash \
    -e SITE_NAME="$SITE" -e NEW_SITE_PY="$new_site_py" -e DB_HOST=db -e DB_PORT=3306 -e DB_ROOT_USER=root \
    -e DB_ROOT_PASSWORD="$db_pw" -e ADMIN_PASSWORD="$admin_pw" \
    "$ref" -ec "$(cat "$out/script.sh")" "$cmd0" "${args[@]}"
}
# watch every process command line while the Job runs
( run_boot > "$out/boot.log" 2>&1; echo $? > "$out/rc" ) &
while [ ! -f "$out/rc" ]; do
  docker exec "$run_id-boot" sh -c 'for f in /proc/[0-9]*/cmdline; do tr "\0" " " < "$f"; echo; done' >> "$out/cmdlines" 2>/dev/null || true
  sleep 1
done
docker rm -f "$run_id-boot" >/dev/null
cat "$out/boot.log" | tr '\r' '\n' | grep -v '^Updating DocTypes' | tail -20
[ "$(cat "$out/rc")" = 0 ] || { echo "FAIL: bootstrap exited $(cat "$out/rc")"; exit 1; }
echo "ok   bootstrap succeeded"
lines=$(wc -l < "$out/cmdlines")
if grep -qF -e "$db_pw" -e "$admin_pw" "$out/cmdlines" "$out/boot.log"; then echo "FAIL: a password is on a command line or in the log"; exit 1; fi
echo "ok   no password in $lines sampled command lines or the log"
grep -q 'new_site\|_new_site\|NEW_SITE_PY\|python -c' "$out/cmdlines" && echo "ok   sampled the installer step" || echo "note: installer step not sampled"

# Administrator password works; root password is used for the site DB user creation only
"${app[@]}" --rm -e ADMIN_PASSWORD="$admin_pw" "$ref" bash -ec "cd sites && ../env/bin/python -c '
import os, frappe
from frappe.utils.password import check_password
frappe.init(\"$SITE\"); frappe.connect()
check_password(\"Administrator\", os.environ[\"ADMIN_PASSWORD\"])
print(\"ok   Administrator password verified\")
print(\"apps:\", frappe.get_installed_apps())
'"
# idempotent rerun
run_boot > "$out/boot2.log" 2>&1 || { cat "$out/boot2.log"; echo "FAIL: rerun"; exit 1; }
docker rm -f "$run_id-boot" >/dev/null
grep -q "already exists; no changes made" "$out/boot2.log" && echo "ok   rerun leaves the site alone"
echo "PASS bootstrap-docker"
