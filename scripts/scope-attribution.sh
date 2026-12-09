# shellcheck shell=bash
# Which lane a break belongs to: the one the commit's conventional scope names,
# where that lane's own release counts the commit as a change. Read for a
# version by actions/git-cliff-version/compute.sh and for the notes by
# render-notes.sh, so both withhold a break on one answer. Sourced, never run.

# A commit belongs to every unit whose shipped files it touches, so one lane's
# marker would otherwise raise every other unit it touched. Measured over three
# hundred first-parent commits of cplieger/go's dev branch: every scope that
# names a lane spells that lane's top-level module directory exactly, so the
# match is exact and no lane is read out of a path, a module or a package name.
declare -A LANE_SCOPES=()
LANE_CLIFF_CONFIG=""
load_lane_scopes() { # <JSON array of lane dirs> <cliff config path> -> fills LANE_SCOPES and LANE_CLIFF_CONFIG; status 1 when the first value is not that array, whose refusal each caller words itself
  local name names
  LANE_SCOPES=()
  jq -e 'type == "array" and all(.[]; type == "string")' <<<"$1" >/dev/null 2>&1 || return 1
  names="$(jq -r '.[]' <<<"$1")" || return 1
  while IFS= read -r name; do
    [ -z "$name" ] || LANE_SCOPES["$name"]=1
  done <<<"$names"
  LANE_CLIFF_CONFIG="$2"
}
# Whether a commit declares a break, and its scope, is git-cliff's own reading,
# so no copy of its grammar is kept. A commit handed by message has an empty id
# there, so the record that handed it names it.
declare -A CLIFF_BREAKS=()
read_cliff_breaks() { # <go-embeds.py records file> <git-cliff argv, range last> -> CLIFF_BREAKS[<sha>] holds "<scope>\n<description>" for each commit git-cliff reads a break in, the scope empty when it names none; each record's message is handed with --with-commit; status 1 when git-cliff or jq fails
  local recs="$1" rec ctx reads sha scope desc rc=0
  shift
  local -a with=()
  CLIFF_BREAKS=()
  while IFS= read -r -d '' rec; do
    with+=(--with-commit "${rec#*$'\n'}")
  done <"$recs"
  ctx="$("${@:1:$#-1}" "${with[@]}" --context "${!#}")" || return 1
  reads="$(mktemp)" || return 1
  jq -j --rawfile recs "$recs" '
    ($recs | split("\u0000") | map(select(. != "") | split("\n") as $p | {sha: $p[0], msg: ($p[1:] | join("\n"))})) as $r
    | .[].commits[] | select(.breaking == true) as $c
    | (if $c.id != "" then $c.id else ($r[] | select(.msg == $c.raw_message) | .sha) end)
    | "\(.)\u0000\($c.scope // "")\u0000\($c.message)\u0000"' <<<"$ctx" >"$reads" || rc=1
  while IFS= read -r -d '' sha && IFS= read -r -d '' scope && IFS= read -r -d '' desc; do
    CLIFF_BREAKS["$sha"]="$scope"$'\n'"$desc"
  done <"$reads"
  rm -f "$reads"
  return "$rc"
}
# Whether the named lane counts the commit decides whether a break withheld
# from this unit can reach any number, so the scope's lane is asked the two
# walks its own release makes. REPO_TYPE decides what the root ships and the
# unit asked here is always a lane, so it is left empty rather than passed on.
lane_counts() { # <lane> <sha> <from> <to> -> status 0 when <lane>'s own run counts <sha> as a change of it, 1 when it counts none, 2 when the walks cannot answer; one pair of walks per call
  local rng="$4" tools owned skips taken rec rc=1
  [ -z "$3" ] || rng="$3..$4"
  tools="$(dirname -- "${BASH_SOURCE[0]}")"
  owned="$(mktemp)" && skips="$(mktemp)" && taken="$(mktemp)" || return 2
  if GO_LANES_JSON="$(jq -cn --arg l "$1" '[$l]')" REPO_TYPE='' \
    bash "$tools/go-modules.sh" commits "$3" "$4" "$1" >"$owned" \
    && python3 "$tools/go-embeds.py" --with-commits "$rng" --owned "$owned" \
      --skips "$skips" --config "$LANE_CLIFF_CONFIG" >"$taken"; then
    if grep -qxF -- "$2" "$skips"; then
      # A commit the lane ships nothing of but a document it embeds is skipped
      # and re-handed, so the re-handed set puts it back as a change.
      while IFS= read -r -d '' rec; do
        [ "${rec%%$'\n'*}" != "$2" ] || rc=0
      done <"$taken"
    else
      rc=0
    fi
  else
    rc=2
  fi
  rm -f "$owned" "$skips" "$taken"
  return "$rc"
}
# shellcheck disable=SC2034 # HELD_SUBJECT and HELD_SCOPE are read by the sourcing script
HELD_SUBJECT="" HELD_SCOPE=""
# shellcheck disable=SC2034 # as above, both are this function's output
withheld_break() { # <message> <unit> <sha> <from> <to> -> after read_cliff_breaks, HELD_SCOPE gets the lane scope of a break <unit> must not take: status 0 when that lane's own run counts <sha> as a change of it, HELD_SUBJECT holding the commit's type, scope and description with no break; status 2 when it counts none; status 1 when no break is withheld and neither is set; status 3 when the walks cannot answer for that lane, whose refusal each caller words itself
  local reading scope subject rc=0
  HELD_SUBJECT="" HELD_SCOPE=""
  reading="${CLIFF_BREAKS[$3]:-}"
  [ -n "$reading" ] || return 1
  scope="${reading%%$'\n'*}"
  [ -n "$scope" ] && [ -n "${LANE_SCOPES[$scope]:-}" ] && [ "$scope" != "$2" ] || return 1
  HELD_SCOPE="$scope"
  # A scope naming a lane that counts nothing from this commit names no lane
  # the break can reach, so withholding it there would drop it from every lane.
  lane_counts "$scope" "$3" "$4" "$5" || rc=$?
  if [ "$rc" -ne 0 ]; then
    [ "$rc" -eq 1 ] || return 3
    return 2
  fi
  # The subject carries the type and scope the bump rules match on; dropping
  # the body drops the footer, the one other place a break is declared.
  # git-cliff's context names no type, so it is what precedes the scope.
  subject="${1%%$'\n'*}"
  HELD_SUBJECT="$(printf '%s(%s): %s' "${subject%%(*}" "$scope" "${reading#*$'\n'}")"
}
