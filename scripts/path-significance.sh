#!/usr/bin/env bash
# Shipped paths of a range per lane, for release.yaml detect and promotion. Env
#   REPO_TYPE SUBPACKAGES_JSON GO_LANES_JSON, then per mode. MODE=release (default),
#   env BEFORE HEAD ANCHOR_SHA CHANNEL: root_changed, subpackages_to_publish,
#   go_modules_to_release, exclude_re to $GITHUB_OUTPUT, plus a summary. MODE=paths,
#   env FROM TO: those keys, `significant` (JSON) and `rebuild_request` (FROM..TO's newest,
#   any REPO_TYPE, or empty) on stdout, from the tree diff alone (no empty-commit rule, no
#   lane tags); REQUEST_CHANNEL=stable counts only TO's first-parent requests (a promotion's
#   second parent brings dev's), unset or dev every non-merge one. Exits 2 on bad input or git.
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
# shellcheck source=SCRIPTDIR/release-tag.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/release-tag.sh"

MODE="${MODE:-release}"
case "$MODE" in
  release | paths) ;;
  *)
    gha_annotate error "path-significance: unknown MODE '%s'" "$MODE" >&2
    exit 2
    ;;
esac
note() {
  if [ "$MODE" = paths ]; then gha_annotate notice '%s' "$*" >&2; else gha_annotate notice '%s' "$*"; fi
}
die() {
  gha_annotate error 'path-significance: %s' "$*" >&2
  exit 2
}
dirs_of() { # <name> <JSON> -> one dir per line; an empty <JSON> is no dirs
  jq -r 'if type == "array" and all(.[]; type == "string") then .[] else error("not an array of strings") end' <<<"$2" \
    || die "$1 must be a JSON array of dirs, got '$2'"
}
SUBPACKAGES=() GO_LANES=()
DIRS=$(dirs_of SUBPACKAGES_JSON "${SUBPACKAGES_JSON:-}")
[ -z "$DIRS" ] || mapfile -t SUBPACKAGES <<<"$DIRS"
DIRS=$(dirs_of GO_LANES_JSON "${GO_LANES_JSON:-}")
[ -z "$DIRS" ] || mapfile -t GO_LANES <<<"$DIRS"

RANGE_START=""
# Every diff counts both sides of a rename (--no-renames): a file leaving a
# lane or moving under an excluded path still changed what the lane ships, and
# a dev build skipped for it leaves a promotion nothing to re-tag.
# Release mode: the range is <anchor>..HEAD, the anchor being the channel's
# newest reachable tag. A dispatch (no `before`) or an unreachable `before`
# (force push) counts every tracked file, so a dispatch stays the repair lever.
if [ "$MODE" = paths ]; then
  : "${FROM:?MODE=paths needs FROM}" "${TO:?MODE=paths needs TO}"
  case "${REQUEST_CHANNEL:-}" in
    "" | dev | stable) ;;
    *) die "REQUEST_CHANNEL must be dev or stable, got '${REQUEST_CHANNEL}'" ;;
  esac
  if ! CHANGED=$(git -c core.quotePath=false diff --no-renames --name-only "$FROM..$TO"); then
    gha_annotate error 'path-significance: cannot diff %s..%s' "${FROM}" "${TO}" >&2
    exit 2
  fi
  BEFORE="$FROM"
  HEAD="$TO"
  CHANNEL=""
  ANCHOR_SHA=""
elif [ -z "$BEFORE" ] || [ "$BEFORE" = "0000000000000000000000000000000000000000" ]; then
  note "No before SHA — treating all tracked files as changed"
  CHANGED=$(git -c core.quotePath=false ls-files)
elif [ -n "$ANCHOR_SHA" ]; then
  if CHANGED=$(git -c core.quotePath=false diff --no-renames --name-only "$ANCHOR_SHA..$HEAD" 2>/dev/null); then
    RANGE_START="$ANCHOR_SHA"
    BEFORE="$ANCHOR_SHA"
    note "deriving changed paths from ${ANCHOR_SHA}..HEAD (newest tag on this channel)"
  else
    note "git diff from the anchor failed — treating all tracked files as changed"
    CHANGED=$(git -c core.quotePath=false ls-files)
  fi
elif CHANGED=$(git -c core.quotePath=false diff --no-renames --name-only "$BEFORE..$HEAD" 2>/dev/null); then
  RANGE_START="$BEFORE"
else
  note "git diff failed (force push or unreachable history) — treating all tracked files as changed"
  CHANGED=$(git -c core.quotePath=false ls-files)
fi

# Paths that never ship in an artifact (extended regex), unless a non-test
# //go:embed names one (shipped, below). Invariant: the
# consumer cliff configs' `exclude_paths` (configs/cliff-*.toml) stay a strict
# subset of this list, and every config file the ci sync writes (editor, lint,
# CI and changelog configs) is matched here.
EXCLUDE_PATTERNS=(
  # Editor / formatter / linter configs
  '(^|/)\.editorconfig$'
  '(^|/)\.gitignore$'
  '(^|/)\.gitattributes$'
  '(^|/)\.dockerignore$'
  '(^|/)\.prettierrc(\.json|\.yaml|\.toml)?$'
  '(^|/)\.prettierignore$'
  '(^|/)\.htmlvalidate\.json$'
  '(^|/)\.stylelintrc\.json$'
  '(^|/)eslint\.config\.(mjs|js|cjs)$'
  '(^|/)eslint\.config\.base\.mjs$'
  '(^|/)vitest\.config\.(ts|js)$'
  '(^|/)tsconfig\.(test|tests|node|stryker)\.json$'
  '(^|/)vitest\.stryker\.config\.(ts|mts|cts|js|mjs|cjs)$'
  '(^|/)playwright\.config\.(ts|mts|cts|js|mjs|cjs)$'
  # Root-anchored only: a nested static-src/tsconfig.json is a tsc build input
  # of the web client a Go binary embeds.
  '^tsconfig\.json$'
  '(^|/)deadset(-ignore|-baseline|-edges)?\.json$'
  # knip's configs.
  '(^|/)(\.knip\.jsonc?|knip\.(jsonc?|[jt]s)|knip\.config\.[jt]s)$'
  '(^|/)stryker\.config\.(json|js|mjs|cjs)$'
  # The weekly mutation run's opt-out (scripts/stryker-shard.py): CI input.
  '(^|/)stryker\.weekly\.json$'
  '(^|/)\.golangci\.(yaml|yml)$'
  # go-ci's opt-in to a module's build-tagged tests: CI input, never shipped.
  '(^|/)\.go-test-tags$'
  # ci's opt-in to a module's Windows and macOS legs: CI input, never shipped.
  '(^|/)\.go-os$'
  # ci's opt-in to run a module's tests when the files they read in another
  # module change: CI input, never shipped.
  '(^|/)\.go-test-reads$'
  '(^|/)\.gremlins\.(yaml|yml)$'
  '(^|/)ruff\.toml$'

  # Docs and license
  '\.md$'
  '(^|/)LICENSE$'
  # The synced license collector: a change to it alone rides each image's next
  # build rather than rebuilding every image the sync reaches.
  '^scripts/collect-licenses\.sh$'
  # README images. Root docs/ only, and valid only while no
  # Dockerfile COPYs or embeds docs/ into an image.
  '^docs/.*\.(png|jpe?g|webp|gif|svg)$'
  # README-companion alert rules. The root alerts.yaml form stays matched
  # until no repo ships one.
  '^alerts/'
  '^alerts\.yaml$'

  # CI / security tooling configs
  '(^|/)cliff\.toml$'
  '(^|/)renovate\.json$'
  '(^|/)\.gitleaks\.toml$'
  '(^|/)\.codeql-suppressions\.yaml$'
  '(^|/)\.trivyignore$'
  '(^|/)\.syft\.yaml$'
  '^\.github/'

  # Test-only inputs read by a test, never by shipped code: deadset-ts's
  # conformance-corpus pin and API snapshot.
  '^corpus\.lock\.json$'
  '^api-surface\.json$'

  # Go test code
  '_test\.go$'
  '(^|/)testdata/'
  '(^|/)testsupport/'
  '(^|/)testcerts/'
  '(^|/)authtest/'
  '(^|/)accesstest/'

  # TS test code
  '\.test\.ts$'
  '\.spec\.ts$'
  '\.fuzz\.test\.ts$'
  '\.property\.test\.ts$'
  '(^|/)__test-helpers__/'
  '(^|/)test-helpers/'
  '(^|/)__snapshots__/'
  '(^|/)test-stubs/'
  '(^|/)fc-strict-setup\.ts$'

  # Generated / vendored output
  '(^|/)dist/'
  '(^|/)coverage/'
  '(^|/)node_modules/'
  '(^|/)static/[^/]+\.js$'
  '(^|/)static/[^/]+\.js\.map$'
  '(^|/)static/style\.css$'
  '(^|/)static/vendor/'

  # Lockfiles: npm publish omits them, consumers resolve from the manifest
  # ranges, and no artifact Dockerfile reads one.
  '(^|/)package-lock\.json$'
  '(^|/)npm-shrinkwrap\.json$'
  '(^|/)yarn\.lock$'
  '(^|/)pnpm-lock\.yaml$'
  '(^|/)bun\.lockb$'
  '(^|/)bun\.lock$'

  # Dev convenience / manual test scripts
  '^compose\.yaml$'
  '^test-validate\.sh$'
  '(^|/)setup-tools\.test\.sh$'
  '^tests/'
)
EXCLUDE_RE=$(
  IFS='|'
  echo "${EXCLUDE_PATTERNS[*]}"
)

# A path the excludes drop still ships when a non-test //go:embed names it
# (grelot's embedded manual.md is its `grelot help`); go-embeds.py reads the
# directives from HEAD's tree. Prints those of the paths on stdin.
TOOLS_DIR=$(dirname "${BASH_SOURCE[0]}")
embedded_of() { # <paths> -> the ones a non-test //go:embed names at HEAD; dies when the tree cannot be read
  [ -n "$1" ] || return 0
  printf '%s\n' "$1" | python3 "$TOOLS_DIR/go-embeds.py" "$HEAD" \
    || die "cannot read the //go:embed directives at ${HEAD}"
}
# shipped <paths> -> the paths that ship: not excluded, or embedded
shipped() {
  local kept dropped embedded
  kept=$(grep -Ev "$EXCLUDE_RE" <<<"$1" || true)
  dropped=$(grep -E "$EXCLUDE_RE" <<<"$1" || true)
  embedded=$(embedded_of "$dropped") || exit 2
  while IFS= read -r f; do
    # stderr: the caller captures stdout, and Actions reads both streams.
    [ -z "$f" ] || note "$f is excluded by name, but a //go:embed names it, so it ships" >&2
  done <<<"$embedded"
  printf '%s\n%s\n' "$kept" "$embedded" | LC_ALL=C sort -u | sed '/^$/d'
}

# A path ships with the units owning it over the range (go-modules.sh paths):
# '.' for the root, else a lane.
declare -A UNITS=()
attribute() { # <from> <paths> <unit>...: UNITS[<path>] gets " <unit> " per unit owning it over <from>..HEAD
  local from=$1 paths=$2 out u f
  shift 2
  UNITS=()
  [ -n "$paths" ] || return 0
  out=$(bash "$TOOLS_DIR/go-modules.sh" paths "$from" "$HEAD" "$@" <<<"$paths") || exit 2
  while IFS=$'\t' read -r u f; do
    [ -z "$f" ] || UNITS["$f"]+=" $u "
  done <<<"$out"
}
owned() { # <paths> [<unit>] -> those UNITS gives <unit>, or any unit; a subpackage keeps its own
  local f s
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if [ -n "${2:-}" ]; then
      [[ ${UNITS[$f]:-} != *" $2 "* ]] || printf '%s\n' "$f"
      continue
    fi
    for s in "${SUBPACKAGES[@]}"; do
      if [[ $f == "$s/"* ]]; then
        printf '%s\n' "$f"
        continue 2
      fi
    done
    if [ -z "${UNITS[$f]:-}" ]; then
      note "$f ships with no lane and not the root (a nested module owns it), so it is not significant" >&2
      continue
    fi
    printf '%s\n' "$f"
  done <<<"$1"
}

if [ -z "$CHANGED" ]; then
  SIGNIFICANT=""
else
  SIGNIFICANT=$(shipped "$CHANGED") || exit 2
  if [ "$MODE" = paths ]; then
    attribute "$FROM" "$SIGNIFICANT" . "${GO_LANES[@]}"
  else
    attribute "$RANGE_START" "$SIGNIFICANT" . "${GO_LANES[@]}"
  fi
  SIGNIFICANT=$(owned "$SIGNIFICANT")
fi

# rebuild-stale.sh's empty commit forces an image rebuild against refreshed
# base packages, and git-cliff cannot see it, so it counts as a significant
# root change. Any other empty commit is a machine PR whose changes reached the
# branch first (a sync or Renovate PR squashed after a promotion carried its
# files), and a library's module or package cannot change without a file, so
# neither releases. REBUILD_SUBJECT is rebuild-stale.sh's; test-path-significance.sh
# holds the two equal.
REBUILD_SUBJECT='fix(deps): rebuild against refreshed base packages'
is_rebuild_request() { # <commit> -> 0 when it changes no file and carries REBUILD_SUBJECT, 1 when it changes a file, 3 when it is another empty commit; dies when git cannot read it
  local files subject
  files=$(git -c core.quotePath=false diff-tree --root --no-commit-id --name-only -r "$1") || die "cannot read the files commit $1 changes"
  [ -z "$files" ] || return 1
  subject=$(git log -1 --format=%s "$1") || die "cannot read the subject of commit $1"
  case "$subject" in
    "$REBUILD_SUBJECT" | "$REBUILD_SUBJECT (#"*")") return 0 ;;
  esac
  return 3
}
is_rebuild_commit() { # <commit>: is_rebuild_request, noting an empty commit that is not one
  local rc=0
  is_rebuild_request "$1" || rc=$?
  [ "$rc" -ne 3 ] || note "commit $1 changes no file and is not a rebuild request, so it is not significant"
  return "$rc"
}

# package.json ships only as a published manifest (a declared TS subpackage's,
# the root one in a ts repo, or a lane's TS half at <lane>/web, which release.yaml
# finds by its jsr.json), and there only through its fields other than
# devDependencies, overrides and version: npm reads overrides from the installing
# project's root manifest alone (https://docs.npmjs.com/cli/v11/configuring-npm/package-json),
# and every publish rewrites version. A published manifest's jsr.json ships
# through every field but version. Any other package.json is dev tooling.
# With no <from> to compare, stay significant.
MANIFESTS=""
[ "${#SUBPACKAGES[@]}" -eq 0 ] || MANIFESTS=$(printf '%s/package.json\n' "${SUBPACKAGES[@]}")
if [ "${REPO_TYPE:-}" = "ts" ]; then
  MANIFESTS=$(printf '%s\npackage.json\n' "$MANIFESTS")
fi
for l in "${GO_LANES[@]}"; do
  if git cat-file -e "$HEAD:$l/web/jsr.json" 2>/dev/null; then
    MANIFESTS=$(printf '%s\n%s/web/package.json\n' "$MANIFESTS" "$l")
  fi
done
# shipped_fields <rev> <file> prints the fields of a manifest that ship, in a
# canonical form: keys sorted, except under exports and imports, whose order is
# Node's condition match order, and typesVersions, whose first matching range
# wins (https://www.typescriptlang.org/docs/handbook/declaration-files/publishing.html#version-selection-with-typesversions);
# nothing printed when <rev> has no such file or it is not JSON.
shipped_fields() {
  git show "$1:$2" 2>/dev/null | jq -c '
    def sortkeys: if type == "object" then to_entries | sort_by(.key) | map(.value |= sortkeys) | from_entries
      elif type == "array" then map(sortkeys) else . end;
    del(.devDependencies, .overrides, .version) | . as $m
    | ($m | del(.exports, .imports, .typesVersions) | sortkeys) + {exports: $m.exports, imports: $m.imports, typesVersions: $m.typesVersions}' 2>/dev/null || true
}
refine_manifests() { # <from> <paths> -> the paths less each manifest file that ships nothing since <from>; dies when the tree cannot be read
  local from=$1 paths=$2 pj b h l manifests embedded
  manifests=$(grep -E '(^|/)(package|jsr)\.json$' <<<"$paths" || true)
  embedded=$(embedded_of "$manifests") || exit 2
  while IFS= read -r pj; do
    [ -z "$pj" ] && continue
    # A non-test //go:embed keeps the file's bytes, so an embedded manifest ships whole.
    grep -qxF -- "$pj" <<<"$embedded" && continue
    case "$pj" in
      */jsr.json | jsr.json)
        # Only a published manifest's jsr.json is judged. Under a lane, any
        # but the half's own is dev tooling, as its package.json is; any other
        # keeps counting as before.
        if ! grep -qxF -- "${pj%jsr.json}package.json" <<<"$MANIFESTS"; then
          for l in "${GO_LANES[@]}"; do
            if [[ $pj == "$l/"* && $pj != "$l/web/jsr.json" ]]; then
              paths=$(grep -vxF -- "$pj" <<<"$paths" || true)
              note "$pj is not a published manifest — dropped from significance" >&2
              break
            fi
          done
          continue
        fi
        ;;
      *)
        if ! grep -qxF -- "$pj" <<<"$MANIFESTS"; then
          paths=$(grep -vxF -- "$pj" <<<"$paths" || true)
          note "$pj is not a published manifest — dropped from significance" >&2
          continue
        fi
        ;;
    esac
    if [ -n "$from" ] && [ "$from" != "0000000000000000000000000000000000000000" ]; then
      b=$(shipped_fields "$from" "$pj")
      h=$(shipped_fields "$HEAD" "$pj")
      if [ -n "$b" ] && [ "$b" = "$h" ]; then
        paths=$(grep -vxF -- "$pj" <<<"$paths" || true)
        note "$pj changed none of the fields it ships, so it is not significant" >&2
      fi
    fi
  done <<<"$manifests"
  printf '%s' "$paths"
}
[ -z "$SIGNIFICANT" ] || SIGNIFICANT=$(refine_manifests "$BEFORE" "$SIGNIFICANT") || exit 2

# A path under a subpackage or owned by a lane belongs to that one, never to
# the root.
ROOT_CHANGED=false
declare -A SUBPKG_CHANGED
declare -A LANE_CHANGED
declare -A LANE_ANCHOR
for s in "${SUBPACKAGES[@]}"; do
  SUBPKG_CHANGED["$s"]=false
done

# A lane is measured from its own newest channel tag: the root anchor ignores
# lane tags, so it predates a lane-only release. Same exact-regex nearest-tag
# rule as compute.sh's nearest_tag, so detect and the lane job agree.
lane_anchor() { # <dir> -> commit of the lane's channel tag nearest HEAD, or nothing; fails when git cannot list the tags or walk HEAD
  local re name obj peeled commit refs revs
  local -A tag_at=()
  re=$(release_tag_re stable "$1")
  [ "$CHANNEL" != dev ] || re=$(release_tag_re any "$1")
  refs=$(git for-each-ref refs/tags --format='%(refname:strip=2) %(objectname) %(*objectname)') || return 1
  while read -r name obj peeled; do
    [[ $name =~ $re ]] || continue
    tag_at["${peeled:-$obj}"]="$name"
  done <<<"$refs"
  [ "${#tag_at[@]}" -gt 0 ] || return 0
  revs=$(git rev-list --topo-order "$HEAD") || return 1
  while read -r commit; do
    if [ -n "$commit" ] && [ -n "${tag_at[$commit]:-}" ]; then
      printf '%s' "$commit"
      return 0
    fi
  done <<<"$revs"
}
for l in "${GO_LANES[@]}"; do
  LANE_CHANGED["$l"]=false
  if [ "$MODE" = release ]; then
    anchor=$(lane_anchor "$l") || die "cannot read lane ${l}'s tags or the history of ${HEAD}"
    LANE_ANCHOR["$l"]=$anchor
  else
    LANE_ANCHOR["$l"]=""
  fi
done

if [ -n "$SIGNIFICANT" ]; then
  while IFS= read -r f; do
    [ -z "$f" ] && continue
    in_subpkg=false
    for s in "${SUBPACKAGES[@]}"; do
      if [[ "$f" == "$s/"* ]]; then
        SUBPKG_CHANGED["$s"]=true
        in_subpkg=true
        break
      fi
    done
    for u in ${UNITS[$f]:-}; do
      if [ "$u" = . ]; then
        $in_subpkg || ROOT_CHANGED=true
      elif [ -z "${LANE_ANCHOR[$u]}" ]; then
        # A lane with no tag on this channel, and every lane in MODE=paths,
        # is owed what the root range shows it owns.
        LANE_CHANGED["$u"]=true
      fi
    done
  done <<<"$SIGNIFICANT"
fi

# Scanned only after the refinement and the classification above, so a dropped
# package.json or a lane-only change still leaves the image its rebuild. A
# subpackage change already rebuilds the image through subpackages_to_publish.
EMPTY_COMMIT=""
subpkg_changed=false
for s in "${SUBPACKAGES[@]}"; do
  [ "${SUBPKG_CHANGED[$s]}" = false ] || subpkg_changed=true
done
if [ "$ROOT_CHANGED" = false ] && [ "$subpkg_changed" = false ] \
  && [ -n "$RANGE_START" ] && [ "${REPO_TYPE:-}" = docker ]; then
  # On stable only main's own rebuild requests count: one reached through a
  # promotion's second parent rebuilt dev's image, and main rebuilds its own.
  WALK=(--no-merges)
  [ "${CHANNEL:-}" != stable ] || WALK+=(--first-parent)
  REVS=$(git rev-list "${WALK[@]}" "$RANGE_START..$HEAD") || die "cannot list the commits of ${RANGE_START}..${HEAD}"
  while IFS= read -r c; do
    [ -z "$c" ] && continue
    if is_rebuild_commit "$c"; then
      EMPTY_COMMIT="$c"
      ROOT_CHANGED=true
      note "commit ${c} is a rebuild request, so it counts as a significant root change"
      break
    fi
  done <<<"$REVS"
fi

# A tagged lane is owed a release when a shipped path under it changed since
# its tag; on stable a lane tag at HEAD is emitted too, so the lane job can
# repair a missing Release. On dev every run selects a lane with no tag yet,
# until it has one, since a newer push may have replaced the run of the push
# that made it a lane; the lane's release checks still apply, so a lane they
# hold back is selected again by the next run. On stable such a lane keeps the
# root-range rule above, so its first stable tag comes from a range that holds
# a change of its own.
for l in "${GO_LANES[@]}"; do
  anchor="${LANE_ANCHOR[$l]}"
  if [ -z "$anchor" ]; then
    if [ "$MODE" = release ] && [ "$CHANNEL" = dev ]; then
      note "lane ${l}: no tag yet, so this run selects it for its first dev version"
      LANE_CHANGED["$l"]=true
    fi
    continue
  fi
  if [ "$anchor" = "$HEAD" ]; then
    if [ "$CHANNEL" = stable ]; then
      LANE_CHANGED["$l"]=true
    fi
    continue
  fi
  note "lane ${l}: deriving changed paths from ${anchor}..HEAD (newest lane tag on this channel)"
  lane_diff=$(git -c core.quotePath=false diff --no-renames --name-only "$anchor..$HEAD" -- "$l/")
  lane_diff=$(refine_manifests "$anchor" "$lane_diff") || exit 2
  if [ -n "$lane_diff" ]; then
    lane_shipped=$(shipped "$lane_diff") || exit 2
    attribute "$anchor" "$lane_shipped" "$l"
    lane_shipped=$(owned "$lane_shipped" "$l")
    [ -z "$lane_shipped" ] || LANE_CHANGED["$l"]=true
  fi
done

SUBS_TO_PUBLISH="[]"
for s in "${SUBPACKAGES[@]}"; do
  if [ "${SUBPKG_CHANGED[$s]}" = "true" ]; then
    SUBS_TO_PUBLISH=$(echo "$SUBS_TO_PUBLISH" | jq -c --arg v "$s" '. + [$v]')
  fi
done

GO_LANES_TO_RELEASE="[]"
for l in "${GO_LANES[@]}"; do
  if [ "${LANE_CHANGED[$l]}" = "true" ]; then
    GO_LANES_TO_RELEASE=$(echo "$GO_LANES_TO_RELEASE" | jq -c --arg v "$l" '. + [$v]')
  fi
done

if [ "$MODE" = paths ]; then
  WALK=(--no-merges)
  [ "${REQUEST_CHANNEL:-}" != stable ] || WALK+=(--first-parent)
  REVS=$(git rev-list "${WALK[@]}" "$FROM..$TO") || die "cannot list the commits of ${FROM}..${TO}"
  REBUILD_REQUEST=""
  while IFS= read -r c; do
    [ -z "$c" ] && continue
    if is_rebuild_request "$c"; then
      REBUILD_REQUEST="$c"
      break
    fi
  done <<<"$REVS"
  echo "root_changed=$ROOT_CHANGED"
  echo "subpackages_to_publish=$SUBS_TO_PUBLISH"
  echo "go_modules_to_release=$GO_LANES_TO_RELEASE"
  echo "exclude_re=$EXCLUDE_RE"
  echo "significant=$(printf '%s' "$SIGNIFICANT" | jq -Rsc 'split("\n") | map(select(. != ""))')"
  echo "rebuild_request=$REBUILD_REQUEST"
  exit 0
fi

{
  echo "root_changed=$ROOT_CHANGED"
  echo "subpackages_to_publish=$SUBS_TO_PUBLISH"
  echo "go_modules_to_release=$GO_LANES_TO_RELEASE"
  echo "exclude_re=$EXCLUDE_RE"
} >>"$GITHUB_OUTPUT"

{
  echo "## Change detection summary"
  echo ""
  echo "**Before:** \`$BEFORE\`"
  echo "**Head:** \`$HEAD\`"
  echo ""
  echo "**Significant paths:**"
  echo '```'
  echo "${SIGNIFICANT:-(none — only excluded paths changed)}"
  if [ -n "$EMPTY_COMMIT" ]; then
    echo "(commit ${EMPTY_COMMIT} changes no file and counts as a root change)"
  fi
  echo '```'
  echo ""
  echo "**Outputs:**"
  echo "- root_changed: $ROOT_CHANGED"
  echo "- subpackages_to_publish: $SUBS_TO_PUBLISH"
  echo "- go_modules_to_release: $GO_LANES_TO_RELEASE"
} >>"$GITHUB_STEP_SUMMARY"
