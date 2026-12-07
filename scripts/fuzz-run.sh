#!/usr/bin/env bash
# Fuzz this shard's share of the Go module in the current directory, from its
# committed seed corpus only: FUZZ_OUT_DIR/findings.txt takes a
# `fuzzname|hash|repo-relative-path|size|base64-preview|module` row per reproducer,
# and broken.txt beside it a target that failed writing none, which fails this run.
# Usage (from the module directory): fuzz-run.sh. Env: SHARD of SHARDS, MODULE (the
# dir, '.' for the root), SOURCE_ROOT (its tree), FUZZ_OUT_DIR, FUZZ_TIME_SECONDS.
set -uo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

: "${SHARD:?}" "${SHARDS:?}" "${MODULE:?}" "${FUZZ_TIME_SECONDS:?}"
root="${SOURCE_ROOT:?}"
out="${FUZZ_OUT_DIR:?}"
: >"${out}/findings.txt"
: >"${out}/broken.txt"

# `go list ./...` is import-path sorted and `go test -list` order is stable for a
# fixed commit, so every shard sees the same ordered list and the round-robin
# slice below partitions it without overlap or gaps.
targets=()
for pkg in $(go list ./...); do
  for fn in $(go test -list '^Fuzz' "$pkg" 2>/dev/null | grep -E '^Fuzz' || true); do
    targets+=("${pkg}|${fn}")
  done
done
total=${#targets[@]}
echo "module ${MODULE} has ${total} fuzz target(s); shard ${SHARD}/${SHARDS}, ${FUZZ_TIME_SECONDS}s/target"
idx=0
ran=0
for entry in "${targets[@]}"; do
  if [ $((idx % SHARDS)) -eq "$SHARD" ]; then
    pkg="${entry%%|*}"
    fn="${entry##*|}"
    gha_annotate group 'fuzz %s (%s)' "${fn}" "${pkg}"
    status=0
    fuzzed=$(go test -run='^$' -fuzz="^${fn}$" -fuzztime="${FUZZ_TIME_SECONDS}s" "$pkg" 2>&1) || status=$?
    printf '%s\n' "$fuzzed"
    rel=$(printf '%s\n' "$fuzzed" | sed -nE 's@.*Failing input written to (testdata/fuzz/[^[:space:]]+).*@\1@p' | head -1)
    if [ -n "$rel" ]; then
      # The seed is on THIS runner only, so its size and preview are captured here
      # and carried through the artifact.
      dir=$(go list -f '{{.Dir}}' "$pkg")
      seed="${dir}/${rel}"
      size=$(wc -c <"$seed" 2>/dev/null || echo 0)
      preview=$(head -c 500 "$seed" 2>/dev/null | base64 -w0 2>/dev/null | head -c 800 || true)
      # For a package at the repo root, dir == the tree, so a ${dir#"$root"/}
      # prefix-strip would not match and would leak an absolute runner path into
      # the issue body: the two parts are stripped separately.
      rel_dir="${dir#"$root"}"
      rel_dir="${rel_dir#/}"
      printf '%s|%s|%s|%s|%s|%s\n' "$fn" "$(basename "$rel")" "${rel_dir:+$rel_dir/}${rel}" "$size" "$preview" "$MODULE" \
        >>"${out}/findings.txt"
    elif [ "$status" -ne 0 ]; then
      # No reproducer: a committed seed or f.Add entry that already fails, or a
      # build failure, so the target never fuzzed. The shard fails rather than
      # filing an issue no seed commit could auto-close.
      printf '%s (%s)\n' "$fn" "$pkg" >>"${out}/broken.txt"
      gha_annotate error '%s (%s) failed without writing a reproducer, from a broken seed corpus or a build failure (see the group log)' "${fn}" "${pkg}"
    fi
    echo "::endgroup::"
    ran=$((ran + 1))
  fi
  idx=$((idx + 1))
done
echo "ran ${ran} target(s); findings: $(wc -l <"${out}/findings.txt")"

if [ -s "${out}/broken.txt" ]; then
  echo "broken target(s) in this shard:"
  cat "${out}/broken.txt"
  exit 1
fi
