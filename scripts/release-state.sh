#!/usr/bin/env bash
# Two-branch release state, one subcommand per release.yaml step: claims, pending, kind-note, publish, ahead, halves,
# number (CLIFF_SCRIPT, GO_LANES_JSON, REPO_TYPE), receipts, receipt TAG COMMIT, readback SITE TAG
# [LANE], provenance and complete (IMAGE@DIGEST SOURCE), hold (drop the nested lanes HEAD holds
# back from a stable run), barrier, renumber-target, renumber-handoff, renumber (re-tag LANE_KEY's
# newest dev build as DEV_VERSION), renumber-subpackages, half-free LANE TAG COMMIT, signing-window
# TAG (EXCLUDE_RE, SUBPACKAGES_JSON), release-digest TAG (IMAGE), security-shas [FLOOR], resolve LANE
# REPO (hold back a lane that does not build). Lane keys: '.' for the root, else the lane dir.
# pending, publish, hold, ahead, halves, number, half-free and resolve hold no token.
set -euo pipefail

TOOLS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$TOOLS/gha-log.sh"
# shellcheck source=SCRIPTDIR/reconciliation.sh
. "$TOOLS/reconciliation.sh"
# shellcheck source=SCRIPTDIR/retry.sh
. "$TOOLS/retry.sh"
# shellcheck source=SCRIPTDIR/tag-ref.sh
. "$TOOLS/tag-ref.sh"

# Owned by scripts/release_channels.py (COMPLETION_RECEIPT_PREFIX, TAG_RECEIPT_PREFIX).
COMPLETION_PREFIX='release/complete/'
TAG_RECEIPT_PREFIX='release/tag/'
# shellcheck disable=SC2016 # markdown backticks, not command substitution
BUILT_FROM_MAIN='Built from `main` for dependency and system-package updates'

die() {
  gha_annotate error '%s' "$*" >&2
  exit 1
}
note() { gha_annotate notice '%s' "$*" >&2; }
out() { printf '%s\n' "$@" >>"${GITHUB_OUTPUT:?}"; }

# One run of path-significance.sh answers a range for every lane at once, and one
# run of purity.py held-lanes a commit for every lane, while the lane loops below
# ask each one lane at a time: L lanes over R promotions ran them L times for each
# of R distinct answers, and cplieger/go's 26 lanes stopped fitting detect's five
# minutes. Both answers describe immutable git objects, so both are memoized for
# the job. On disk, because every caller reads them inside $(…), where a die must
# end only the substitution and a parent-shell cache would never see a write.
MEMO_SEP=$'\x1f'
memo() { # <key> <command...> -> the command's stdout, computed once per key and job
  local dir file tmp
  dir="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/release-state-memo"
  file="${dir}/$(printf '%s' "$1" | sha256sum | cut -d' ' -f1)"
  if [ ! -f "$file" ]; then
    mkdir -p "$dir" || return 1
    tmp=$(mktemp "${file}.XXXXXX") || return 1
    # Written aside and moved, so a reader never sees a partial answer.
    if ! "${@:2}" >"$tmp" || ! mv -f "$tmp" "$file"; then
      rm -f "$tmp"
      return 1
    fi
  fi
  cat "$file"
}
# A key carries every input its answer depends on, so two steps of one job share a
# hit and never a wrong one; nothing keyed on a mutable ref is memoized at all,
# a tag list above all, which a later job's own tagging moves. An environment input
# MODE=paths grows belongs in this key: CHANNEL stays out only because that mode
# blanks it and leaves RANGE_START empty, which puts its one read out of reach.
sig_paths() { # <from> <to> -> path-significance.sh MODE=paths over <from>..<to>, once per job; fails when it does
  local f t
  f=$(git rev-parse --verify "$1") || return 1
  t=$(git rev-parse --verify "$2") || return 1
  memo "sig${MEMO_SEP}${f}${MEMO_SEP}${t}${MEMO_SEP}${REPO_TYPE:-}${MEMO_SEP}${SUBPACKAGES_JSON:-}${MEMO_SEP}${GO_LANES_JSON:-}${MEMO_SEP}${REQUEST_CHANNEL:-}" \
    env MODE=paths FROM="$f" TO="$t" bash "$TOOLS/path-significance.sh"
}

# Each predicate below answers 0 or 1 and dies when git or jq cannot tell, so
# an error never reads as "no". Inside $(…) a die ends only the substitution,
# so a caller there checks the status.
is_ancestor() { # <a> <b> -> 0 when a is an ancestor of b, 1 when not
  local rc=0
  git merge-base --is-ancestor "$1" "$2" || rc=$?
  [ "$rc" -le 1 ] || die "git cannot tell whether ${1} is an ancestor of ${2}"
  return "$rc"
}
has_commit() { # <commit> -> 0 when this checkout holds it, 1 when not
  local rc=0
  git rev-parse --verify --quiet "${1}^{commit}" >/dev/null || rc=$?
  [ "$rc" -le 1 ] || die "git cannot tell whether this checkout holds ${1}"
  return "$rc"
}
has_path() { # <commit> <path> -> 0 when the commit's tree holds the path, 1 when not
  local entry
  entry=$(git ls-tree --full-tree --name-only "$1" -- "$2") || die "git cannot read ${2} at ${1}"
  [ -n "$entry" ]
}
in_list() { # <what the array is> <value> <JSON array> -> 0 when the array holds the value, 1 when not
  local got
  got=$(jq -n --arg v "$2" --argjson a "$3" '$a | if type == "array" then any(.[]; . == $v) else error("not an array") end') \
    || die "cannot read ${1} '${3}' as a JSON array"
  [ "$got" = true ]
}
is_promotion() { # <commit> -> 0 when it is a reconciliation commit, 1 when not
  local rc=0
  is_reconciliation "$1" || rc=$?
  [ "$rc" -le 1 ] || die "cannot tell whether ${1} is a promotion commit"
  return "$rc"
}

esc() { printf '%s' "$1" | sed -e 's/[][\.|(){}?+*^$]/\\&/g'; }
lane_dir() { if [ "$1" = . ]; then printf ''; else printf '%s' "$1"; fi; }
stable_re() { # <key>
  if [ "$1" = . ]; then
    printf '%s' '^v[0-9]+\.[0-9]+\.[0-9]+$'
  else
    printf '^%s/v[0-9]+\\.[0-9]+\\.[0-9]+$' "$(esc "$1")"
  fi
}
dev_re() { # <key>
  local re
  re=$(stable_re "$1")
  printf '%s' "${re%\$}-dev\\.[0-9]+\$"
}
core() { # <tag> -> X.Y.Z of a stable or dev tag of any lane
  local v="${1##*/}"
  v="${v#v}"
  printf '%s' "${v%%-*}"
}
counter() { # <tag> -> N of a -dev.N tag, 0 for a stable one
  case "$1" in *-dev.*) printf '%s' "${1##*-dev.}" ;; *) printf 0 ;; esac
}
vkey() { # X.Y.Z [N] -> fixed-width sortable key
  local IFS=. p
  read -ra p <<<"$1"
  printf '%010d%010d%010d%010d' "$((10#${p[0]}))" "$((10#${p[1]}))" "$((10#${p[2]}))" "$((10#${2:-0}))"
}
gt() { [[ $(vkey "$1") > $(vkey "$2") ]]; } # X.Y.Z X.Y.Z
tag_gt() { [[ $(vkey "$(core "$1")" "$(counter "$1")") > $(vkey "$(core "$2")" "$(counter "$2")") ]]; }

lane_keys() { # -> '.' when the root releases, then each nested lane
  case "${REPO_TYPE:-none}" in docker | go | ts) echo . ;; esac
  jq -r '.[]' <<<"${GO_LANES_JSON:-[]}"
}
tags_of() { # <regex> -> "<tag> <commit>" per matching tag; fails when git cannot list the tags
  local name obj peeled refs
  refs=$(git for-each-ref refs/tags --format='%(refname:strip=2) %(objectname) %(*objectname)') || return 1
  while read -r name obj peeled; do
    if [[ $name =~ $1 ]]; then
      printf '%s %s\n' "$name" "${peeled:-$obj}"
    fi
  done <<<"$refs"
}
highest_stable() { # <key> [below X.Y.Z] -> "<tag> <commit>" of the lane's highest stable tag by version; fails with tags_of
  local best="" at="" name c tags
  tags=$(tags_of "$(stable_re "$1")") || return 1
  while read -r name c; do
    if [ -n "${2:-}" ] && ! gt "$2" "$(core "$name")"; then
      continue
    fi
    if [ -z "$best" ] || gt "$(core "$name")" "$(core "$best")"; then
      best=$name at=$c
    fi
  done <<<"$tags"
  [ -z "$best" ] || printf '%s %s\n' "$best" "$at"
}
nearest_dev_tag() { # <commit> <key> [proven] -> the highest dev tag of the lane on the commit nearest <commit> that carries one, with proven that commit's highest dev_proven one or nothing; fails when git cannot list the tags or walk <commit>'s history, or GitHub cannot tell a proof
  local -A at=()
  local name c tags revs best
  tags=$(tags_of "$(dev_re "$2")") || return 1
  while read -r name c; do
    [ -n "$name" ] || continue
    at[$c]+="$name "
  done <<<"$tags"
  [ "${#at[@]}" -gt 0 ] || return 0
  revs=$(git rev-list --topo-order "$1") || return 1
  while read -r c; do
    [ -n "${at[$c]:-}" ] || continue
    best=""
    for name in ${at[$c]}; do
      [ -z "${3:-}" ] || dev_proven "$2" "$name" "$c" || continue
      if [ -z "$best" ] || tag_gt "$name" "$best"; then
        best=$name
      fi
    done
    printf '%s' "$best"
    return 0
  done <<<"$revs"
}

# A lane is affected by R when R's diff from its first parent changes a path the
# lane ships (path-significance.sh MODE=paths; TS subpackages share the root).
affects() { # <R> <key>; dies when path-significance.sh fails or answers no lane list
  local res mods
  res=$(sig_paths "$1^1" "$1") \
    || die "path significance of ${1}^1..${1} failed"
  if [ "$2" = . ]; then
    if grep -qx 'root_changed=true' <<<"$res"; then
      return 0
    fi
    [ "$(sed -n 's/^subpackages_to_publish=//p' <<<"$res")" != '[]' ]
  else
    mods=$(sed -n 's/^go_modules_to_release=//p' <<<"$res")
    in_list "go_modules_to_release of ${1}^1..${1}" "$2" "$mods"
  fi
}
# A nested lane is held back at a commit whose tree pins one of its own
# manifests' first-party dependencies at a dev version (purity.py, the rule
# promote.py applies): no stable run publishes it there. The root is never held;
# promote.py refuses such a root.
held_lanes_at() { # <commit> -> JSON object {lane: [violation, ...]} of the lanes held there, once per job; fails when purity.py does
  local c
  c=$(git rev-parse --verify "$1") || return 1
  memo "held${MEMO_SEP}${c}${MEMO_SEP}${GO_LANES_JSON:-[]}" \
    env GO_LANES_JSON="${GO_LANES_JSON:-[]}" python3 "$TOOLS/purity.py" held-lanes "$c"
}
is_held() { # <commit> <key> -> 0 when the commit holds the lane back, 1 when not; dies when it cannot tell
  local held got
  [ "$2" != . ] || return 1
  held=$(held_lanes_at "$1") || die "cannot tell which lanes ${1} holds back"
  got=$(jq -r --arg k "$2" 'has($k)' <<<"$held") || die "purity.py held-lanes printed no JSON object for ${1}"
  [ "$got" = true ]
}
# A promotion that held a lane back is not that lane's promotion: it published
# nothing of it, so the lane is not pending there and no later stable run
# publishes it on that promotion's account.
newest_affecting() { # <from> <to> <key> -> the newest reconciliation of from..to that affected the lane and did not hold it back; fails when reconciliations_in, affects or is_held does
  local c found="" recs
  recs=$(reconciliations_in "$1" "$2") || return 1
  while IFS= read -r c; do
    if [ -n "$c" ] && affects "$c" "$3" && ! is_held "$c" "$3"; then
      found=$c
    fi
  done <<<"$recs"
  printf '%s' "$found"
}
# A docker or TS root's dev tag is a claim that may never have been published
# or may have been handed off, so naming one needs GitHub's receipts (a token).
kind_note() { # <release commit> <pending R or ''> <key> -> the release body's opening kind line, naming only a proven dev build; fails with git rev-parse or nearest_dev_tag
  local t d from
  if [ -z "$2" ]; then
    printf '%s' "$BUILT_FROM_MAIN"
    return 0
  fi
  t=$(git rev-parse "$2^2") || return 1
  d=$(nearest_dev_tag "$t" "$3" proven) || return 1
  if [ -n "$d" ]; then from="\`$d\`"; else from="\`dev\` at \`${t:0:12}\`"; fi
  if [ "$1" = "$2" ]; then
    printf 'Promoted from %s' "$from"
  else
    # shellcheck disable=SC2016 # markdown backticks
    printf 'Built from `main`, including the promotion of %s' "$from"
  fi
}

cmd_pending() {
  local main=HEAD head state='{}' lanes='[]' keys key h h_tag h_commit r in_range kind repair_kind prev prev_r
  case "${CHANNEL:-}" in
    stable) ;;
    dev)
      main=refs/remotes/origin/main
      git rev-parse --verify --quiet "${main}^{commit}" >/dev/null \
        || die "a dev run needs ${main} to find pending promotions. Check out with fetch-depth: 0."
      ;;
    *) die "CHANNEL must be dev or stable, got '${CHANNEL:-}'" ;;
  esac
  head=$(git rev-parse HEAD)
  keys=$(lane_keys) || die "GO_LANES_JSON '${GO_LANES_JSON:-}' is not a JSON array of lane dirs"
  while IFS= read -r key; do
    [ -n "$key" ] || continue
    h=$(highest_stable "$key") || die "cannot read lane ${key}'s stable tags"
    h_tag=${h% *} h_commit=${h#* }
    # Same refusal as compute.sh's: a stable run behind its lane's highest
    # stable tag is older than a published release.
    if [ "$CHANNEL" = stable ] && [ -n "$h_commit" ] && ! is_ancestor "$h_commit" "$head"; then
      die "lane ${key}: the highest stable tag ${h_tag} is on ${h_commit}, which HEAD does not contain, so an older commit is not published above it"
    fi
    r=$(newest_affecting "$h_commit" "$main" "$key") || die "cannot tell which of lane ${key}'s promotions on ${main} is pending"
    in_range=false kind="" repair_kind="" prev_r=""
    if [ "$CHANNEL" = stable ]; then
      [ -z "$r" ] || in_range=true
      if ! claims_proof "$key" || [ -z "$r" ]; then
        kind=$(kind_note "$head" "$r" "$key") || die "cannot find lane ${key}'s promoted dev build for its kind line"
      fi
      if [ -n "$h_tag" ]; then
        prev=$(highest_stable "$key" "$(core "$h_tag")") || die "cannot read lane ${key}'s stable tags"
        prev_r=$(newest_affecting "${prev#* }" "$h_commit" "$key") || die "cannot tell which of lane ${key}'s promotions up to ${h_tag} it published"
        if ! claims_proof "$key"; then
          repair_kind=$(kind_note "$h_commit" "$prev_r" "$key") || die "cannot find lane ${key}'s promoted dev build for its kind line"
        fi
      fi
    fi
    state=$(jq -c --arg k "$key" --arg lane "$(lane_dir "$key")" --arg h_tag "$h_tag" --arg h_commit "$h_commit" \
      --arg commit "$r" --argjson in_range "$in_range" --arg kind "$kind" --arg repair "$repair_kind" --arg repair_r "$prev_r" \
      '. + {($k): {lane: $lane, h_tag: $h_tag, h_commit: $h_commit, commit: $commit, version: "",
        in_range: $in_range, kind_note: $kind, repair_kind_note: $repair, repair_commit: $repair_r}}' <<<"$state")
    lanes=$(jq -c --arg k "$key" --arg lane "$(lane_dir "$key")" '. + [{key: $k, lane: $lane}]' <<<"$lanes")
    gha_say 'lane %s: highest stable %s, pending promotion %s, in range %s' "${key}" "${h_tag:-<none>}" "${r:-<none>}" "${in_range}"
  done <<<"$keys"
  out "state=${state}" "lanes=${lanes}" \
    "any=$(jq -r 'any(.[]; .commit != "")' <<<"$state")" \
    "in_range_any=$(jq -r 'any(.[]; .in_range)' <<<"$state")" \
    "root_in_range=$(jq -r '.["."].in_range // false' <<<"$state")" \
    "root_commit=$(jq -r '.["."].commit // ""' <<<"$state")" \
    "root_kind_note=$(jq -r '.["."].kind_note // ""' <<<"$state")"
}

# The root's kind line on stable, from the promotion pending found (STATE).
cmd_kind_note() {
  local kind head r
  head=$(git rev-parse HEAD) || die "cannot read HEAD for the root's kind line"
  r=$(jq -er 'if has(".") then .["."].commit else error end' <<<"${STATE:?}") \
    || die "STATE is not the pending step's state"
  kind=$(kind_note "$head" "$r" .) || die "cannot find the root's promoted dev build for its kind line"
  out "kind_note=${kind}"
}

# The root publishes every promotion past its stable tag, since an earlier one
# whose run failed may have changed a subpackage the newest did not.
root_promotions() { # <state> -> the root's in-range promotions past its stable tag, oldest first
  local row r h
  row=$(jq -r '.["."] // {} | select(.in_range) | [.commit, (.h_commit // "")] | @tsv' <<<"$1") || return 1
  [ -n "$row" ] || return 0
  IFS=$'\t' read -r r h <<<"$row"
  [ -z "$r" ] || reconciliations_in "$h" "$r"
}

# A pending promotion is a reason to publish its lane on its own: the commit
# that triggered this run may ship nothing (R's own run failed, then a docs-only
# S landed). Unions each in-range lane into the current publication sets.
cmd_publish() {
  local state="${STATE:?}" rc="${ROOT_CHANGED:-false}" subs="${SUBPACKAGES_TO_PUBLISH:-[]}" mods="${GO_MODULES_TO_RELEASE:-[]}"
  local key r c recs res rows
  [ "${CHANNEL:-}" = stable ] || die "publish describes a stable run's range, but this run is on the '${CHANNEL:-}' channel"
  rows=$(jq -r 'to_entries[] | select(.value.in_range) | [.key, .value.commit] | @tsv' <<<"$state") \
    || die "STATE is not the pending step's state"
  while IFS=$'\t' read -r key r; do
    [ -n "$key" ] || continue
    if [ "$key" = . ]; then
      recs=$(root_promotions "$state") || die "cannot list the root's promotions past its stable tag up to ${r}"
      while IFS= read -r c; do
        [ -n "$c" ] || continue
        res=$(sig_paths "$c^1" "$c") \
          || die "path significance of ${c}^1..${c} failed"
        if grep -qx 'root_changed=true' <<<"$res"; then
          rc=true
        fi
        subs=$(jq -c --argjson add "$(sed -n 's/^subpackages_to_publish=//p' <<<"$res")" \
          'reduce $add[] as $x (.; if any(.[]; . == $x) then . else . + [$x] end)' <<<"$subs")
      done <<<"$recs"
    else
      mods=$(jq -c --arg l "$key" 'if any(.[]; . == $l) then . else . + [$l] end' <<<"$mods")
    fi
    note "lane ${key}: this run publishes the pending promotion ${r}"
  done <<<"$rows"
  out "root_changed=${rc}" "subpackages_to_publish=${subs}" "go_modules_to_release=${mods}"
}

# A stable run publishes no nested lane HEAD holds back, whatever put it on the
# list (a changed path or a pending promotion): it would hand its consumers a
# pre-release they never chose. The lane publishes from the first stable run
# whose tree pins it only at stable versions.
cmd_hold() {
  local mods="${GO_MODULES_TO_RELEASE:-[]}" held kept l why
  [ "${CHANNEL:-}" = stable ] || die "hold narrows a stable run, but this run is on the '${CHANNEL:-}' channel"
  held=$(held_lanes_at HEAD) || die "cannot tell which lanes HEAD holds back"
  kept=$(jq -c --argjson held "$held" '[.[] | select(. as $l | $held | has($l) | not)]' <<<"$mods") \
    || die "GO_MODULES_TO_RELEASE '${mods}' is not a JSON array of lane dirs"
  while IFS=$'\t' read -r l why; do
    [ -n "$l" ] || continue
    note "lane ${l}: held back, because it pins a first-party dependency at a dev version (${why}). It publishes from the first stable run whose tree pins it only at stable versions."
  done < <(jq -r --argjson mods "$mods" 'to_entries[] | select(.key as $k | $mods | index($k)) | [.key, (.value | join("; "))] | @tsv' <<<"$held")
  out "go_modules_to_release=${kept}"
}

# Every lane the barrier plans, beside every lane this run may tag: the
# barrier leaves a held lane out of its plan, so its verdict comes first.
cmd_resolve_lanes() {
  local mods="${GO_MODULES_TO_RELEASE:-[]}" state="${STATE:-}" lanes
  [ -n "$state" ] || state='{}'
  lanes=$(jq -cn --argjson m "$mods" --argjson s "$state" \
    '$m + ($s | to_entries | map(select(.key != "." and .value.in_range) | .key)) | unique') \
    || die "GO_MODULES_TO_RELEASE '${mods}' must be a JSON array of lane dirs, and STATE a JSON object of lanes"
  out "resolve_lanes=${lanes}"
}

# go as a consumer of the lane runs it: GOWORK=off, since a go.work answers a
# sibling from its directory and hides a pin a consumer cannot resolve; in
# place, since a relative replace resolves only inside the checkout. This
# repository's modules go direct, from the checkout's tags only, so a tag made
# after the checkout is never read; the runner's privacy settings and the
# checksum database still apply, which catches a moved tag. git's file://
# transport walks any suffix, so every byte but newline (refused in a key)
# maps to itself: only the bare repository URL reaches the checkout.
resolve_go() { # <lane dir> <repo top> <module prefix> <go args...>
  local url="https://$3" n=1 i h c noproxy
  local cfg=("GIT_CONFIG_KEY_0=url.file://$2/.git.insteadOf" "GIT_CONFIG_VALUE_0=$url")
  for i in {1..255}; do
    [ "$i" != 10 ] || continue
    printf -v h %02x "$i"
    printf -v c '%b' "\\x$h"
    cfg+=("GIT_CONFIG_KEY_$n=url.$url$c.insteadOf" "GIT_CONFIG_VALUE_$n=$url$c")
    n=$((n + 1))
  done
  noproxy=$(cd "$1" && env GOWORK=off GOFLAGS= GOTOOLCHAIN=auto go env GONOPROXY) || return
  (cd "$1" && env GOWORK=off GOFLAGS=-mod=readonly GOTOOLCHAIN=auto GONOPROXY="${noproxy:+$noproxy,}$3" GIT_TERMINAL_PROMPT=0 \
    GIT_CONFIG_COUNT="$n" "${cfg[@]}" go "${@:4}")
}
resolve_own() { # <module prefix> -> the ERE of a go line naming one of this repository's modules at a version
  printf '^go: %s(/[^@ ]*)?@[^ :]+: ' "${1//./\\.}"
}
# A hold needs every line go printed to be one its code explains, so an
# outage's line beside a recognised one fails the leg. go prints a missing
# go.sum line beside a failed fetch of the same version, so that line goes
# with the fetch's code. A missing or mis-cut tag is read only off this
# repository's modules, which come from the checkout's own git. Compile errors
# are read only from the build, under their package's header, and only of the
# kinds a sibling's changed API gives.
resolve_class() { # <go log> <module prefix> <code for a compile error, '' when none can occur> -> code, the lines it quotes, the pins they name
  local own ce
  own=$(resolve_own "$2")
  # The messages go's type checker (src/cmd/compile/internal/types2) gives a
  # use that a changed exported API no longer fits. Those only the lane's own
  # code can cause (a syntax error, an unused variable, a missing return) are
  # left out, since no pin explains them.
  ce='undefined: |.+ undefined \(|cannot use |cannot convert |assignment mismatch: |invalid (operation|argument|append|copy): '
  ce+='|(not enough|too many) (arguments in call to |return values|type arguments for type )|got [0-9]+ type arguments but want [0-9]+$'
  ce+='|(missing argument|too many arguments) in conversion to |in call to .+, |.+ does not satisfy |multiple-value .+ in single-value context$'
  ce+='|.+ (is not a type|used as type|is not an expression|used as value( or type)?)$|too (few|many) values in struct literal of type '
  ce+='|unknown field [^ ]+ in struct literal of type |(cannot refer to|implicit assignment to) unexported field |[^ ]+ is not a field$'
  ce+='|invalid composite literal |invalid map key type |ambiguous selector |cannot assign to |use of package [^ ]+ not in selector$'
  ce+='|cannot call pointer method |invalid method expression |cannot range over |range over .+ permits |cannot (index|slice) '
  ce+='|non-boolean condition in |impossible type (assertion|switch case): |duplicate case |.+ (truncated to|overflows) [^ ]+$'
  ce+='|[^ ]+ already declared through dot-import of |"[^"]+" imported (as [^ ]+ )?and not used$'
  ce+='|.+ requires go[0-9.]+ or later \(-lang was set to go[0-9.]+; check go\.mod\)$|too many errors$'
  BUILD=$3 \
    VM="${own}(invalid version: |reading [^ ]+ at revision [^ ]+: )unknown revision [^ :]+\$" \
    TP="${own}invalid version: ([^ ]+ has (non-\\.\\.\\./v[0-9]+|post-v[0-9]+|malformed) module path \"[^\"]*\"( \\(and \\.\\.\\./v[0-9]+/go\\.mod does not exist\\))?|missing [^ ]*go\\.mod( and \\.\\.\\./v[0-9]+/go\\.mod)?) at revision [^ ]+\$" \
    PG="${own}parsing go\\.mod:\$" PGC=$'^\n\tmodule declares its path as: [^ \t\n]+\n\t        but was required as: [^ \t\n]+$' \
    MS='^go: [^ @]+@[^ :]+: missing go\.sum entry for go\.mod file; to add it:$' \
    CE=$'^[^ \t]+\\.go:[0-9]+:[0-9]+: ('"$ce)" \
    CEC=$'^(\n\t(\t?(have|want) [^\n]*|[^\n]* (does not implement|cannot have dynamic type) [^\n]*|[^ \t\n]+\\.go:[0-9]+:[0-9]+: (previous case|other declaration of [^\n]+)))+$' \
    SB=$'^[^ \t]+\\.go:[0-9]+:[0-9]+: missing go\\.sum entry (for module providing package [^ ]+( \\(imported by [^ )]+\\))?|needed to verify package [^ ]+( \\(imported by [^ )]+\\))? is provided by exactly one module)(; to add:)?$' \
    SBC=$'^\n\t(go get( -t)? |go mod download )[^\t\n]+$' \
    RM=$'^[^ \t]+\\.go:[0-9]+:[0-9]+: cannot find module providing package [^ :]+: import lookup disabled by -mod=readonly$' \
    awk '
    function text(i, s) { s = h[i] c[i]; gsub(/[ \t\n]+/, " ", s); return s }
    function at(i, s) { s = h[i]; sub(/^go: /, "", s); sub(/: .*/, "", s); return s }
    /^go: (downloading|finding) / { cur = 0; next }
    /^\t/ && cur { c[cur] = c[cur] "\n" $0; k[cur]++; next }
    { cur = ++n; h[n] = $0; c[n] = ""; k[n] = 0 }
    END {
      E["vm"] = "resolve.version-missing"; E["tp"] = "resolve.tag-path-mismatch"; E["si"] = "resolve.sum-incomplete"
      E["rm"] = "resolve.require-missing"; E["ce"] = ENVIRON["BUILD"]
      for (i = 1; i <= n; i++) {
        m = at(i); sub(/@.*/, "", m)
        if (k[i] == 0 && h[i] ~ ENVIRON["VM"]) t[i] = "vm"
        else if ((k[i] == 0 && h[i] ~ ENVIRON["TP"]) || (k[i] == 2 && h[i] ~ ENVIRON["PG"] && c[i] ~ ENVIRON["PGC"])) t[i] = "tp"
        else if (k[i] == 1 && h[i] ~ ENVIRON["MS"] && c[i] == "\n\tgo mod download " m) t[i] = "ms"
        else if (ENVIRON["BUILD"] == "") t[i] = "bad"
        else if (k[i] == 0 && h[i] ~ /^# [^ ]+$/) t[i] = "hdr"
        else if (h[i] ~ ENVIRON["CE"] && (k[i] == 0 || c[i] ~ ENVIRON["CEC"])) t[i] = "ce"
        else if (k[i] == 0 && h[i] ~ ENVIRON["RM"]) t[i] = "rm"
        else if ((k[i] == 0 || (k[i] == 1 && c[i] ~ ENVIRON["SBC"])) && h[i] ~ ENVIRON["SB"]) t[i] = "si"
        else t[i] = "bad"
        if (t[i] == "vm" || t[i] == "tp") fetch[at(i)] = 1
      }
      for (i = 1; i <= n; i++) {
        if (t[i] == "hdr") { blk = 1; if (t[i + 1] != "ce") t[i] = "bad" }
        else if (t[i] == "ce") { if (!blk) t[i] = "bad" }
        else blk = 0
        if (t[i] == "ms") t[i] = (at(i) in fetch) ? "paired" : "si"
        if (t[i] == "bad") { if (!bad) bad = i }
        else if (t[i] in E && !(t[i] in seen)) { seen[t[i]] = 1; cls = t[i]; ncls++ }
      }
      if (bad || ncls != 1) {
        q = bad ? bad : 1
        if (t[q] == "bad" && h[q] ~ /^# [^ ]+$/ && q < n) q++
        print "resolve.unclassified"; print text(q); print ""; exit
      }
      for (i = 1; i <= n; i++) if (t[i] == cls) {
        q = q (q == "" ? "" : "; ") text(i)
        if (h[i] ~ /^go: / && !(at(i) in named)) { named[at(i)] = 1; p = p (p == "" ? "" : ", ") at(i) }
      }
      print E[cls]; print q; print p
    }' "$1"
}
# go stops at a missing go.sum entry before it reads the go.mod the entry
# covers, so a tag cut from another module path reads as untidy. mod download
# with a version reads that go.mod, and run outside any module it writes no
# go.mod or go.sum.
resolve_declared() { # <lane dir> <repo top> <module prefix> <go log> -> "<pin> <path its go.mod declares>" for the first pin that differs, nothing when none does; fails when a go.mod cannot be read
  local away pin json gomod path rc=0
  away=$(mktemp -d) || return 1
  while read -r pin; do
    json=
    if ! json=$(resolve_go "$away" "$2" "$3" mod download -json "$pin" 2>"$away.err") \
      || ! gomod=$(jq -er '.GoMod | strings' <<<"$json") \
      || ! json=$(resolve_go "$away" "$2" "$3" mod edit -json "$gomod" 2>"$away.err") \
      || ! path=$(jq -er '.Module.Path | strings' <<<"$json"); then
      { cat "$away.err" && printf '%s\n' "$json"; } | gha_say_lines >&2
      printf '%s\n' "$pin"
      rc=1
      break
    fi
    if [ "$path" != "${pin%@*}" ]; then
      printf '%s %s\n' "$pin" "$path"
      break
    fi
  done < <(grep -E "$(resolve_own "$3")missing go\.sum entry" "$4" | sed -E 's/^go: ([^ :]+): .*/\1/' | sort -u)
  return "$rc"
}
# A require-missing hold's remedy differs for a sibling module not required
# yet, a package added after the required version, and a package this commit
# does not have, so the nearest go.mod above the package names its module.
resolve_provider() { # <repo top> <module prefix> <package> -> "<module path> present|absent", or " absent" when no module holds it; fails when a go.mod cannot be read
  local rel=${3#"$2"} d mod pkgdir files
  rel=${rel#/} d=$rel
  while :; do
    if [ -f "$1/${d:+$d/}go.mod" ]; then
      mod=$(resolve_go "$1" "$1" "$2" mod edit -json "${d:+$d/}go.mod" | jq -er '.Module.Path | strings') || return 1
      if [ "$3" = "$mod" ] || [ "${3#"$mod"/}" != "$3" ]; then
        pkgdir=${3#"$mod"} pkgdir=${pkgdir#/}
        pkgdir=$d${d:+${pkgdir:+/}}$pkgdir
        files=$(git -C "$1" ls-files --full-name -- "${pkgdir:-.}") || return 1
        awk -v p="${pkgdir:+$pkgdir/}" 'index($0, p) == 1 && substr($0, length(p) + 1) ~ /^[^\/]+\.go$/ && $0 !~ /_test\.go$/ { f = 1 }
          END { exit !f }' <<<"$files" && echo "$mod present" || echo "$mod absent"
        return 0
      fi
    fi
    [ -n "$d" ] || break
    case $d in */*) d=${d%/*} ;; *) d= ;; esac
  done
  echo " absent"
}
# A consumer builds the module zip go cuts from the tag, which drops a link
# and refuses a name that collides by case, so a lane can build in place and
# not from its tag. GO_ZIP_CHECK (scripts/go-zip-check) applies go's rules.
resolve_zip() { # <lane dir> <scratch file> -> "<path>: <reason>" per committed file the module zip refuses or leaves out; fails when the files cannot be read, its stderr in <scratch file>
  local list rc=0
  list=$(mktemp)
  git -C "$1" ls-files -z >"$list" 2>"$2" || return 1
  (cd "$1" && "$GO_ZIP_CHECK" <"$list" 2>"$2") || rc=$?
  [ "$rc" = 0 ] || [ "$rc" = 1 ]
}
# The builds besides the host's that ci's own checks give a lane: each OS
# GO_OS_FILES (scripts/go-os-files, the matcher go-os-ci.yaml's runners come
# from) names for a lane file, at both GOARCHes it weighs and without cgo, as
# go-os-ci.yaml's cross-vet builds; then the noui tag and the lane's
# .go-test-tags, the tags go-ci.yaml builds it with. The walk keeps the files
# the lane's go build reads, as ci.yaml's go_os_inputs does for a CI module.
resolve_builds() { # <lane dir> -> "<GOOS>/<GOARCH>" or "-tags <tags>" per build, one per line; fails when the matcher or .go-test-tags cannot be read
  local oses tags
  oses=$(git ls-files -z -- "$1/*.go" "$1/*/go.mod" | LANE=$1 awk '
    BEGIN { RS = "\0"; l = ENVIRON["LANE"] "/" }
    { rel = substr($0, length(l) + 1) }
    ("/" rel) ~ /\/[_.]/ || rel ~ /(^|\/)(node_modules|vendor|testdata)\// { next }
    rel ~ /\/go\.mod$/ { bound[substr(rel, 1, length(rel) - 7)] = 1; next }
    rel !~ /_test\.go$/ { file[++nf] = rel }
    END {
      for (i = 1; i <= nf; i++) {
        d = file[i]
        while (index(d, "/")) { sub(/\/[^\/]*$/, "", d); if (d in bound) break }
        if (!(d in bound)) printf "%s\t%s%s\n", ENVIRON["LANE"], l, file[i]
      }
    }' | "$GO_OS_FILES" | cut -f1) || return 1
  awk 'NF && !seen[$0]++ { print $0 "/amd64"; print $0 "/arm64" }' <<<"$oses"
  echo "-tags noui"
  [ -f "$1/.go-test-tags" ] || return 0
  tags=$(grep -v '^[[:space:]]*$' "$1/.go-test-tags" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//') || true
  if ! grep -Eqx '[A-Za-z0-9_.]+(,[A-Za-z0-9_.]+)*' <<<"$tags" || [ "$(wc -l <<<"$tags")" -ne 1 ]; then
    echo "${1}/.go-test-tags holds no one line of comma-separated Go build tags, which go-ci.yaml requires" >&2
    return 1
  fi
  [ "$tags" = noui ] || echo "-tags ${tags}"
}
# A lane that does not resolve is held back: this run does not tag it, and
# its siblings publish. A go failure the check cannot classify fails the leg.
cmd_resolve() { # <lane dir> <owner/repo>
  local dir=$1 prefix="github.com/$2" top log json code pkg directives cls rc=0 compile='' declared='' first='' pin=''
  local zipped='' builds b label='' provider='' required=''
  top=$(git rev-parse --show-toplevel) || die "lane ${dir}: not inside a git checkout"
  [ -x "${GO_OS_FILES:-}" ] || die "the go-os file matcher '${GO_OS_FILES:-}' was not built"
  [ -x "${GO_ZIP_CHECK:-}" ] || die "the module zip checker '${GO_ZIP_CHECK:-}' was not built"
  log=$(mktemp)
  # go applies replace and exclude only in the main module, so with either
  # this build judges code a consumer never builds.
  if ! json=$(resolve_go "$dir" "$top" "$prefix" mod edit -json 2>"$log") \
    || ! directives=$(jq -er 'def at: if .Version then "\(.Path) \(.Version)" else .Path end;
      if (.Module.Path | type) != "string" then error("no module path") else . end
      | [((.Replace // [])[] | "replace \(.Old | at) => \(.New | at)"), ((.Exclude // [])[] | "exclude \(. | at)")] | join("; ")' <<<"$json" 2>>"$log"); then
    gha_say_lines <"$log" >&2
    die "[resolve.unclassified] lane ${dir}: go mod edit -json gave no go.mod this check can read, so whether the lane resolves is unknown. It is neither tagged nor held: rerun the job once the cause is fixed."
  fi
  if [ -z "$directives" ]; then
    zipped=$(resolve_zip "$dir" "$log") || {
      gha_say_lines <"$log" >&2
      die "[resolve.unclassified] lane ${dir}: the module zip check could not read its committed files, so whether the lane resolves is unknown. It is neither tagged nor held: rerun the job once the cause is fixed."
    }
  fi
  if [ -n "$directives" ]; then
    code=resolve.local-directive
  elif [ -n "$zipped" ]; then
    code=resolve.zip-invalid first=$(paste -sd';' <<<"$zipped" | sed 's/;/; /g')
  else
    builds=$(resolve_builds "$dir" 2>"$log") || {
      gha_say_lines <"$log" >&2
      die "[resolve.unclassified] lane ${dir}: ci's go-os matcher or the lane's .go-test-tags gave no list of builds this check can read, so whether the lane resolves is unknown. It is neither tagged nor held: rerun the job once the cause is fixed."
    }
    resolve_go "$dir" "$top" "$prefix" list -m all >"$log" 2>&1 || rc=$?
    if [ "$rc" = 0 ]; then resolve_go "$dir" "$top" "$prefix" mod download >"$log" 2>&1 || rc=$?; fi
    if [ "$rc" = 0 ]; then
      compile=resolve.code-mismatch
      # -o /dev/null: a lane that is one main package would get its binary
      # written into the checkout.
      resolve_go "$dir" "$top" "$prefix" build -o /dev/null ./... >"$log" 2>&1 || rc=$?
    fi
    while [ "$rc" = 0 ] && IFS= read -r b; do
      [ -n "$b" ] || continue
      if [ "${b#-tags }" != "$b" ]; then
        label="with ${b}"
        resolve_go "$dir" "$top" "$prefix" build -tags "${b#-tags }" -o /dev/null ./... >"$log" 2>&1 || rc=$?
      else
        label="for ${b} with CGO_ENABLED=0"
        GOOS=${b%/*} GOARCH=${b#*/} CGO_ENABLED=0 resolve_go "$dir" "$top" "$prefix" build -o /dev/null ./... >"$log" 2>&1 || rc=$?
      fi
      [ "$rc" != 0 ] || gha_say 'lane %s: its packages also build %s' "${dir}" "${label}"
    done <<<"$builds"
    if [ "$rc" = 0 ]; then
      gha_say 'lane %s: its module graph resolves and its packages build at this commit with GOWORK=off' "${dir}"
      out "held=false" "code="
      return 0
    fi
    mapfile -t cls < <(resolve_class "$log" "$prefix" "$compile")
    code=${cls[0]:-resolve.unclassified} first=${cls[1]:-} pin=${cls[2]:-}
    # A status above 128 is a signal's: the log go left is cut short.
    if [ "$rc" -gt 128 ]; then
      code=resolve.unclassified first="go exited with status ${rc}, stopped by a signal"
    elif [ -z "$first" ]; then
      first="go exited with status ${rc} and printed nothing"
    fi
    [ -z "$label" ] || first="built ${label}: ${first}"
  fi
  gha_say_lines <"$log" >&2
  if [ "$code" = resolve.sum-incomplete ]; then
    declared=$(resolve_declared "$dir" "$top" "$prefix" "$log") \
      || die "[resolve.unclassified] lane ${dir}: go cannot read the go.mod of its pin ${declared}, so whether the lane resolves is unknown. It is neither tagged nor held: rerun the job once the cause is fixed."
  fi
  if [ -n "$declared" ]; then
    code=resolve.tag-path-mismatch pin=${declared%% *}
    first="go mod download ${pin}: its go.mod declares module ${declared#* }"
  fi
  pkg=$(sed -nE 's/.*cannot find module providing package ([^ :]+).*/\1/p' <<<"${first%%; *}")
  case "$code" in
    resolve.local-directive)
      gha_annotate warning "[%s] lane %s: held back, because its go.mod carries %s. go applies replace and exclude only to the module it builds, and a consumer ignores them, so this lane would publish code its consumers do not build. Drop them from %s/go.mod: this lane publishes from that change." \
        "${code}" "${dir}" "${directives}" "${dir}"
      ;;
    resolve.zip-invalid)
      gha_annotate warning "[%s] lane %s: held back, because the module zip go cuts from its tag would refuse or leave out committed files (%s). A consumer builds that zip, not this checkout, so it would not get the code this check builds. Rename the files whose names collide or break go's rules, and commit each file a link points to in place of the link: this lane publishes from that change." \
        "${code}" "${dir}" "${first}"
      ;;
    resolve.version-missing)
      gha_annotate warning "[%s] lane %s: held back, because its go.mod pins %s, a version no tag publishes yet (%s). That is a sibling's untagged version or path raise (/vN to /vN+1), whose go.sum entry cannot be written until its tag exists. Such a pin is never written in the commit that changes the sibling: this lane publishes from the first later change that pins the tagged version." \
        "${code}" "${dir}" "${pin}" "${first}"
      ;;
    resolve.tag-path-mismatch)
      gha_annotate warning "[%s] lane %s: held back, because its go.mod pins %s, a tag that exists but was cut from another module path (%s). A published version cannot change: the sibling retracts it and publishes a version cut from the path this lane imports, and this lane publishes from the first later change that pins that version." \
        "${code}" "${dir}" "${pin}" "${first}"
      ;;
    resolve.sum-incomplete)
      gha_annotate warning "[%s] lane %s: held back, because its go.sum lacks an entry for a version its go.mod pins (%s). Run go mod tidy in %s with GOWORK=off and commit go.sum: this lane publishes from that change." \
        "${code}" "${dir}" "${first}" "${dir}"
      ;;
    resolve.require-missing)
      if [ "$pkg" = "$prefix" ] || [ "${pkg#"$prefix"/}" != "$pkg" ]; then
        provider=$(resolve_provider "$top" "$prefix" "$pkg") \
          || die "[resolve.unclassified] lane ${dir}: the go.mod of the module holding ${pkg} cannot be read, so whether the lane resolves is unknown. It is neither tagged nor held: rerun the job once the cause is fixed."
        required=$(jq -r --arg m "${provider% *}" '[(.Require // [])[] | select(.Path == $m) | .Version][0] // ""' <<<"$json")
      fi
      if [ "${provider#* }" = absent ]; then
        gha_annotate warning "[%s] lane %s: held back, because it imports %s, a package this repository does not have at this commit (%s). It was removed or renamed, or the import is mistyped: fix the import in %s, and this lane publishes from that change." \
          "${code}" "${dir}" "${pkg}" "${first}" "${dir}"
      elif [ -n "$required" ]; then
        gha_annotate warning "[%s] lane %s: held back, because it imports %s, which %s@%s, the version its go.mod requires, does not provide (%s). This commit's %s has it, so the sibling added it after that version, and it is not tagged yet. Never repin in the commit that adds it: once the sibling's tag exists, a later change repins, and this lane publishes from it." \
          "${code}" "${dir}" "${pkg}" "${provider% *}" "${required}" "${first}" "${provider% *}"
      elif [ -n "$provider" ]; then
        gha_annotate warning "[%s] lane %s: held back, because it imports %s, which no module its go.mod requires provides (%s). That is a sibling's path raise (/vN to /vN+1) or a sibling module, whose require may name only a tagged version, so it is never written in the commit that changes the sibling: once the sibling's tag exists, a later change adds the require, and this lane publishes from it." \
          "${code}" "${dir}" "${pkg}" "${first}"
      else
        gha_annotate warning "[%s] lane %s: held back, because it imports %s, which no module its go.mod requires provides (%s). Run go mod tidy in %s with GOWORK=off and commit go.mod and go.sum: this lane publishes from that change." \
          "${code}" "${dir}" "${pkg}" "${first}" "${dir}"
      fi
      ;;
    resolve.code-mismatch)
      gha_annotate warning "[%s] lane %s: held back, because it does not build against the versions its go.mod pins (%s). go reports two causes alike, and their remedies are opposite, so read the sibling's history for what the error names. If a sibling removed or changed it inside the same module path, port this lane in the same commit as that change. If this lane was ported to a sibling's untagged change, such as a path raise (/vN to /vN+1) or a version not tagged yet, do not repin it in that commit: the repin comes in a later change, once the sibling's tag exists, and this lane publishes from it." \
        "${code}" "${dir}" "${first}"
      ;;
    *)
      die "[${code}] lane ${dir}: go failed in a way this check cannot read (${first}), so whether the lane resolves is unknown. It is neither tagged nor held: rerun the job once the cause is fixed."
      ;;
  esac
  out "held=true" "code=${code}"
}

# A lane is tagged, and its half published, only on an explicit verdict that
# it resolves at the commit at hand: a missing or unreadable one is no answer.
cmd_verdict() { # <lane> <verdict file> <commit>; BARRIER_HELD: the barrier's {lane: code}
  local lane=$1 f=$2 commit=$3 barrier="${BARRIER_HELD:-}" v held code by
  [ -n "$barrier" ] || barrier='{}'
  [ -f "$f" ] || die "lane ${lane}: no resolve verdict for ${commit}, so it is neither tagged nor published. Rerun the run's failed jobs."
  v=$(jq -er --arg l "$lane" --arg c "$commit" 'if type == "object" and .lane == $l and .commit == $c
    and (.held | type) == "boolean" and (.code | type) == "string" then "\(.held) \(.code)" else error("no verdict") end' "$f") \
    || die "lane ${lane}: ${f} is no resolve verdict of this lane at ${commit}, so it is neither tagged nor published"
  held=${v%% *} code=${v#* }
  by=$(jq -r --arg l "$lane" 'if type == "object" then .[$l] // "" | strings else error("no object") end' <<<"$barrier") \
    || die "BARRIER_HELD '${barrier}' is not a JSON object of lanes"
  if [ "$held" = true ]; then
    note "lane ${lane}: held back at this commit [${code}], so it is neither tagged nor its half published"
  elif [ -n "$by" ]; then
    held=true code=$by
    note "lane ${lane}: held back by the barrier [${code}], so it is neither tagged nor its half published"
  fi
  out "held=${held}" "code=${code}"
}

# A dev build is numbered as the next promotion, so a build of a library lane
# that ships its highest stable tag's code would rank above that stable and move
# every consumer's dev pin onto a pre-release holding nothing new. Such a lane
# is dropped from a dev run: a go or ts root with the TS subpackages sharing its
# version, and every nested Go lane. A lane with a dev tag already above its
# stable keeps building: consumers sit on that tag, and only a newer dev build
# carries the stable's code past it. An image root keeps its build, which a
# promotion re-tags.
cmd_ahead() {
  local rc="${ROOT_CHANGED:-false}" subs="${SUBPACKAGES_TO_PUBLISH:-[]}" mods="${GO_MODULES_TO_RELEASE:-[]}"
  local kept='[]' l s h c name _c res devs lanes mods_past
  [ "${CHANNEL:-}" = dev ] || die "ahead narrows a dev run, but this run is on the '${CHANNEL:-}' channel"
  ships_past_stable() { # <key> -> 1 only when the lane has a stable tag, no dev tag above it, and HEAD ships its code
    s=$(highest_stable "$1") || die "cannot read lane ${1}'s stable tags"
    read -r h c <<<"$s"
    [ -n "$h" ] || return 0
    devs=$(tags_of "$(dev_re "$1")") || die "cannot read lane ${1}'s dev tags"
    while read -r name _c; do
      if [ -n "$name" ] && gt "$(core "$name")" "$(core "$h")"; then
        return 0
      fi
    done <<<"$devs"
    res=$(sig_paths "$c" HEAD) \
      || die "path significance of ${h}..HEAD failed"
    if [ "$1" = . ]; then
      grep -qx 'root_changed=true' <<<"$res" && return 0
      [ "$(sed -n 's/^subpackages_to_publish=//p' <<<"$res")" = '[]' ] || return 0
    else
      mods_past=$(sed -n 's/^go_modules_to_release=//p' <<<"$res")
      in_list "go_modules_to_release of ${h}..HEAD" "$1" "$mods_past" && return 0
    fi
    note "lane ${1}: HEAD ships the code of ${h}, so this run cuts no dev build of it"
    return 1
  }
  if { [ "$rc" = true ] || [ "$subs" != '[]' ]; } && { [ "${REPO_TYPE:-}" = go ] || [ "${REPO_TYPE:-}" = ts ]; } \
    && ! ships_past_stable .; then
    rc=false subs='[]'
  fi
  lanes=$(jq -r '.[]' <<<"$mods") || die "GO_MODULES_TO_RELEASE '${mods}' is not a JSON array of lane dirs"
  while IFS= read -r l; do
    [ -n "$l" ] || continue
    ships_past_stable "$l" || continue
    kept=$(jq -c --arg v "$l" '. + [$v]' <<<"$kept")
  done <<<"$lanes"
  out "root_changed=${rc}" "subpackages_to_publish=${subs}" "go_modules_to_release=${kept}"
}

cmd_number() {
  local state="${STATE:?}" key r v res rows
  : "${CLIFF_SCRIPT:?}"
  rows=$(jq -r 'to_entries[] | select(.value.commit != "") | [.key, .value.commit] | @tsv' <<<"$state") \
    || die "STATE is not the pending step's state"
  while IFS=$'\t' read -r key r; do
    [ -n "$key" ] || continue
    if [ "$key" = . ]; then
      res=$(LANE="" bash "$CLIFF_SCRIPT" pending-version "$r") \
        || die "could not number the pending promotion ${r}: ${res}"
    else
      res=$(LANE="" bash "$CLIFF_SCRIPT" pending-version "$r" "$key") \
        || die "could not number the pending promotion ${r} of lane ${key}: ${res}"
    fi
    v=$(tail -n1 <<<"$res")
    [[ $v =~ $(stable_re "$key") ]] || die "pending-version of ${r} answered '${v}', not a stable version of lane ${key}"
    state=$(jq -c --arg k "$key" --arg v "$v" '.[$k].version = $v' <<<"$state")
    gha_say 'lane %s: the promotion %s publishes %s' "${key}" "${r}" "${v}"
  done <<<"$rows"
  out "state=${state}" "root_version=$(jq -r '.["."].version // ""' <<<"$state")"
}

lane_anchor() { # <key> -> the commit of the lane's channel tag nearest HEAD (stable, or either on dev), or nothing; fails with tags_of or a walk of HEAD
  local -A at=()
  local name c tags revs
  tags=$(tags_of "$(stable_re "$1")") || return 1
  if [ "${CHANNEL:-}" = dev ]; then
    tags+=$'\n'$(tags_of "$(dev_re "$1")") || return 1
  fi
  while read -r name c; do
    [ -z "$name" ] || at[$c]=1
  done <<<"$tags"
  [ "${#at[@]}" -gt 0 ] || return 0
  revs=$(git rev-list --topo-order HEAD) || return 1
  while IFS= read -r c; do
    if [ -n "${at[$c]:-}" ]; then
      printf '%s' "$c"
      return 0
    fi
  done <<<"$revs"
}
# A lane's TS half ships what a root subpackage would: path-significance.sh's
# exclusions and published-manifest rule decide, over the range and, with
# promotions, each promotion's own diff in it, as published_subpackages counts.
half_changed() { # <lane> <from commit or ''> <to> [promotions] -> 0 when the half at <lane>/web changed; dies when it cannot tell
  local from=$2 f t res subs recs c ranges
  [ -n "$from" ] || from=$(git hash-object -t tree /dev/null)
  ranges="$from $3"
  if [ "${4:-}" = promotions ]; then
    recs=$(reconciliations_in "$2" "$3") || die "cannot list the promotions of ${2:-the root}..${3}"
    while IFS= read -r c; do
      [ -z "$c" ] || ranges+=$'\n'"${c}^1 ${c}"
    done <<<"$recs"
  fi
  while read -r f t; do
    res=$(MODE=paths FROM="$f" TO="$t" REPO_TYPE=none SUBPACKAGES_JSON="$(jq -cn --arg d "$1/web" '[$d]')" GO_LANES_JSON="$(jq -cn --arg d "$1" '[$d]')" \
      bash "$TOOLS/path-significance.sh") || die "path significance of ${f}..${t} failed"
    subs=$(sed -n 's/^subpackages_to_publish=//p' <<<"$res")
    if in_list "subpackages_to_publish of ${f}..${t}" "$1/web" "$subs"; then
      return 0
    fi
  done <<<"$ranges"
  return 1
}
cmd_halves() {
  local mods="${GO_MODULES_TO_RELEASE:-[]}" halves="${GO_HALVES_JSON:-[]}" pub='[]' l a lanes with=""
  case "${CHANNEL:-}" in dev) ;; stable) with=promotions ;; *) die "CHANNEL must be dev or stable, got '${CHANNEL:-}'" ;; esac
  lanes=$(jq -r --argjson h "$halves" '.[] | select(. as $l | any($h[]; . == $l))' <<<"$mods") \
    || die "GO_MODULES_TO_RELEASE '${mods}' and GO_HALVES_JSON '${halves}' must be JSON arrays of lane dirs"
  while IFS= read -r l; do
    [ -n "$l" ] || continue
    a=$(lane_anchor "$l") || die "cannot read lane ${l}'s tags or the history of HEAD"
    if half_changed "$l" "$a" HEAD "$with"; then
      pub=$(jq -c --arg v "$l" '. + [$v]' <<<"$pub")
      gha_say "lane %s: %s/web changed since %s, so it publishes at the lane's version" "${l}" "${l}" "${a:-its first commit}"
    else
      gha_say 'lane %s: %s/web is unchanged since %s' "${l}" "${l}" "${a:-its first commit}"
    fi
  done <<<"$lanes"
  out "halves_to_publish=${pub}"
}

subpackages_at() { # <commit> -> JSON array of the first-level dirs carrying a jsr.json at <commit>
  local d
  git ls-tree -d --name-only "$1" | while IFS= read -r d; do
    if has_path "$1" "$d/jsr.json"; then printf '%s\n' "$d"; fi
  done | jq -Rsc 'split("\n") | map(select(. != ""))'
}
# TS subpackages share the root version and publish after the root tag, so a
# root release is complete only once each subpackage its range changed is
# published too: the range from the root tag below it, every subpackage when
# there is none, plus each promotion's own diff, as detect's publish step adds.
published_subpackages() { # <root tag> <commit> -> JSON array of subpackage dirs
  local all prev subs from to res add recs c ranges
  all=$(subpackages_at "$2") || return 1
  if [ "$all" = '[]' ]; then
    echo '[]'
    return 0
  fi
  prev=$(highest_stable . "$(core "$1")") || return 1
  prev=${prev#* }
  if [ -z "$prev" ]; then
    echo "$all"
    return 0
  fi
  recs=$(reconciliations_in "$prev" "$2") || return 1
  ranges="$prev $2"
  while IFS= read -r c; do
    [ -z "$c" ] || ranges+=$'\n'"${c}^1 ${c}"
  done <<<"$recs"
  subs='[]'
  while read -r from to; do
    res=$(MODE=paths FROM="$from" TO="$to" SUBPACKAGES_JSON="$all" GO_LANES_JSON='[]' bash "$TOOLS/path-significance.sh") || return 1
    add=$(sed -n 's/^subpackages_to_publish=//p' <<<"$res")
    subs=$(jq -c --argjson add "$add" 'reduce $add[] as $x (.; if any(.[]; . == $x) then . else . + [$x] end)' <<<"$subs")
  done <<<"$ranges"
  printf '%s\n' "$subs"
}

success_contexts() { # <repo> <commit> -> the context of each success status of the commit, every page read
  python3 "$TOOLS/ghrest.py" walk "repos/${1}/commits/${2}/statuses" | jq -r 'select(.state == "success") | .context'
}

cmd_receipts() {
  local state="${STATE:?}" repo="${GITHUB_REPOSITORY:?}" repairs='[]' key tag commit kind contexts site subs shas floor rows prev repair_r
  rows=$(jq -r 'to_entries[] | select(.value.h_tag != "") | [.key, .value.h_tag, .value.h_commit, .value.repair_kind_note] | @tsv' <<<"$state") \
    || die "STATE is not the pending step's state"
  while IFS=$'\t' read -r key tag commit kind; do
    [ -n "$key" ] || continue
    # cmd_claims found no Release: the claim's writes may not have run, which
    # only a run at its commit can redo.
    if [ "$key" = . ] && [[ " ${UNPROVEN:-} " == *" ${tag} "* ]]; then
      if [ "$commit" = "$(git rev-parse HEAD)" ]; then
        gha_say 'lane .: %s is claimed here with no Release, so this run publishes it' "${tag}"
        continue
      fi
      die "${tag} is claimed at ${commit} with no Release, so its release run did not finish publishing it, and no repair can. Re-run all jobs of the release run of ${commit}, which publishes ${tag}, then rerun this run."
    fi
    if ! contexts=$(success_contexts "$repo" "$commit"); then
      die "could not read the statuses of ${commit}, the commit of ${tag}, so its completion is not guessed"
    fi
    if grep -qxF "${COMPLETION_PREFIX}${tag}" <<<"$contexts"; then
      gha_say 'lane %s: %s carries its completion receipt' "${key}" "${tag}"
      continue
    fi
    subs='[]'
    if [ "$key" = . ]; then
      site=${REPO_TYPE:?}
      subs=$(published_subpackages "$tag" "$commit") || die "could not tell which subpackages ${tag} publishes"
    else
      site=lane
      if has_path "$commit" "$key/web/jsr.json"; then
        prev=$(highest_stable "$key" "$(core "$tag")") || die "cannot read lane ${key}'s stable tags"
        if half_changed "$key" "${prev#* }" "$commit" promotions; then
          subs=$(jq -cn --arg d "$key/web" '[$d]')
        fi
      fi
    fi
    if claims_proof "$key"; then
      repair_r=$(jq -r '.["."].repair_commit // ""' <<<"$state")
      kind=$(kind_note "$commit" "$repair_r" .) || die "cannot find the root's promoted dev build for ${tag}'s kind line"
    fi
    note "lane ${key}: ${tag} has no completion receipt, so this run repairs it at ${commit} first"
    repairs=$(jq -c --arg k "$key" --arg lane "$(lane_dir "$key")" --arg tag "$tag" --arg commit "$commit" \
      --arg site "$site" --arg kind "$kind" --arg subs "$subs" \
      '. + [{key: $k, lane: $lane, tag: $tag, commit: $commit, site: $site, kind_note: $kind, subpackages: $subs}]' <<<"$repairs")
  done <<<"$rows"
  floor=$(notes_floor "$state" "$repairs") || die "could not date the notes ranges of this run"
  if ! shas=$(security_shas "$floor"); then
    die "could not list the merged security pull requests of ${repo}"
  fi
  out "repairs=${repairs}" "repair_publishes=$(jq -c '[.[] | select(.subpackages != "[]")]' <<<"$repairs")" \
    "repair_images=$(jq -c '[.[] | select(.site == "docker")]' <<<"$repairs")" \
    "security_shas=$(tr '\n' ' ' <<<"$shas" | sed 's/ *$//')"
}

# The oldest commit any notes range of this run can start after: per lane, the
# tag below a repaired version, else the lane's highest stable tag. Empty when
# a lane has no such tag, since its range then starts at the root.
notes_floor() { # <state> <repairs> -> epoch seconds, or nothing
  local key h_tag h_commit base floor="" t rows
  rows=$(jq -r 'to_entries[] | [.key, .value.h_tag, .value.h_commit] | @tsv' <<<"$1") || return 1
  while IFS=$'\t' read -r key h_tag h_commit; do
    [ -n "$key" ] || continue
    base=$h_commit
    if jq -e --arg k "$key" 'any(.[]; .key == $k)' <<<"$2" >/dev/null; then
      base=$(highest_stable "$key" "$(core "$h_tag")") || return 1
      base=${base#* }
    fi
    [ -n "$base" ] || return 0
    t=$(git log -1 --format=%ct "$base") || return 1
    if [ -z "$floor" ] || [ "$t" -lt "$floor" ]; then floor=$t; fi
  done <<<"$rows"
  printf '%s' "$floor"
}
# A promotion's range reaches dev's own merges through R's second parent, and a
# dev PR's squash commit is not the one its main twin made, so both bases count.
security_shas() { # <floor epoch or ''> -> merge SHAs of merged Renovate security PRs into main or dev
  local base shas="" deadline=$((SECONDS + SECURITY_SCAN_SECONDS))
  for base in main dev; do
    shas+=$(security_shas_into "$base" "$1" "$deadline") || return 1
    shas+=$'\n'
  done
  awk 'NF && !seen[$0]++' <<<"$shas"
}
# Newest-updated first, stopping at a page that ends before the floor: a PR
# merged after a range's base was updated no earlier, and the day of slack
# absorbs skew between a merge and its commit's date. ghrest.py walk owns the
# listing's end, its continuations, the page cap and the deadline, and prints
# nothing unless the whole listing was read in time, so a prefix is never
# published as the whole of it. One deadline covers both bases, so a slow main
# cannot spend the dev read's budget and leave the job timeout to stop it.
SECURITY_PAGE_CAP=${SECURITY_PAGE_CAP:-20}
SECURITY_SCAN_SECONDS=${SECURITY_SCAN_SECONDS:-240}
# Every field the selection and the date floor read, typed as GitHub documents
# a pull request: https://docs.github.com/en/rest/pulls/pulls#list-pull-requests
SECURITY_PULL='type == "object"
  and (.merged_at == null or (.merged_at | type) == "string")
  and (.head | type) == "object" and (.head.ref | type) == "string"
  and (.labels | type) == "array" and all(.labels[]; type == "object" and (.name | type) == "string")
  and (.updated_at | type) == "string" and (.updated_at | test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$"))
  and (.merge_commit_sha == null or (.merge_commit_sha | type == "string" and test("^[0-9a-f]{40}$")))'
# GitHub leaves merge_commit_sha null until a merge commit exists, so a merged
# row without one is an incomplete answer, and printing it would drop the mark.
SECURITY_MERGE='.merged_at != null and (.head.ref | startswith("renovate/")) and any(.labels[]; .name == "security")'
security_shas_into() { # <base> <floor epoch or ''> <deadline in SECONDS>
  local rows err left=$(($3 - SECONDS)) stop=()
  if [ "$left" -le 0 ]; then
    gha_annotate error 'the closed pull requests of %s did not end within %ss' "$1" "$SECURITY_SCAN_SECONDS" >&2
    return 1
  fi
  [ -z "$2" ] || stop=(--stop-before updated_at "$(($2 - 86400))")
  err=$(mktemp) || return 1
  if ! rows=$(python3 "$TOOLS/ghrest.py" walk "repos/${GITHUB_REPOSITORY}/pulls?state=closed&base=${1}&sort=updated&direction=desc" \
    --cap "$SECURITY_PAGE_CAP" --deadline "$left" "${stop[@]}" 2>"$err"); then
    gha_annotate error 'the closed pull requests of %s were not read whole: %s' "$1" "$(tr '\n' ' ' <"$err")" >&2
    rm -f "$err"
    return 1
  fi
  rm -f "$err"
  if ! jq -ne "[inputs] | all(.[]; ${SECURITY_PULL})" <<<"$rows" >/dev/null; then
    gha_annotate error 'a closed pull request of %s is not the pull request object GitHub documents' "$1" >&2
    return 1
  fi
  if ! jq -ne "[inputs] | all(.[] | select(${SECURITY_MERGE}); .merge_commit_sha != null)" <<<"$rows" >/dev/null; then
    gha_annotate error 'a merged Renovate security pull request into %s has no merge commit SHA' "$1" >&2
    return 1
  fi
  jq -r "select(${SECURITY_MERGE}) | .merge_commit_sha" <<<"$rows"
}

cmd_receipt() { # <tag> <commit>
  local tag="${1:?usage: receipt TAG COMMIT}" commit="${2:?usage: receipt TAG COMMIT}" repo="${GITHUB_REPOSITORY:?}"
  gh api "repos/${repo}/releases/tags/${tag}" >/dev/null \
    || die "${tag} has no published Release, so its completion receipt is not recorded"
  gh api -X POST "repos/${repo}/statuses/${commit}" -f state=success -f context="${COMPLETION_PREFIX}${tag}" \
    -f description="Release and registry readback verified" \
    -f target_url="${GITHUB_SERVER_URL:-https://github.com}/${repo}/actions/runs/${GITHUB_RUN_ID:-0}" >/dev/null
  gha_say 'recorded %s%s on %s' "${COMPLETION_PREFIX}" "${tag}" "${commit}"
}

answers() { # <label> <command...>: retry.sh's await_registry, then the verdict
  local label=$1
  shift
  if await_registry "$label" "$@"; then
    gha_say 'ok: %s' "${label}"
    return 0
  fi
  gha_annotate error '%s does not answer' "${label}" >&2
  return 1
}
fetch() { curl -fsSL --connect-timeout 10 --max-time 30 -o /dev/null "$1"; }
npm_answers() { # <package> <version>: answers for npm's version document, within retry.sh's NPM_SCAN_SECONDS
  REGISTRY_WAIT_SECONDS=$NPM_SCAN_SECONDS answers "npm ${1}@${2}" fetch "https://registry.npmjs.org/${1}/${2}"
}
INDEX_TYPES='application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json'
registry_digest() { # <registry host> <token url> <repository> <ref> <accept> -> the digest served, or nothing
  local token
  token=$(curl -fsSL --connect-timeout 10 --max-time 30 --retry 3 --retry-all-errors "$2" | jq -r .token) || return 0
  curl -fsSI --connect-timeout 10 --max-time 30 -H "Authorization: Bearer ${token}" -H "Accept: $5" \
    "https://${1}/v2/${3}/manifests/${4}" 2>/dev/null \
    | tr -d '\r' | awk 'tolower($1) == "docker-content-digest:" { print $2 }' || true
}
ghcr_digest() { # <repository> <ref> [accept] -> the digest GHCR serves (an index by default), or nothing
  registry_digest ghcr.io "https://ghcr.io/token?scope=repository:${1}:pull" "$1" "$2" "${3:-$INDEX_TYPES}"
}
# A retried curl writes every attempt's reply to stdout, so a header read keeps
# the last reply and a body read goes through a file, which each retry truncates.
last_reply() { awk '/^HTTP\// { b = "" } { b = b $0 "\n" } END { printf "%s", b }'; }
http_read() { # <url> -> its body, a newline and the HTTP status; fails when nothing answers
  local f code
  f=$(mktemp)
  code=$(curl -sS --connect-timeout 10 --max-time 30 --retry 3 -o "$f" -w '%{http_code}' "$1") || {
    rm -f "$f"
    return 1
  }
  cat "$f"
  rm -f "$f"
  printf '\n%s' "$code"
}
# ghcr_state <repository> <ref> -> the index digest served, or "absent" on a 404. When GHCR
# cannot tell it prints why and fails: 2 when the token endpoint refuses an anonymous read
# (HTTP 403, a private or missing package), 1 otherwise.
ghcr_state() {
  local f code token hdr status digest
  f=$(mktemp)
  code=$(curl -sSL --connect-timeout 10 --max-time 30 --retry 3 --retry-all-errors -o "$f" -w '%{http_code}' \
    "https://ghcr.io/token?scope=repository:${1}:pull") || code=none
  token=$(jq -r '.token // empty' "$f" 2>/dev/null) || token=""
  rm -f "$f"
  case "$code" in
    200) [ -n "$token" ] || {
      echo "its token endpoint answered no token"
      return 1
    } ;;
    403)
      echo "its token endpoint refused an anonymous read (HTTP 403)"
      return 2
      ;;
    none)
      echo "its token endpoint did not answer"
      return 1
      ;;
    *)
      echo "its token endpoint answered HTTP ${code}"
      return 1
      ;;
  esac
  hdr=$(curl -sSI --connect-timeout 10 --max-time 30 --retry 3 -H "Authorization: Bearer ${token}" \
    -H "Accept: ${INDEX_TYPES}" "https://ghcr.io/v2/${1}/manifests/${2}" | tr -d '\r' | last_reply) || {
      echo "its manifest endpoint did not answer"
      return 1
    }
  status=$(awk 'NR == 1 { print $2 }' <<<"$hdr")
  case "$status" in
    200)
      digest=$(awk 'tolower($1) == "docker-content-digest:" { print $2 }' <<<"$hdr")
      [ -n "$digest" ] || {
        echo "its manifest endpoint answered no digest"
        return 1
      }
      printf '%s\n' "$digest"
      ;;
    404) echo absent ;;
    *)
      echo "its manifest endpoint answered HTTP ${status:-nothing}"
      return 1
      ;;
  esac
}
hub_digest() { # <repository> <ref>
  registry_digest registry-1.docker.io \
    "https://auth.docker.io/token?service=registry.docker.io&scope=repository:${1}:pull" "$1" "$2" "$INDEX_TYPES"
}
# serves <digest> <digest command...>
serves() { [ "$("${@:2}")" = "$1" ]; }
# cosign retries none of its own network calls, so only its verification
# verdicts (sigstore/cosign pkg/cosign/verify.go) mean "not signed there".
verified_at() { # <image@digest> <commit> <signature|sbom>: 0 when docker-release.yaml in a run of this repository at <commit> signed it (or attested its SPDX SBOM), 1 not; dies when cosign cannot tell
  local i err
  local -a verb=(verify)
  [ "$3" = signature ] || verb=(verify-attestation --type spdxjson)
  for i in 1 2 3 4 5; do
    err=$(cosign "${verb[@]}" --certificate-oidc-issuer https://token.actions.githubusercontent.com \
      --certificate-identity-regexp '^https://github\.com/cplieger/ci/\.github/workflows/docker-release\.yaml@' \
      --certificate-github-workflow-repository "${GITHUB_REPOSITORY:?}" --certificate-github-workflow-sha "$2" \
      "$1" 2>&1 >/dev/null) && return 0
    case "$err" in *"no matching signatures"* | *"no matching attestations"* | *"no signatures found"*) return 1 ;; esac
    [ "$i" -lt 5 ] && sleep "${READBACK_SLEEP:-20}"
  done
  die "cosign could not verify $1 at $2: $(printf '%s' "$err" | tail -n 1)"
}

# A stable tag published before its repository released from dev may be
# served by a build signed at a later first-parent commit that re-pushed the
# tag, so the window runs from the tag's commit up to the lane's next stable tag.
publishing_window() { # <tag> <commit> -> the tag's commit, then each later commit that may have re-pushed the tag; fails when git cannot tell the commit's ancestry, or the ancestry-path walk or a later commit's tag list fails
  local c name revs names
  printf '%s\n' "$2"
  is_ancestor "$2" HEAD || return 0
  revs=$(git rev-list --first-parent --ancestry-path --reverse "$2..HEAD") || return 1
  while IFS= read -r c; do
    [ -n "$c" ] || continue
    names=$(git tag --points-at "$c") || return 1
    while IFS= read -r name; do
      if [[ $name =~ $(stable_re .) ]] && [ "$name" != "$1" ]; then
        return 0
      fi
    done <<<"$names"
    printf '%s\n' "$c"
  done <<<"$revs"
}
window_order() { # <tag> <commit> -> publishing_window, the tag's commit first, then newest first; fails with it
  local -a w
  local i win
  win=$(publishing_window "$1" "$2") || return 1
  mapfile -t w <<<"$win"
  printf '%s\n' "${w[0]}"
  for ((i = ${#w[@]} - 1; i > 0; i--)); do
    printf '%s\n' "${w[i]}"
  done
}
signed_in_window() { # <image@digest> <commits, one per line, in the order to ask> [signature|sbom]
  local c
  while IFS= read -r c; do
    [ -n "$c" ] || continue
    verified_at "$1" "$c" "${3:-signature}" && return 0
  done <<<"$2"
  return 1
}
# A re-tagged image is never signed or attested again, and a run can push its
# sha- tag and die before either: an image is complete only once a
# docker-release.yaml run its source carries signed it and attested its SBOM.
provenance_gap() { # <image@digest> <source commit> -> why the image is incomplete, nothing when complete; dies when cosign cannot tell
  local ref=$1 src=$2 window
  window=$(bash "$TOOLS/promote-digest.sh" --sources "$src") \
    || die "cannot tell which commits could have built ${ref}"
  if ! signed_in_window "$ref" "$window" signature; then
    printf '%s carries no signature from a docker-release.yaml run of %s at %s or an ancestor whose image it carries, because its build stopped before signing' \
      "$ref" "$GITHUB_REPOSITORY" "$src"
  elif ! signed_in_window "$ref" "$window" sbom; then
    printf '%s carries no SPDX SBOM attestation from a docker-release.yaml run of %s at %s or an ancestor whose image it carries, because its build stopped before attesting' \
      "$ref" "$GITHUB_REPOSITORY" "$src"
  fi
}
cmd_provenance() { # <image@digest> <source commit, promote-digest.sh's promote_source>
  local ref="${1:?usage: provenance IMAGE@DIGEST SOURCE}" src="${2:?usage: provenance IMAGE@DIGEST SOURCE}" gap
  gap=$(provenance_gap "$ref" "$src") || exit 1
  [ -z "$gap" ] || die "${gap}, so it is not promoted"
  gha_say 'ok: %s was signed and attested by the build it promotes' "${ref}"
}
# Exit 3: incomplete, so the caller builds from source instead.
cmd_complete() { # <image@digest> <source commit>
  local ref="${1:?usage: complete IMAGE@DIGEST SOURCE}" src="${2:?usage: complete IMAGE@DIGEST SOURCE}" gap
  gap=$(provenance_gap "$ref" "$src") || exit 1
  if [ -n "$gap" ]; then
    note "${gap}, so it is not reused"
    exit 3
  fi
  gha_say 'ok: %s was signed and attested by the build that made it' "${ref}"
}
# An image is signed by the run that built it: a promotion's by the dev run
# of its promoted commit or of a first-parent ancestor it carries unchanged,
# main's commits included; any other tag's at its commit, at such an ancestor
# whose image it re-tagged, or in its publishing window. promote-digest.sh
# owns which ancestors those are.
signing_window() { # <tag, or the commit it is about to name> -> the commits whose docker-release.yaml run may have signed the tag's image, in the order to try
  local commit
  commit=$(git rev-list -n1 "$1") || die "no tag ${1} in this checkout"
  if is_promotion "$commit"; then
    bash "$TOOLS/promote-digest.sh" --sources "${commit}^2" || return 1
  else
    bash "$TOOLS/promote-digest.sh" --sources "$commit" || return 1
    window_order "$1" "$commit" | tail -n +2
  fi
}

# A stable image tag is complete only at the digest its release published:
# R's Promoted-Digest, signed and attested by the build it promotes, for a
# promotion, else a digest a docker-release.yaml run in the tag's signing
# window signed. Every registry that run writes must serve it, and so must
# each dashboard artifact the commit ships (dashboards.sh).
release_digest() { # <tag> -> the digest the tag's release published: R's Promoted-Digest, else what GHCR serves at the tag
  local commit want
  : "${IMAGE:?}"
  commit=$(git rev-list -n1 "$1") || die "no tag ${1} in this checkout"
  if is_promotion "$commit"; then
    promoted_digest "$commit" || case $? in
      1) die "${1} is on the promotion ${commit}, which carries no root Promoted-Digest" ;;
      *) die "cannot read the Promoted-Digest trailers of ${1}'s promotion ${commit}" ;;
    esac
  else
    want=$(ghcr_digest "$IMAGE" "$1")
    [ -n "$want" ] || die "ghcr.io/${IMAGE}:${1} does not exist"
    printf '%s\n' "$want"
  fi
}
readback_image() { # <tag>
  local tag=$1 commit want dashboards file package dash window
  commit=$(git rev-list -n1 "$tag") || die "no tag ${tag} in this checkout"
  want=$(release_digest "$tag") || exit 1
  if is_promotion "$commit"; then
    cmd_provenance "ghcr.io/${IMAGE}@${want}" "$(git rev-parse "${commit}^2")"
  else
    window=$(signing_window "$tag") || die "cannot tell which commits could have signed ${tag}'s image"
    signed_in_window "ghcr.io/${IMAGE}@${want}" "$window" \
      || die "ghcr.io/${IMAGE}:${tag} is ${want}, which no docker-release.yaml run at ${commit}, an ancestor whose image it carries, or a later main commit below the next stable tag signed"
  fi
  answers "ghcr.io/${IMAGE}:${tag} at ${want}" serves "$want" ghcr_digest "$IMAGE" "$tag" || return 1
  if [[ ${REGISTRIES:-} == *dockerhub* ]]; then
    answers "docker.io/${IMAGE}:${tag} at ${want}" serves "$want" hub_digest "$IMAGE" "$tag" || return 1
  fi
  dashboards=$(bash "$TOOLS/dashboards.sh" list-tree "$commit") || die "cannot list the dashboards ${tag} ships at ${commit}"
  [ -n "$dashboards" ] || return 0
  window=$(window_order "$tag" "$commit") || die "cannot tell which commits could have signed ${tag}'s dashboard"
  while IFS= read -r file; do
    package=$(bash "$TOOLS/dashboards.sh" package "$file") || exit 1
    dash=$(ghcr_digest "${IMAGE}/${package}" "$tag" application/vnd.oci.image.manifest.v1+json)
    if [ -z "$dash" ] || ! signed_in_window "ghcr.io/${IMAGE}/${package}@${dash}" "$window"; then
      die "ghcr.io/${IMAGE}/${package}:${tag} is '${dash}', which no docker-release.yaml run at ${commit} or a later main commit below the next stable tag signed"
    fi
    gha_say 'ok: ghcr.io/%s/%s:%s -> %s' "${IMAGE}" "${package}" "${tag}" "${dash}"
  done <<<"$dashboards"
}

cmd_readback() { # <site> <tag> [lane]; SUBPACKAGES: the root release's subpackage dirs (JSON)
  local site="${1:?}" tag="${2:?}" lane="${3:-}" mod pkg manifest sub subs ver="${2##*/}"
  subs=$(jq -r '.[]' <<<"${SUBPACKAGES:-[]}") || die "SUBPACKAGES '${SUBPACKAGES:-}' is not a JSON array of subpackage dirs"
  case "$site" in
    go | lane)
      mod=$(git show "${tag}:${lane:+$lane/}go.mod" | awk '$1=="module"{print $2; exit}' | tr -d '"' | sed 's/[A-Z]/!\L&/g')
      [ -n "$mod" ] || die "no module directive in ${tag}:${lane:+$lane/}go.mod"
      answers "proxy.golang.org ${mod}@${ver}" fetch "https://proxy.golang.org/${mod}/@v/${ver}.info"
      ;;
    ts)
      pkg=$(git show "${tag}:package.json" | jq -r .name)
      npm_answers "$pkg" "${ver#v}"
      answers "jsr ${pkg}@${ver#v}" fetch "https://jsr.io/${pkg}/${ver#v}_meta.json"
      ;;
    docker) readback_image "$tag" ;;
    *) die "unknown readback site '${site}'" ;;
  esac
  while IFS= read -r sub; do
    [ -n "$sub" ] || continue
    manifest=$(git show "${tag}:${sub}/package.json") || die "no ${sub}/package.json at ${tag}"
    pkg=$(jq -r .name <<<"$manifest") || die "${sub}/package.json at ${tag} is not JSON"
    if [ "$(jq -r '.private // false' <<<"$manifest")" = true ]; then
      gha_say 'ok: %s is private, so no registry holds it' "${pkg}"
      continue
    fi
    npm_answers "$pkg" "${ver#v}" || return 1
    answers "jsr ${pkg}@${ver#v}" fetch "https://jsr.io/${pkg}/${ver#v}_meta.json" || return 1
  done <<<"$subs"
}

# A root docker or ts version's tag is its claim, made before its first write,
# and only its proof, written after its last, shows it published: a dev tag's
# release/tag receipt, a stable tag's Release. A Go tag and a lane's tag are
# their own publication.
claims_proof() { # <key> -> 0 when the lane's tag is a claim that needs a proof
  [ "$1" = . ] && { [ "${REPO_TYPE:-}" = docker ] || [ "${REPO_TYPE:-}" = ts ]; }
}
tag_proven() { # <tag> <commit> -> 0 when the root tag's proof exists, 1 when not; dies when GitHub cannot tell
  local contexts state
  if [[ $1 =~ $(dev_re .) ]]; then
    contexts=$(success_contexts "${GITHUB_REPOSITORY:?}" "$2") \
      || die "could not read the statuses of ${2}, so whether ${1} was published is not guessed"
    grep -qxF "${TAG_RECEIPT_PREFIX}${1}" <<<"$contexts"
  else
    state=$(bash "$TOOLS/release-exists.sh" "$1") || die "cannot tell whether ${1} has a Release, so whether it was published is not guessed"
    [ "$state" = present ]
  fi
}
# Before the cliff config runs: the root's claimed and unproven channel tags
# that compute.sh reads (UNPROVEN). On dev, every dev tag nearer HEAD than its
# newest proven one or a stable tag; on stable, HEAD's tags and the highest.
cmd_claims() {
  local unproven="" c name stop head tags revs high
  local -A dev_at=() stable_at=()
  if ! claims_proof .; then
    out "unproven="
    return 0
  fi
  tags=$(tags_of "$(stable_re .)") || die "cannot read the root's stable tags"
  while read -r name c; do
    [ -n "$name" ] || continue
    stable_at[$c]+="$name "
  done <<<"$tags"
  if [ "${CHANNEL:?}" = dev ]; then
    tags=$(tags_of "$(dev_re .)") || die "cannot read the root's dev tags"
    while read -r name c; do
      [ -n "$name" ] || continue
      dev_at[$c]+="$name "
    done <<<"$tags"
    revs=$(git rev-list --topo-order HEAD) || die "git cannot walk HEAD's history"
    while read -r c; do
      [ -z "${stable_at[$c]:-}" ] || break
      [ -n "${dev_at[$c]:-}" ] || continue
      stop=""
      for name in ${dev_at[$c]}; do
        if tag_proven "$name" "$c"; then stop=1; else unproven+=" $name"; fi
      done
      [ -z "$stop" ] || break
    done <<<"$revs"
  else
    head=$(git rev-parse HEAD) || die "git cannot resolve HEAD"
    high=$(highest_stable .) || die "cannot read the root's stable tags"
    for name in ${stable_at[$head]:-} ${high%% *}; do
      case " $unproven " in *" $name "*) continue ;; esac
      tag_proven "$name" "" || unproven+=" $name"
    done
  fi
  [ -z "$unproven" ] || note "claimed with no proof of publication:${unproven}"
  out "unproven=${unproven# }"
}

dev_proven() { # <key> <dev tag> <commit> -> 0 when the tag needs no proof (a Go root or lane) or its receipt exists
  ! claims_proof "$1" || tag_proven "$2" "$3"
}
# A root image's receipt follows verify-publish's registry readback, a TS
# root's follows npm publish alone, so npm is read here.
dev_published() { # <key> <dev tag> <commit> -> 0 when dev_proven and, for a TS root, npm serves the version
  local pkg
  dev_proven "$1" "$2" "$3" || return 1
  [ "$1" = . ] && [ "${REPO_TYPE:-}" = ts ] || return 0
  pkg=$(jq -r .name package.json) || return 1
  npm_answers "$pkg" "${2#v}" >/dev/null
}
# has_dev_above and built_past answer the barrier's rank question, so they die
# on an unreadable tag list rather than answer no: run them in the main shell.
has_dev_above() { # <key> <X.Y.Z> -> 0 when a published dev build of the lane on dev's history ranks above X.Y.Z
  local name c tags
  tags=$(tags_of "$(dev_re "$1")") || die "cannot read lane ${1}'s dev tags"
  while read -r name c; do
    [ -n "$name" ] || continue
    if gt "$(core "$name")" "$2" && is_ancestor "$c" refs/remotes/origin/dev && dev_published "$1" "$name" "$c"; then
      return 0
    fi
  done <<<"$tags"
  return 1
}
# An unproven claim is no build: renumber would publish its unchecked image, and
# settle_dev_head's dev run of the head finishes it instead.
built_past() { # <key> <T> -> 0 when dev's history holds a proven dev build of the lane that T cannot reach
  local name c tags
  tags=$(tags_of "$(dev_re "$1")") || die "cannot read lane ${1}'s dev tags"
  while read -r name c; do
    [ -n "$name" ] || continue
    if is_ancestor "$c" refs/remotes/origin/dev && ! is_ancestor "$c" "$2" && dev_proven "$1" "$name" "$c"; then
      return 0
    fi
  done <<<"$tags"
  return 1
}

# A dev tag whose commit no branch reaches is an artefact of a rewritten history, not dropped work:
# no stable tag can contain a commit no line of development has either. Judged against every branch
# ref held, not dev alone: what makes the tag an artefact is that NOTHING carries its commit, and a
# commit some branch carries is live work. A non-zero status is git failing, so the caller refuses.
reaching_branch() { # <commit> -> prints one branch ref reaching <commit>, in a single walk
  git for-each-ref --contains "$1" --count=1 --format='%(refname)' refs/heads refs/remotes
}

# Semver ranks v2.0.0 above every v2.0.0-dev.N, so a stable tag whose commit does not contain the
# prereleases of its OWN BASE publishes older behaviour under a higher version. Same-base only, and
# that distinction is the whole rule: "main is behind dev" is the normal state of a two-branch
# repository, not the defect, and refusing on it would block ordinary patch releases. Every dev tag
# of the base is tested rather than the highest, because a line whose top tag was reverted while an
# earlier one carried the fix is what sampling misses. docs/workflows.md "The dev-line ancestry
# gate" states the property, the fixtures it rests on and why it is not the API check. A shallow
# checkout is refused: dev tags it never fetched read the same as a base with no prereleases.
stable_contains_dev_line() { # <lane> <stable tag> <target commit>; refuses, naming what it drops
  local lane=$1 tag=$2 sha=$3 dev re reaching ref='' compared=0 dropped='' orphaned='' excluded='' lost own=.
  [[ $tag != */* ]] || own=${tag%/*}
  [ "$lane" = "$own" ] || die "lane ${lane} was asked about ${tag}, which belongs to lane ${own}: a lane is told about its own dev line only, so nothing is published, tagged or receipted for it"
  [ "$(git rev-parse --is-shallow-repository 2>/dev/null)" = false ] || die "lane ${lane} cannot be told whether ${tag} at ${sha} drops its dev line, because this checkout is shallow, so the gate needs a fetch-depth 0 checkout and nothing is published, tagged or receipted for it"
  re=$(dev_re "$lane")
  while IFS= read -r dev; do
    [ -n "$dev" ] || continue
    [[ $dev =~ $re ]] || continue
    if ! git merge-base --is-ancestor "$dev" "$sha" 2>/dev/null; then
      reaching=$(reaching_branch "$dev") \
        || die "lane ${lane} cannot be told whether ${dev} sits off the repository's branches, because git cannot walk this checkout's branch refs for its commit, so nothing is published, tagged or receipted for it"
      if [ -z "$reaching" ]; then
        # Asked here rather than up front, and once: a base whose dev tags are all contained, and
        # a flagged tag some branch still carries, are answered without any view of the branches.
        if [ -z "$ref" ]; then
          # The reference needed present is the dev branch's own, which has_dev_above and built_past
          # already reason from: the line being judged is the dev line, and a ref is a property of
          # this checkout where a remote's refspec is a property of a future fetch. With no origin
          # the checkout IS the repository, so refs/heads/dev is that reference there.
          ref=refs/remotes/origin/dev
          git remote get-url origin >/dev/null 2>&1 || ref=refs/heads/dev
          git rev-parse --verify --quiet "${ref}^{commit}" >/dev/null \
            || die "lane ${lane} cannot be told whether ${tag} at ${sha} would drop the work of ${dev} or whether ${dev} sits off the repository's branches, because this checkout holds no ${ref}, so either this checkout was not given the dev branch, which a fetch-depth 0 checkout carries, or the repository has no dev branch at all and nothing is left to judge these prereleases against, and nothing is published, tagged or receipted for it"
        fi
        orphaned="${orphaned:+${orphaned}, }${dev}"
        continue
      fi
      lost=$(git log --format='%h %s' "${sha}..${dev}" --) \
        || die "lane ${lane} cannot be told whether ${tag} at ${sha} would drop the work of ${dev}, because git cannot walk between them, so nothing is published, tagged or receipted for it"
      dropped="${dropped}${dev} (not in ${sha}):"$'\n'"${lost}"$'\n'
    fi
    compared=$((compared + 1))
  done <<<"$(git tag --list "${tag}-dev.*")"
  [ -z "$orphaned" ] || excluded=" Excluded from it: ${orphaned}, because no branch ref of this checkout reaches them, a rewritten history being the usual cause. A commit no branch carries cannot be inside any stable tag, so no stable tag is behind those."
  note "lane ${lane}: ${tag} at ${sha} was tested against the dev tags of its own base (compared: ${compared}).${excluded}"
  [ -z "$dropped" ] && return 0
  gha_annotate error '%s' "lane ${lane}: ${tag} would be cut from ${sha}, which does not contain every dev tag of ${tag}, so it would publish older behaviour under a higher version that Renovate and go get both read as an upgrade. It drops:"$'\n'"${dropped}" >&2
  die "lane ${lane} would publish ${tag} without the work its own dev line already carries, so nothing is published, tagged or receipted for it"
}

# A dev run publishes a TS subpackage only when its range changed it, and only
# after the run's root tag, so no root dev tag shows whether it published.
promoted_subpackages() { # <R> -> JSON array of the subpackages R's promotion publishes
  local res all
  all=$(subpackages_at "$1") || return 1
  res=$(MODE=paths FROM="$1^1" TO="$1" SUBPACKAGES_JSON="$all" GO_LANES_JSON='[]' \
    bash "$TOOLS/path-significance.sh") || return 1
  sed -n 's/^subpackages_to_publish=//p' <<<"$res"
}
# A lane's half publishes after the lane's tag, so the barrier holds for it as
# for a root subpackage once a promotion past the lane's stable tag changed it.
half_rows() { # <state> <plan> -> "<lane>/web\t<T>\t<V>" per in-range lane whose promotions changed its half
  local key r v h c t recs
  while IFS=$'\t' read -r key r v; do
    [ -n "$key" ] && [ "$key" != . ] || continue
    has_path "$r" "$key/web/jsr.json" || continue
    h=$(jq -r --arg k "$key" '.[$k].h_commit // ""' <<<"$1")
    recs=$(reconciliations_in "$h" "$r") || die "cannot list lane ${key}'s promotions past its stable tag"
    while IFS= read -r c; do
      [ -n "$c" ] || continue
      half_changed "$key" "${c}^1" "$c" || continue
      t=$(git rev-parse "${r}^2") || die "lane ${key}: cannot read the commit ${r} promoted"
      printf '%s\t%s\t%s\n' "$key/web" "$t" "$v"
      break
    done <<<"$recs"
  done <<<"$2"
}
last_change() { # <ref> <dir> -> the newest first-parent commit of ref whose own diff changes what the subpackage ships; fails when git cannot walk ref or read a commit's diff
  local c from res revs subs
  revs=$(git rev-list --first-parent "$1" -- "$2") || return 1
  while IFS= read -r c; do
    [ -n "$c" ] || continue
    if has_commit "${c}^1"; then
      from="${c}^1"
    else
      from=$(git hash-object -t tree /dev/null) || return 1
    fi
    res=$(MODE=paths FROM="$from" TO="$c" SUBPACKAGES_JSON="$(jq -cn --arg d "$2" '[$d]')" GO_LANES_JSON='[]' \
      bash "$TOOLS/path-significance.sh") || return 1
    subs=$(sed -n 's/^subpackages_to_publish=//p' <<<"$res")
    if in_list "subpackages_to_publish of ${from}..${c}" "$2" "$subs"; then
      printf '%s' "$c"
      return 0
    fi
  done <<<"$revs"
}
sub_dev_heads() { # <dir> <commit> -> "<version> <gitHead>" per -dev.N version npm serves; nothing on a 404; fails when npm cannot tell
  local pkg res code
  pkg=$(git show "$2:$1/package.json" | jq -er '.name | strings') || return 1
  res=$(http_read "https://registry.npmjs.org/${pkg}") || return 1
  code=${res##*$'\n'}
  case "$code" in
    404) return 0 ;;
    200) ;;
    *) return 1 ;;
  esac
  jq -r '.versions // {} | to_entries[] | select(.key | test("-dev\\.[0-9]+$")) | "\(.key) \(.value.gitHead // "")"' <<<"${res%$'\n'*}"
}
# A subpackage's dev build is complete once npm serves a -dev.N version
# published from its newest change on dev or a descendant on dev. With T, a
# change past T must also rank above V, as a root build past T must. A private
# one at dev's head is always complete: its publish is a dry run.
sub_dev_state() { # <dir> <T or ''> <V> -> "ok", "incomplete <change>" or "below <change>"; fails when git or npm cannot tell
  local dir=$1 t=$2 v=$3 private l heads ver head complete=false above=false
  has_path refs/remotes/origin/dev "${dir}/package.json" || {
    echo ok
    return 0
  }
  private=$(git show "refs/remotes/origin/dev:${dir}/package.json" | jq -r '.private // false') || return 1
  if [ "$private" = true ]; then
    echo ok
    return 0
  fi
  l=$(last_change refs/remotes/origin/dev "$dir") || return 1
  if [ -z "$l" ]; then
    echo ok
    return 0
  fi
  heads=$(sub_dev_heads "$dir" refs/remotes/origin/dev) || return 1
  while read -r ver head; do
    [ -n "$head" ] || continue
    # npm's gitHead may name a commit this checkout never fetched.
    has_commit "$head" || continue
    is_ancestor "$l" "$head" || continue
    is_ancestor "$head" refs/remotes/origin/dev || continue
    complete=true
    if gt "$(core "$ver")" "$(core "$v")"; then above=true; fi
  done <<<"$heads"
  if [ "$complete" = false ]; then
    echo "incomplete $l"
  elif [ -z "$t" ] || is_ancestor "$l" "$t" || [ "$above" = true ]; then
    echo ok
  else
    echo "below $l"
  fi
}
subs_lacking() { # <rows "<dir>\t<T>\t<V>"> [state] -> "<dir> <state> <change>" per subpackage not ok (or only in that state)
  local dir t v st
  while IFS=$'\t' read -r dir t v; do
    [ -n "$dir" ] || continue
    st=$(sub_dev_state "$dir" "$t" "$v") || die "subpackage ${dir}: cannot tell whether npm serves its newest dev build"
    [ "$st" != ok ] || continue
    [ -z "${2:-}" ] || [ "${st%% *}" = "$2" ] || continue
    printf '%s %s\n' "$dir" "$st"
  done <<<"$1"
}
# A filtered run search serves at most 1,000 runs, so ghrest.py walk --runs
# fails one that reaches that ceiling rather than answer its prefix:
# https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow
runs_of() { python3 "$TOOLS/ghrest.py" walk --runs "repos/${GITHUB_REPOSITORY}/actions/workflows/${WORKFLOW}/runs?branch=dev${1:-}"; }
# Every wait of one barrier draws on one read budget, and the dev-run wait
# leaves RENUMBER_READS of it, so the renumber run the hold dispatches is
# waited for past its three chained renumber jobs' timeout-minutes. BARRIER_SECONDS
# bounds the whole hold in time: it covers the read budget's sleeps and an npm
# wait (NPM_SCAN_SECONDS) on each side of the renumber's publish, with 25 min
# to spare for slow reads, so even a wedged read ends the hold with its reason
# inside the barrier job's timeout-minutes.
BARRIER_READS=${BARRIER_POLLS:-240}
RENUMBER_READS=${RENUMBER_POLLS:-120}
BARRIER_SECONDS=${BARRIER_SECONDS:-11100}
read_floor=0
spend_read() { # <what>: one read of the barrier's budget above read_floor, or die naming what it waited for
  [ "$BARRIER_READS" -gt "$read_floor" ] || die "gave up waiting for $1"
  BARRIER_READS=$((BARRIER_READS - 1))
}
poll() { # <what> <reads> <command...>: until the command prints 0 or "done" on <reads> consecutive reads, POLL_SECONDS apart
  local what=$1 reads=$2 got ok=0
  shift 2
  while spend_read "$what"; do
    got=$("$@") || die "could not read ${what}"
    case "$got" in
      0 | done)
        ok=$((ok + 1))
        [ "$ok" -lt "$reads" ] || return 0
        ;;
      *)
        ok=0
        gha_say 'waiting for %s (%s)' "${what}" "${got}"
        ;;
    esac
    sleep "${POLL_SECONDS:-30}"
  done
}
# shellcheck disable=SC2329 # invoked through poll
run_done() {
  local s
  s=$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}" --jq '.status + " " + (.conclusion // "")') || return 1
  case "$s" in "completed "*) echo 'done' ;; *) echo "$s" ;; esac
}
run_id=0 run_conclusion="" run_head=""
# API version 2026-03-10 always answers a dispatch with the id of the run it
# created (it has no return_run_details), so the wait follows that run and
# never one another actor dispatched beside it:
# https://docs.github.com/en/rest/actions/workflows?apiVersion=2026-03-10#create-a-workflow-dispatch-event
dispatch_wait() { # <what> [input=value...]: dispatches WORKFLOW on dev, waits for that run, sets run_id, run_conclusion and run_head
  local what=$1 kv s fields=()
  shift
  for kv in "$@"; do fields+=(-f "inputs[${kv%%=*}]=${kv#*=}"); done
  run_id=$(gh api -X POST -H 'X-GitHub-Api-Version: 2026-03-10' \
    "repos/${GITHUB_REPOSITORY}/actions/workflows/${WORKFLOW}/dispatches" -f ref=dev "${fields[@]}" \
    --jq '.workflow_run_id // ""') || die "could not dispatch the ${what} run"
  [[ $run_id =~ ^[1-9][0-9]*$ ]] || die "the ${what} dispatch named no run ('${run_id}'), so the stable publish stays held"
  echo "dispatched the ${what} run ${run_id}"
  poll "${what} run ${run_id}" 1 run_done
  s=$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${run_id}" --jq '(.conclusion // "") + " " + (.head_sha // "")') \
    || die "could not read run ${run_id}"
  run_conclusion=${s%% *} run_head=${s#* }
}
# shellcheck disable=SC2329 # invoked through poll
head_unfinished() { # <commit> -> how many push release runs of the commit are unfinished
  runs_of "&head_sha=$1" | jq -r 'select(.event == "push") | select(.status != "completed") | .id' | wc -l
}
# A queued renumber run replaces the dev run pending in their concurrency group
# and builds nothing, and a push run can still fail, so the hold releases only
# once a release run of dev's head succeeded: an unfinished push run is waited
# for, else a normal dev run (which republishes only an unproven claim at the
# head) is dispatched and its own run waited for. A dev tag at the head proves
# one lane only. A newer queued run cancels the dispatched one, so a cancelled
# one is dispatched again for dev's head as it then stands. dev_moved is set
# when it waited, and settled_run names the run that succeeded.
settled="" settled_run="" dev_moved=""
settle_dev_head() {
  local head runs
  dev_moved=""
  while :; do
    git fetch --quiet --force --tags origin '+refs/heads/dev:refs/remotes/origin/dev' || die "cannot fetch dev"
    head=$(git rev-parse refs/remotes/origin/dev)
    [ "$head" != "$settled" ] || return 0
    runs=$(runs_of "&head_sha=${head}" \
      | jq -r 'select(.event == "push") | if .status != "completed" then "live" elif .conclusion == "success" then "ok \(.id)" else "failed" end') \
      || die "could not list the dev release runs of ${head}. Rerun this run."
    settled_run=$(sed -n 's/^ok //p' <<<"$runs" | head -n1)
    [ -z "$settled_run" ] || return 0
    dev_moved=1
    if grep -qx live <<<"$runs"; then
      poll "the push release run of dev's head ${head}" 1 head_unfinished "$head"
      continue
    fi
    note "dev's head ${head} has no push release run that succeeded or is still running, so a dev release of it was dispatched"
    dispatch_wait "dev release"
    case "$run_conclusion" in
      success)
        [[ $run_head =~ ^[0-9a-f]{40}$ ]] || die "dev release run ${run_id} names no commit it built, so the stable publish stays held"
        settled=$run_head settled_run=$run_id
        ;;
      cancelled) echo "dev release run ${run_id} was cancelled; settling dev's head again" ;;
      *) die "dev release run ${run_id} of dev's head ${head} concluded '${run_conclusion}', so the stable publish stays held" ;;
    esac
  done
}

# download-artifact extracts each verdict artifact into a folder of its name,
# or a lone one at the top.
verdicts_in() { # <dir or ''> -> JSON {lane: verdict} of the verdict files there; fails on one that is no verdict
  local f fs=()
  [ -n "$1" ] || {
    echo '{}'
    return 0
  }
  for f in "$1/held.json" "$1"/*/held.json; do [ ! -f "$f" ] || fs+=("$f"); done
  [ "${#fs[@]}" -gt 0 ] || {
    echo '{}'
    return 0
  }
  jq -sc 'if all(.[]; type == "object" and (.lane | type) == "string" and (.commit | type) == "string"
    and (.held | type) == "boolean" and (.code | type) == "string") then map({(.lane): .}) | add else error("no verdict") end' "${fs[@]}"
}
run_held() { # <run id> <lane> -> the code that run held the lane back with, nothing when it did not; fails when GitHub cannot tell
  local id zip
  id=$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/$1/artifacts?name=$(handoff_name held "$2")" \
    --jq '[.artifacts[] | select(.expired | not) | .id] | max // ""') || return 1
  [ -n "$id" ] || return 0
  zip=$(mktemp)
  gh api "repos/${GITHUB_REPOSITORY}/actions/artifacts/${id}/zip" >"$zip" || return 1
  python3 -c 'import sys, zipfile; sys.stdout.write(zipfile.ZipFile(sys.argv[1]).read("held.json").decode())' "$zip" \
    | jq -r --arg l "$2" 'if .lane == $l and (.held | type) == "boolean" then if .held then .code else "" end else error("no verdict") end'
}

# Invariant: a stable release never outranks newer dev content, so nothing is
# pushed before every dev release run that started before main held R
# finished, a release run of dev's head succeeded, and dev ranks above the
# version published. The root's tag is claimed earlier, which dev's numbering
# already counts: compute.sh numbers dev above the pending promotion's version.
cmd_barrier() {
  local state="${STATE:?}" plan cutoff key r v c p need="" subrows="" subs s t st lacking waited="" recs rows
  local verdicts head="" kept="" renumber_run verdict_run="" holds='{}' code
  : "${GITHUB_REPOSITORY:?}" "${WORKFLOW:?}" "${GITHUB_RUN_ID:?}"
  plan=$(jq -r --arg root "${ROOT_VERSION:-}" \
    'to_entries[] | select(.value.in_range) | [.key, .value.commit, (if .key == "." then $root else .value.version end)] | @tsv' <<<"$state")
  [ -n "$plan" ] || {
    echo "no pending promotion in range; nothing to hold"
    return 0
  }
  # A lane held back at this commit publishes nothing this barrier could hold
  # for; one with no verdict is held for as before, since its leg fails.
  verdicts=$(verdicts_in "${VERDICTS:-}") || die "${VERDICTS} holds a file that is no lane's resolve verdict"
  while IFS=$'\t' read -r key r v; do
    if [ "$key" != . ]; then
      [ -n "$head" ] || head=$(git rev-parse HEAD) || die "cannot read the commit this run publishes"
      code=$(jq -r --arg k "$key" --arg c "$head" '.[$k] | select(. != null and .commit == $c and .held) | .code' <<<"$verdicts")
      if [ -n "$code" ]; then
        note "lane ${key}: held back at this commit [${code}], so the barrier waits for nothing of it"
        continue
      fi
    fi
    kept+="${key}"$'\t'"${r}"$'\t'"${v}"$'\n'
  done <<<"$plan"
  plan=${kept%$'\n'}
  [ -n "$plan" ] || {
    echo "every lane in range is held back; nothing to hold"
    return 0
  }
  while IFS=$'\t' read -r key r v; do
    [ -n "$v" ] || die "lane ${key}: no version to hold the barrier for"
  done <<<"$plan"
  # R's committer date precedes the main ref update, so a dev run started in
  # between would slip past it. This run exists only once main holds R, so its
  # creation time is a bound at or after the update.
  cutoff=$(gh api "repos/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}" --jq .created_at) \
    || die "could not read this run's creation time"
  [[ $cutoff =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$ ]] \
    || die "this run's creation time '${cutoff}' is not an RFC 3339 UTC timestamp"
  # Inclusive: created_at has second resolution, so a run created in the
  # cutoff's own second may have started before main held R.
  # Each status is a separate read, so they go in lifecycle order (a run that
  # moves forward between reads is met again later) and a zero must hold on
  # two polls (a run that moves back into waiting is met on the next).
  # shellcheck disable=SC2329 # invoked through poll
  pending_runs() { # [cutoff]: unset counts every unfinished run
    local s n=0 c sel=""
    [ -z "${1:-}" ] || sel=" | select(.created_at <= \"${1}\")"
    for s in requested pending waiting queued in_progress; do
      c=$(runs_of "&status=${s}" | jq -r ".${sel} | .id" | wc -l) || return 1
      n=$((n + c))
    done
    echo "$n"
  }
  read_floor=$RENUMBER_READS
  poll "dev release runs created before ${cutoff}" 2 pending_runs "$cutoff"
  git fetch --quiet --force --tags origin '+refs/heads/dev:refs/remotes/origin/dev' || die "cannot fetch dev"
  # The rank checks below see a root dev tag only, and a dev run publishes a
  # subpackage after that tag: each subpackage the run publishes (every root
  # promotion's, as cmd_publish takes them) needs a dev build of its newest dev
  # change, ranking above the version when that change is past the newest T.
  # Renumber publishes one that is missing or below.
  recs=$(root_promotions "$state") || die "cannot list the root's promotions past its stable tag"
  subs='[]'
  while IFS= read -r c; do
    [ -n "$c" ] || continue
    s=$(promoted_subpackages "$c") || die "cannot tell which subpackages ${c} publishes"
    subs=$(jq -c --argjson add "$s" 'reduce $add[] as $x (.; if any(.[]; . == $x) then . else . + [$x] end)' <<<"$subs")
  done <<<"$recs"
  if [ -n "$recs" ]; then
    c=$(tail -n1 <<<"$recs")
    t=$(git rev-parse "$c^2") || die "lane .: cannot read the commit ${c} promoted"
    rows=$(jq -r '.[]' <<<"$subs")
    while IFS= read -r s; do
      [ -z "$s" ] || subrows+="${s}"$'\t'"${t}"$'\t'"${ROOT_VERSION:-}"$'\n'
    done <<<"$rows"
  fi
  subrows+=$(half_rows "$state" "$plan") || exit 1
  lacking=$(subs_lacking "$subrows" incomplete)
  if [ -n "$lacking" ]; then
    poll "every dev release run, as a subpackage's newest dev change has no dev build on npm" 2 pending_runs
    git fetch --quiet --force --tags origin '+refs/heads/dev:refs/remotes/origin/dev' || die "cannot fetch dev"
    waited=1
  fi
  assess() { # sets need and lacking from dev as last fetched
    need=""
    lacking=$(subs_lacking "$subrows")
    while read -r s st c; do
      [ -n "$s" ] || continue
      note "subpackage ${s}: dev's change ${c} has no dev build on npm$([ "$st" = incomplete ] || echo " above the version")"
    done <<<"$lacking"
    while IFS=$'\t' read -r key r v; do
      p=$(git rev-parse "$r^2") || die "lane ${key}: cannot read the commit ${r} promoted"
      if has_dev_above "$key" "$(core "$v")"; then
        gha_say 'lane %s: dev already ranks above %s' "${key}" "${v}"
      elif built_past "$key" "$p"; then
        note "lane ${key}: dev holds a build past the promoted commit numbered below ${v}"
        need="${need}${key} "
      else
        gha_say 'lane %s: dev holds no build past the promoted commit' "${key}"
      fi
    done <<<"$plan"
  }
  assess
  # Queueing the renumber run cancels a dev run pending in its concurrency
  # group, so it is dispatched only once no dev run is unfinished; a run that
  # finished meanwhile may already rank dev above the version.
  while :; do
    if { [ -n "$need" ] || [ -n "$lacking" ]; } && [ -z "$waited" ]; then
      poll "every dev release run, before the renumber run joins their concurrency group" 2 pending_runs
      git fetch --quiet --force --tags origin '+refs/heads/dev:refs/remotes/origin/dev' || die "cannot fetch dev"
      assess
    fi
    if [ -n "$need" ] || [ -n "$lacking" ]; then break; fi
    settle_dev_head
    [ -n "$dev_moved" ] || return 0
    waited=""
    assess
  done
  read_floor=0
  dispatch_wait renumber mode=renumber
  renumber_run=$run_id
  case "$run_conclusion" in
    success) verdict_run=$run_id ;;
    # A dev run queued behind the renumber run replaced it in the group, and
    # numbers dev's head itself.
    cancelled) poll "every dev release run, as renumber run ${run_id} was cancelled" 2 pending_runs ;;
    *) die "renumber run ${run_id} concluded '${run_conclusion}', so the stable publish stays held" ;;
  esac
  # The renumber run's publish starts a propagation of its own.
  REGISTRY_WAITED=0
  settle_dev_head
  [ -n "$verdict_run" ] || verdict_run=$settled_run
  # A lane the run that numbered dev held back at its build gets no dev build
  # above the version, so this run holds it back too and its siblings publish.
  held_by_dev() { # <lane> -> 0 once the lane is in holds, 1 when that run did not hold it back
    [ "$1" != . ] && [ -n "$verdict_run" ] || return 1
    [ "$(jq -r --arg k "$1" 'has($k)' <<<"$holds")" = false ] || return 0
    code=$(run_held "$verdict_run" "$1") || die "lane ${1}: cannot read run ${verdict_run}'s resolve verdict for it, so the stable publish stays held"
    [ -n "$code" ] || return 1
    gha_annotate warning "[%s] lane %s: held back, because dev run %s held its build back, so no dev build of it ranks above this run's version. The lane publishes from the first stable run after a dev build of it resolves." \
      "${code}" "${1}" "${verdict_run}"
    holds=$(jq -c --arg k "$1" --arg c "$code" '. + {($k): $c}' <<<"$holds")
  }
  half_lane() { # <subpackage dir> -> the planned nested lane whose half it is, nothing for a root subpackage
    local k
    while IFS=$'\t' read -r k _; do
      if [ "$k" != . ] && [ "$1" = "$k/web" ]; then
        echo "$k"
        return 0
      fi
    done <<<"$plan"
  }
  while IFS=$'\t' read -r key r v; do
    p=$(git rev-parse "$r^2") || die "lane ${key}: cannot read the commit ${r} promoted"
    built_past "$key" "$p" || continue
    if has_dev_above "$key" "$(core "$v")"; then
      gha_say 'lane %s: dev now ranks above %s' "${key}" "${v}"
    else
      held_by_dev "$key" || die "lane ${key}: renumber run ${renumber_run} left no dev build above ${v}"
    fi
  done <<<"$plan"
  # Before the npm wait, which a held lane's half would only run out.
  if [ -n "$verdict_run" ] && [ -n "$(while IFS=$'\t' read -r s t v; do half_lane "$s"; done <<<"$subrows")" ]; then
    lacking=$(subs_lacking "$subrows")
    while read -r s st c; do
      [ -z "$s" ] || [ -z "$(half_lane "$s")" ] || held_by_dev "$(half_lane "$s")" || true
    done <<<"$lacking"
  fi
  if [ "$holds" != '{}' ]; then
    subrows=$(while IFS=$'\t' read -r s t v; do
      [ -n "$s" ] || continue
      key=$(half_lane "$s")
      [ -n "$key" ] && [ "$(jq -r --arg k "$key" 'has($k)' <<<"$holds")" = true ] || printf '%s\t%s\t%s\n' "$s" "$t" "$v"
    done <<<"$subrows")
  fi
  # npm's packument can trail a publish by minutes. A subs_lacking that
  # cannot tell ends the wait, and the call after it dies saying so.
  subs_served() { [ -z "$(subs_lacking "$subrows")" ]; }
  REGISTRY_WAIT_SECONDS=$NPM_SCAN_SECONDS await_registry "every subpackage's dev build on npm" subs_served || true
  lacking=$(subs_lacking "$subrows")
  while read -r s st c; do
    [ -n "$s" ] || continue
    die "subpackage ${s}: renumber run ${renumber_run} left dev's change ${c} with no dev build on npm$([ "$st" = incomplete ] || echo " above the version"), so the stable publish stays held"
  done <<<"$lacking"
  [ "$holds" = '{}' ] || out "held=${holds}"
}

# The commit a renumber run numbers and tags must be the same one, so this
# checks the lane's newest dev build out before the job computes its version.
# EXPECT_COMMIT: the build an earlier job numbered; a newer one refuses.
cmd_renumber_target() {
  local key="${LANE_KEY:?}" d_tag d
  d_tag=$(nearest_dev_tag HEAD "$key") || die "cannot read lane ${key}'s dev tags"
  if [ -z "$d_tag" ]; then
    note "lane ${key}: this branch has no dev build, so nothing is renumbered"
    out "commit="
    return 0
  fi
  d=$(git rev-list -n1 "$d_tag")
  [ -z "${EXPECT_COMMIT:-}" ] || [ "$d" = "$EXPECT_COMMIT" ] \
    || die "lane ${key}: the newest build is now ${d_tag} at ${d}, not the ${EXPECT_COMMIT} this run numbered. Rerun the renumber."
  git checkout --quiet --detach "$d"
  gha_say "lane %s: renumbering %s's build at %s" "${key}" "${d_tag}" "${d}"
  out "commit=${d}"
}

# A git tag cannot move an npm consumer: the package at the build is published
# under the new pre-release and `dev` dist-tag, and read back. npm_dev_state
# reads before the claim, publish_npm_dev writes after it. An existing version
# is accepted only when npm recorded it from this commit.
npm_dev_state() { # <dev tag> <commit> -> "publish" when npm lacks the version, nothing when it holds this commit's; dies otherwise
  local pkg ver="${1#v}" res code head
  pkg=$(jq -r .name package.json) || die "no package.json name to publish ${1} under"
  res=$(http_read "https://registry.npmjs.org/${pkg}/${ver}") || res=$'\n000'
  code=${res##*$'\n'}
  case "$code" in
    404) echo publish ;;
    200)
      head=$(jq -r '.gitHead // ""' <<<"${res%$'\n'*}") || head=""
      [ "$head" = "$2" ] \
        || die "npm ${pkg}@${ver} is already published from '${head:-an unrecorded commit}', not ${2}. A published version never moves, so the build is not renumbered over it."
      note "npm ${pkg}@${ver} already published from ${2}"
      ;;
    *) die "npm cannot tell whether ${pkg}@${ver} exists (HTTP ${code}), so ${1} is not published or tagged" ;;
  esac
}
publish_npm_dev() { # <dev tag> <npm_dev_state's answer>
  local pkg ver="${1#v}"
  pkg=$(jq -r .name package.json) || die "no package.json name to publish ${1} under"
  if [ "$2" = publish ]; then
    npm pkg set version="$ver"
    npm publish --access public --tag dev
  fi
  npm_answers "$pkg" "$ver" || die "npm ${pkg}@${ver} does not read back, so ${1} is not published"
}

carries_lower() { # <key> <dev tag> <commit> -> 0 when the commit also carries a lower dev tag of the lane
  local name c tags
  tags=$(tags_of "$(dev_re "$1")") || die "cannot read lane ${1}'s dev tags"
  while read -r name c; do
    [ -n "$name" ] && [ "$c" = "$3" ] && tag_gt "$2" "$name" && return 0
  done <<<"$tags"
  return 1
}
renumber_build() { # <key> <new dev version> -> the build at HEAD to renumber, or nothing when it already ranks there
  local key=$1 new=$2 d_tag d
  [ "${CHANNEL:-}" = dev ] || die "renumber runs on the dev channel only"
  [[ $new =~ $(dev_re "$key") ]] || die "'${new}' is not a dev version of lane ${key}"
  d_tag=$(nearest_dev_tag HEAD "$key") || die "cannot read lane ${key}'s dev tags"
  if [ -z "$d_tag" ]; then
    note "lane ${key}: this branch has no dev build, so nothing is renumbered"
    return 0
  fi
  d=$(git rev-list -n1 "$d_tag")
  [ "$d" = "$(git rev-parse HEAD)" ] \
    || die "lane ${key}: ${new} was computed at HEAD, but the newest build is ${d_tag} at ${d}. Check that build out first."
  # compute.sh answers the build's own newest tag only when that claim is
  # unproven (UNPROVEN). It is a renumber's own when the build also carries the
  # lower number it lifts; a dev release run's claim is that run's to finish.
  if [ "$d_tag" = "$new" ]; then
    carries_lower "$key" "$new" "$d" \
      || die "lane ${key}: ${new} at ${d} is a dev release run's unfinished claim, so it is not renumbered. Rerun all jobs of that run, then rerun this renumber."
    printf '%s\n' "$d"
    return 0
  fi
  if ! gt "$(core "$new")" "$(core "$d_tag")"; then
    note "lane ${key}: ${d_tag} already ranks at or above ${new}, so nothing is renumbered"
    return 0
  fi
  printf '%s\n' "$d"
}

# The job that ran the cliff config holds no write scope, so it hands the
# version and build to the job that tags: through job outputs for the TS
# root, through an artifact per matrix leg.
cmd_renumber_handoff() {
  local key="${LANE_KEY:?}" new="${DEV_VERSION:?}" d
  d=$(renumber_build "$key" "$new") || exit 1
  [ -n "$d" ] || return 0
  gha_say 'lane %s: %s for the build at %s goes to the tagging job' "${key}" "${new}" "${d}"
  out "version=${new}" "commit=${d}"
}

# A handoff was written by a job that ran the repository's config, so it is
# read as data and refused unless it is a version and a full commit id.
cmd_handoff_read() { # <file>
  local v c
  v=$(jq -er '.version | strings' "$1") || die "handoff ${1} carries no version"
  c=$(jq -er '.commit | strings' "$1") || die "handoff ${1} carries no commit"
  [ -z "$c" ] || [[ $c =~ ^[0-9a-f]{40}$ ]] || die "handoff commit '${c}' is not a commit id"
  [ -z "$v" ] || [[ $v =~ ^[A-Za-z0-9._/-]+$ ]] || die "handoff version '${v}' is not a version"
  [ -z "$c" ] || [ -n "$v" ] || die "handoff names the build ${c} with no version"
  out "version=${v}" "commit=${c}"
}

handoff_name() { # <prefix> <id> -> an artifact name unique per id, which may hold a slash
  printf '%s-%s\n' "$1" "$(printf '%s' "$2" | sha256sum | cut -c1-16)"
}

# A lane's version is also its half's npm version, so before the lane's tag it
# is refused when npm serves it from another commit, or when it does not rank
# above every version npm holds from outside this repository (the package's
# history from before it moved here), which <lane>/.first-version seeds past.
cmd_half_free() { # <lane> <lane tag> <commit>
  local lane=$1 tag=$2 commit=$3 manifest pkg ver res code doc at v h top="" a b c
  has_path "$commit" "$lane/web/jsr.json" || return 0
  manifest=$(git show "$commit:$lane/web/package.json") || die "no ${lane}/web/package.json at ${commit}"
  if [ "$(jq -r '.private // false' <<<"$manifest")" = true ]; then
    note "lane ${lane}: its half is private, so npm holds none of its versions"
    return 0
  fi
  pkg=$(jq -er '.name | strings' <<<"$manifest") || die "${lane}/web/package.json at ${commit} names no package"
  ver=${tag##*/}
  ver=${ver#v}
  res=$(http_read "https://registry.npmjs.org/${pkg}") || res=$'\n000'
  code=${res##*$'\n'}
  case "$code" in
    404) return 0 ;;
    200) doc=${res%$'\n'*} ;;
    *) die "npm cannot tell which versions of ${pkg} exist (HTTP ${code}), so ${tag} is not tagged" ;;
  esac
  at=$(jq -r --arg v "$ver" '.versions // {} | if has($v) then "at " + (.[$v].gitHead // "") else "" end' <<<"$doc") \
    || die "npm's answer for ${pkg} is not a packument, so ${tag} is not tagged"
  if [ -n "$at" ]; then
    [ "${at#at }" = "$commit" ] \
      || die "npm already serves ${pkg}@${ver} from '${at#at }', not ${commit}, so ${tag} is not tagged"
    note "npm ${pkg}@${ver} is already published from ${commit}"
    return 0
  fi
  while read -r v h; do
    [ -n "$v" ] || continue
    # A version published from a commit of this repository is the lane's own,
    # which may rank anywhere; only the others bound it.
    if [ -n "$h" ] && has_commit "$h"; then continue; fi
    if [ -z "$top" ] || gt "$(core "$v")" "$top"; then top=$(core "$v"); fi
  done < <(jq -r '.versions // {} | to_entries[] | "\(.key) \(.value.gitHead // "")"' <<<"$doc")
  if [ -n "$top" ] && ! gt "$(core "$tag")" "$top"; then
    IFS=. read -r a b c <<<"$top"
    die "npm holds ${pkg}@${top} from outside this repository, so ${tag} would not rank above it. Before the lane's first stable tag, commit ${lane}/.first-version holding v${a}.${b}.$((c + 1)) or higher."
  fi
}

# After LANE_KEY's renumber, at the build renumber-target checked out: each of
# its subpackages (a lane's: its half) the barrier finds without a dev build,
# or below the pending version, is published from this build under its newest
# dev tag.
cmd_renumber_subpackages() {
  local state="${STATE:?}" key="${LANE_KEY:-.}" d_tag r v t="" s st c dirs='[]' all='[]' rows who="the root's"
  [ "${CHANNEL:-}" = dev ] || die "renumber runs on the dev channel only"
  [ "$key" = . ] || who="lane ${key}'s"
  d_tag=$(nearest_dev_tag HEAD "$key") || die "cannot read lane ${key}'s dev tags"
  [ -n "$d_tag" ] && [ "$(git rev-list -n1 "$d_tag")" = "$(git rev-parse HEAD)" ] \
    || die "HEAD is not ${who} newest dev build. Check that build out with renumber-target first."
  r=$(jq -r --arg k "$key" '.[$k].commit // ""' <<<"$state")
  v=$(jq -r --arg k "$key" '.[$k].version // ""' <<<"$state")
  [ -z "$r" ] || t=$(git rev-parse "$r^2")
  if [ "$key" = . ]; then
    all=$(subpackages_at HEAD) || die "cannot list the subpackages of the build ${d_tag}"
  elif has_path HEAD "$key/web/jsr.json"; then
    all=$(jq -cn --arg d "$key/web" '[$d]')
  fi
  rows=$(jq -r '.[]' <<<"$all")
  while IFS= read -r s; do
    [ -n "$s" ] || continue
    st=$(sub_dev_state "$s" "$t" "${v:-v0.0.0}") || die "subpackage ${s}: cannot tell whether npm serves its newest dev build"
    [ "$st" != ok ] || continue
    c=${st#* }
    if ! is_ancestor "$c" HEAD; then
      note "subpackage ${s}: dev's change ${c} is newer than the build ${d_tag}, so that change's own dev run publishes it"
      continue
    fi
    dirs=$(jq -c --arg s "$s" '. + [$s]' <<<"$dirs")
    gha_say "subpackage %s: publishing the build %s for dev's change %s" "${s}" "${d_tag}" "${c}"
  done <<<"$rows"
  out "version=${d_tag}" "dirs=${dirs}"
}

# A version tag serving another digest is another build's published version.
retag_state() { # <repository> <digest> <new tag> <commit> -> "write" when the tag is absent, nothing when it serves the digest; dies otherwise
  local served
  served=$(ghcr_state "$1" "$3") || die "cannot tell whether ghcr.io/${1}:${3} exists, because ${served}, so it is not written"
  if [ "$served" = "$2" ]; then
    note "ghcr.io/${1}:${3} already serves the build at ${4}"
  elif [ "$served" != absent ]; then
    die "ghcr.io/${1}:${3} already serves ${served}, not the build at ${4} (${2}). A published version never moves, so the build is not renumbered over it."
  else
    echo write
  fi
}
retag() { # <repository> <digest> <new tag>
  local meta got
  meta=$(mktemp "${RUNNER_TEMP:-/tmp}/renumber-meta.XXXXXX")
  docker buildx imagetools create --metadata-file "$meta" -t "ghcr.io/${1}:${3}" "ghcr.io/${1}@${2}"
  got=$(jq -r '."containerimage.descriptor".digest' "$meta")
  rm -f "$meta"
  [ "$got" = "$2" ] || die "re-tagging ${2} as ${1}:${3} changed the digest to ${got}"
}

# Every read and refusal comes first, then the claim (the tag), the writes
# under the version, and the receipt that proves them, so a refused claim
# writes nothing and a failed write leaves the claim for compute.sh to resume.
cmd_renumber() {
  local key="${LANE_KEY:?}" new="${DEV_VERSION:?}" repo="${GITHUB_REPOSITORY:?}" d digest names n state w rc npm=""
  local -a writes=()
  d=$(renumber_build "$key" "$new") || exit 1
  [ -n "$d" ] || return 0
  if [ "$key" = . ] && [ "${REPO_TYPE:-}" = docker ]; then
    digest=$(ghcr_digest "${IMAGE:?}" "sha-${d}")
    [ -n "$digest" ] || die "ghcr.io/${IMAGE}:sha-${d} does not exist, and renumber re-tags an existing build but never builds one"
    w=$(retag_state "$IMAGE" "$digest" "$new" "$d") || exit 1
    [ -z "$w" ] || writes+=("$IMAGE $digest $new")
    # Each runner image the build published (runner_images.py) takes <name>-<new>.
    names=$(git ls-tree -r --name-only "$d" -- images | sed -n 's|^images/\([^/]*\)/Dockerfile$|\1|p') \
      || die "cannot list the runner images at ${d}"
    for n in $names; do
      rc=0
      state=$(ghcr_state "${IMAGE}-runner" "${n}-sha-${d}") || rc=$?
      case "$rc" in
        0) ;;
        2) die "cannot read ghcr.io/${IMAGE}-runner:${n}-sha-${d}, because ${state}, so ${new} is not tagged. GHCR refuses an anonymous read of a private package: its owner makes it public in the package settings" ;;
        *) die "cannot read ghcr.io/${IMAGE}-runner:${n}-sha-${d}, because ${state}, so ${new} is not tagged" ;;
      esac
      [ "$state" != absent ] || die "ghcr.io/${IMAGE}-runner:${n}-sha-${d} does not exist, and renumber re-tags an existing build but never builds one"
      w=$(retag_state "${IMAGE}-runner" "$state" "${n}-${new}" "$d") || exit 1
      [ -z "$w" ] || writes+=("${IMAGE}-runner $state ${n}-${new}")
    done
  fi
  if [ "$key" = . ] && [ "${REPO_TYPE:-}" = ts ]; then
    npm=$(npm_dev_state "$new" "$d") || exit 1
  elif [ "$key" != . ]; then
    cmd_half_free "$key" "$new" "$d"
  fi
  tag_ref "$repo" "$new" "$d" || die "tag ${new} is not at ${d}, so the build is not renumbered (tag_ref rc $?)"
  for w in "${writes[@]}"; do
    # shellcheck disable=SC2086 # three words
    retag $w
  done
  if [ "$key" = . ] && [ "${REPO_TYPE:-}" = ts ]; then
    publish_npm_dev "$new" "$npm"
  fi
  # A tag that is its own publication (not claims_proof) goes with a failed
  # receipt, which the audit would read as a hand-made tag.
  if ! gh api -X POST "repos/${repo}/statuses/${d}" -f state=success -f context="${TAG_RECEIPT_PREFIX}${new}" \
    -f description="created by the dev renumber run" \
    -f target_url="${GITHUB_SERVER_URL:-https://github.com}/${repo}/actions/runs/${GITHUB_RUN_ID:-0}" >/dev/null; then
    if ! claims_proof "$key" && [ "$TAG_CREATED" = true ]; then
      gh api -X DELETE "repos/${repo}/git/refs/tags/${new}" >/dev/null
    fi
    die "receipt for ${new} not recorded"
  fi
  gha_say 'lane %s: the build at %s is now also %s' "${key}" "${d}" "${new}"
}

case "${1:-}" in
  pending | publish | hold | ahead | halves | number | receipts | renumber | claims) "cmd_$1" ;;
  barrier)
    rc=0
    timeout --kill-after=10 "$BARRIER_SECONDS" "$BASH" "${BASH_SOURCE[0]}" barrier-wait || rc=$?
    case "$rc" in
      0) ;;
      124 | 137) die "gave up waiting, because the barrier passed its ${BARRIER_SECONDS} s deadline. The stable publish stays held." ;;
      *) exit "$rc" ;;
    esac
    ;;
  barrier-wait) cmd_barrier ;;
  kind-note) cmd_kind_note ;;
  renumber-target) cmd_renumber_target ;;
  renumber-handoff) cmd_renumber_handoff ;;
  renumber-subpackages) cmd_renumber_subpackages ;;
  half-free)
    [ "$#" -eq 4 ] || die "usage: release-state.sh half-free <lane> <tag> <commit>"
    cmd_half_free "$2" "$3" "$4"
    ;;
  resolve)
    [ "$#" -eq 3 ] || die "usage: release-state.sh resolve <lane> <owner/repo>"
    cmd_resolve "$2" "$3"
    ;;
  resolve-lanes) cmd_resolve_lanes ;;
  verdict)
    [ "$#" -eq 4 ] || die "usage: release-state.sh verdict <lane> <verdict file> <commit>"
    cmd_verdict "$2" "$3" "$4"
    ;;
  handoff-read) cmd_handoff_read "${2:?usage: release-state.sh handoff-read <file>}" ;;
  dev-line)
    [ "$#" -eq 4 ] || die "usage: release-state.sh dev-line <lane> <stable tag> <commit>"
    stable_contains_dev_line "$2" "$3" "$4"
    ;;
  handoff-name) handoff_name "${2:?usage: release-state.sh handoff-name <prefix> <id>}" "${3:?usage: release-state.sh handoff-name <prefix> <id>}" ;;
  signing-window) signing_window "${2:?usage: release-state.sh signing-window <tag>}" ;;
  release-digest) release_digest "${2:?usage: release-state.sh release-digest <tag>}" ;;
  security-shas) security_shas "${2:-}" ;;
  receipt | readback | provenance | complete)
    cmd="cmd_$1"
    shift
    "$cmd" "$@"
    ;;
  *) die "usage: release-state.sh claims|pending|kind-note|publish|ahead|halves|number|receipts|receipt|readback|provenance|complete|barrier|renumber-target|renumber-handoff|renumber-subpackages|half-free|resolve|resolve-lanes|verdict|handoff-read|handoff-name|dev-line|renumber|signing-window|release-digest|security-shas" ;;
esac
