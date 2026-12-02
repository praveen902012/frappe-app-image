#!/usr/bin/env bash
# Chart checks without a cluster: lint, render both values files, render the bootstrap Job,
# and prove that every guardrail makes `helm template` fail.
#   chart/tests/guardrails.sh            (needs helm on PATH; HELM=/path/to/helm to override)
set -euo pipefail
chart=$(cd "$(dirname "$0")/.." && pwd)
helm=${HELM:-helm}
digest=$(printf '0%.0s' $(seq 64))
img=(--set erpnext.image.repository=ghcr.io/example/frappe-apps --set "erpnext.image.tag=ci@sha256:$digest")
generic=(--set site.name=frappe.example.com "${img[@]}")
example=(-f "$chart/values.16x.example.yaml" "${img[@]}")
out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT
fails=0

ok()  { echo "ok   $*"; }
bad() { echo "FAIL $*"; fails=$((fails + 1)); }

echo "== lint"
"$helm" lint "$chart" "${generic[@]}"
"$helm" lint "$chart" "${example[@]}"

echo "== render"
"$helm" template frappe-apps "$chart" -n frappe-apps "${generic[@]}" > "$out/generic.yaml" && ok "values.yaml renders"
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" > "$out/16x.yaml" && ok "values.16x.example.yaml renders"
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set site.bootstrap.enabled=true --set 'site.bootstrap.installApps={my_app,other_app}' \
  --show-only templates/site-bootstrap-job.yaml > "$out/bootstrap.yaml" && ok "bootstrap Job renders"
grep -q -- '"--install-app=my_app"' "$out/bootstrap.yaml" && grep -q -- '"--install-app=other_app"' "$out/bootstrap.yaml" \
  && ok "bootstrap passes one --install-app per entry" || bad "bootstrap --install-app args"
grep -qi -- 'install-app=erpnext' "$out/bootstrap.yaml" && bad "bootstrap mentions --install-app=erpnext" || ok "no --install-app=erpnext"
grep -q 'list-apps' "$out/bootstrap.yaml" && ok "bootstrap verifies list-apps" || bad "bootstrap list-apps check missing"
grep -qiE -- '--(mariadb-root|db-root|admin)-password' "$out/bootstrap.yaml" && bad "bootstrap passes a password option" || ok "no password option in the bootstrap Job"
grep -q '_new_site(' "$out/bootstrap.yaml" && ok "bootstrap uses frappe.installer._new_site" || bad "bootstrap installer step missing"
grep -q 'activeDeadlineSeconds: 2400' "$out/bootstrap.yaml" && ok "bootstrap activeDeadlineSeconds" || bad "bootstrap activeDeadlineSeconds"
valkey='docker.io/valkey/valkey:7.2.14@sha256:ef0f9fb533b1f06fb7aba6478d758ca1c077d49e2bcb2b4365a4ea7f50b6d42e'
[ "$(grep -c "image: $valkey$" "$out/16x.yaml")" -ge 2 ] && ok "valkey pinned by digest" || bad "valkey image not pinned"
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" --skip-tests > "$out/notests.yaml"
unpinned=$(grep -E '^\s*image:' "$out/notests.yaml" | grep -v '@sha256:[a-f0-9]\{64\}' || true)
[ -z "$unpinned" ] && ok "every image pinned by digest (--skip-tests)" || bad "unpinned images: $unpinned"
grep -q 'image: busybox' "$out/16x.yaml" && ok "upstream helm-test pod (busybox) present only as a test hook; never run" || true
sa=$(awk '/^kind: ServiceAccount$/{f=1} f&&/^  name:/{n=$2} f&&/^automountServiceAccountToken:/{print n": "$2; f=0}' "$out/16x.yaml")
echo "$sa" | grep -q '^frappe-apps: false$' && ok "app ServiceAccount has automountServiceAccountToken: false" || bad "app ServiceAccount automount ($sa)"
echo "$sa" | grep -q 'true' && bad "a ServiceAccount automounts its token" || ok "no ServiceAccount automounts its token"
for f in "$out"/generic.yaml "$out"/16x.yaml; do
  grep -q '^kind: Secret$' "$f" && bad "$(basename "$f") renders a Secret" || ok "$(basename "$f") renders no Secret"
  grep -qE 'image: "?(docker\.io/)?frappe/erpnext' "$f" && bad "$(basename "$f") uses frappe/erpnext" || ok "$(basename "$f") no frappe/erpnext image"
done

# expect_fail <description> <pattern in the error> <helm template args...>
expect_fail() {
  local desc=$1 pattern=$2; shift 2
  local log="$out/err.txt"
  if "$helm" template "$@" > /dev/null 2> "$log"; then
    bad "$desc (rendered, expected failure)"
  elif grep -q -- "$pattern" "$log"; then
    ok "$desc"
  else
    bad "$desc (failed for another reason:)"; cat "$log"
  fi
}

echo "== guardrails (each must fail)"
expect_fail "namespace erpnext" 'namespace "erpnext"' frappe-apps "$chart" -n erpnext "${example[@]}"
expect_fail "release frappe" 'release name "frappe"' frappe "$chart" -n frappe-apps "${example[@]}"
expect_fail "installApps erpnext" 'installApps contains erpnext' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set 'site.bootstrap.installApps={my_app,erpnext}'
expect_fail "installApps ERPNext (case)" 'installApps contains erpnext' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set 'site.bootstrap.installApps={ERPNext}'
expect_fail "installApps shell metacharacters" 'not a valid Frappe app name' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set 'site.bootstrap.installApps={a;rm}'
expect_fail "mutable tag" 'must be pinned' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.image.tag=v1.0.0
expect_fail "latest tag" 'must be pinned' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.image.tag=latest
expect_fail "short digest" 'must be pinned' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.image.tag=v1@sha256:abc
expect_fail "image frappe/erpnext" 'ERPNext image' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.image.repository=frappe/erpnext
expect_fail "image docker.io/frappe/erpnext" 'ERPNext image' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.image.repository=docker.io/frappe/erpnext
expect_fail "image frappe/erpnext + allowMutableTag" 'ERPNext image' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set erpnext.image.repository=docker.io/frappe/erpnext --set erpnext.image.tag=v16.35.0 --set allowMutableTag=true
expect_fail "placeholder image (values.16x.example.yaml as is)" 'must be lowercase' frappe-apps "$chart" -n frappe-apps -f "$chart/values.16x.example.yaml"
expect_fail "upstream createSite enabled" 'createSite' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.jobs.createSite.enabled=true
expect_fail "bootstrap via --show-only still guarded" 'release name "frappe"' frappe "$chart" -n frappe-apps "${example[@]}" \
  --set site.bootstrap.enabled=true --show-only templates/site-bootstrap-job.yaml
expect_fail "site.name not in ingress hosts" 'must be one of erpnext.ingress.hosts' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set site.name=other.example.com
expect_fail "dbHost mismatch" 'erpnext.dbHost must be' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.dbHost=frappe-mariadb
expect_fail "missing image" 'erpnext.image.repository is required' frappe-apps "$chart" -n frappe-apps --set site.name=x.example.com
for w in nginx socketio worker.gunicorn worker.scheduler worker.default worker.short worker.long; do
  expect_fail "$w sidecars" "erpnext.$w.sidecars/initContainers must be empty" frappe-apps "$chart" -n frappe-apps "${example[@]}" \
    --set "erpnext.$w.sidecars[0].name=x" --set "erpnext.$w.sidecars[0].image=busybox"
  expect_fail "$w initContainers" "erpnext.$w.sidecars/initContainers must be empty" frappe-apps "$chart" -n frappe-apps "${example[@]}" \
    --set "erpnext.$w.initContainers[0].name=x" --set "erpnext.$w.initContainers[0].image=busybox"
done
for j in configure volumePermissions migrate backup custom clearCache dropSite createMultipleSites; do
  expect_fail "upstream job $j enabled" "erpnext.jobs" frappe-apps "$chart" -n frappe-apps "${example[@]}" --set "erpnext.jobs.$j.enabled=true"
done
for sub in mariadb-sts mariadb-subchart postgresql-sts redis-cache dragonfly-queue; do
  expect_fail "bundled $sub enabled" "erpnext.$sub.enabled must be false" frappe-apps "$chart" -n frappe-apps "${example[@]}" --set "erpnext.$sub.enabled=true"
done
expect_fail "externalRedis in another namespace" 'externalRedis.cache' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set erpnext.externalRedis.cache=redis://frappe-valkey-cache.erpnext.svc.cluster.local:6379
expect_fail "externalRedis outside the cluster" 'externalRedis.queue' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set erpnext.externalRedis.queue=redis://redis.example.com:6379
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.externalRedis.cache=redis://my-cache.frappe-apps.svc:6379 > /dev/null \
  && ok "externalRedis in the release namespace renders" || bad "externalRedis in the release namespace"
expect_fail "valkey tag override" 'valkey-cache.image must be' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.valkey-cache.image.tag=8.0
expect_fail "valkey repository override" 'valkey-queue.image must be' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.valkey-queue.image.repository=evil/valkey
expect_fail "valkey registry override" 'valkey-queue.image must be' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.valkey-queue.image.registry=ghcr.io
expect_fail "global.imageRegistry" 'global.imageRegistry' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set global.imageRegistry=evil.example.com
expect_fail "valkey metrics sidecar" 'metrics.enabled' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.valkey-cache.metrics.enabled=true
expect_fail "valkey disabled" 'valkey-queue.enabled must be true' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.valkey-queue.enabled=false
expect_fail "external DB in another namespace" 'must be a Service in namespace frappe-apps' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set database.enabled=false --set erpnext.dbHost=frappe-mariadb.erpnext.svc.cluster.local
expect_fail "external DB outside the cluster" 'must be a Service in namespace frappe-apps' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set database.enabled=false --set erpnext.dbHost=db.example.com
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" --set database.enabled=false --set erpnext.dbHost=my-db.frappe-apps.svc > /dev/null \
  && ok "external DB in the release namespace renders" || bad "external DB in the release namespace"
expect_fail "upstream ServiceAccount re-enabled" 'erpnext.serviceAccount must be' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.serviceAccount.create=true

echo "== allowErpnext test switch (off by default)"
grep -q '^allowErpnext: false$' "$chart/values.yaml" && ok "allowErpnext defaults to false" || bad "allowErpnext default"
boot=(--set site.bootstrap.enabled=true --show-only templates/site-bootstrap-job.yaml)
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" "${boot[@]}" > "$out/boot-default.yaml"
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" "${boot[@]}" --set allowErpnext=false > "$out/boot-off.yaml"
cmp -s "$out/boot-default.yaml" "$out/boot-off.yaml" && ok "allowErpnext=false renders the same bootstrap Job as the default" || bad "allowErpnext=false differs from the default"
for check in 'GUARDRAIL: refusing to install erpnext' 'GUARDRAIL: image contains apps/erpnext' 'lists erpnext' 'refusing to install erpnext\")'; do
  grep -qF -- "$check" "$out/boot-off.yaml" && ok "off: bootstrap keeps: $check" || bad "off: bootstrap lost: $check"
done
grep -q 'this image contains apps/erpnext' "$out/16x.yaml" && ok "off: configure Job refuses an image with apps/erpnext" || bad "off: configure Job check missing"
expect_fail "off: allowErpnext=false still refuses erpnext" 'installApps contains erpnext' frappe-apps "$chart" -n frappe-apps "${example[@]}" \
  --set allowErpnext=false --set 'site.bootstrap.installApps={erpnext,hrms}'
expect_fail "allowErpnext must be a boolean" 'allowErpnext must be true or false' frappe-apps "$chart" -n frappe-apps "${example[@]}" --set-string allowErpnext=yes
on=("${example[@]}" --set allowErpnext=true --set 'site.bootstrap.installApps={erpnext,hrms}')
"$helm" template frappe-apps "$chart" -n frappe-apps "${on[@]}" "${boot[@]}" > "$out/boot-on.yaml" && ok "on: erpnext and hrms render" || bad "on: render"
grep -q -- '"--install-app=erpnext"' "$out/boot-on.yaml" && grep -q -- '"--install-app=hrms"' "$out/boot-on.yaml" && ok "on: one --install-app per entry" || bad "on: --install-app args"
grep -qE 'app" = erpnext|image contains apps/erpnext|lists erpnext' "$out/boot-on.yaml" && bad "on: an ERPNext refusal is still in the bootstrap script" || ok "on: the bootstrap script's ERPNext refusals are off"
grep -q 'if False:  # allowErpnext test switch' "$out/boot-on.yaml" && ok "on: new_site.py's own refusal is off" || bad "on: new_site.py refusal still active"
grep -q 'TEST SWITCH allowErpnext is on' "$out/boot-on.yaml" && ok "on: the Job says the switch is on" || bad "on: no notice in the Job"
"$helm" template frappe-apps "$chart" -n frappe-apps "${on[@]}" > "$out/on.yaml"
name_off=$(grep -o 'frappe-apps-configure-[0-9a-f]*' "$out/16x.yaml" | head -1)
name_on=$(grep -o 'frappe-apps-configure-[0-9a-f]*' "$out/on.yaml" | head -1)
[ -n "$name_on" ] && [ "$name_on" != "$name_off" ] && ok "on: the configure Job gets a new name" || bad "on: configure Job name unchanged"
expect_fail "on: namespace erpnext still refused" 'namespace "erpnext"' frappe-apps "$chart" -n erpnext "${on[@]}"
expect_fail "on: release frappe still refused" 'release name "frappe"' frappe "$chart" -n frappe-apps "${on[@]}"
expect_fail "on: frappe/erpnext image still refused" 'ERPNext image' frappe-apps "$chart" -n frappe-apps "${on[@]}" --set erpnext.image.repository=frappe/erpnext
expect_fail "on: mutable tag still refused" 'must be pinned' frappe-apps "$chart" -n frappe-apps "${on[@]}" --set erpnext.image.tag=latest
expect_fail "on: upstream createSite still refused" 'createSite' frappe-apps "$chart" -n frappe-apps "${on[@]}" --set erpnext.jobs.createSite.enabled=true

echo "== allowMutableTag permits a plain tag"
"$helm" template frappe-apps "$chart" -n frappe-apps "${example[@]}" --set erpnext.image.tag=dev --set allowMutableTag=true > /dev/null \
  && ok "allowMutableTag=true" || bad "allowMutableTag=true"

if [ "$fails" -ne 0 ]; then echo "$fails check(s) failed"; exit 1; fi
echo "all chart checks passed"
