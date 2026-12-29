#!/usr/bin/env bash
# Tag creation for the release workflows; source it (it sets no shell options).
# Needs the fleet's Python on PATH (gh-api.sh).
# shellcheck disable=SC2034 # TAG_CREATED, CLAIMED and CLAIM_AT are the caller's to read

# release_channels.HANDOFF_PREFIX reads this context.
TAG_HANDOFF_PREFIX='release/handoff/'
# claim_held posts it and tag-unclaim.sh's claim_unused reads it.
TAG_CLAIM_PREFIX='release/claim/'
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
# shellcheck source=SCRIPTDIR/gh-api.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gh-api.sh"
# shellcheck source=SCRIPTDIR/release-tag.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/release-tag.sh"

# tag_ref <owner/repo> <tag> <commit>: makes refs/tags/<tag> point at <commit> through gh_again,
# reading the tag again before each create: a release run's lanes create tags in one repository at
# once, and gh_unsettled names the refusals that concurrency earns. The cwd must be a non-shallow checkout of
# <owner/repo>, which cwd_is_checkout_of holds it to. Returns 0 once the tag is at <commit>, with
# TAG_CREATED=true only when a create this call sent was accepted; 1 when the tag is at another
# commit, which is never moved; 2 when every attempt failed; 3 when the dev-line gate refused the
# tag or the cwd is a checkout of another repository.
tag_ref() {
  local lane
  TAG_CREATED=false TAG_ELSEWHERE=""
  # Every path that creates a stable tag reaches this funnel, so the dev-line ancestry gate sits
  # here and not at any one decision: none of the tags it stops came from a promotion anyone chose.
  if [[ $2 != *"$RELEASE_DEV_MARK"* ]]; then
    lane=.
    [[ $2 != */* ]] || lane=${2%/*}
    cwd_is_checkout_of "$1" || return 3
    bash "$(dirname -- "${BASH_SOURCE[0]}")/release-state.sh" dev-line "$lane" "$2" "$3" || return 3
  fi
  gh_again tag_ref_once "$1" "$2" "$3" || return 2
  [ -n "$TAG_ELSEWHERE" ] || return 0
  gha_annotate error 'Tag %s exists at %s, not %s. A published version never moves, so nothing is published under it.' "$2" "${TAG_ELSEWHERE}" "$3"
  return 1
}

# The create is sent to <owner/repo> while the dev-line gate reads the dev line from the cwd, two
# names for one repository that nothing else ties together: were they to diverge, one repository's
# tags would authorise the other's tag, the silent wrong answer the gate exists to stop. A cwd whose
# origin names no GitHub repository is NOT checked, by design: a bare test repository is the
# legitimate case, and its dev tags are local either way, so the guard catches a real mismatch in
# CI and not a contrived one.
cwd_is_checkout_of() { # <owner/repo>
  local url
  url=$(git remote get-url origin 2>/dev/null) || return 0
  # Anchored on github.com as actions/comment-audit/comment-audit.py's reader is, with the trailing
  # slash stripped before the .git: an origin this cannot read names no repository, which is the
  # unchecked arm above rather than a mismatch.
  url=${url%/}
  url=${url%.git}
  [[ $url =~ github\.com[:/]([^/]+/[^/]+)$ ]] || return 0
  [ "${BASH_REMATCH[1]}" = "$1" ] && return 0
  gha_annotate error 'A tag of %s is being created from a checkout of %s, so the dev line was read from another repository and nothing is tagged.' "$1" "${BASH_REMATCH[1]}"
  return 1
}
tag_ref_once() { # <owner/repo> <tag> <commit> -> gh_again's codes: 1 to read and decide again
  local at rc=0 err
  err=$(mktemp)
  at=$(gh_api "repos/$1/git/ref/tags/$2" --jq .object.sha 2>"$err") || rc=$?
  [ "$rc" -eq 0 ] || [ "$rc" -eq 4 ] || cat "$err" >&2
  if [ "$rc" -eq 0 ]; then
    rm -f "$err"
    if [ "$at" = "$3" ]; then
      gha_annotate notice 'Tag %s already exists at %s, so it is reused' "$2" "$3"
    else
      TAG_ELSEWHERE=$at
    fi
    return 0
  fi
  if [ "$rc" -ne 4 ]; then
    rm -f "$err"
    return 2
  fi
  if gh_api "repos/$1/git/refs" -f ref="refs/tags/$2" -f sha="$3" >/dev/null 2>"$err"; then
    rm -f "$err"
    TAG_CREATED=true
    return 0
  fi
  cat "$err" >&2
  rc=2
  ! gh_unsettled "$err" || rc=1
  rm -f "$err"
  return "$rc"
}

# branch_moved_past <owner/repo> <branch> <commit>: prints the branch's head and
# returns 0 when it is not <commit>, 1 when it is; prints nothing and returns 2
# when the head cannot be read.
branch_moved_past() {
  local head
  head=$(gh_api "repos/$1/git/ref/heads/$2" --jq .object.sha 2>/dev/null) || return 2
  [ -n "$head" ] || return 2
  printf '%s' "$head"
  [ "$head" != "$3" ]
}

# tag_ref_or_handoff <owner/repo> <branch> <tag> <commit>: tag_ref for a release run on <branch>.
# Once a push that edits workflow files lands past <commit>, GitHub refuses the
# integration token's ref create (ui#42, deadset#281, toolbelt#506), and runs
# queue per ref, so the run on the new head releases this range under its own
# claim. Returns 0 when the tag is at <commit>, 2 when the create failed after
# <branch> moved on (a handoff, warned and recorded on <commit>), else tag_ref's
# own code: 1 for a tag elsewhere or a create that failed under this head, 3 for
# a dev-line refusal.
tag_ref_or_handoff() {
  local rc=0 head mrc=0
  tag_ref "$1" "$3" "$4" || rc=$?
  [ "$rc" -eq 2 ] || return "$rc"
  head=$(branch_moved_past "$1" "$2" "$4") || mrc=$?
  case "$mrc" in
    0)
      gha_annotate warning 'tag %s not created: %s advanced past %s (now %s), and a superseded run loses ref-create. The run on the new head releases this range.' "$3" "$2" "$4" "${head}"
      handoff_record "$1" "$3" "$4" "the run on ${head}"
      return 2
      ;;
    1) gha_annotate error "tag create for %s failed while this run is still %s's head. It is not a superseded run, so check the token's permissions and the API." "$3" "$2" ;;
    *) gha_annotate error "tag create for %s failed and %s's head is unreadable, so a handoff cannot be confirmed." "$3" "$2" ;;
  esac
  return 1
}

# handoff_record <owner/repo> <tag> <commit> <what releases it>: the
# release/handoff/<tag> status on the handed-off <commit>, naming the run or the
# later version that releases its changes. Best effort: the handoff stands
# without it.
handoff_record() {
  gh_api -X POST "repos/$1/statuses/$3" -f state=success -f context="${TAG_HANDOFF_PREFIX}$2" \
    -f description="$4 releases this commit's changes" \
    -f target_url="${GITHUB_SERVER_URL:-https://github.com}/$1/actions/runs/${GITHUB_RUN_ID:-0}" >/dev/null \
    || gha_annotate warning 'handoff record for %s not posted on %s, so only this log names %s as what releases it.' "$2" "$3" "$4"
}

# later_dev_tag <branch> <tag> <commit>: prints "<tag> <commit>" of a dev tag
# of <tag>'s lane (its dir/ prefix, none for the root) that supersedes <tag>:
# one ranking above it on <commit> itself (a renumbered build), else the
# newest on a descendant of <commit> that origin/<branch> holds; nothing when
# none, 1 when git cannot tell. It reads the job's checkout
# (fetch-depth 0) unfetched: only release runs, queued one at a time per
# branch, create a dev tag, and a lane's only from its own job.
later_dev_tag() {
  local -A at=()
  local name obj peeled refs revs c re lane=""
  [[ $2 != */* ]] || lane=${2%/*}/
  re=$(release_tag_re dev "${lane%/}")
  # Version order, so a commit carrying two of the lane's dev tags (a renumbered
  # build) maps to the higher one.
  refs=$(git for-each-ref --sort=v:refname refs/tags --format='%(refname:strip=2) %(objectname) %(*objectname)') || return 1
  while read -r name obj peeled; do
    if [[ $name =~ $re ]] && [ "$name" != "$2" ]; then
      at[${peeled:-$obj}]=$name
    fi
  done <<<"$refs"
  c=$(git rev-parse --verify -q "$3^{commit}") || return 1
  if [ -n "${at[$c]:-}" ] && [ "$(printf '%s\n%s\n' "${2#"$lane"}" "${at[$c]#"$lane"}" | sort -V | tail -n1)" != "${2#"$lane"}" ]; then
    printf '%s %s\n' "${at[$c]}" "$c"
    return 0
  fi
  revs=$(git rev-list --ancestry-path "$3..refs/remotes/origin/$1") || return 1
  # A run started again has its origin/<branch> set back to its own commit by
  # actions/checkout, so an empty range asks the lane's tags themselves.
  if [ -z "$revs" ]; then
    refs=$(git for-each-ref --contains "$c" --sort=-v:refname refs/tags --format='%(refname:strip=2) %(objectname) %(*objectname)') || return 1
    while read -r name obj peeled; do
      if [[ $name =~ $re ]] && [ "${peeled:-$obj}" != "$c" ]; then
        printf '%s %s\n' "$name" "${peeled:-$obj}"
        return 0
      fi
    done <<<"$refs"
    return 0
  fi
  while read -r c; do
    if [ -n "$c" ] && [ -n "${at[$c]:-}" ]; then
      printf '%s %s\n' "${at[$c]}" "$c"
      return 0
    fi
  done <<<"$revs"
}

# claim_version <owner/repo> <branch> <tag> <commit> <channel>: a release job's
# claim, before the version's first write. Sets CLAIMED, and claimed= in
# GITHUB_OUTPUT: true once <tag> is at <commit>, false on a handoff; returns 1
# when the version cannot be claimed. On dev, a dev tag of the lane that
# supersedes <tag> (later_dev_tag) already ships this commit's changes, so the
# claim hands off before any create: a new tag would rank this older tree
# above it, and a reused one would move the dev channel back. <tag> held at
# another commit is refused whatever later tag exists.
claim_version() {
  local rc=0 later at
  CLAIMED=false TAG_CREATED=false
  at=$(git rev-list -n1 "$3" 2>/dev/null || true)
  if [ "$5" = dev ] && { [ -z "$at" ] || [ "$at" = "$4" ]; }; then
    if ! later=$(later_dev_tag "$2" "$3" "$4"); then
      gha_annotate error 'git cannot tell whether a later dev tag on %s holds %s, so %s is not claimed.' "$2" "$4" "$3"
      return 1
    fi
    if [ -n "$later" ]; then
      gha_annotate notice '%s at %s already ships the changes of %s, so nothing is published under %s.' "${later% *}" "${later#* }" "$4" "$3"
      handoff_record "$1" "$3" "$4" "${later% *} at ${later#* }"
      echo "claimed=false" >>"${GITHUB_OUTPUT:?}"
      return 0
    fi
  fi
  tag_ref_or_handoff "$1" "$2" "$3" "$4" || rc=$?
  case "$rc" in
    0) CLAIMED=true ;;
    2) ;;
    *) return 1 ;;
  esac
  echo "claimed=$CLAIMED" >>"${GITHUB_OUTPUT:?}"
}

# claim_held <owner/repo> <branch> <tag> <commit> <channel>: a publishing
# job's check of the claim job's claim, never a create (one sent after a
# newer push is refused). With <tag> at <commit>: on dev, when a later dev
# tag of the lane supersedes <tag> (a failed-jobs rerun keeps the claim job's
# first answer), hands off with claimed=false; else posts release/claim/<tag>
# on <commit> and writes claimed=true. Returns 1 when the tag is elsewhere,
# absent or unreadable, git cannot tell, or the status is not posted.
claim_held() {
  local later
  if ! claim_read "$1" "$3"; then
    gha_annotate error "tag %s cannot be read, so this run's claim of it at %s is unconfirmed and nothing is published under it." "$3" "$4"
    return 1
  fi
  if [ -z "$CLAIM_AT" ]; then
    gha_annotate error "tag %s does not exist, so nothing is published under it. An attempt that ended before its first write deleted this run's claim: rerun all jobs so the claim job claims it again." "$3"
    return 1
  fi
  if [ "$CLAIM_AT" != "$4" ]; then
    gha_annotate error "tag %s is at %s, not this run's commit %s, so nothing is published under it." "$3" "${CLAIM_AT}" "$4"
    return 1
  fi
  if [ "$5" = dev ]; then
    if ! later=$(later_dev_tag "$2" "$3" "$4"); then
      gha_annotate error 'git cannot tell whether a later dev tag on %s holds %s, so nothing is published under %s.' "$2" "$4" "$3"
      return 1
    fi
    if [ -n "$later" ]; then
      gha_annotate notice '%s at %s already ships the changes of %s, so nothing is published under %s.' "${later% *}" "${later#* }" "$4" "$3"
      handoff_record "$1" "$3" "$4" "${later% *} at ${later#* }"
      echo "claimed=false" >>"${GITHUB_OUTPUT:?}"
      return 0
    fi
  fi
  if ! gh_again claim_status "$1" "$3" "$4"; then
    gha_annotate error "the %s%s status was not posted on %s, so nothing is published under %s, which would let the run's end delete it." "${TAG_CLAIM_PREFIX}" "$3" "$4" "$3"
    return 1
  fi
  echo "claimed=true" >>"${GITHUB_OUTPUT:?}"
}

# claim_status <owner/repo> <tag> <commit>: posts release/claim/<tag>; a status
# is additive, so any failure is worth deciding again (gh_again's 1).
claim_status() {
  gh_api -X POST "repos/$1/statuses/$3" -f state=success -f context="${TAG_CLAIM_PREFIX}$2" \
    -f description="the release run writes under this claim" \
    -f target_url="${GITHUB_SERVER_URL:-https://github.com}/$1/actions/runs/${GITHUB_RUN_ID:-0}" >/dev/null \
    || return 1
}

# claim_read <owner/repo> <tag>: CLAIM_AT is the tag's commit, empty when
# GitHub answers 404; returns 1 on any other failure, said on stderr.
claim_read() {
  local rc=0 err
  err=$(mktemp)
  CLAIM_AT=$(gh_api "repos/$1/git/ref/tags/$2" --jq .object.sha 2>"$err") || rc=$?
  [ "$rc" -eq 0 ] || CLAIM_AT=""
  [ "$rc" -eq 0 ] || [ "$rc" -eq 4 ] || cat "$err" >&2
  rm -f "$err"
  [ "$rc" -eq 0 ] || [ "$rc" -eq 4 ]
}

# untagged_handed_off <owner/repo> <branch> <tag> <commit>: for <tag> not at
# <commit>, 0 when the branch moved past it (warned here), so the run on the
# new head releases it; 1 when <commit> is still the head, 2 when that cannot
# be told.
untagged_handed_off() {
  local head rc=0
  head=$(branch_moved_past "$1" "$2" "$4") || rc=$?
  [ "$rc" -eq 0 ] || return "$rc"
  gha_annotate warning '%s is not tagged at %s and %s advanced past it (now %s), so the run on the new head releases it.' "$3" "$4" "$2" "${head}"
}

# root_handed_off <owner/repo> <branch> <version> <commit> <channel>: for a job
# after the root's claim, 0 when that claim handed <version> off (warned
# here), as claim_version decides: untagged, or a later dev tag over the one
# at <commit>. 1 when the root claimed it at <commit>, 2 when that cannot be
# told.
root_handed_off() {
  local later
  if [ "$(git rev-list -n1 "$3" 2>/dev/null || true)" != "$4" ]; then
    untagged_handed_off "$1" "$2" "$3" "$4"
    return
  fi
  [ "$5" = dev ] || return 1
  later=$(later_dev_tag "$2" "$3" "$4") || return 2
  [ -n "$later" ] || return 1
  gha_annotate warning '%s at %s was handed off to %s at %s, which ships its changes.' "$3" "$4" "${later% *}" "${later#* }"
  return 0
}

# package_handed_off <owner/repo> <branch> <tag> <commit> <channel> <package.json>:
# for a package published at <tag>'s version after its root or lane claim, 0
# when it is not published here (warned): <tag> handed off untagged, or on
# dev a later dev tag of the lane exists and npm's dev dist-tag ranks above
# the version. A later tag alone is not enough, since its range starts at
# <tag>; the dev channel is linear, so an npm dev build above the version
# comes from a descendant. 1 when it is published here, 2 when that cannot be
# told.
package_handed_off() {
  local later dev ver=${3##*/}
  if [ "$(git rev-list -n1 "$3" 2>/dev/null || true)" != "$4" ]; then
    untagged_handed_off "$1" "$2" "$3" "$4"
    return
  fi
  [ "$5" = dev ] || return 1
  later=$(later_dev_tag "$2" "$3" "$4") || return 2
  [ -n "$later" ] || return 1
  dev=$(npm_dev_above "$6" "${ver#v}") || return
  gha_annotate warning "%s is not published at %s: npm's dev dist-tag already names %s, and %s at %s holds %s." "$(jq -r .name "$6")" "$3" "${dev}" "${later% *}" "${later#* }" "$4"
}

# npm_dev_above <package.json> <X.Y.Z-dev.N>: prints npm's dev dist-tag of the
# package and returns 0 when it ranks above the version; 1 when it is absent
# or not above it, or the package is private (a dry run, on no registry); 2
# when npm cannot be read. Equal is this version's own build, which a publish
# skips as published and verify-publish reads back.
npm_dev_above() {
  local pkg body code dev=""
  [ "$(jq -r '.private // false' "$1" 2>/dev/null)" != true ] || return 1
  pkg=$(jq -er .name "$1") || return 2
  body=$(mktemp)
  # npm's CDN serves the packument up to 300 s stale (cache-control max-age=300)
  # and ignores a no-cache request header; a unique query string misses it.
  code=$(curl -sS --retry 3 --connect-timeout 10 --max-time 30 -H 'Accept: application/vnd.npm.install-v1+json' \
    -o "$body" -w '%{http_code}' "https://registry.npmjs.org/${pkg}?t=${EPOCHREALTIME//[!0-9]/}") || code=000
  if [ "$code" = 200 ]; then
    dev=$(jq -r '."dist-tags".dev // ""' "$body") || code=000
  fi
  rm -f "$body"
  case "$code" in
    200 | 404) ;;
    *) return 2 ;;
  esac
  [ -n "$dev" ] && [ "$dev" != "$2" ] && [ "$(printf '%s\n%s\n' "$2" "$dev" | sort -V | tail -n1)" = "$dev" ] || return 1
  printf '%s' "$dev"
}
