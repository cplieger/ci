#!/usr/bin/env bash
# The run's-end delete of an unused claim; source it after retry.sh (it sets no
# shell options). Apart from tag-ref.sh because it runs Python (ghrest.py), so
# only the job that deletes a claim sets Python up.
# shellcheck source=SCRIPTDIR/tag-ref.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/tag-ref.sh"

# claim_unused <owner/repo> <tag> <commit>: at a run's end, deletes <tag> when
# it is at <commit> with no release/claim/<tag> status there, since then no
# write ran under it (claim_held posts the status first). A tag at <commit>
# for a version the run releases is never proven: a proven one is an anchor,
# and a run never releases its anchor's commit. Returns 0 when the tag is
# absent, elsewhere, kept or deleted; 1 when GitHub cannot read or delete it.
claim_unused() {
  local contexts
  if ! retry claim_read "$1" "$2"; then
    gha_annotate error 'tag %s cannot be read, so whether this run left an unused claim of it at %s is unknown.' "$2" "$3"
    return 1
  fi
  if [ "$CLAIM_AT" != "$3" ]; then
    gha_annotate notice 'tag %s is not at %s, so this run holds no claim of it.' "$2" "$3"
    return 0
  fi
  if ! contexts=$(retry success_statuses "$1" "$3"); then
    gha_annotate error 'the statuses of %s cannot be read, so tag %s is kept and may be an unused claim: delete refs/tags/%s when no release run wrote under it.' "$3" "$2" "$2"
    return 1
  fi
  if grep -qxF "${TAG_CLAIM_PREFIX}$2" <<<"$contexts"; then
    gha_annotate notice 'a release run wrote under tag %s at %s, so the tag stays.' "$2" "$3"
    return 0
  fi
  if ! retry gh api -X DELETE "repos/$1/git/refs/tags/$2" >/dev/null; then
    gha_annotate error 'tag %s at %s has nothing written under it, and GitHub refused its delete. Delete refs/tags/%s by hand: until then it stands as an unproven claim of a version never published.' "$2" "$3" "$2"
    return 1
  fi
  gha_annotate notice "nothing was written under tag %s, so this run's claim of it is deleted." "$2"
}

# success_statuses <owner/repo> <commit>: the context of each success status of
# the commit, printed only once ghrest.py walk read every page, since a delete
# decided on a prefix would drop a tag a release run wrote under.
success_statuses() {
  local rows
  rows=$(python3 "$(dirname -- "${BASH_SOURCE[0]}")/ghrest.py" walk "repos/$1/commits/$2/statuses") || return 1
  jq -r 'select(.state == "success") | .context' <<<"$rows"
}
