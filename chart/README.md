# frappe-apps Helm chart

Runs the image built by this repository (Frappe framework + the custom apps in `apps.json`,
**no ERPNext**) on k3s. It wraps the vendored upstream `frappe/erpnext` chart **8.0.80**
(`charts/erpnext-8.0.80.tgz`), which is the generic Frappe chart: nginx, Gunicorn, Socket.IO,
scheduler, default/short/long workers and Valkey. Its ERPNext-specific parts (the
`createSite`/`createMultipleSites` jobs, whose upstream default is `installApps: [erpnext]`, and
the `frappe/erpnext` image) are disabled and guarded.

The chart adds what the upstream chart cannot do under the `restricted` Pod Security policy:
a MariaDB StatefulSet, the sites PVC, a configure Job, and an on-demand site-bootstrap Job.

**Always install it as a NEW release in its own namespace.** On cluster 16X the existing ERPNext
release `frappe` in namespace `erpnext` must never be targeted, upgraded or pointed at this image.
The chart refuses to render for that release name or namespace.

## Guardrails

Every template includes `templates/_helpers.tpl` → `frappe-apps.guardrails`, so these also fire
with `--show-only`. `helm template`/`install`/`upgrade` fail when:

| Condition | Why |
| --- | --- |
| namespace is `erpnext` | the existing ERPNext release lives there |
| release name is `frappe` | the existing ERPNext release name |
| `site.bootstrap.installApps` contains `erpnext` (any case) or a non app-name string | ERPNext is never installed |
| `erpnext.image.tag` is not `<tag>@sha256:<64 hex>` | immutable images only; `allowMutableTag: true` for local experiments |
| `erpnext.image.repository` is `frappe/erpnext` (any registry prefix) or ends in `/erpnext` | ERPNext images are refused |
| `erpnext.image.repository` has uppercase letters | catches the `OWNER` placeholder |
| any `erpnext.jobs.*.enabled` (createSite, configure, migrate, backup, custom, …) | upstream defaults install erpnext; the wrapper's own Jobs replace them |
| non-empty `sidecars` / `initContainers` on nginx, socketio or any worker | extra containers could run any image next to the sites volume |
| any bundled `mariadb*`, `postgresql*`, `redis-*`, `dragonfly-*` enabled; `valkey-cache`/`valkey-queue` disabled | only the wrapper MariaDB and the pinned Valkey run |
| `erpnext.valkey-{cache,queue}.image` other than `docker.io/valkey/valkey:7.2.14@sha256:ef0f9fb5…`; `global.imageRegistry` set; Valkey `metrics.enabled` / `extraInitContainers` | Valkey is pinned by digest |
| `erpnext.externalRedis.cache/queue` not `redis://<service>[.<release namespace>[.svc[.cluster.local]]]:<port>` | no Redis outside the release namespace (e.g. the ERPNext release's) |
| `database.enabled=false` with `erpnext.dbHost` outside the release namespace | no database outside the release namespace |
| `erpnext.serviceAccount` not `{create: false, name: <fullname>}` | the chart's own ServiceAccount (no token automount) must be used |
| `erpnext.dbHost` ≠ `<fullname>-mariadb` (while `database.enabled`), `existingClaim` ≠ `storage.sites.name`, `site.name` neither an ingress host nor `erpnext.nginx.environment.frappeSiteNameHeader` | consistency |

At run time the configure and bootstrap Jobs also stop if the image contains `apps/erpnext`, and
the bootstrap Job fails if `bench --site <site> list-apps` lists erpnext.

**Test switch.** `allowErpnext: true` (default `false`) accepts `erpnext` in
`site.bootstrap.installApps` and an image that contains `apps/erpnext`, for a test image built
with `ALLOW_ERPNEXT=1`. It is for tests only. With it on, the rows above about the namespace, the
release name, the `frappe/erpnext` image, pinned tags and upstream jobs still apply. With it off
the chart renders exactly as it did before the switch existed.

`chart/tests/guardrails.sh` proves each guardrail (CI runs it, see `.github/workflows/chart.yml`).

## Values

Start from `values.16x.example.yaml` (cluster 16X) or write your own `*.local.yaml` (ignored by Git).

| Setting | Default | Purpose |
| --- | --- | --- |
| `site.name` | required | Site directory and Host header; must be an ingress host |
| `site.bootstrap.installApps` | `[]` | Apps installed into the new site after frappe, in order |
| `site.bootstrap.activeDeadlineSeconds` | `2400` | Upper bound of the bootstrap Job (frappe-deployer waits the same) |
| `erpnext.imagePullSecrets` | `[]` | `[{name: <dockerconfigjson Secret>}]` for a private image |
| `erpnext.image.repository` / `.tag` | required | `ghcr.io/<owner>/frappe-apps`, `<tag>@sha256:<digest>` |
| `erpnext.fullnameOverride` | `frappe-apps` | Prefix of all object names; keep it equal to the release name |
| `erpnext.ingress.*` | disabled, `frappe.example.com` | Host, TLS secret, `cert-manager.io/cluster-issuer` |
| `storage.sites.*` | `frappe-apps-sites`, 20Gi, default class, RWO | Sites PVC (`helm.sh/resource-policy: keep`) |
| `database.*` | MariaDB 10.11.19 (digest-pinned), 20Gi, default class | Root password from Secret `<fullname>-db` key `mariadb-root-password` |
| `site.bootstrap.adminSecretName` | `<fullname>-admin` key `password` | Administrator password |
| `*.nodeSelector` | `{}` | With an RWO sites volume, pin **every** consumer to one node |

Valkey runs `docker.io/valkey/valkey:7.2.14@sha256:ef0f9fb533b1f06fb7aba6478d758ca1c077d49e2bcb2b4365a4ea7f50b6d42e`
(multi-arch index), pinned in `values.yaml` and enforced by the guardrails. The upstream
workloads (nginx, gunicorn, socketio, workers, scheduler) run as the ServiceAccount `<fullname>`
that this chart creates with `automountServiceAccountToken: false` (`templates/serviceaccount.yaml`;
the upstream chart's ServiceAccount has no such switch, so `erpnext.serviceAccount.create` is
false). Valkey's own ServiceAccounts do not automount either; no pod of the release gets an API
token.

**Helm tests are not used.** The upstream chart always ships a `helm test` hook pod
(`<fullname>-test-connection`, image `busybox`, unpinned, not restricted-compliant) and it cannot
be disabled through values. Test hooks are never created by `install`/`upgrade`, only by
`helm test`, which neither this README nor frappe-deployer runs; `helm template --skip-tests`
leaves it out (the Valkey subchart's test pods render only with Valkey auth, which is off).

Valkey services are named after the release (`<release>-valkey-cache`, `<release>-valkey-queue`);
the configure Job derives the Redis URLs from the release name. `FRAPPE_SOCKETIO_PORT=9000` is set
on Socket.IO because Kubernetes service-link env vars can otherwise override its listen port.

## Install on 16X as a new release

Prerequisites: Helm 3.13+ or 4, `kubectl` for 16X, the image pushed by the build workflow (its run
summary prints `repository` and `tag@sha256:digest`). If the GHCR package is private, create a
docker-registry pull Secret in `frappe-apps` and set `erpnext.imagePullSecrets`. The chart package
itself must be public if frappe-deployer installs it: its runner pulls charts anonymously.

```sh
cp chart/values.16x.example.yaml chart/values.16x.local.yaml
# edit chart/values.16x.local.yaml: erpnext.image.repository / tag, site.bootstrap.installApps
```

### Secrets (never in values, never in shell history)

Separate MariaDB root and Administrator passwords, each typed at a silent prompt (zsh syntax as in
the ERPNext README; in bash use `read -rsp 'prompt' VAR`):

```sh
kubectl create namespace frappe-apps --dry-run=client -o yaml | kubectl apply -f -
kubectl label namespace frappe-apps pod-security.kubernetes.io/enforce=restricted --overwrite
read -rs 'DB_ROOT_PASSWORD?MariaDB root password: '; echo
printf %s "$DB_ROOT_PASSWORD" | kubectl -n frappe-apps create secret generic frappe-apps-db --from-file=mariadb-root-password=/dev/stdin
unset DB_ROOT_PASSWORD
read -rs 'ADMIN_PASSWORD?Frappe Administrator password: '; echo
printf %s "$ADMIN_PASSWORD" | kubectl -n frappe-apps create secret generic frappe-apps-admin --from-file=password=/dev/stdin
unset ADMIN_PASSWORD
```

### Dry run

Client-side, no cluster access needed (renders and validates against the built-in API schemas):

```sh
helm install frappe-apps ./chart -n frappe-apps --create-namespace \
  -f chart/values.16x.example.yaml \
  --set erpnext.image.repository=ghcr.io/OWNER_LOWERCASE/frappe-apps \
  --set erpnext.image.tag='TAG@sha256:DIGEST' \
  --dry-run=client
```

(With your local copy, replace `-f chart/values.16x.example.yaml --set ...` by
`-f chart/values.16x.local.yaml`.) `--dry-run=server` instead sends every object to the 16X API
server for validation and admission (Pod Security, CRDs, existing objects) without persisting
anything. It needs kubeconfig access to the cluster and is read-only, but it does talk to the
cluster: run it deliberately. `helm template` + review is the offline equivalent:

```sh
helm lint ./chart -f chart/values.16x.local.yaml
helm template frappe-apps ./chart -n frappe-apps -f chart/values.16x.local.yaml > /tmp/frappe-apps.yaml
grep -nE 'kind: (PersistentVolumeClaim|Ingress|Job|StatefulSet)|storageClassName:|claimName:|secretKeyRef:|image:|hostname:' /tmp/frappe-apps.yaml
```

### Install

```sh
helm upgrade --install frappe-apps ./chart -n frappe-apps \
  -f chart/values.16x.local.yaml --wait --wait-for-jobs --timeout 20m
kubectl -n frappe-apps get pvc,pods,deploy,statefulset,job,ingress,certificate
```

The published chart works the same: `oci://ghcr.io/<owner>/charts/frappe-apps --version <v>`
instead of `./chart`.

### Create the site once (bootstrap)

Wait for the `frappe-apps-configure-*` Job to complete. The bootstrap Job is never part of an
install or upgrade; render and apply it separately. It is idempotent (an existing site is left
alone, no `--force`), installs the `site.bootstrap.installApps` entries in order, and fails if
`list-apps` shows erpnext.

No password is ever on a command line (visible in `/proc/*/cmdline` and process listings): instead
of `bench new-site --mariadb-root-password=… --admin-password=…`, the Job runs a small Python step
(`files/new_site.py`, passed in the `NEW_SITE_PY` env var) with bench's own interpreter. It reads
`DB_ROOT_PASSWORD` / `ADMIN_PASSWORD` (from the Secrets) from its environment, removes them from it,
and calls `frappe.installer._new_site` with the same arguments `bench new-site` would pass for
Frappe v16.35.0 (`db_type=mariadb`, `db_host`/`db_port`, `mariadb_user_host_login_scope='%'`,
`install_apps`, the Administrator password). A failed creation is rolled back (site directory and
database) so a rerun starts clean.

```sh
kubectl -n frappe-apps get jobs
helm template frappe-apps ./chart -n frappe-apps -f chart/values.16x.local.yaml \
  --set site.bootstrap.enabled=true \
  --show-only templates/site-bootstrap-job.yaml | kubectl -n frappe-apps apply -f -
kubectl -n frappe-apps wait --for=condition=complete job/frappe-apps-create-site --timeout=40m
kubectl -n frappe-apps logs job/frappe-apps-create-site
```

## Verify

```sh
SITE=apps.206-51-227-68.sslip.io
kubectl -n frappe-apps exec deployment/frappe-apps-gunicorn -- bench --site $SITE list-apps   # no erpnext
kubectl -n frappe-apps rollout status deployment/frappe-apps-gunicorn
kubectl -n frappe-apps rollout status deployment/frappe-apps-nginx
kubectl -n frappe-apps rollout status deployment/frappe-apps-socketio
curl -fsS https://$SITE/api/method/ping                     # {"message":"pong"}
curl -fsS https://$SITE/login | grep -c 'assets/'
curl -fsS "https://$SITE/socket.io/?EIO=4&transport=polling"
kubectl -n frappe-apps exec deployment/frappe-apps-gunicorn -- bench --site $SITE doctor
kubectl -n frappe-apps get certificate frappe-apps-tls
```

Sign in at `https://$SITE/login` as `Administrator`; check that Desk loads with assets, a
background job runs (worker log) and the scheduler log advances.

## Upgrade

Back up first (`bench --site <site> backup --with-files`, copy it off the cluster), keep the previous
image digest and chart version, set the new `erpnext.image.tag`, repeat lint/template, then:

```sh
helm upgrade frappe-apps ./chart -n frappe-apps -f chart/values.16x.local.yaml --wait --wait-for-jobs --timeout 20m
kubectl -n frappe-apps exec deployment/frappe-apps-gunicorn -- bench --site <site> migrate
```

A new app added to the image is not installed in an existing site by the bootstrap Job; run
`bench --site <site> install-app <app>` (never `erpnext`). `helm rollback` does not reverse a
database migration; restore the pre-migration backup for that.

## Never

- Never install or upgrade with release `frappe` or in namespace `erpnext`, and never point the
  existing `frappe` release at this image (its values carry `erpnext` in the site).
- Never put passwords in values files or `--set`; the chart renders no Secret.
- Never delete the PVCs on uninstall: the sites PVC is kept by policy, the MariaDB claim is retained.

## Development

```sh
chart/tests/guardrails.sh      # lint + render both values files + every guardrail must fail
# the rendered bootstrap Job against pinned MariaDB/Valkey in Docker (no network); checks that no
# password appears on any process command line while it runs, the Administrator login, and a rerun
chart/tests/bootstrap-docker.sh frappe-apps-local:v16.35.0-core-local [app ...]
```

## Publishing (`.github/workflows/chart.yml`)

On `main`, after the tests, the workflow pushes `oci://ghcr.io/<owner>/charts/frappe-apps:<version>`
only when `helm show chart` fails with a confirmed not-found (any other error, e.g. auth or
network, fails the job: versions are never overwritten). The run summary prints
`chart_digest=sha256:<hex>`, the sha256 of the pushed `.tgz` (what `helm pull` returns), which
frappe-deployer pins. Make the `charts/frappe-apps` package public (the deployer pulls anonymously).
