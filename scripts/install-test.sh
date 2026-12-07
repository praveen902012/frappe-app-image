#!/usr/bin/env bash
# End-to-end install test, the same way the Helm chart runs the image:
#   empty sites volume -> configure (chart's configure Job script) -> new site with every
#   custom app (Frappe's installer, scripts/new_site.py) -> gunicorn + socketio + nginx -> /api/method/ping == pong.
# Passwords travel only in environments (docker run -e NAME, value taken from this script's
# environment), never on a command line: not in `docker run` argv, not in the container's argv.
#
#   scripts/install-test.sh IMAGE_REF
# Writes build/install-test.env with INSTALL_SECONDS. KEEP=1 leaves everything running.
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
ref=${1:?usage: install-test.sh IMAGE_REF}

# Same versions as 16X, pinned by digest.
MARIADB_IMAGE=${MARIADB_IMAGE:-docker.io/library/mariadb:10.11.19@sha256:e5fe75b2b9de0eb9f6f9a4d9c97272fb3a7480e389ccd487a786bab2a12cc0d7}
VALKEY_IMAGE=${VALKEY_IMAGE:-docker.io/valkey/valkey:7.2.14@sha256:ef0f9fb533b1f06fb7aba6478d758ca1c077d49e2bcb2b4365a4ea7f50b6d42e}
SITE=${SITE:-test.localhost}
run_id=frappe-it-$$
net=$run_id vol=$run_id-sites
db_pw=$(openssl rand -hex 16)
admin_pw=$(openssl rand -hex 16)
mkdir -p "$root/build"

cleanup() {
  [[ "${KEEP:-0}" == 1 ]] && { echo "KEEP=1: leaving network $net, volume $vol and $run_id-* containers"; return; }
  docker rm -f "$run_id-db" "$run_id-redis" "$run_id-web" "$run_id-socketio" "$run_id-nginx" >/dev/null 2>&1 || true
  docker volume rm "$vol" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# Chart-like security for every app container.
app=(docker run --network "$net" --user 1000:1000 --cap-drop ALL --security-opt no-new-privileges
     --mount "type=volume,src=$vol,dst=/home/frappe/frappe-bench/sites,volume-nocopy")

docker network create "$net" >/dev/null
docker volume create "$vol" >/dev/null
# An empty PVC + fsGroup 1000 in Kubernetes; here: an empty volume owned by 1000.
docker run --rm --user 0 --mount "type=volume,src=$vol,dst=/s,volume-nocopy" --entrypoint chown "$ref" 1000:1000 /s

# Same server options as the chart's MariaDB ConfigMap.
MARIADB_ROOT_PASSWORD=$db_pw docker run -d --name "$run_id-db" --network "$net" --network-alias mariadb \
  -e MARIADB_ROOT_PASSWORD "$MARIADB_IMAGE" \
  --character-set-server=utf8mb4 --collation-server=utf8mb4_unicode_ci \
  --skip-character-set-client-handshake --skip-innodb-read-only-compressed >/dev/null
docker run -d --name "$run_id-redis" --network "$net" --network-alias redis "$VALKEY_IMAGE" >/dev/null

for _ in $(seq 60); do
  docker exec "$run_id-db" healthcheck.sh --connect --innodb_initialized >/dev/null 2>&1 && break
  sleep 2
done
docker exec "$run_id-db" healthcheck.sh --connect --innodb_initialized >/dev/null

# The chart's configure Job, verbatim apart from the values.
"${app[@]}" --rm "$ref" bash -ec '
  ls -1 apps > sites/apps.txt
  test -f sites/common_site_config.json || echo "{}" > sites/common_site_config.json
  bench set-config -gp db_port 3306
  bench set-config -g db_host mariadb
  bench set-config -g redis_cache redis://redis:6379
  bench set-config -g redis_queue redis://redis:6379
  bench set-config -g redis_socketio redis://redis:6379
  bench set-config -gp socketio_port 9000'

mapfile -t custom < <(python3 -c "import json;[print(a['name']) for a in json.load(open('$root/apps.json'))[1:]]")
echo "new site $SITE with apps: frappe ${custom[*]}"

start=$(date +%s)
# What `bench new-site --db-type=mariadb --db-host=mariadb --db-port=3306 --mariadb-root-username=root
# --mariadb-user-host-login-scope=% --install-app ...` does (the chart's site-bootstrap Job), through
# Frappe's installer API so DB_ROOT_PASSWORD / ADMIN_PASSWORD are read from the environment.
DB_ROOT_PASSWORD=$db_pw ADMIN_PASSWORD=$admin_pw \
"${app[@]}" --rm -i -e DB_ROOT_PASSWORD -e ADMIN_PASSWORD -e DB_HOST=mariadb -e DB_PORT=3306 \
  --workdir /home/frappe/frappe-bench/sites "$ref" \
  /home/frappe/frappe-bench/env/bin/python - "$SITE" "${custom[@]}" < "$root/scripts/new_site.py" \
  | tr '\r' '\n' | grep -v --line-buffered '^Updating DocTypes'
install_seconds=$(( $(date +%s) - start ))
echo "INSTALL_SECONDS=$install_seconds" > "$root/build/install-test.env"
echo "new site took ${install_seconds}s"

# ERPNext is on the site only when it was one of the apps to install.
if [[ " ${custom[*]} " == *" erpnext "* ]]; then
  "${app[@]}" --rm "$ref" bash -ec "bench --site '$SITE' list-apps; bench --site '$SITE' list-apps | grep -qi '^erpnext'"
else
  "${app[@]}" --rm "$ref" bash -ec "bench --site '$SITE' list-apps; ! bench --site '$SITE' list-apps | grep -qi erpnext"
fi

"${app[@]}" -d --name "$run_id-web" --network-alias web "$ref" >/dev/null
"${app[@]}" -d --name "$run_id-socketio" --network-alias socketio -e FRAPPE_SOCKETIO_PORT=9000 \
  "$ref" node /home/frappe/frappe-bench/apps/frappe/socketio.js >/dev/null

probe() {  # curl from inside the network, using the image's own curl
  docker run --rm --network "$net" --entrypoint curl "$ref" -fsS --retry 30 --retry-delay 2 \
    --retry-all-errors -H "Host: $SITE" "$@"
}
ping=$(probe http://web:8000/api/method/ping) || {
  echo "the web container did not answer; its log:"; docker logs "$run_id-web" 2>&1 | tail -50; exit 1; }
echo "ping: $ping"
[[ "$ping" == '{"message":"pong"}' ]] || { docker logs "$run_id-web" | tail -50; exit 1; }
io=$(probe 'http://socketio:9000/socket.io/?EIO=4&transport=polling') || {
  echo "the socketio container did not answer; its log:"; docker logs "$run_id-socketio" 2>&1 | tail -50; exit 1; }
echo "socket.io: ${io:0:60}"
[[ "$io" == 0\{* ]] || { docker logs "$run_id-socketio" | tail -50; exit 1; }
# nginx in front, as the charts run it (uid/gid 1000): it writes its config at start.
"${app[@]}" -d --name "$run_id-nginx" --network-alias nginx -e BACKEND=web:8000 -e SOCKETIO=socketio:9000 \
  -e FRAPPE_SITE_NAME_HEADER="$SITE" "$ref" nginx-entrypoint.sh >/dev/null
via=$(probe http://nginx:8080/api/method/ping) || {
  echo "nginx did not answer; its log:"; docker logs "$run_id-nginx" 2>&1 | tail -50; exit 1; }
echo "ping through nginx: $via"
[[ "$via" == '{"message":"pong"}' ]] || { docker logs "$run_id-nginx" 2>&1 | tail -50; exit 1; }
echo "PASS install test (${install_seconds}s for the new site)"
