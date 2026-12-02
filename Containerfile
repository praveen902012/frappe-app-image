# syntax=docker/dockerfile:1@sha256:572cebbc2b15e6f84c077742952674889cb63cd5e9b80abdffcbe587b6f19183
#
# Frappe framework + custom apps (no ERPNext), for the frappe/erpnext Helm chart.
# Build with scripts/build.sh; it derives every build arg below from apps.json.
#
# Upstream pins (frappe_docker 51a27404, the commit that published the v16.35.0 images):
#   frappe/build:v16.35.0  Python 3.14.7, Node 24.21.0, Debian 12, bench 5.31.0, build tools
#   frappe/base:v16.35.0   same runtime without compilers; nginx, wkhtmltopdf, chromium, node
ARG BUILD_IMAGE=docker.io/frappe/build:v16.35.0@sha256:1287daac854c11a0f422809e9d46f6e183609f98f6a80c81972a94b25c0c06ec
ARG BASE_IMAGE=docker.io/frappe/base:v16.35.0@sha256:e22739dbdcf1d2267711e369bc65cdd5f8ca15e4f474fe883cc9f1905cb4b023
ARG FRAPPE_DOCKER_REPO=https://github.com/frappe/frappe_docker.git
ARG FRAPPE_DOCKER_COMMIT=51a27404fa88cfa7e1bd50403c3267961daf9aee
# Debian packages (security updates and the apps' extra packages) come from
# snapshot.debian.org at this time, so a rebuild gets the same versions. Bump it to take
# newer security fixes; it changes only the runtime OS layer.
ARG DEBIAN_SNAPSHOT=20261202T000000Z

# --------------------------------------------------------------------------- upstream entrypoints
FROM scratch AS upstream-scripts
ARG FRAPPE_DOCKER_REPO
ARG FRAPPE_DOCKER_COMMIT
ADD --keep-git-dir=false ${FRAPPE_DOCKER_REPO}#${FRAPPE_DOCKER_COMMIT}:resources/core /core

# --------------------------------------------------------------------------- frappe (rarely changes)
FROM ${BUILD_IMAGE} AS core
USER frappe
WORKDIR /home/frappe
ENV FRAPPE_DOCKER_BUILD=1 \
    UV_LINK_MODE=copy \
    PIP_NO_CACHE_DIR=1
ARG FRAPPE_URL
ARG FRAPPE_BRANCH
ARG FRAPPE_COMMIT
RUN --mount=type=bind,source=image/bench_apps.py,target=/opt/build/bench_apps.py \
    --mount=type=cache,id=frappe-uv,target=/home/frappe/.cache/uv,uid=1000,gid=1000 \
    --mount=type=cache,id=frappe-yarn,target=/home/frappe/.cache/yarn,uid=1000,gid=1000 \
    test -n "$FRAPPE_COMMIT" && python3 /opt/build/bench_apps.py core

# Runtime copy of the frappe bench: node_modules pruned, assets moved out of sites/.
FROM core AS core-runtime
ARG FRAPPE_NODE_MODULES_KEEP=""
RUN --mount=type=bind,source=image/bench_apps.py,target=/opt/build/bench_apps.py \
    /home/frappe/frappe-bench/env/bin/python /opt/build/bench_apps.py finalize-core

# --------------------------------------------------------------------------- custom apps
# Only this stage reruns when a custom app changes. Its output (/home/frappe/delta) holds
# just the custom apps plus the files they added to env/, assets/ and sites/.
FROM core AS custom
ARG CUSTOM_APPS="[]"
ARG APPS_LOCK=""
# Test switch, off by default (scripts/build.sh passes 1 only for ALLOW_ERPNEXT=1 and then
# labels the image io.frappe.erpnext="allowed-for-test").
ARG ALLOW_ERPNEXT=0
# 0. Debian packages the custom apps need only to build (apps.json "apt_build"), as root.
#    Nothing outside the bench reaches the runtime image, so they are not shipped.
ARG DEBIAN_SNAPSHOT
ARG APT_BUILD_PACKAGES=""
USER root
RUN --mount=type=bind,source=image/bench_apps.py,target=/opt/build/bench_apps.py \
    python3 -I -S /opt/build/bench_apps.py os-build
USER frappe
# 1. git only: the token secret is mounted in this RUN alone, which runs nothing but this
#    stdlib script (-I -S: no site-packages) and git. Checks out each app at its pinned commit.
RUN --mount=type=bind,source=image/bench_apps.py,target=/opt/build/bench_apps.py \
    --mount=type=secret,id=git_token,uid=1000,gid=1000,required=false \
    python3 -I -S /opt/build/bench_apps.py fetch-custom
# 2. bench get-app <local checkout>, setup, build: no secret mounted, no token in the env, so
#    the apps' build backends, pip/uv and yarn scripts cannot read it.
RUN --mount=type=bind,source=image/bench_apps.py,target=/opt/build/bench_apps.py \
    --mount=type=cache,id=frappe-uv,target=/home/frappe/.cache/uv,uid=1000,gid=1000 \
    --mount=type=cache,id=frappe-yarn,target=/home/frappe/.cache/yarn,uid=1000,gid=1000 \
    /home/frappe/frappe-bench/env/bin/python /opt/build/bench_apps.py custom

# --------------------------------------------------------------------------- runtime image
FROM ${BASE_IMAGE} AS runtime
ARG FRAPPE_COMMIT
ARG APP_NAMES=""
ARG IMAGE_SOURCE=""
LABEL org.opencontainers.image.title="frappe-apps" \
      org.opencontainers.image.description="Frappe framework with custom apps (no ERPNext)" \
      org.opencontainers.image.source="${IMAGE_SOURCE}" \
      io.frappe.apps="${APP_NAMES}" \
      io.frappe.frappe.commit="${FRAPPE_COMMIT}"

# OS layer: Debian security updates and the custom apps' runtime Debian packages (apps.json
# "apt") from the dated snapshot; then npm/corepack, uv and pip are removed (the running
# image never installs anything). Depends only on these args, so app changes reuse it.
ARG DEBIAN_SNAPSHOT
ARG APT_PACKAGES=""
LABEL io.frappe.debian.snapshot="${DEBIAN_SNAPSHOT}"
USER root
RUN --mount=type=bind,source=image/bench_apps.py,target=/opt/build/bench_apps.py \
    python3 -I -S /opt/build/bench_apps.py os-runtime

# Layer order: frappe (stable) first, custom apps (changes often) last.
COPY --link --from=core-runtime --chown=1000:1000 /home/frappe/frappe-bench /home/frappe/frappe-bench
COPY --link --from=custom --chown=1000:1000 /home/frappe/delta/ /home/frappe/frappe-bench/
COPY --link --from=upstream-scripts --chmod=755 /core/main-entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --link --from=upstream-scripts --chmod=755 /core/start.sh /usr/local/bin/start.sh

WORKDIR /home/frappe/frappe-bench
VOLUME ["/home/frappe/frappe-bench/sites", "/home/frappe/frappe-bench/logs"]
USER frappe
ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["start.sh"]
