#!/usr/bin/env bash
# Prove the image pushed BY DIGEST holds exactly the layers that were tested, and only then tag it.
#   TESTED_CONFIG_DIGEST=sha256:... scripts/verify-pushed.sh TESTED_LOCAL_REF PUSHED_REF [TAG_REF]
#
#   PUSHED_REF  the pushed image, IMAGE@sha256:... (scripts/build.sh OUTPUT=push pushes untagged)
#   TAG_REF     IMAGE:TAG to create once the checks pass, with
#               `docker buildx imagetools create -t TAG_REF PUSHED_REF`. buildx (v0.39) wraps a
#               single manifest in a one-entry OCI index, so the tag must then resolve either to
#               PUSHED_REF's digest itself or to an index whose ONLY manifest is that digest
#               (linux/amd64). Without TAG_REF nothing is tagged.
#
# Compares uncompressed layer digests (diff_ids); they don't depend on gzip/zstd.
# If TESTED_CONFIG_DIGEST is set (CONFIG_DIGEST of the tested build), the pushed image's
# config digest must equal it too (same config = same diff_ids, env, entrypoint, labels).
# Writes build/verify.json for scripts/report.py (written again after tagging).
set -euo pipefail
root=$(cd "$(dirname "$0")/.." && pwd)
local_ref=${1:?}; pushed_ref=${2:?}; tag_ref=${3:-}
out="$root/build/verify.json"
mkdir -p "$root/build"

pushed_digest=""
[[ "$pushed_ref" =~ @(sha256:[0-9a-f]{64})$ ]] && pushed_digest=${BASH_REMATCH[1]}
if [[ -n "$tag_ref" && -z "$pushed_digest" ]]; then
  echo "FAIL PUSHED_REF must be IMAGE@sha256:... when a TAG_REF is given" >&2; exit 1
fi

norm() { python3 -c 'import json,sys;print("\n".join(json.loads(sys.stdin.read())))'; }
tested=$(docker image inspect --format '{{json .RootFS.Layers}}' "$local_ref" | norm)
pushed=$(docker buildx imagetools inspect --format '{{json .Image.RootFS.DiffIDs}}' "$pushed_ref" | norm)
pushed_config=$(docker buildx imagetools inspect --raw "$pushed_ref" \
  | python3 -c 'import json,sys;print(json.load(sys.stdin).get("config",{}).get("digest",""))')

diff_ok=false; config_ok=null; tagged=false; tag_digest=""; status=0
[[ "$tested" == "$pushed" ]] && diff_ok=true
if [[ -n "${TESTED_CONFIG_DIGEST:-}" ]]; then
  if [[ "$TESTED_CONFIG_DIGEST" == "$pushed_config" ]]; then config_ok=true; else config_ok=false; fi
fi

write_json() {
  python3 - "$out" "$diff_ok" "$config_ok" "$(wc -l <<<"$tested")" "${TESTED_CONFIG_DIGEST:-}" \
    "$pushed_config" "$pushed_ref" "$pushed_digest" "$tagged" "$tag_ref" "$tag_digest" <<'PY'
import json, sys
(path, diff_ok, config_ok, layers, tested_cfg, pushed_cfg, pushed_ref, pushed_digest,
 tagged, tag_ref, tag_digest) = sys.argv[1:]
res = {"diff_ids_match": diff_ok == "true",
       "config_digest_match": None if config_ok == "null" else config_ok == "true",
       "layers": int(layers), "tested_config_digest": tested_cfg or None,
       "pushed_config_digest": pushed_cfg or None}
res["passed"] = res["diff_ids_match"] and res["config_digest_match"] is not False
# Added fields (push by digest, tag only after the checks above passed).
res.update({"pushed_ref": pushed_ref or None, "pushed_digest": pushed_digest or None,
            "tagged": tagged == "true", "tag_ref": tag_ref or None,
            "tag_digest": tag_digest or None})
json.dump(res, open(path, "w"), indent=2)
PY
}
write_json

if [[ "$diff_ok" != true ]]; then
  echo "FAIL pushed image layers differ from the tested image" >&2
  diff <(echo "$tested") <(echo "$pushed") >&2 || true
  status=1
fi
if [[ "$config_ok" == false ]]; then
  echo "FAIL pushed config $pushed_config != tested config $TESTED_CONFIG_DIGEST" >&2
  status=1
fi
if [[ $status != 0 ]]; then
  [[ -n "$tag_ref" ]] && echo "NOT tagging $tag_ref; the untagged digest $pushed_ref stays unreferenced" >&2
  exit $status
fi
echo "PASS pushed image = tested image ($(wc -l <<<"$tested") layers${TESTED_CONFIG_DIGEST:+, config $pushed_config})"

if [[ -n "$tag_ref" ]]; then
  docker buildx imagetools create --tag "$tag_ref" "$pushed_ref"
  # Prints the tag's digest on line 1 and "ok" on line 2 if the tag is the pushed manifest or
  # an index holding only it.
  check=$(docker buildx imagetools inspect --raw "$tag_ref" | python3 -c '
import hashlib, json, sys
raw = sys.stdin.buffer.read(); want = sys.argv[1]
digest = "sha256:" + hashlib.sha256(raw).hexdigest()
doc = json.loads(raw)
ms = doc.get("manifests")
ok = digest == want or (ms is not None and len(ms) == 1 and ms[0].get("digest") == want
                        and (ms[0].get("platform") or {}).get("architecture", "amd64") == "amd64")
print(digest); print("ok" if ok else "bad")' "$pushed_digest")
  tag_digest=${check%%$'\n'*}
  if [[ "${check##*$'\n'}" != ok ]]; then
    echo "FAIL $tag_ref resolves to $tag_digest, which is not (an index of only) $pushed_digest" >&2
    write_json
    exit 1
  fi
  tagged=true
  write_json
  echo "PASS tagged $tag_ref -> $pushed_digest"
fi
