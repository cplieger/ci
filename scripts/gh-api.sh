#!/usr/bin/env bash
# The one way a shell script calls the GitHub API; source it (it sets no shell
# options). Needs the fleet's Python on PATH.
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

# gh_api <gh api arguments>: the call under ghrest.py's retry policy (`ghrest.py
# api` owns the exit codes: 0, 4 for a 404, 3 for a deferred DELETE, 2 otherwise).
gh_api() { python3 "$(dirname -- "${BASH_SOURCE[0]}")/ghrest.py" api "$@"; }

# gh_walk <path> [ghrest.py walk options]: every item of a paged listing, one JSON
# line each, printed only once the walk read it whole.
gh_walk() { python3 "$(dirname -- "${BASH_SOURCE[0]}")/ghrest.py" walk "$@"; }

# ghrest.py's Client never resends a POST, which may have applied, nor a DELETE a
# rate limit deferred: the caller reads again and decides. gh_again <fn> [args]
# runs that decision until fn returns 0, at most GH_TRIES times, waiting
# GH_BACKOFF seconds doubling between, Client's tries and backoff
# (test_gh_api.py keeps them equal); fn returns 1 to decide again, any other
# code to stop. Returns fn's last code, annotated when every try asked again.
# READBACK_SLEEP replaces each wait's length.
GH_TRIES=4
GH_BACKOFF=2
gh_again() {
  local attempt=1 delay=$GH_BACKOFF rc
  while true; do
    rc=0
    "$@" || rc=$?
    [ "$rc" -eq 1 ] || return "$rc"
    if [ "$attempt" -ge "$GH_TRIES" ]; then
      gha_annotate error '%s failed after %s attempts' "$1" "${GH_TRIES}"
      return 1
    fi
    gha_annotate warning '%s attempt %s/%s failed, so it is decided again in %ss' "$1" "${attempt}" "${GH_TRIES}" "${delay}"
    sleep "${READBACK_SLEEP:-$delay}"
    attempt=$((attempt + 1)) delay=$((delay * 2))
  done
}

# gh_unsettled <stderr of a failed gh_api write>: 0 when the write is worth
# deciding again: a 5xx or a lost reply may have applied it, and GitHub refuses a
# concurrent write to one repository with a 409 or a bare 422 (#845,
# github/rest-api-description#4887). Any other refusal is GitHub's answer.
gh_unsettled() { grep -qE ': HTTP (409|422|5[0-9]{2})\b|: no HTTP response \(' "$1"; }
