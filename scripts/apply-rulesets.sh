#!/usr/bin/env bash
# Create or update one repo's rulesets from configs/rulesets/, matched by name: dev,
# legacy-tags and main on a two-branch repo (no main if dev-only), perf-trend on a repo whose
# default branch runs the synced performance trend. Usage: scripts/apply-rulesets.sh [--dry-run] <repo>, a
# repository of the ci's owner (owner.sh). Refuses a repo that is neither (exit 2). Applies main only when a job of ci.yaml on
# both branches calls a meta-workflow pin whose validate needs the pr-policy intake job, else
# exit 1: without the intake, main's ruleset would admit any head.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$ROOT/scripts/gha-log.sh"
# shellcheck source=SCRIPTDIR/owner.sh
. "$ROOT/scripts/owner.sh"
OWNER=$(ci_owner) || exit 2

dry_run=false
if [ "${1:-}" = --dry-run ]; then
  dry_run=true
  shift
fi
repo="${1:-}"
if [ "$#" -ne 1 ] || ! repo_name "$repo" 'the <repo> argument'; then
  echo "usage: $0 [--dry-run] <repo>" >&2
  exit 2
fi

raw() { # <path> <ref> -> the file's bytes at <ref>
  gh api -H 'Accept: application/vnd.github.raw+json' "repos/$1?ref=$2"
}

meta="$(gh api "repos/${OWNER}/${repo}")"
# GitHub answers a moved or renamed repository at its old path.
full="$(jq -r .full_name <<<"$meta")"
if [ "$full" != "${OWNER}/${repo}" ]; then
  echo "refusing ${OWNER}/${repo}: GitHub answers it as ${full}, not a repository of ${OWNER}" >&2
  exit 2
fi
model="$(python3 -c 'import json, sys; sys.path.insert(0, sys.argv[1]); import release_channels as rc; r = json.loads(sys.stdin.read()); print(str(rc.is_two_branch(r)).lower(), str(rc.has_main_channel(r)).lower())' \
  "$ROOT/scripts" <<<"$meta")"
read -r two_branch main_channel <<<"$model"
trend_caller=.github/workflows/perf-trend.yaml
trend=true
if ! err="$(raw "${OWNER}/${repo}/contents/${trend_caller}" "$(jq -r .default_branch <<<"$meta")" 2>&1 >/dev/null)"; then
  if [[ $err != *'(HTTP 404)'* ]]; then
    echo "${OWNER}/${repo}: ${trend_caller} unreadable: ${err}" >&2
    exit 1
  fi
  trend=false
fi
if [ "$two_branch" = false ] && [ "$trend" = false ]; then
  echo "refusing ${OWNER}/${repo}: not a two-branch repository (want a public, non-fork, non-archived repo whose default branch is dev) and it runs no performance trend (${trend_caller})" >&2
  exit 2
fi

# stdin: a workflow. Prints each distinct pin of the owner's meta workflow that a
# job's `uses:` names, one per line; exits non-zero when the workflow does not parse.
meta_pins() {
  OWNER="$OWNER" python3 -c '
import os, re, sys, yaml
pin = re.compile(re.escape(os.environ["OWNER"]) + r"/ci/\.github/workflows/ci\.yaml@([0-9a-f]{40})")
try:
    jobs = (yaml.safe_load(sys.stdin) or {}).get("jobs") or {}
    uses = [job.get("uses") for job in jobs.values() if isinstance(job, dict)]
except (yaml.YAMLError, AttributeError):
    sys.exit(1)
found = {m[1] for u in uses if isinstance(u, str) and (m := pin.fullmatch(u))}
print("\n".join(sorted(found)))
'
}

# stdin: the meta workflow. Exits 0 when its `jobs` maps `pr-policy` to a job and
# `validate`, the ruleset's required context, needs it; 1 when not; 3 when it does
# not parse.
has_pr_policy() {
  python3 -c '
import sys, yaml
try:
    doc = yaml.safe_load(sys.stdin)
except yaml.YAMLError:
    sys.exit(3)
jobs = doc.get("jobs") if isinstance(doc, dict) else None
if not isinstance(jobs, dict):
    sys.exit(3)
validate = jobs.get("validate")
needs = validate.get("needs") if isinstance(validate, dict) else None
needs = [needs] if isinstance(needs, str) else needs if isinstance(needs, list) else []
sys.exit(0 if isinstance(jobs.get("pr-policy"), dict) and "pr-policy" in needs else 1)
'
}

# Prints the reason `main` must wait, or nothing when every branch's pin is ready.
main_blocker() {
  local base content pins pin rc
  for base in dev main; do
    if ! content="$(raw "${OWNER}/${repo}/contents/.github/workflows/ci.yaml" "$base")"; then
      echo "${base}: .github/workflows/ci.yaml unreadable"
      return
    fi
    if ! pins="$(meta_pins <<<"$content")"; then
      echo "${base}: .github/workflows/ci.yaml does not parse as a workflow"
      return
    fi
    if [ "$(grep -c . <<<"$pins")" -ne 1 ]; then
      echo "${base}: want exactly one ${OWNER}/ci ci.yaml pin, found '${pins//$'\n'/ }'"
      return
    fi
    pin="$pins"
    if ! content="$(raw "${OWNER}/ci/contents/.github/workflows/ci.yaml" "$pin")"; then
      echo "${base}: ${OWNER}/ci ci.yaml at ${pin} unreadable"
      return
    fi
    rc=0
    has_pr_policy <<<"$content" || rc=$?
    case "$rc" in
      0) ;;
      1)
        echo "${base}: pinned ${OWNER}/ci ${pin} has no pr-policy job that validate needs"
        return
        ;;
      *)
        echo "${base}: pinned ${OWNER}/ci ${pin} ci.yaml does not parse as a workflow"
        return
        ;;
    esac
  done
}

blocker=''
files=()
if [ "$two_branch" = true ]; then
  files+=("$ROOT/configs/rulesets/dev.json")
  if [ "$main_channel" = false ]; then
    echo "main ruleset skipped: ${OWNER}/${repo} is dev-only and has no main"
  else
    blocker="$(main_blocker)"
    if [ -z "$blocker" ]; then
      files+=("$ROOT/configs/rulesets/main.json")
      echo "main ruleset allowed: dev and main pin a meta workflow of ${OWNER}/ci whose validate needs pr-policy"
    else
      echo "main ruleset refused: ${blocker}" >&2
    fi
  fi
  # A release tag renamed under legacy/ keeps its old Release and download URLs.
  files+=("$ROOT/configs/rulesets/legacy-tags.json")
fi
if [ "$trend" = true ]; then
  files+=("$ROOT/configs/rulesets/perf-trend.json")
fi

for file in "${files[@]}"; do
  name="$(jq -r .name "$file")"
  if [ "$dry_run" = true ]; then
    echo "would apply ${OWNER}/${repo} ruleset ${name}: $(jq -c . "$file")"
    continue
  fi
  # The whole listing decides create or update, so a ruleset past its first
  # page is updated rather than created a second time, and a listing that
  # could not be read whole writes nothing.
  if ! listing="$(python3 "$ROOT/scripts/ghrest.py" walk "repos/${OWNER}/${repo}/rulesets")"; then
    echo "${OWNER}/${repo}: the ruleset listing could not be read whole; nothing written" >&2
    exit 1
  fi
  id="$(jq -r --arg n "$name" 'select(.name == $n) | .id' <<<"$listing")"
  if [[ $id == *$'\n'* ]]; then
    echo "${OWNER}/${repo}: more than one ruleset is named ${name} (ids ${id//$'\n'/, }); nothing written" >&2
    exit 1
  fi
  if [ -n "$id" ]; then
    gh api -X PUT "repos/${OWNER}/${repo}/rulesets/${id}" --input "$file" >/dev/null
    echo "updated ${OWNER}/${repo} ruleset ${name} (id ${id})"
  else
    id="$(gh api -X POST "repos/${OWNER}/${repo}/rulesets" --input "$file" --jq .id)"
    echo "created ${OWNER}/${repo} ruleset ${name} (id ${id})"
  fi
done

[ -z "$blocker" ]
