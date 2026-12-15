#!/usr/bin/env bash
# Renders one released lane's notes for release.yaml and docker-release.yaml:
#   --site docker|go|ts|lane --version V --release-commit SHA --repo OWNER/NAME --out FILE
#   [--lane DIR] [--go-lanes JSON] [--kind-note TEXT] [--sbom-prev F --sbom-new F]
#   [--security-shas F] [--inventory PATH] [--config FILE]; --print-previous, without --out,
#   prints the lane's previous stable tag by version (the range start) and stops.
#   [--sbom-changes] --sbom-prev F --sbom-new F alone prints the number of package
#   changes the System packages block would list, and stops. The notes cover
#   previous..--release-commit and its diffs; git-cliff runs the repo's config, so no token.
set -euo pipefail
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
# shellcheck source=SCRIPTDIR/release-tag.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/release-tag.sh"
# shellcheck source=SCRIPTDIR/scope-attribution.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/scope-attribution.sh"

die() {
  gha_say 'render-notes: %s' "$*" >&2
  exit 2
}

SITE="" VERSION="" OUT="" COMMIT="" LANE="" GO_LANES_JSON="[]"
PRINT_PREVIOUS=false SBOM_CHANGES=false KIND_NOTE="" REPO=""
SBOM_PREV="" SBOM_NEW="" SECURITY_SHAS="" CONFIG=""
INVENTORY="$(dirname "$0")/inventory.py"
while [ "$#" -gt 0 ]; do
  case "$1" in
    --print-previous) PRINT_PREVIOUS=true ;;
    --sbom-changes) SBOM_CHANGES=true ;;
    --site | --version | --out | --release-commit | --lane | --go-lanes | --kind-note | --repo | --sbom-prev | --sbom-new | --security-shas | --inventory | --config)
      [ "$#" -ge 2 ] || die "$1 needs a value"
      case "$1" in
        --site) SITE=$2 ;;
        --version) VERSION=$2 ;;
        --out) OUT=$2 ;;
        --release-commit) COMMIT=$2 ;;
        --lane) LANE=$2 ;;
        --go-lanes) GO_LANES_JSON=${2:-[]} ;;
        --kind-note) KIND_NOTE=$2 ;;
        --repo) REPO=$2 ;;
        --sbom-prev) SBOM_PREV=$2 ;;
        --sbom-new) SBOM_NEW=$2 ;;
        --security-shas) SECURITY_SHAS=$2 ;;
        --inventory) INVENTORY=$2 ;;
        --config) CONFIG=$2 ;;
      esac
      shift
      ;;
    *) die "unknown argument: $1" ;;
  esac
  shift
done

# shellcheck disable=SC2016 # jq program, not shell
SBOM_CHANGES_JQ='
def roots: [.documentDescribes // [] | .[]]
  + [.relationships[]? | select(.relationshipType == "DESCRIBES" and .spdxElementId == "SPDXRef-DOCUMENT") | .relatedSpdxElement];
def entries: roots as $r
  | [ .packages[]?
      | select(.SPDXID as $id | ($r | index($id)) == null)
      | .name as $n
      | { key: (([.externalRefs[]? | select(.referenceType == "purl") | .referenceLocator] | first // "")
               | sub("@.*$"; "") | if . == "" then "name:" + $n else . end),
          name: $n, version: (.versionInfo // "") } ]
  | group_by(.key)
  | map({ key: .[0].key, value: { name: .[0].name, versions: (map(.version) | unique) } })
  | from_entries;
($prev[0] | entries) as $a | ($new[0] | entries) as $b
| [ ([$a, $b] | map(keys) | add | unique)[] as $k
    | if ($a | has($k) | not) then
        { name: $b[$k].name, line: "- Added `\($b[$k].name)` \($b[$k].versions | join(", "))" }
      elif ($b | has($k) | not) then
        { name: $a[$k].name, line: "- Removed `\($a[$k].name)` \($a[$k].versions | join(", "))" }
      elif $a[$k].versions != $b[$k].versions then
        { name: $a[$k].name, line: "- `\($a[$k].name)` \($a[$k].versions | join(", ")) to \($b[$k].versions | join(", "))" }
      else empty end ]
| sort_by(.name, .line)'
SBOM_DIFF_JQ="${SBOM_CHANGES_JQ}"'
| if length == 0 then empty else
    "<details>\n<summary>System packages: \(length) change\(if length == 1 then "" else "s" end) ("
    + (map(.name) | .[0:3] | join(", "))
    + ")</summary>\n\n" + (map(.line) | join("\n")) + "\n\n</details>"
  end'

if [ "$SBOM_CHANGES" = true ]; then
  if [ -z "$SBOM_PREV" ] || [ -z "$SBOM_NEW" ]; then
    die "--sbom-changes needs --sbom-prev and --sbom-new"
  fi
  for f in "$SBOM_PREV" "$SBOM_NEW"; do
    jq -e '(.packages | type) == "array"' "$f" >/dev/null 2>&1 || die "${f} is not an SPDX document"
  done
  jq -nr --slurpfile prev "$SBOM_PREV" --slurpfile new "$SBOM_NEW" "${SBOM_CHANGES_JQ} | length"
  exit 0
fi

case "$SITE" in docker | go | ts | lane) ;; *) die "--site must be docker, go, ts or lane, got '${SITE}'" ;; esac
[ -n "$VERSION" ] || die "--version is required"
[ -n "$OUT" ] || [ "$PRINT_PREVIOUS" = true ] || die "--out is required"
if [ "$SITE" = lane ]; then
  [ -n "$LANE" ] || die "--site lane needs --lane"
else
  [ -z "$LANE" ] || die "--lane is only valid with --site lane"
fi
if [ -n "${GITHUB_TOKEN:-}${GH_TOKEN:-}" ]; then
  die "refusing to run with GITHUB_TOKEN or GH_TOKEN set: git-cliff executes the repository's cliff config"
fi
# Keeps a cliff command from reading the OIDC request pair directly. Not the
# boundary: an ancestor's environment still holds it, and only a job without
# id-token keeps it from the config.
unset ACTIONS_ID_TOKEN_REQUEST_URL ACTIONS_ID_TOKEN_REQUEST_TOKEN
# Refused rather than read as naming no lane: an empty lane list would leave a
# break the scope gives another lane silently attributed by path.
if ! load_lane_scopes "$GO_LANES_JSON" "${CONFIG:-${GIT_CLIFF_CONFIG:-cliff.toml}}"; then
  die "--go-lanes must be a JSON array of strings, not ${GO_LANES_JSON}"
fi
CLIFF=${CLIFF_BIN:-git-cliff}
CLIFF_ARGS=()
[ -z "$CONFIG" ] || CLIFF_ARGS+=(--config "$CONFIG")

if [ "$SITE" = lane ]; then
  PATTERN=$(release_tag_re stable "$LANE")
  PREFIX="${LANE}/"
else
  PATTERN=$(release_tag_re stable)
  PREFIX=""
fi

owned_commits() { # <range start> <commit> -> go-modules.sh commits of this lane, or the root's
  if [ "$SITE" = lane ]; then
    GO_LANES_JSON="$(jq -cn --arg l "$LANE" '[$l]')" bash "$(dirname "$0")/go-modules.sh" commits "$1" "$2" "$LANE"
  else
    GO_LANES_JSON="$GO_LANES_JSON" REPO_TYPE="$SITE" bash "$(dirname "$0")/go-modules.sh" commits "$1" "$2" .
  fi
}

# A break the scope hands another lane is withdrawn from these notes. A scope
# naming a lane whose own release counts nothing from the commit names no lane
# the break can reach, so these notes keep it, as the version does.
withhold() { # <message> <unit> <sha> <from> <to>: HELD_SUBJECT holds the subject this lane takes in place of <message>, or nothing
  local rc=0
  withheld_break "$@" || rc=$?
  case "$rc" in
    0)
      gha_annotate notice '%s marks a break its scope gives %s, so these notes list it under its own type' \
        "$3" "$HELD_SCOPE" >&2
      ;;
    2)
      gha_annotate notice '%s declares a break scoped to %s, whose own release counts no change from it, so these notes keep the break' \
        "$3" "$HELD_SCOPE" >&2
      ;;
    3) die "cannot tell whether $3 is a change ${HELD_SCOPE} counts, so the break it declares cannot be attributed" ;;
  esac
}

version_key() { # X.Y.Z -> fixed-width sortable key
  local IFS=. parts
  read -r -a parts <<<"$1"
  printf '%010d%010d%010d' "$((10#${parts[0]}))" "$((10#${parts[1]}))" "$((10#${parts[2]}))"
}

previous_stable_tag() {
  local want best="" best_key="" tag key
  want=$(version_key "${VERSION#"${PREFIX}v"}")
  while IFS= read -r tag; do
    key=$(version_key "${tag#"${PREFIX}v"}")
    if [[ $key < $want ]] && { [ -z "$best" ] || [[ $key > $best_key ]]; }; then
      best=$tag best_key=$key
    fi
  done < <(git tag --list | grep -E "$PATTERN" || true)
  printf '%s' "$best"
}

render() {
  [ -n "$COMMIT" ] || die "--release-commit is required"
  [ -n "$REPO" ] || die "--repo is required"
  grep -Eq "$PATTERN" <<<"$VERSION" || die "--version ${VERSION} is not a stable version of this lane"
  if [ "$SITE" != docker ] && [ -n "${SBOM_PREV}${SBOM_NEW}" ]; then
    die "--sbom-prev/--sbom-new are only valid with --site docker"
  fi
  local commit prev range changes deps="" sbom="" parts=()
  commit=$(git rev-parse --verify "${COMMIT}^{commit}") || die "--release-commit ${COMMIT} is not a commit"
  prev=$(previous_stable_tag)
  range=$commit
  [ -z "$prev" ] || range="${prev}..${commit}"
  # go-modules.sh commits and go-embeds.py decide which commits git-cliff lists.
  local -a with=() skip=() held_pairs=()
  local msg sha rec embeds order owned skips msgs unit="${LANE:-.}"
  local -A skipped=()
  embeds=$(mktemp)
  order=$(mktemp)
  owned=$(mktemp)
  skips=$(mktemp)
  msgs=$(mktemp)
  # shellcheck disable=SC2064 # the paths are fixed now
  trap "rm -f '$embeds' '$order' '$owned' '$skips' '$msgs'" EXIT
  owned_commits "$prev" "$commit" >"$owned" || die "cannot tell which commits of ${range} belong to ${LANE:-the root}"
  python3 "$(dirname "$0")/go-embeds.py" --with-commits "$range" --owned "$owned" --skips "$skips" \
    --config "${CONFIG:-${GIT_CLIFF_CONFIG:-cliff.toml}}" --positions "$order" >"$embeds" \
    || die "cannot read the //go:embed directives over ${range}"
  while IFS= read -r sha; do
    skip+=(--skip-commit "$sha")
    skipped["$sha"]=1
  done <"$skips"
  read_cliff_breaks "$embeds" "$CLIFF" --tag-pattern "$PATTERN" --tag "$VERSION" "${skip[@]}" "${CLIFF_ARGS[@]}" "$range" \
    || die "git-cliff --context failed over ${range}, so which commits declare a break is unknown"
  # Each go-embeds.py record is a sha and then the message: git-cliff takes the
  # message, withhold the sha to ask whose break it carries.
  while IFS= read -r -d '' rec; do
    sha="${rec%%$'\n'*}" msg="${rec#*$'\n'}"
    withhold "$msg" "$unit" "$sha" "$prev" "$commit"
    [ -z "$HELD_SUBJECT" ] || held_pairs+=("$HELD_SUBJECT" "$msg")
    with+=(--with-commit "${HELD_SUBJECT:-$msg}")
  done <"$embeds"
  git log -z --reverse --format='%H%n%B' "$range" -- >"$msgs" \
    || die "cannot read the commit messages of ${range}"
  # The rest of the range git-cliff reads for itself, so a break these notes
  # must not carry is withdrawn here as compute.sh withdraws it from the
  # version: the commit is skipped and handed back without its marker. Only the
  # shas go-embeds.py left out of the skips reach this, and a re-handed subject
  # carries no sha for the path filters to reject: were those skips narrowed to
  # doc-only commits, another lane's breaking commits would be listed here.
  while IFS= read -r -d '' rec; do
    sha="${rec%%$'\n'*}"
    [ -z "${skipped[$sha]:-}" ] || continue
    withhold "${rec#*$'\n'}" "$unit" "$sha" "$prev" "$commit"
    [ -n "$HELD_SUBJECT" ] || continue
    skip+=(--skip-commit "$sha")
    with+=(--with-commit "$HELD_SUBJECT")
    held_pairs+=("$HELD_SUBJECT" "$sha")
  done <"$msgs"
  if [ "${#with[@]}" -eq 0 ]; then
    changes=$("$CLIFF" --tag-pattern "$PATTERN" --tag "$VERSION" "${skip[@]}" "${CLIFF_ARGS[@]}" --strip header "$range")
  else
    # git-cliff 2.14.2 adds --with-commit commits to its last release, an empty
    # one after the tagged release, which renders as a second block; so the
    # releases' commits are merged into the tagged one, sorted back into the
    # range's order (a --with-commit commit has an empty id, so it is found by
    # its message, and a stripped subject by what it replaced: the whole message
    # where the commit was re-handed for an embedded doc, else its sha).
    local ctx
    ctx=$("$CLIFF" --tag-pattern "$PATTERN" --tag "$VERSION" "${skip[@]}" "${CLIFF_ARGS[@]}" "${with[@]}" --context "$range")
    changes=$(jq --slurpfile at "$order" '
      ($ARGS.positional | [range(0; length; 2) as $i | {key: .[$i], value: .[$i + 1]}] | from_entries) as $held
      | ($at[0].commits + $at[0].messages) as $pos
      | (map(select(.version != null)) + map(select(.version == null))) as $r
      | [$r[0] + {commits: ($r | map(.commits) | add
          | sort_by((if .id != "" then $pos[.id]
              else $pos[.raw_message] // $pos[$held[.raw_message] // ""] end) // 1e9))}]' \
      --args "${held_pairs[@]}" <<<"$ctx" \
      | "$CLIFF" "${CLIFF_ARGS[@]}" --from-context - --strip header)
  fi
  if [ -n "$prev" ]; then
    changes+=$'\n\n'"**Full changelog**: https://github.com/${REPO}/compare/${prev}...${VERSION}"
    local inv=(diff --git-dir . --from "$prev" --to "$commit" --lane "${LANE:-.}" --format markdown)
    [ -z "$SECURITY_SHAS" ] || inv+=(--security-shas "$SECURITY_SHAS")
    deps=$(python3 "$INVENTORY" "${inv[@]}")
  fi
  if [ -n "$SBOM_PREV" ] && [ -n "$SBOM_NEW" ]; then
    sbom=$(jq -nr --slurpfile prev "$SBOM_PREV" --slurpfile new "$SBOM_NEW" "$SBOM_DIFF_JQ")
  elif [ -n "${SBOM_PREV}${SBOM_NEW}" ]; then
    echo "render-notes: one SBOM given, so no system-package diff" >&2
  fi
  local part
  for part in "$KIND_NOTE" "$changes" "$deps" "$sbom"; do
    part=$(printf '%s\n' "$part" | sed '/./,$!d')
    [ -z "$(tr -d '[:space:]' <<<"$part")" ] || parts+=("$part")
  done
  : >"$OUT"
  local i
  for i in "${!parts[@]}"; do
    [ "$i" -eq 0 ] || printf '\n' >>"$OUT"
    printf '%s\n' "${parts[$i]}" >>"$OUT"
  done
}

if [ "$PRINT_PREVIOUS" = true ]; then
  grep -Eq "$PATTERN" <<<"$VERSION" || die "--version ${VERSION} is not a stable version of this lane"
  previous_stable_tag
  echo
else
  render
fi
