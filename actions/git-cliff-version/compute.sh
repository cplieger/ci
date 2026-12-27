#!/usr/bin/env bash
# Version arithmetic for the release channels, configured by environment
# (CHANNEL, LANE, GO_LANES_JSON, REPO_TYPE for the root, CLIFF_BIN,
# PENDING_VERSION, PENDING_COMMIT, PENDING_IN_RANGE, UNPROVEN); results go to
# $GITHUB_OUTPUT.
# `compute.sh pending-version <commit> [lane]` prints a pending promotion's
# version instead. Callers: action.yml, scripts/release-state.sh,
# test-cliff-bump-semantics.sh.
set -euo pipefail

# shellcheck source=SCRIPTDIR/../../scripts/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts/gha-log.sh"
# shellcheck source=SCRIPTDIR/../../scripts/go-module-path.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts/go-module-path.sh"
# shellcheck source=SCRIPTDIR/../../scripts/scope-attribution.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts/scope-attribution.sh"
# shellcheck source=SCRIPTDIR/../../scripts/release-tag.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts/release-tag.sh"

PENDING_OF=""
case "${1:-}" in
  "") ;;
  pending-version)
    PENDING_OF="${2:-}"
    [ -n "$PENDING_OF" ] || {
      echo "::error::usage: compute.sh pending-version <commit> [lane]"
      exit 1
    }
    LANE="${3:-${LANE:-}}"
    ;;
  *)
    gha_annotate error "unknown compute.sh command '%s'" "$1"
    exit 1
    ;;
esac

CHANNEL="${CHANNEL:-stable}"
LANE="${LANE:-}"
GO_LANES_JSON="${GO_LANES_JSON:-[]}"
REPO_TYPE="${REPO_TYPE:-}"
CLIFF_BIN="${CLIFF_BIN:-git-cliff}"
UNPROVEN="${UNPROVEN:-}"

case "$CHANNEL" in
  dev | stable) ;;
  *)
    gha_annotate error "channel must be 'dev' or 'stable', got '%s'" "${CHANNEL}"
    exit 1
    ;;
esac

# The tag universe is stable versions only, anchored at both ends: a lane tag
# (yamlenv/v1.0.0) and any pre-release (v1.3.0-dev.7, v1.3.0-rc.1) must stay
# invisible to the version base, or the next stable version would be computed
# from them. The same exact regex filters the anchor tags below.
if [ -n "$LANE" ]; then
  PATTERN=$(release_tag_re stable "$LANE")
  PREFIX="${LANE}/"
  ARGS=(--tag-pattern "$PATTERN")
  # The synced config's initial_tag is root-shaped and would fail the pattern.
  # git-cliff reads it only while the lane has no stable tag, so a committed
  # <lane>/.first-version, read at the revision numbered, seeds the lane's
  # first version (a package that already holds v1.x on npm continues there).
  SEED_AT="${PENDING_OF:-HEAD}"
  FIRST=v1.0.0
  if ! seed_entry="$(git ls-tree --name-only "$SEED_AT" -- "${LANE}/.first-version")"; then
    gha_annotate error 'git cannot read %s/.first-version at %s' "${LANE}" "${SEED_AT}"
    exit 1
  fi
  if [ -n "$seed_entry" ]; then
    FIRST="$(git show "${SEED_AT}:${LANE}/.first-version")"
    if ! [[ $FIRST =~ $(release_tag_re stable) ]]; then
      gha_annotate error "%s/.first-version holds '%s', not one line vX.Y.Z" "${LANE}" "${FIRST}"
      exit 1
    fi
  fi
  export GIT_CLIFF__BUMP__INITIAL_TAG="${LANE}/${FIRST}"
else
  PATTERN=$(release_tag_re stable)
  PREFIX=""
  ARGS=(--tag-pattern "$PATTERN")
  case "$REPO_TYPE" in
    docker | go | ts | none) ;;
    *)
      gha_annotate error "repo-type must be docker, go, ts or none for the root version, got '%s'" "${REPO_TYPE}"
      exit 1
      ;;
  esac
fi

# The dev counter reads existing tags, so a shallow or stale tag list would
# reuse a taken number.
git fetch --tags --quiet origin 2>/dev/null || true

err="$(mktemp)"
trap 'rm -f "$err" "$err.embeds" "$err.owned" "$err.skips" "$err.msgs"' EXIT

nearest_tag() { # <regex> -> the tag matching it on the commit nearest HEAD, or nothing; fails when git cannot list the tags or walk HEAD
  local -A tag_at=()
  local name obj peeled commit refs revs
  refs="$(git for-each-ref refs/tags --format='%(refname:strip=2) %(objectname) %(*objectname)')" || return 1
  while read -r name obj peeled; do
    [[ $name =~ $1 ]] || continue
    [[ " $UNPROVEN " != *" $name "* ]] || continue
    tag_at["${peeled:-$obj}"]="$name"
  done <<<"$refs"
  [ "${#tag_at[@]}" -gt 0 ] || return 0
  revs="$(git rev-list --topo-order HEAD)" || return 1
  while read -r commit; do
    if [ -n "${tag_at[$commit]:-}" ]; then
      printf '%s' "${tag_at[$commit]}"
      return 0
    fi
  done <<<"$revs"
}

patch_bump() { # vX.Y.Z (with optional lane prefix) -> vX.Y.(Z+1)
  local bare="${1#"$PREFIX"v}" major minor patch
  IFS=. read -r major minor patch <<<"$bare"
  printf '%sv%s.%s.%s' "$PREFIX" "$major" "$minor" "$((patch + 1))"
}
dev_version() { # base -> base-dev.<count of existing base-dev.N tags + 1>; fails when git cannot list the tags
  local n=0 tags
  tags="$(release_dev_tags_of "$1")" || return 1
  [ -z "$tags" ] || n=$(wc -l <<<"$tags")
  printf '%s%s%s' "$1" "$RELEASE_DEV_MARK" "$((n + 1))"
}

# ── Every version below matches PATTERN ─────────────────────────────────────
semver() { # <version> -> "X Y Z" in base 10
  local bare="${1#"$PREFIX"v}" major minor patch
  IFS=. read -r major minor patch <<<"$bare"
  printf '%s %s %s' "$((10#$major))" "$((10#$minor))" "$((10#$patch))"
}
version_gt() { # <a> <b> -> status 0 when a ranks above b
  local -a a b
  local i
  read -ra a <<<"$(semver "$1")"
  read -ra b <<<"$(semver "$2")"
  for i in 0 1 2; do
    if [ "${a[i]}" -ne "${b[i]}" ]; then
      [ "${a[i]}" -gt "${b[i]}" ]
      return
    fi
  done
  return 1
}
raise() { # <version> <major|minor> -> the next version of that kind
  local -a v
  read -ra v <<<"$(semver "$1")"
  if [ "$2" = major ]; then
    printf '%sv%s.0.0' "$PREFIX" "$((v[0] + 1))"
  else
    printf '%sv%s.%s.0' "$PREFIX" "${v[0]}" "$((v[1] + 1))"
  fi
}
level_between() { # <from> <to> -> the largest component <to> raises over <from>
  local -a a b
  read -ra a <<<"$(semver "$1")"
  read -ra b <<<"$(semver "$2")"
  if [ "${b[0]}" -gt "${a[0]}" ]; then
    echo major
  elif [ "${b[0]}" -lt "${a[0]}" ]; then
    echo none
  elif [ "${b[1]}" -gt "${a[1]}" ]; then
    echo minor
  elif [ "${b[1]}" -eq "${a[1]}" ] && [ "${b[2]}" -gt "${a[2]}" ]; then
    echo patch
  else
    echo none
  fi
}
stable_tags() { # -> "<tag> <commit>" per stable tag of the lane, all refs; fails when git cannot list the tags
  local name obj peeled refs
  refs="$(git for-each-ref refs/tags --format='%(refname:strip=2) %(objectname) %(*objectname)')" || return 1
  while read -r name obj peeled; do
    [[ $name =~ $PATTERN ]] || continue
    printf '%s %s\n' "$name" "${peeled:-$obj}"
  done <<<"$refs"
}
tags_in_range() { # <from> <to> -> "<tag> " per stable tag of the lane on a commit of from..to; fails when git cannot list the range or the tags
  local -A in_range=()
  local c name commit revs tags
  revs="$(git rev-list "$1..$2")" || return 1
  while IFS= read -r c; do
    [ -n "$c" ] || continue
    in_range["$c"]=1
  done <<<"$revs"
  tags="$(stable_tags)" || return 1
  while read -r name commit; do
    [ -n "$name" ] || continue
    [ -z "${in_range[$commit]:-}" ] || printf '%s ' "$name"
  done <<<"$tags"
}
is_ancestor() { # <a> <b> -> 0 when a is an ancestor of b, 1 when not; exits when git cannot tell
  local rc=0
  git merge-base --is-ancestor "$1" "$2" || rc=$?
  if [ "$rc" -gt 1 ]; then
    gha_annotate error 'git cannot tell whether %s is an ancestor of %s' "${1}" "${2}"
    exit 1
  fi
  return "$rc"
}
# A break the scope hands another lane is withdrawn from this unit's range. A
# scope naming a lane whose own release counts nothing from the commit names no
# lane the break can reach, so it stays attributed by path, as for no scope.
withhold() { # <message> <unit> <sha> <from> <to>: HELD_SUBJECT holds the subject this unit takes in place of <message>, or nothing; exits when the scope's lane cannot be asked whether it counts the commit
  local rc=0
  withheld_break "$@" || rc=$?
  case "$rc" in
    0)
      gha_annotate notice '%s marks a break its scope gives %s, so %s counts it as a change without the break' \
        "$3" "$HELD_SCOPE" "${LANE:-the root}" >&2
      ;;
    2)
      gha_annotate notice '%s declares a break scoped to %s, whose own release counts no change from it, so the break stays attributed by path and %s takes it' \
        "$3" "$HELD_SCOPE" "${LANE:-the root}" >&2
      ;;
    3)
      gha_annotate error 'cannot tell whether %s is a change %s counts, so the break it declares cannot be attributed' \
        "$3" "$HELD_SCOPE"
      exit 1
      ;;
  esac
}
# git-cliff supplies the change level only, read as its proposal against its
# own base under the repo's [bump] rules (a 0.x breaking change is a minor on
# cliff-alpha). An empty <from> means no stable tag, so git-cliff reads <to>'s
# whole history and answers its initial_tag. Invariant: no stable tag sits
# inside a range (main's rise along its chain, dev commits carry none);
# git-cliff would split there, so refuse.
cliff_level() { # <from> <to> -> sets LEVEL and CLIFF_VERSION (its proposal)
  local ctx fields prev ver tagged to
  local -a range
  # git-cliff takes a single revision as a commit id only.
  to="$(git rev-parse --verify "$2^{commit}")" || {
    gha_annotate error 'git cannot resolve %s to a commit, so git-cliff has no revision to read' "${2}"
    exit 1
  }
  range=("$to")
  if [ -n "$1" ]; then
    range=("$1..$2")
    tagged="$(tags_in_range "$1" "$2")" || {
      gha_annotate error 'git cannot list the stable tags or the commits of %s' "${range[*]}"
      exit 1
    }
    if [ -n "$tagged" ]; then
      gha_annotate error 'stable tags %ssit inside %s, so no change level is read across them' "${tagged}" "${range[*]}"
      exit 1
    fi
  fi
  # git-cliff counts only the commits go-modules.sh commits gives this module,
  # and one changing only an embedded doc of it ships (go-embeds.py).
  local -a with=() skip=()
  local msg sha rec unit=. lanes="$GO_LANES_JSON"
  local -A skipped=()
  if [ -n "$LANE" ]; then
    unit="$LANE"
    lanes="$(jq -cn --arg l "$LANE" '[$l]')"
  fi
  load_lane_scopes "$GO_LANES_JSON" "${GIT_CLIFF_CONFIG:-cliff.toml}" || {
    gha_annotate error "GO_LANES_JSON must be a JSON array of lane dirs, got '%s'" "${GO_LANES_JSON}"
    exit 1
  }
  if ! GO_LANES_JSON="$lanes" REPO_TYPE="$REPO_TYPE" bash "$(dirname "${BASH_SOURCE[0]}")/../../scripts/go-modules.sh" \
    commits "$1" "$to" "$unit" >"$err.owned"; then
    gha_annotate error 'cannot tell which commits of %s belong to %s' "${range[*]}" "${LANE:-the root}"
    exit 1
  fi
  python3 "$(dirname "${BASH_SOURCE[0]}")/../../scripts/go-embeds.py" --with-commits "${range[0]}" \
    --owned "$err.owned" --skips "$err.skips" --config "${GIT_CLIFF_CONFIG:-cliff.toml}" >"$err.embeds" || {
      gha_annotate error 'cannot read the //go:embed directives over %s' "${range[*]}"
      exit 1
    }
  while IFS= read -r sha; do
    skip+=(--skip-commit "$sha")
    skipped["$sha"]=1
  done <"$err.skips"
  if ! read_cliff_breaks "$err.embeds" "$CLIFF_BIN" "${ARGS[@]}" "${skip[@]}" "${range[@]}" 2>"$err"; then
    gha_annotate error 'git-cliff --context failed over %s, so which commits declare a break is unknown:' "${range[*]}"
    sed 's/^/  /' "$err" >&2 || true
    exit 1
  fi
  # Each go-embeds.py record is a sha and then the message: git-cliff takes the
  # message, withhold the sha to ask whose break it carries.
  while IFS= read -r -d '' rec; do
    sha="${rec%%$'\n'*}" msg="${rec#*$'\n'}"
    withhold "$msg" "$unit" "$sha" "$1" "$to"
    with+=(--with-commit "${HELD_SUBJECT:-$msg}")
  done <"$err.embeds"
  if ! git log -z --reverse --format='%H%n%B' "${range[@]}" -- >"$err.msgs"; then
    gha_annotate error 'git cannot read the commit messages of %s' "${range[*]}"
    exit 1
  fi
  # The rest of the range git-cliff reads for itself, so a break this unit must
  # not take is withdrawn here: the commit is skipped and handed back without
  # its marker, still a change for this unit at its own type's level. Only the
  # shas go-embeds.py left out of the skips reach this, and a re-handed subject
  # carries no sha for the config's path filters to reject: were those skips
  # narrowed to doc-only commits, another lane's breaking commits would be added
  # here as changes of this unit, at their own type's level.
  while IFS= read -r -d '' rec; do
    sha="${rec%%$'\n'*}"
    [ -z "${skipped[$sha]:-}" ] || continue
    withhold "${rec#*$'\n'}" "$unit" "$sha" "$1" "$to"
    [ -n "$HELD_SUBJECT" ] || continue
    skip+=(--skip-commit "$sha")
    with+=(--with-commit "$HELD_SUBJECT")
  done <"$err.msgs"
  if ! ctx="$("$CLIFF_BIN" --bump --context "${ARGS[@]}" "${skip[@]}" "${with[@]}" "${range[@]}" 2>"$err")"; then
    gha_annotate error 'git-cliff --bump --context failed over %s:' "${range[*]}"
    sed 's/^/  /' "$err" >&2 || true
    exit 1
  fi
  # '|' rather than a tab: read strips a leading empty field at a whitespace IFS.
  fields="$(jq -r 'if length == 1 then [(.[0].previous.version // ""), (.[0].version // "")] | join("|") else "releases \(length)" end' <<<"$ctx")"
  case "$fields" in
    "releases 0")
      # No release over the whole history means no commit in it releases anything:
      # the line has no version yet. With a tag the count is always one.
      if [ -z "$PENDING_OF" ] && [ -z "$1" ] && [ -z "$H" ]; then
        no_version_yet
      fi
      gha_annotate error 'git-cliff returned no release over %s, expected one' "${range[*]}"
      exit 1
      ;;
    releases*)
      gha_annotate error 'git-cliff returned %s releases over %s, expected one' "${fields#releases }" "${range[*]}"
      exit 1
      ;;
  esac
  IFS='|' read -r prev ver <<<"$fields"
  if ! [[ $ver =~ $PATTERN ]] || { [ -n "$prev" ] && ! [[ $prev =~ $PATTERN ]]; }; then
    gha_annotate error "git-cliff proposed '%s' over '%s', which is not of the form %svX.Y.Z, so it is refused" "${ver}" "${prev:-<none>}" "${PREFIX}"
    exit 1
  fi
  CLIFF_VERSION="$ver"
  LEVEL=none
  if [ -n "$prev" ]; then
    LEVEL="$(level_between "$prev" "$ver")"
  fi
}
# The answer for a line whose commits release nothing yet, such as a new repository's main
# before its first promotion: no version, and release=false tells its caller that this is an
# answer. It ends the run.
no_version_yet() {
  {
    echo "base="
    echo "dev_version="
    echo "latest="
    echo "anchor_sha="
    echo "version="
    echo "release=false"
    echo "h_tag="
    echo "range_from="
    echo "change_level=none"
    echo "declared_refusal="
    echo "declared_refusal_code="
  } >>"$GITHUB_OUTPUT"
  echo "Computed version: none yet (no tag, and no commit that releases anything; channel: ${CHANNEL})"
  exit 0
}
# Which versions a module path can publish: scripts/go-module-path.sh owns the rule and its
# parser. A path with no suffix declares v0 or v1.
declared_major() { # -> "<N> <module path>", N being 0 for a path with no suffix; nothing when the lane is no module; status 1 after writing the `unnumberable` outputs when a go.mod is there and declares no readable path
  local file=go.mod path major code why unreadable
  [ -z "$PREFIX" ] || file="${PREFIX%/}/go.mod"
  git cat-file -e "HEAD:${file}" 2>/dev/null || return 0
  # A go.mod no module path can be read out of is not a module the rule can judge, and the release
  # path asserts the same path with the same parser (scripts/go-module-path.sh), whose stdout on a
  # refusal carries the code and the edit that repairs it.
  path="$(git show "HEAD:${file}" | go_module_path)" || {
    IFS=$'\t' read -r code why <<<"$path"
    unreadable="$(printf '%s at HEAD declares no module path the rule can read, so the major it publishes inside is unknown: it %s' "${file}" "${why}")"
    gha_annotate error '[%s] %s' "${code}" "${unreadable}" >&2
    # Written before the abort, so a caller reading this step's outputs after it failed names
    # this one lane's condition instead of losing every lane's result with the status.
    {
      printf 'unnumberable=%s\n' "${unreadable}"
      printf 'unnumberable_code=%s\n' "${code}"
    } >>"$GITHUB_OUTPUT"
    return 1
  }
  major=0
  case "$path" in
    */v[0-9]*)
      major="${path##*/v}"
      [[ $major =~ ^[0-9]+$ ]] || major=0
      ;;
  esac
  printf '%s %s' "$major" "$path"
}

# The declared major decides which major the version sits in and the change level decides within
# it. A computed major the declared path cannot carry is a refusal and not a clamp: clamping ships
# a break as a minor of the old major.
# The refusal is a result and not an exit, because this step computes the root's candidate before
# anything decides which lanes publish, and because what it costs differs per caller: promote.py
# refuses the promotion for the root and holds the lane for a lane. Two results from one decision
# are set rather than printed, a command substitution losing the refusal with the subshell, and it
# is annotated too, since a release run reads this step's log and not its outputs.
inside_declared_major() { # <version> -> VERSION_IN_DECLARED_MAJOR, DECLARED_REFUSAL, DECLARED_REFUSAL_CODE
  local version="$1" declared="" path="" computed carries fields
  VERSION_IN_DECLARED_MAJOR="$version"
  DECLARED_REFUSAL=""
  DECLARED_REFUSAL_CODE=""
  # Assigned before the read: a command substitution's status is the read's, so an unreadable
  # go.mod would otherwise pass as a lane holding no module.
  fields="$(declared_major)" || exit 1
  read -r declared path <<<"$fields"
  read -r computed _ _ <<<"$(semver "$version")"
  # A lane that publishes no Go module has no major to declare, and its versions are nobody's
  # import path: the rule binds a module path alone.
  [ -n "$declared" ] || return 0
  # A path with no suffix resolves at v0 and v1 alone, so it carries a major of 1 at most.
  carries="$declared"
  if [ "$declared" -eq 0 ]; then
    carries=1
  fi
  if [ "$computed" -lt "$declared" ]; then
    gha_annotate notice 'the module path declares /v%s and no stable v%s exists, so the first release inside it is numbered %sv%s.0.0 rather than %s' \
      "${declared}" "${declared}" "${PREFIX}" "${declared}" "${version}" >&2
    VERSION_IN_DECLARED_MAJOR="${PREFIX}v${declared}.0.0"
    return 0
  fi
  [ "$computed" -gt "$carries" ] || return 0
  # An app's root module is the one nobody imports: it keeps the plain repository path at every
  # major, so a version above what that path carries is right there and docker-release.yaml's
  # root check refuses a /vN suffix instead. The exemption binds this arm alone, the clamp above
  # still raising such a root into a major its path declares. Every other root cuts the vX.Y.Z
  # tag Go resolves against its module path, and release.yaml's go and ts jobs both assert it
  # before they tag; a `none` root computes no version at all.
  [ -n "$LANE" ] || [ "$REPO_TYPE" != docker ] || return 0
  IFS=$'\t' read -r DECLARED_REFUSAL_CODE DECLARED_REFUSAL <<<"$(module_major_refusal "${PREFIX}go.mod" "$path" "$computed" "$version")"
  gha_annotate warning '[%s] %s' "${DECLARED_REFUSAL_CODE}" "${DECLARED_REFUSAL}" >&2
}

promotion_version() { # <H> <level> -> the next major for a breaking range, else the next minor
  if [ "$2" = major ]; then
    raise "$1" major
  else
    raise "$1" minor
  fi
}
# Fixed once: the lowest stable tag on <R> or a descendant published the
# promotion, receipt or not; otherwise the stable run's arithmetic over P..R,
# P being the highest stable tag on any other commit.
# <R>: a promotion release-state.sh pending found affecting the lane.
pending_version_of() { # <R> -> the version the pending promotion publishes
  local r="$1" name commit lowest="" p="" p_commit="" tags
  tags="$(stable_tags)" || {
    gha_annotate error 'git cannot list the tags, so the stable tags on %s are unknown' "${r}"
    exit 1
  }
  while read -r name commit; do
    [ -n "$name" ] || continue
    if is_ancestor "$r" "$commit"; then
      if [ -z "$lowest" ] || version_gt "$lowest" "$name"; then
        lowest="$name"
      fi
    elif [ -z "$p" ] || version_gt "$name" "$p"; then
      p="$name"
      p_commit="$commit"
    fi
  done <<<"$tags"
  if [ -n "$lowest" ]; then
    printf '%s\n' "$lowest"
    return 0
  fi
  cliff_level "$p_commit" "$r"
  if [ -n "$p" ]; then
    printf '%s\n' "$(promotion_version "$p" "$LEVEL")"
  else
    printf '%s\n' "$CLIFF_VERSION"
  fi
}

# shellcheck source=SCRIPTDIR/../../scripts/reconciliation.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/../../scripts/reconciliation.sh"

is_promotion() { # <commit> -> 0 when it is a reconciliation commit, 1 when not; exits when the commit is unknown or git cannot read it
  local rc=0
  is_reconciliation "$1" || rc=$?
  if [ "$rc" -gt 1 ]; then
    gha_annotate error "cannot tell whether '%s' is a promotion commit" "${1}"
    exit 1
  fi
  return "$rc"
}

if [ -n "$PENDING_OF" ]; then
  if ! is_promotion "$PENDING_OF"; then
    gha_annotate error "'%s' is not a reconciliation commit, so it is not numbered as a promotion" "${PENDING_OF}"
    exit 1
  fi
  R="$(git rev-parse "$PENDING_OF^{commit}")" || {
    gha_annotate error "git cannot resolve '%s' to a commit" "${PENDING_OF}"
    exit 1
  }
  pending_version_of "$R"
  exit 0
fi

DEV_PATTERN=$(release_tag_re dev "$LANE")
# UNPROVEN (release-state.sh claims): the root's tags claimed before their
# writes and never proven published. Such a tag anchors no range, so its
# changes ship in the next version, and dev_version still counts it; one at
# HEAD is the version this commit still has to publish.
for t in $UNPROVEN; do
  if [ -n "$LANE" ] || ! [[ $t =~ $PATTERN || $t =~ $DEV_PATTERN ]]; then
    gha_annotate error "unproven tag '%s' is not a root version tag" "${t}"
    exit 1
  fi
done
REACHABLE_STABLE="$(nearest_tag "$PATTERN")" || {
  echo "::error::git cannot list the tags or walk HEAD, so the nearest stable tag is unknown"
  exit 1
}
if [ "$CHANNEL" = dev ]; then
  ANCHOR_REF="$(nearest_tag "${PATTERN}|${DEV_PATTERN}")" || {
    echo "::error::git cannot list the tags or walk HEAD, so the nearest stable or dev tag is unknown"
    exit 1
  }
else
  ANCHOR_REF="$REACHABLE_STABLE"
fi
ANCHOR_SHA=""
if [ -n "$ANCHOR_REF" ]; then
  ANCHOR_SHA="$(git rev-list -n1 "$ANCHOR_REF")" || {
    gha_annotate error 'git cannot resolve the anchor tag %s to a commit' "${ANCHOR_REF}"
    exit 1
  }
fi

PENDING_VERSION="${PENDING_VERSION:-}"
PENDING_IN_RANGE="${PENDING_IN_RANGE:-false}"
case "$PENDING_IN_RANGE" in
  false) ;;
  true)
    if [ "$CHANNEL" != stable ]; then
      gha_annotate error "pending-in-range describes a stable run's range, but this run is on the %s channel" "${CHANNEL}"
      exit 1
    fi
    ;;
  *)
    gha_annotate error "pending-in-range must be 'true' or 'false', got '%s'" "${PENDING_IN_RANGE}"
    exit 1
    ;;
esac
if [ -n "$PENDING_VERSION" ] && ! [[ $PENDING_VERSION =~ $PATTERN ]]; then
  gha_annotate error "pending-version '%s' is not of the form %svX.Y.Z" "${PENDING_VERSION}" "${PREFIX}"
  exit 1
fi
PENDING_COMMIT="${PENDING_COMMIT:-}"
if [ -n "$PENDING_COMMIT" ]; then
  if [ "$CHANNEL" = stable ]; then
    echo "::error::pending-commit is a dev run's range floor, but this run is on the stable channel"
    exit 1
  fi
  if ! [[ $PENDING_COMMIT =~ ^[0-9a-f]{40}$ ]]; then
    gha_annotate error "pending-commit '%s' is not a 40-character commit id" "${PENDING_COMMIT}"
    exit 1
  fi
  if ! is_promotion "$PENDING_COMMIT"; then
    gha_annotate error "'%s' is not a promotion commit, so it is no range floor" "${PENDING_COMMIT}"
    exit 1
  fi
fi
if [ "$CHANNEL" = dev ] && [ "${PENDING_VERSION:+set}" != "${PENDING_COMMIT:+set}" ]; then
  echo "::error::pending-version and pending-commit name one pending promotion, so both or neither are set"
  exit 1
fi

HEAD_SHA="$(git rev-parse HEAD)" || {
  echo "::error::git cannot resolve HEAD, so the stable tag on HEAD is unknown"
  exit 1
}
H_TAG="" H_COMMIT="" HEAD_TAG=""
TAGS="$(stable_tags)" || {
  echo "::error::git cannot list the tags, so the highest stable tag is unknown"
  exit 1
}
while read -r name commit; do
  if [ -z "$H_TAG" ] || version_gt "$name" "$H_TAG"; then
    H_TAG="$name"
    H_COMMIT="$commit"
  fi
  if [ "$commit" = "$HEAD_SHA" ] && { [ -z "$HEAD_TAG" ] || version_gt "$name" "$HEAD_TAG"; }; then
    HEAD_TAG="$name"
  fi
done <<<"$TAGS"
# Every stable tag sits on main's history, so a stable HEAD that does not
# contain H is an older commit (a re-run after a newer release): numbering it
# above H would publish older content as the newest version.
if [ "$CHANNEL" = stable ] && [ -n "$H_COMMIT" ] && ! is_ancestor "$H_COMMIT" HEAD; then
  gha_annotate error 'the highest stable tag %s is on %s, which HEAD does not contain, so an older commit is not published above it' "${H_TAG}" "${H_COMMIT}"
  exit 1
fi
H="$H_TAG"
if [ "$CHANNEL" = dev ] && [ -n "$PENDING_VERSION" ] && { [ -z "$H" ] || version_gt "$PENDING_VERSION" "$H"; }; then
  H="$PENDING_VERSION"
fi

DECLARED_REFUSAL=""
DECLARED_REFUSAL_CODE=""
# A stable run at a tagged commit is the repair of that release: same version.
if [ "$CHANNEL" = stable ] && [ -n "$HEAD_TAG" ]; then
  RANGE_FROM=""
  LEVEL=none
  BASE="$HEAD_TAG"
else
  # A dev lane's pending promotion is its unpublished range floor (release-state.sh
  # pending owns which); otherwise the floor is the lane's highest stable tag.
  if [ "$CHANNEL" = dev ] && [ -n "$PENDING_COMMIT" ]; then
    RANGE_FROM="$PENDING_COMMIT"
  else
    RANGE_FROM="$H_COMMIT"
  fi
  cliff_level "$RANGE_FROM" HEAD
  if [ -z "$H" ]; then
    BASE="$CLIFF_VERSION"
  elif [ "$CHANNEL" = stable ] && [ "$PENDING_IN_RANGE" = false ]; then
    BASE="$(patch_bump "$H")"
  else
    BASE="$(promotion_version "$H" "$LEVEL")"
  fi
  # Last, over whatever the arithmetic produced: the number a lane publishes is the module's to
  # decide, and a repair of an existing tag (above) is left alone, since that version is published.
  inside_declared_major "$BASE"
  BASE="$VERSION_IN_DECLARED_MAJOR"
fi
LATEST="$H_TAG"
if ! [[ $BASE =~ $PATTERN ]]; then
  gha_annotate error "computed version '%s' is not of the form %svX.Y.Z, so it is refused" "${BASE}" "${PREFIX}"
  exit 1
fi

DEV_VERSION="$(dev_version "$BASE")" || {
  gha_annotate error 'git cannot list the %s%s* tags, so the dev counter is unknown' "${BASE}" "${RELEASE_DEV_MARK}"
  exit 1
}
dev_gt() { # <a> <b>, dev tags -> status 0 when a ranks above b
  local mark=$RELEASE_DEV_MARK
  if [ "${1%"$mark"*}" != "${2%"$mark"*}" ]; then
    version_gt "${1%"$mark"*}" "${2%"$mark"*}"
    return
  fi
  [ "${1##*"$mark"}" -gt "${2##*"$mark"}" ]
}
RESUME=""
if [ "$CHANNEL" = dev ] && [ -n "$UNPROVEN" ]; then
  AT_HEAD="$(git tag --points-at HEAD)" || {
    echo "::error::git cannot list the tags at HEAD, so a claim there is unknown"
    exit 1
  }
  for t in $UNPROVEN; do
    if [[ $t =~ $DEV_PATTERN ]] && grep -qxF -- "$t" <<<"$AT_HEAD" && { [ -z "$RESUME" ] || dev_gt "$t" "$RESUME"; }; then
      RESUME="$t"
    fi
  done
fi
if [ -n "$RESUME" ]; then
  DEV_VERSION="$RESUME"
  BASE="${RESUME%"$RELEASE_DEV_MARK"*}"
  gha_annotate notice '%s is claimed at HEAD and was never proven published, so this run publishes it' "${RESUME}"
fi
if [ "$BASE" = "$LATEST" ]; then
  RELEASE=false
else
  RELEASE=true
fi

{
  echo "base=${BASE}"
  echo "dev_version=${DEV_VERSION}"
  echo "latest=${LATEST}"
  echo "anchor_sha=${ANCHOR_SHA}"
  echo "version=${BASE}"
  echo "release=${RELEASE}"
  echo "h_tag=${H_TAG}"
  echo "range_from=${RANGE_FROM}"
  echo "change_level=${LEVEL}"
  echo "declared_refusal=${DECLARED_REFUSAL}"
  echo "declared_refusal_code=${DECLARED_REFUSAL_CODE}"
} >>"$GITHUB_OUTPUT"
echo "Computed version: ${BASE} (dev: ${DEV_VERSION}; H: ${H:-<none>}; highest stable tag: ${H_TAG:-<none>}; range: ${RANGE_FROM:-<root>}..HEAD; level: ${LEVEL}; channel: ${CHANNEL})"
