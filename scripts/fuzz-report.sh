#!/usr/bin/env bash
# File one issue per fuzz finding of REPO and close the ones whose reproducer seed
# is now committed, from the findings.txt files every shard of REPO uploaded. A
# failed write is recorded and the loop goes on, so every finding gets its issue
# and the run still ends red; scripts/tracker_issue.py owns the API handling.
# Usage (from the repository tree, at the commit the shards fuzzed): fuzz-report.sh
# Env: GH_TOKEN, REPO (owner/name), RUN_URL, SHARD_FINDINGS (where the shard
# artifacts were downloaded) and RUNNER_TEMP.
set -uo pipefail

here="$(dirname -- "${BASH_SOURCE[0]}")"
# shellcheck source=SCRIPTDIR/gha-log.sh
. "${here}/gha-log.sh"

: "${REPO:?}" "${RUN_URL:?}" "${RUNNER_TEMP:?}"
findings="${SHARD_FINDINGS:?}"
tracker="${here}/tracker_issue.py"
had_failure=0

# Consolidate findings from every shard of this repo into one list.
merged="${RUNNER_TEMP}/findings.txt"
: >"$merged"
find "$findings" -name findings.txt -exec cat {} + 2>/dev/null | sort -u >"$merged" || true
echo "consolidated $(wc -l <"$merged") finding(s) for ${REPO}"

printf 'Recurred in %s\n' "$RUN_URL" >"$RUNNER_TEMP/recurred.md"
while IFS='|' read -r target hash path size preview module; do
  [ -z "$target" ] && continue
  title="[fuzz] ${target} regression — ${hash}"
  # A nested module's tests run from its own dir, never the root's, and its title
  # names it: two modules can share a target name and a reproducer hash, and the
  # title is the finding's identity.
  repro="go test -run='^${target}\$/${hash}' ./..."
  head="**Target**: \`${target}\`"
  if [ -n "${module:-}" ] && [ "$module" != . ]; then
    title="[fuzz] ${target} (${module}) regression — ${hash}"
    repro="cd ${module} && ${repro}"
    head="${head}"$'\n'"**Module**: \`${module}\`"
  fi
  cat >"$RUNNER_TEMP/finding.md" <<EOF
${head}
**Reproducer hash**: \`${hash}\`
**Found in**: ${RUN_URL}

**Reproduce locally:**

\`\`\`bash
${repro}
\`\`\`

**Seed file**: \`${path}\` (${size} bytes, base64 preview):

\`\`\`
${preview}
\`\`\`

---

Auto-created by the weekly fuzz run. Auto-closes when the seed file at
\`${path}\` is committed to the repo (becomes a deterministic regression
test in the seed corpus → exercised by every PR's \`Test (race)\` step).
EOF
  python3 "$tracker" --repo "$REPO" --label fuzz-finding --title "$title" \
    --mode recur --body-file "$RUNNER_TEMP/finding.md" \
    --comment-file "$RUNNER_TEMP/recurred.md" || had_failure=1
done <"$merged"

# A seed corpus lives at the package level (internal/foo/testdata/fuzz/...), so the
# search covers the issue's module: a nested module's tree for an issue naming it,
# the root's tree outside every nested module for one that names none.
python3 "$tracker" --repo "$REPO" --label fuzz-finding --mode list \
  >"$RUNNER_TEMP/open-findings.tsv" || had_failure=1
nested=$(bash "${here}/go-units.sh" . | cut -f1 | grep -vxF . || true)
while IFS=$'\t' read -r _ title; do
  target=$(sed -nE 's|^\[fuzz\] ([A-Za-z][A-Za-z0-9_]*)( \([A-Za-z0-9._/-]+\))? regression .+$|\1|p' <<<"$title")
  module=$(sed -nE 's|^\[fuzz\] [A-Za-z][A-Za-z0-9_]* \(([A-Za-z0-9._/-]+)\) regression .+$|\1|p' <<<"$title")
  hash=$(sed -nE 's|^.+ — ([a-f0-9]+)$|\1|p' <<<"$title")
  { [ -z "$target" ] || [ -z "$hash" ]; } && continue
  # Only a module this tree holds, which also keeps the title from steering the
  # search outside it.
  if [ -n "$module" ] && ! grep -qxF -- "$module" <<<"$nested"; then
    continue
  fi
  start=.
  [ -z "$module" ] || start="./${module}"
  prune=()
  for d in $nested; do
    if [ -z "$module" ] || [[ $d == "$module"/* ]]; then
      prune+=(-path "./${d}" -prune -o)
    fi
  done
  if ! seedpath=$(find "$start" ${prune[@]+"${prune[@]}"} -path "*/testdata/fuzz/${target}/${hash}" -print -quit); then
    gha_annotate warning "the seed search for '%s' failed, so the issue stays open this week" "${title}"
    had_failure=1
    continue
  fi
  if [ -n "$seedpath" ]; then
    msg="Closed automatically: seed \`${seedpath#./}\` was committed; now part of the deterministic regression corpus."
    printf '%s\n' "$msg" >"$RUNNER_TEMP/closed.md"
    python3 "$tracker" --repo "$REPO" --label fuzz-finding --title "$title" \
      --mode close-when-clean --comment-file "$RUNNER_TEMP/closed.md" || had_failure=1
  fi
done <"$RUNNER_TEMP/open-findings.tsv"

if [ "$had_failure" -ne 0 ]; then
  gha_annotate error 'one or more issue operations failed for %s' "${REPO}"
  exit 1
fi
