{{/* Base name of everything this chart creates: erpnext.fullnameOverride (required). */}}
{{- define "frappe-apps.fullname" -}}
{{- required "erpnext.fullnameOverride is required (normally the release name)" .Values.erpnext.fullnameOverride | trunc 50 | trimSuffix "-" -}}
{{- end -}}

{{- define "frappe-apps.image" -}}
{{- printf "%s:%s" .Values.erpnext.image.repository .Values.erpnext.image.tag -}}
{{- end -}}

{{- define "frappe-apps.dbSecretName" -}}
{{- default (printf "%s-db" (include "frappe-apps.fullname" .)) .Values.database.secretName -}}
{{- end -}}

{{- define "frappe-apps.adminSecretName" -}}
{{- default (printf "%s-admin" (include "frappe-apps.fullname" .)) .Values.site.bootstrap.adminSecretName -}}
{{- end -}}

{{- define "frappe-apps.bootstrapJobName" -}}
{{- default (printf "%s-create-site" (include "frappe-apps.fullname" .)) .Values.site.bootstrap.jobName -}}
{{- end -}}

{{- define "frappe-apps.redisCache" -}}
{{- default (printf "redis://%s-valkey-cache:6379" .Release.Name) .Values.erpnext.externalRedis.cache -}}
{{- end -}}

{{- define "frappe-apps.redisQueue" -}}
{{- default (printf "redis://%s-valkey-queue:6379" .Release.Name) .Values.erpnext.externalRedis.queue -}}
{{- end -}}

{{/* The only Valkey image the chart runs (multi-arch index digest of valkey/valkey:7.2.14). */}}
{{- define "frappe-apps.valkeyTag" -}}
7.2.14@sha256:ef0f9fb533b1f06fb7aba6478d758ca1c077d49e2bcb2b4365a4ea7f50b6d42e
{{- end -}}

{{- define "frappe-apps.labels" -}}
app.kubernetes.io/name: frappe-apps
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/*
Guardrails. Included by every template of this chart, so they also fire with --show-only.
This chart must never render anything that could touch the existing ERPNext release
(release "frappe" in namespace "erpnext") or install ERPNext.
*/}}
{{- define "frappe-apps.guardrails" -}}
{{- if eq .Release.Namespace "erpnext" -}}
{{- fail "GUARDRAIL: namespace \"erpnext\" belongs to the existing ERPNext release; install frappe-apps in its own namespace (e.g. -n frappe-apps)" -}}
{{- end -}}
{{- if eq .Release.Name "frappe" -}}
{{- fail "GUARDRAIL: release name \"frappe\" is the existing ERPNext release; use a new release name (e.g. frappe-apps)" -}}
{{- end -}}
{{- $repo := required "erpnext.image.repository is required (the image built by this repository)" .Values.erpnext.image.repository -}}
{{- $tag := required "erpnext.image.tag is required (\"<tag>@sha256:<digest>\")" .Values.erpnext.image.tag -}}
{{- if ne $repo (lower $repo) -}}
{{- fail (printf "GUARDRAIL: erpnext.image.repository %q must be lowercase (replace the OWNER placeholder with your lowercased GitHub owner)" $repo) -}}
{{- end -}}
{{- if or (regexMatch "^((docker\\.io|index\\.docker\\.io|registry-1\\.docker\\.io)/)?frappe/erpnext$" $repo) (regexMatch "(^|/)erpnext$" $repo) -}}
{{- fail (printf "GUARDRAIL: image repository %q is an ERPNext image; frappe-apps only runs the Frappe custom-apps image" $repo) -}}
{{- end -}}
{{- if not .Values.allowMutableTag -}}
{{- if not (regexMatch "^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}@sha256:[a-f0-9]{64}$" $tag) -}}
{{- fail (printf "GUARDRAIL: erpnext.image.tag %q must be pinned as \"<tag>@sha256:<64 hex>\" (or set allowMutableTag=true for local experiments)" $tag) -}}
{{- end -}}
{{- end -}}
{{- if not (kindIs "bool" .Values.allowErpnext) -}}
{{- fail "GUARDRAIL: allowErpnext must be true or false (it is a test switch; the default is false)" -}}
{{- end -}}
{{- $site := required "site.name is required" .Values.site.name -}}
{{- if not (regexMatch "^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.)*[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$" $site) -}}
{{- fail (printf "GUARDRAIL: site.name %q is not a valid lowercase DNS name" $site) -}}
{{- end -}}
{{- range .Values.site.bootstrap.installApps -}}
{{- if and (eq (lower (toString .)) "erpnext") (not (eq (toString $.Values.allowErpnext) "true")) -}}
{{- fail "GUARDRAIL: site.bootstrap.installApps contains erpnext; this chart never installs ERPNext" -}}
{{- end -}}
{{- if not (regexMatch "^[a-z][a-z0-9_]*$" (toString .)) -}}
{{- fail (printf "GUARDRAIL: site.bootstrap.installApps entry %q is not a valid Frappe app name" (toString .)) -}}
{{- end -}}
{{- end -}}
{{- if or .Values.erpnext.jobs.createSite.enabled .Values.erpnext.jobs.createMultipleSites.enabled -}}
{{- fail "GUARDRAIL: erpnext.jobs.createSite/createMultipleSites (upstream, default installApps [erpnext]) must stay disabled; use site.bootstrap" -}}
{{- end -}}
{{- /* Every upstream job stays off: the wrapper's configure and site-bootstrap Jobs replace them. */ -}}
{{- range $job, $cfg := .Values.erpnext.jobs -}}
{{- if and (kindIs "map" $cfg) $cfg.enabled -}}
{{- fail (printf "GUARDRAIL: erpnext.jobs.%s.enabled must be false; this chart runs no upstream job" $job) -}}
{{- end -}}
{{- end -}}
{{- /* No extra containers in any upstream workload (they could run any image with the sites volume). */ -}}
{{- $w := .Values.erpnext.worker -}}
{{- $workloads := dict "nginx" .Values.erpnext.nginx "socketio" .Values.erpnext.socketio "worker.gunicorn" $w.gunicorn "worker.scheduler" $w.scheduler "worker.default" $w.default "worker.short" $w.short "worker.long" $w.long -}}
{{- range $name, $cfg := $workloads -}}
{{- if or (dig "sidecars" list $cfg) (dig "initContainers" list $cfg) -}}
{{- fail (printf "GUARDRAIL: erpnext.%s.sidecars/initContainers must be empty" $name) -}}
{{- end -}}
{{- end -}}
{{- /* Only the wrapper MariaDB and the pinned Valkey: every other bundled database/cache stays off. */ -}}
{{- range $sub := list "mariadb" "mariadb-sts" "mariadb-subchart" "postgresql" "postgresql-sts" "postgresql-subchart" "redis-cache" "redis-queue" "dragonfly-cache" "dragonfly-queue" -}}
{{- if dig $sub "enabled" false $.Values.erpnext -}}
{{- fail (printf "GUARDRAIL: erpnext.%s.enabled must be false" $sub) -}}
{{- end -}}
{{- end -}}
{{- if dig "imageRegistry" "" (.Values.global | default dict) -}}
{{- fail "GUARDRAIL: global.imageRegistry must be empty (it would re-point the pinned Valkey image)" -}}
{{- end -}}
{{- range $v := list "valkey-cache" "valkey-queue" -}}
{{- $cfg := index $.Values.erpnext $v | default dict -}}
{{- if not $cfg.enabled -}}
{{- fail (printf "GUARDRAIL: erpnext.%s.enabled must be true (external Redis is not supported)" $v) -}}
{{- end -}}
{{- $img := $cfg.image | default dict -}}
{{- if or (ne (toString (dig "registry" "docker.io" $img)) "docker.io") (ne (toString $img.repository) "valkey/valkey") (ne (toString $img.tag) (include "frappe-apps.valkeyTag" $)) -}}
{{- fail (printf "GUARDRAIL: erpnext.%s.image must be docker.io/valkey/valkey:%s" $v (include "frappe-apps.valkeyTag" $)) -}}
{{- end -}}
{{- if or (dig "metrics" "enabled" false $cfg) (dig "extraInitContainers" list $cfg) -}}
{{- fail (printf "GUARDRAIL: erpnext.%s.metrics.enabled and extraInitContainers are not allowed" $v) -}}
{{- end -}}
{{- end -}}
{{- /* Redis and database hosts: a Service in the release namespace only. */ -}}
{{- $inNs := printf "^[a-z0-9]([-a-z0-9]*[a-z0-9])?(\\.%s(\\.svc(\\.cluster\\.local)?)?)?$" .Release.Namespace -}}
{{- range $k := list "cache" "queue" -}}
{{- $url := toString (dig $k "" ($.Values.erpnext.externalRedis | default dict)) -}}
{{- if and $url (not (regexMatch (printf "^redis://%s:[0-9]{1,5}$" (trimSuffix "$" (trimPrefix "^" $inNs))) $url)) -}}
{{- fail (printf "GUARDRAIL: erpnext.externalRedis.%s %q must be redis://<service>[.%s[.svc[.cluster.local]]]:<port> (release namespace only)" $k $url $.Release.Namespace) -}}
{{- end -}}
{{- end -}}
{{- if .Values.database.enabled -}}
{{- $want := printf "%s-mariadb" (include "frappe-apps.fullname" .) -}}
{{- if ne (toString .Values.erpnext.dbHost) $want -}}
{{- fail (printf "erpnext.dbHost must be %q (the wrapper MariaDB Service) while database.enabled; got %q" $want (toString .Values.erpnext.dbHost)) -}}
{{- end -}}
{{- else if not (regexMatch $inNs (toString .Values.erpnext.dbHost)) -}}
{{- fail (printf "GUARDRAIL: erpnext.dbHost %q must be a Service in namespace %s while database.enabled=false" (toString .Values.erpnext.dbHost) .Release.Namespace) -}}
{{- end -}}
{{- /* The upstream ServiceAccount is replaced by templates/serviceaccount.yaml (no token automount). */ -}}
{{- if or (dig "serviceAccount" "create" true .Values.erpnext) (ne (toString (dig "serviceAccount" "name" "" .Values.erpnext)) (include "frappe-apps.fullname" .)) -}}
{{- fail (printf "erpnext.serviceAccount must be {create: false, name: %s} (this chart creates it without token automount)" (include "frappe-apps.fullname" .)) -}}
{{- end -}}
{{- if ne (toString .Values.erpnext.persistence.worker.existingClaim) (toString .Values.storage.sites.name) -}}
{{- fail (printf "erpnext.persistence.worker.existingClaim (%q) must equal storage.sites.name (%q)" (toString .Values.erpnext.persistence.worker.existingClaim) (toString .Values.storage.sites.name)) -}}
{{- end -}}
{{- if .Values.erpnext.ingress.enabled -}}
{{- $hosts := list -}}
{{- range .Values.erpnext.ingress.hosts -}}{{- $hosts = append $hosts .host -}}{{- end -}}
{{- $siteHeader := toString (dig "environment" "frappeSiteNameHeader" "" .Values.erpnext.nginx) -}}
{{- if not (or (has $site $hosts) (eq $siteHeader $site)) -}}
{{- fail (printf "site.name %q must be one of erpnext.ingress.hosts (%s), or set erpnext.nginx.environment.frappeSiteNameHeader to it; Frappe resolves the site from the Host header" $site (join ", " $hosts)) -}}
{{- end -}}
{{- end -}}
{{- end -}}
