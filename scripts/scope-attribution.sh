# shellcheck shell=bash
# Which lane a breaking marker belongs to: the one its conventional scope
# names. actions/git-cliff-version/compute.sh reads it for a lane's version and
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
load_lane_scopes() { # <JSON array of lane dirs> -> fills LANE_SCOPES; status 1 when the value is not that array, whose refusal each caller words itself
  local name names
  LANE_SCOPES=()
  jq -e 'type == "array" and all(.[]; type == "string")' <<<"$1" >/dev/null 2>&1 || return 1
  names="$(jq -r '.[]' <<<"$1")" || return 1
  while IFS= read -r name; do
    [ -z "$name" ] || LANE_SCOPES["$name"]=1
  done <<<"$names"
}
# Either footer spelling at a line opening, broader than what git-cliff reads
# as breaking: an over-match re-hands a subject at the level git-cliff gave it
# anyway, while an under-match would leave a real break attributed by path.
BREAKING_FOOTER_RE=$'(^|\n)BREAKING[ -]CHANGE'
withheld_break() { # <message> <unit> -> its subject with the breaking marker stripped, when the message declares a break and its scope names a lane other than <unit>; nothing otherwise
  local subject head type scope marker
  subject="${1%%$'\n'*}"
  [[ $subject =~ ^([a-zA-Z]+)\(([^()]+)\)(!?): ]] || return 0
  head="${BASH_REMATCH[0]}" type="${BASH_REMATCH[1]}" scope="${BASH_REMATCH[2]}" marker="${BASH_REMATCH[3]}"
  # Membership decides, not whether the commit changes that lane, so a break
  # scoped to a lane it leaves alone reaches no lane at all.
  [ -n "${LANE_SCOPES[$scope]:-}" ] && [ "$scope" != "$2" ] || return 0
  [ -n "$marker" ] || [[ $1 =~ $BREAKING_FOOTER_RE ]] || return 0
  # The subject carries the type and scope the bump rules match on; dropping
  # the body drops the footer, the one other place a break is declared.
  printf '%s(%s):%s' "$type" "$scope" "${subject#"$head"}"
}
