# shellcheck shell=bash
# Sourced by scripts/build.sh. Reads `bench_apps.py build-args` output (KEY=VALUE lines) on
# stdin and sets exactly the allow-listed variables below; never `declare`/`eval` of input.
# Rejects unknown, duplicate or missing keys, malformed lines and values with control
# characters (a value with a newline shows up as an extra, malformed or unknown line).
BUILD_ARG_KEYS=(FRAPPE_MAJOR BUILD_IMAGE BASE_IMAGE FRAPPE_DOCKER_COMMIT FRAPPE_URL FRAPPE_BRANCH FRAPPE_COMMIT CUSTOM_APPS APPS_LOCK APP_NAMES PIN7 HAS_PRIVATE
                APT_PACKAGES APT_BUILD_PACKAGES)

load_build_args() {
  local line key value n=0 seen=" "
  while IFS= read -r line || [[ -n "$line" ]]; do
    n=$((n + 1))
    [[ -z "$line" ]] && continue
    if [[ "$line" == *[[:cntrl:]]* ]]; then
      echo "build-args line $n: control character in the value" >&2; return 1
    fi
    if [[ "$line" != *=* ]]; then
      echo "build-args line $n: not KEY=VALUE" >&2; return 1
    fi
    key=${line%%=*}
    value=${line#*=}
    case " ${BUILD_ARG_KEYS[*]} " in
      *" $key "*) ;;
      *) echo "build-args line $n: unexpected key" >&2; return 1 ;;
    esac
    if [[ "$seen" == *" $key "* ]]; then
      echo "build-args line $n: duplicate $key" >&2; return 1
    fi
    seen+="$key "
    printf -v "$key" '%s' "$value"
  done
  for key in "${BUILD_ARG_KEYS[@]}"; do
    [[ "$seen" == *" $key "* ]] || { echo "build-args: $key missing" >&2; return 1; }
  done
  [[ "$FRAPPE_COMMIT" =~ ^[0-9a-f]{40}$ ]] || { echo "build-args: bad FRAPPE_COMMIT" >&2; return 1; }
  [[ "$FRAPPE_MAJOR" =~ ^[0-9]{2}$ ]] || { echo "build-args: bad FRAPPE_MAJOR" >&2; return 1; }
  local img_re='^docker\.io/frappe/(build|base):v[0-9]+\.[0-9]+\.[0-9]+@sha256:[0-9a-f]{64}$'
  [[ "$BUILD_IMAGE" =~ $img_re && "$BASE_IMAGE" =~ $img_re ]] || { echo "build-args: bad BUILD_IMAGE or BASE_IMAGE" >&2; return 1; }
  [[ "$FRAPPE_DOCKER_COMMIT" =~ ^[0-9a-f]{40}$ ]] || { echo "build-args: bad FRAPPE_DOCKER_COMMIT" >&2; return 1; }
  [[ "$PIN7" =~ ^([0-9a-f]{7}|core)$ ]] || { echo "build-args: bad PIN7" >&2; return 1; }
  [[ "$HAS_PRIVATE" =~ ^[01]$ ]] || { echo "build-args: bad HAS_PRIVATE" >&2; return 1; }
  [[ "$FRAPPE_BRANCH" =~ ^[A-Za-z0-9._/-]{1,100}$ ]] || { echo "build-args: bad FRAPPE_BRANCH" >&2; return 1; }
  local apt_re='^([a-z0-9][a-z0-9+.-]{1,62}( [a-z0-9][a-z0-9+.-]{1,62})*)?$'
  [[ "$APT_PACKAGES" =~ $apt_re ]] || { echo "build-args: bad APT_PACKAGES" >&2; return 1; }
  [[ "$APT_BUILD_PACKAGES" =~ $apt_re ]] || { echo "build-args: bad APT_BUILD_PACKAGES" >&2; return 1; }
}
