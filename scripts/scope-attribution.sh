# shellcheck shell=bash
# Which lane a breaking marker belongs to: the one its conventional scope
# names, where the commit changes a file that lane ships.
# actions/git-cliff-version/compute.sh reads it for a lane's version and
# render-notes.sh for that lane's notes, so the number and the notes withhold a
# break on one answer. Sourced, never run.

# A commit belongs to every unit whose shipped files it touches, so one lane's
# marker would otherwise raise every other unit it touched (a generator and the
# module whose files it generates travel in one commit). Measured over three
# hundred first-parent commits of cplieger/go's dev branch: every scope that
# names a lane spells that lane's top-level module directory exactly, and the
# three that name no lane (deps, sync, devdeps) match no directory. The match
# is therefore exact, and any other scope, like a commit with none, names no
# lane and is attributed by path alone, as before this rule.
declare -A LANE_SCOPES=()
LANE_SCOPES_JSON="[]"
load_lane_scopes() { # <JSON array of lane dirs> -> fills LANE_SCOPES and LANE_SCOPES_JSON; status 1 when the value is not that array, whose refusal each caller words itself
  local name names
  LANE_SCOPES=()
  jq -e 'type == "array" and all(.[]; type == "string")' <<<"$1" >/dev/null 2>&1 || return 1
  names="$(jq -r '.[]' <<<"$1")" || return 1
  while IFS= read -r name; do
    [ -z "$name" ] || LANE_SCOPES["$name"]=1
  done <<<"$names"
  LANE_SCOPES_JSON="$1"
}
# Either footer spelling at a line opening, broader than what git-cliff reads
# as breaking: an over-match re-hands a subject at the level git-cliff gave it
# anyway, while an under-match would leave a real break attributed by path.
BREAKING_FOOTER_RE=$'(^|\n)BREAKING[ -]CHANGE'
# Whether a lane is in a commit at all is the question the release gate asks of
# the lane it is about to publish, so the answer comes from the same walk.
# REPO_TYPE decides what the root ships, never a lane, and the unit asked here
# is always a lane of the list, so it is left empty rather than passed on.
declare -A LANE_COMMITS=()
lane_in_commit() { # <lane> <sha> <from> <to> -> status 0 when go-modules.sh gives <lane> a path <sha> changes, 1 when it gives it none, 2 when it cannot walk the range; one walk per lane and range
  local key="$3..$4|$1" walk s
  if [ -z "${LANE_COMMITS[$key]:-}" ]; then
    walk="$(GO_LANES_JSON="$LANE_SCOPES_JSON" REPO_TYPE='' \
      bash "$(dirname -- "${BASH_SOURCE[0]}")/go-modules.sh" commits "$3" "$4" "$1")" || return 2
    LANE_COMMITS["$key"]=1
    while IFS=$'\t' read -r s _; do
      [ -z "$s" ] || LANE_COMMITS["$key|$s"]=1
    done <<<"$walk"
  fi
  [ -n "${LANE_COMMITS["$key|$2"]:-}" ]
}
# shellcheck disable=SC2034 # HELD_SUBJECT and HELD_SCOPE are read by the sourcing script
HELD_SUBJECT="" HELD_SCOPE=""
# shellcheck disable=SC2034 # as above, both are this function's output
withheld_break() { # <message> <unit> <sha> <from> <to> -> HELD_SCOPE gets the lane scope of a break <unit> must not take: status 0 when that lane has a changed file in <sha>, HELD_SUBJECT holding the subject with its marker stripped; status 2 when it has none; status 1 when no break is withheld and neither is set; status 3 when go-modules.sh cannot walk <from>..<to> for that lane, whose refusal each caller words itself
  local subject head type scope marker rc=0
  HELD_SUBJECT="" HELD_SCOPE=""
  subject="${1%%$'\n'*}"
  [[ $subject =~ ^([a-zA-Z]+)\(([^()]+)\)(!?): ]] || return 1
  head="${BASH_REMATCH[0]}" type="${BASH_REMATCH[1]}" scope="${BASH_REMATCH[2]}" marker="${BASH_REMATCH[3]}"
  [ -n "${LANE_SCOPES[$scope]:-}" ] && [ "$scope" != "$2" ] || return 1
  [ -n "$marker" ] || [[ $1 =~ $BREAKING_FOOTER_RE ]] || return 1
  HELD_SCOPE="$scope"
  # A scope naming a lane this commit leaves alone names no lane the commit can
  # release, so withholding the break there would drop it from every lane.
  lane_in_commit "$scope" "$3" "$4" "$5" || rc=$?
  if [ "$rc" -ne 0 ]; then
    [ "$rc" -eq 1 ] || return 3
    return 2
  fi
  # The subject carries the type and scope the bump rules match on; dropping
  # the body drops the footer, the one other place a break is declared.
  HELD_SUBJECT="$(printf '%s(%s):%s' "$type" "$scope" "${subject#"$head"}")"
}
