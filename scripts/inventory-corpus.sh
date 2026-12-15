#!/usr/bin/env bash
# Coverage oracle for scripts/inventory.py: fails when a package file Renovate
# manages on a base is not read by the engine (DEV-ONLY, not a failure, on another
# base when main ran and does not manage it), when a file the engine reads does not
# parse or order, or when Renovate extracts nothing where the engine reads records.
#   inventory-corpus.sh [--base BRANCH]... [--work DIR] [owner/repo ...]
# No repo: each two-branch repo (release_channels.py) of the ci's owner (owner.sh),
# main-channel ones only on main; a named one must be the owner's. RENOVATE_CMD (default:
# local `renovate`) runs as `<cmd> <cfg> <args>`: <cfg> is RENOVATE_ADDITIONAL_CONFIG_FILE, report at --report-path.
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
# shellcheck source=SCRIPTDIR/owner-repos.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/owner-repos.sh"

here=$(cd "$(dirname "$0")" && pwd)
bases=()
work=
repos=()
while [ $# -gt 0 ]; do
  case $1 in
    --base)
      bases+=("$2")
      shift 2
      ;;
    --work)
      work=$2
      shift 2
      ;;
    -*)
      echo "usage: $0 [--base BRANCH]... [--work DIR] [owner/repo ...]" >&2
      exit 2
      ;;
    *)
      repos+=("$1")
      shift
      ;;
  esac
done
[ ${#bases[@]} -gt 0 ] || bases=(main)
owner=$(ci_owner) || exit 2
for repo in "${repos[@]}"; do
  owner_repo "$owner" "$repo" || exit 2
done
# main first: the other bases read its expected sets.
ordered=()
for base in "${bases[@]}"; do
  [ "$base" = main ] && ordered=(main "${ordered[@]}") || ordered+=("$base")
done
bases=("${ordered[@]}")
if [ -z "$work" ]; then
  work=$(mktemp -d)
  trap 'rm -rf "$work"' EXIT
fi
mkdir -p "$work"

run_local_renovate() {
  local cfg=$1
  shift
  RENOVATE_ADDITIONAL_CONFIG_FILE=$cfg renovate "$@"
}
read -r -a renovate_cmd <<<"${RENOVATE_CMD:-run_local_renovate}"

# Package files (and their lockfiles) of <repo> holding a dependency Renovate
# does not skip, update pending or not: an up-to-date surface still meets the
# next update. A repo the report has no clean, well-formed result for fails; one
# that has writes to <count-file> how many dependencies it extracted outside
# .github/, whose workflow and composite-action pins ship nothing and which the
# engine skips.
managed_package_files() {
  python3 - "$1" "$2" "$3" <<'PY'
import json
import sys

report, repo = json.load(open(sys.argv[1], encoding='utf-8')), sys.argv[2]
entry = report.get('repositories', {}).get(repo)
if entry is None or entry.get('problems') or report.get('problems'):
    sys.exit(f'{repo}: no clean Renovate result in the report')
managers = entry.get('packageFiles')
if not isinstance(managers, dict) or not all(
    isinstance(pfs, list)
    and all(
        isinstance(pf, dict)
        and isinstance(pf.get('packageFile'), str)
        and isinstance(pf.get('deps'), list)
        and all(isinstance(d, dict) for d in pf['deps'])
        for pf in pfs
    )
    for pfs in managers.values()
):
    sys.exit(f'{repo}: report has no packageFiles.<manager>[].{{packageFile,deps}} result')
files, extracted = set(), 0
for package_files in managers.values():
    for pf in package_files:
        if pf['packageFile'].startswith('.github/'):
            continue
        extracted += len(pf['deps'])
        if any(not d.get('skipReason') for d in pf['deps']):
            files.add(pf['packageFile'])
            files.update(pf.get('lockFiles') or [])
with open(sys.argv[3], 'w', encoding='utf-8') as count:
    count.write(f'{extracted}\n')
print('\n'.join(sorted(files)))
PY
}

main_repos=("${repos[@]}")
if [ ${#repos[@]} -eq 0 ]; then
  # A failed listing must stop the run, which a process substitution would hide.
  rows=$(owner_repos "$owner")
  listing=$(jq -c 'select(.archived | not) | select(.fork | not) | {name, full_name, default_branch, visibility, fork, archived}' <<<"$rows")
  names=$(jq -r '"\(.name) \(.full_name)"' <<<"$listing")
  declare -A full_name=()
  while read -r name full; do
    [ -n "$name" ] || continue
    full_name[$name]=$full
  done <<<"$names"
  two_branch=$(python3 "$here/release_channels.py" two-branch <<<"$listing")
  main_channel=$(python3 "$here/release_channels.py" main-channel <<<"$listing")
  while read -r name; do
    [ -z "$name" ] || repos+=("${full_name[$name]}")
  done <<<"$two_branch"
  while read -r name; do
    [ -z "$name" ] || main_repos+=("${full_name[$name]}")
  done <<<"$main_channel"
fi
for base in "${bases[@]}"; do
  if { [ "$base" = main ] && [ ${#main_repos[@]} -eq 0 ]; } || [ ${#repos[@]} -eq 0 ]; then
    gha_annotate error 'no repo to check on %s' "$base" >&2
    exit 1
  fi
done

failed=0
rm -f "$work"/expected-main-*.txt
# One run per base: in multi-base mode the report keeps the first base's
# package files only. `force` outranks each repo's own baseBranchPatterns.
for base in "${bases[@]}"; do
  base_repos=("${repos[@]}")
  [ "$base" != main ] || base_repos=("${main_repos[@]}")
  cfg="$work/corpus-$base.json"
  report="$work/report-$base.json"
  rm -f "$report"
  jq -n --arg base "$base" '{force: {baseBranchPatterns: [$base]}}' >"$cfg"
  echo "== Renovate lookup on $base over ${#base_repos[@]} repo(s)"
  "${renovate_cmd[@]}" "$cfg" --dry-run=lookup --report-type=file "--report-path=$report" \
    --autodiscover=false "${base_repos[@]}"
  if [ ! -s "$report" ]; then
    gha_annotate error 'Renovate wrote no report at %s' "$report" >&2
    exit 1
  fi
  for repo in "${base_repos[@]}"; do
    expected="$work/expected-$base-${repo//\//_}.txt"
    count="$work/extracted-$base-${repo//\//_}.txt"
    if ! managed_package_files "$report" "$repo" "$count" >"$expected"; then
      rm -f "$expected"
      failed=1
      continue
    fi
    clone="$work/clone-$base-${repo//\//_}"
    rm -rf "$clone"
    git clone --quiet --depth 1 --branch "$base" "${CORPUS_GIT_BASE:-https://github.com}/$repo.git" "$clone"
    # Every surface must parse and order, Renovate-managed or not: diff parses them all and dominance orders them.
    refused="$work/refused-$base-${repo//\//_}.txt"
    if ! surfaces_json=$(python3 "$here/inventory.py" surfaces --git-dir "$clone" --rev HEAD 2>"$refused"); then
      sed "s|^inventory: |UNREADABLE $repo@$base: |" "$refused"
      failed=1
    fi
    read_files=$(jq -r '.[]' <<<"$surfaces_json")
    on_main="$work/expected-main-${repo//\//_}.txt"
    while IFS= read -r f; do
      [ -n "$f" ] || continue
      if grep -qxF -- "$f" <<<"$read_files"; then
        continue
      fi
      if [ "$base" != main ] && [ -f "$on_main" ] && ! grep -qxF -- "$f" "$on_main"; then
        echo "DEV-ONLY $repo@$base: $f"
      else
        echo "UNREAD $repo@$base: $f"
        failed=1
      fi
    done <"$expected"
    echo "checked $repo@$base: $(grep -c . "$expected" || true) package file(s) Renovate manages"
    # An extraction of nothing proves no package file read, so it passes only for
    # a revision in which the engine finds no dependency either.
    if [ "$(<"$count")" -eq 0 ]; then
      records_err="$work/records-$base-${repo//\//_}.txt"
      if ! records_json=$(python3 "$here/inventory.py" records --git-dir "$clone" --rev HEAD 2>"$records_err"); then
        gha_annotate error 'Renovate extracted no dependency from %s@%s, and inventory.py cannot read its records: %s' "$repo" "$base" "$(tr '\n' ' ' <"$records_err")" >&2
        failed=1
      elif [ "$(jq length <<<"$records_json")" -ne 0 ]; then
        gha_annotate error 'Renovate extracted no dependency from %s@%s, where inventory.py reads %s record(s)' "$repo" "$base" "$(jq length <<<"$records_json")" >&2
        failed=1
      fi
    fi
  done
done
if [ "$failed" -ne 0 ]; then
  echo "RESULT: FAIL (a Renovate result is missing or extracted nothing from a repo holding dependencies, a package file it manages is not read by inventory.py, or one inventory.py reads is refused)"
  exit 1
fi
echo "RESULT: PASS"
