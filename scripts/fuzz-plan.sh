#!/usr/bin/env bash
# The fuzz shard plan for the repository tree TREE of REPO, as a JSON array on
# stdout: one `{dir, slug, shard, shards, time}` row per shard of each Go module
# holding a `func Fuzz` target, empty for a tree with none. Its log goes to
# stderr, so a caller captures the plan alone.
# Usage: fuzz-plan.sh TREE REPO
set -euo pipefail

here="$(dirname -- "${BASH_SOURCE[0]}")"
# shellcheck source=SCRIPTDIR/gha-log.sh
. "${here}/gha-log.sh"

tree="${1:?tree}"
repo="${2:?repo}"

# Per-target fuzz budget in seconds — the single knob. Every row carries it to the
# shard that runs it (`go test -fuzztime`) and the shard count below is sized from
# it, so a plan and the run it plans cannot price a target differently.
FUZZ_TIME_SECONDS=120
# Max fuzzing seconds per shard. 4h leaves ~2h headroom under the 6h hosted-runner
# ceiling for clone + build + baseline-coverage overhead.
SHARD_BUDGET_SECONDS=14400

# One unit per Go module, the root and each nested one, since a module's
# `go list ./...` never crosses into another. The count is a proxy for
# `go test -list '^Fuzz'` that only sizes the shards; each shard recomputes the
# exact list at run time.
units=$(bash "${here}/go-units.sh" "${tree}" '^func Fuzz')

rows='[]'
while IFS=$'\t' read -r dir slug count; do
  [ -n "${dir}" ] || continue
  if [ "${count:-0}" -eq 0 ]; then
    gha_say 'skip %s:%s: no fuzz targets' "${repo}" "${dir}" >&2
    continue
  fi
  # shards = ceil(count * FUZZ_TIME_SECONDS / SHARD_BUDGET_SECONDS), >= 1
  shards=$(((count * FUZZ_TIME_SECONDS + SHARD_BUDGET_SECONDS - 1) / SHARD_BUDGET_SECONDS))
  [ "${shards}" -lt 1 ] && shards=1
  gha_say 'include %s:%s: %s target(s) -> %s shard(s)' "${repo}" "${dir}" "${count}" "${shards}" >&2
  for i in $(seq 0 $((shards - 1))); do
    rows=$(jq -c --arg d "${dir}" --arg slug "${slug}" \
      --argjson sh "${i}" --argjson tot "${shards}" --argjson t "${FUZZ_TIME_SECONDS}" \
      '. + [{dir: $d, slug: $slug, shard: $sh, shards: $tot, time: $t}]' <<<"${rows}")
  done
done <<<"${units}"

printf '%s\n' "${rows}"
