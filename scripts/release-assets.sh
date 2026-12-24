#!/usr/bin/env bash
# An image's Release assets in one directory: the SBOM, each tree file (the tree's dashboards, then
# TREE_FILES) and any opted-in client binaries, each with a cosign bundle and, but the SBOM, a .sha256.
#   stage <tree-ish> <dir>  writes each tree file the tree holds into an existing <dir>, with its checksum; reads git in the working directory
#   build <tree-ish> <tag> <dir>  with BINARIES=<name>=<package>, builds the package at the tree, inside its module, for linux and each system the module's .go-os declares, on amd64 and arm64, as <name>-<goos>-<goarch>[.exe] with its checksum, linked with -X main.version=<tag> (a no-op unless main declares version), writes the license texts of all they link as LICENSES.txt with its checksum, and lists binaries and texts in <dir>/binary-assets.txt once all are built; without BINARIES it builds nothing and writes the list empty
#   sign <tag> <dir>        writes <file>.sigstore.json beside the SBOM and each staged file
#   names <tag> <dir>       prints the Release's asset names, one per line; fails naming the first file <dir> lacks or holds empty
#   check <tag> <name...>   fails naming the first name GITHUB_REPOSITORY's published Release of <tag> does not list
#   cleanup-drafts <tag>    deletes every draft Release of <tag> in GITHUB_REPOSITORY, before that Release is created
set -euo pipefail

TOOLS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$TOOLS/gha-log.sh"
# shellcheck source=SCRIPTDIR/retry.sh
. "$TOOLS/retry.sh"
# shellcheck source=SCRIPTDIR/gh-api.sh
. "$TOOLS/gh-api.sh"
# shellcheck source=SCRIPTDIR/go-opt-in-files.sh
. "$TOOLS/go-opt-in-files.sh"

SBOM=sbom.spdx.json
# A file's asset name is its basename, so no two paths here may share one, nor
# a dashboard's (dashboards.sh).
TREE_FILES=(docs/openapi.json)
# Not an asset: the build step writes it once every binary is built, empty without
# BINARIES; sign and names refuse a directory without it rather than guess.
BINARY_LIST=binary-assets.txt
LICENSE_TEXTS=LICENSES.txt

die() {
  gha_annotate error '%s' "$*" >&2
  exit 1
}

tree_paths() { # <tree-ish> -> the path of each tree file the tree may hold
  bash "$TOOLS/dashboards.sh" list-tree "$1" || return
  printf '%s\n' "${TREE_FILES[@]}"
}

# A part is the file, its checksum or its bundle; names reads a lone part as a
# file handed on incomplete.
staged_names() { # <dir> -> the asset name of each tree file <dir> holds a part of, in tree_paths order
  local path f
  (
    shopt -s nullglob
    for f in "$1"/grafana-dashboard*.json "$1"/grafana-dashboard*.json.sha256 "$1"/grafana-dashboard*.json.sigstore.json; do
      f=${f##*/}
      f=${f%.sha256}
      printf '%s\n' "${f%.sigstore.json}"
    done
  ) | bash "$TOOLS/dashboards.sh" filter || return
  for path in "${TREE_FILES[@]}"; do
    printf '%s\n' "${path##*/}"
  done
}

cmd_stage() { # <tree-ish> <dir>
  local tree=$1 dir=$2 paths path name entry
  paths=$(tree_paths "$tree")
  while IFS= read -r path; do
    entry=$(git ls-tree --full-tree "$tree" -- "$path") || die "git cannot read ${path} at ${tree}"
    [ -n "$entry" ] || continue
    name=${path##*/}
    # A symlink's blob is its target's path, which would ship as the asset.
    case "$entry" in
      100644\ * | 100755\ *) ;;
      *) die "${path} at ${tree} is not a regular file, so ${name} cannot be published from it." ;;
    esac
    git cat-file blob "${tree}:${path}" >"$dir/$name" || die "git cannot read ${path} at ${tree}"
    (cd "$dir" && sha256sum "$name" >"$name.sha256")
  done <<<"$paths"
}

# client_module <package>, in the tree's worktree: the repository path of the
# package's module, the nearest go.mod at or above it. On status 1 stdout is the
# reason.
client_module() {
  local mod=$1 top dir
  # A symlink could lead the build out of the tree or past the module the path
  # names, so the package's real path must be the one it is named by.
  top=$(pwd -P)
  dir=$(cd "$1" 2>/dev/null && pwd -P) || dir=
  if [ "$dir" != "$top${1#.}" ]; then
    printf '%s is no directory inside the tree' "$1"
    return 1
  fi
  until [ -f "$mod/go.mod" ] || [ -L "$mod/go.mod" ]; do
    if [ "$mod" = . ]; then
      printf 'no go.mod is at or above %s' "$1"
      return 1
    fi
    mod=${mod%/*}
  done
  if [ -L "$mod/go.mod" ]; then
    printf '%s/go.mod is a symlink' "${mod#./}"
    return 1
  fi
  printf '%s' "${mod#./}"
}

cmd_build() { # <tree-ish> <tag> <dir>
  local tree=$1 tag=$2 dir=$3 name pkg mod oses rel goos goarch out built=()
  rm -f -- "$dir/$BINARY_LIST"
  if [ -z "${BINARIES:-}" ]; then
    : >"$dir/$BINARY_LIST"
    return 0
  fi
  case "$BINARIES" in
    *=*) name=${BINARIES%%=*} pkg=${BINARIES#*=} ;;
    *) die "BINARIES must be <name>=<package>, got '${BINARIES}'" ;;
  esac
  case "$name" in
    '' | .* | *[!a-z0-9._-]*) die "the binary name in BINARIES must be lowercase letters, digits, '.', '_' or '-', got '${name}'" ;;
  esac
  [[ "$pkg" =~ ^\.(/[A-Za-z0-9_][A-Za-z0-9_-]*(\.[A-Za-z0-9_-]+)*)*$ ]] \
    || die "the package in BINARIES must be . or ./<dir>, each part of <dir> a plain name, got '${pkg}'"
  # A worktree of the tree, so the binary is the release commit's whatever the
  # job checked out.
  BUILD_TREE=$(mktemp -d)
  TEXTS=$(mktemp -d)
  trap 'git worktree remove --force "$BUILD_TREE" 2>/dev/null || rm -rf -- "$BUILD_TREE"; rm -rf -- "$TEXTS"' EXIT
  git worktree add --quiet --detach "$BUILD_TREE" "$tree" || die "git cannot check out ${tree} to build ${name}"
  mod=$(cd "$BUILD_TREE" 2>&1 && client_module "$pkg") \
    || die "${name} cannot be built from ${tree}: ${mod}. ${tag} is not published without it."
  oses=$(cd "$BUILD_TREE" 2>&1 && go_os_list "$mod") \
    || die "${name} cannot be built from ${tree}: ${oses}. ${tag} is not published without it."
  # go refuses a nested module's package from the root, and a go.work would
  # build it against the workspace's modules, not the module's requirements.
  rel=$pkg
  [ "$mod" = . ] || rel=.${pkg#"./$mod"}
  for goos in linux $oses; do
    for goarch in amd64 arm64; do
      out="${name}-${goos}-${goarch}"
      [ "$goos" != windows ] || out="${out}.exe"
      (cd "$BUILD_TREE/$mod" && CGO_ENABLED=0 GOOS="$goos" GOARCH="$goarch" GOWORK=off \
        go build -trimpath -buildmode=exe -ldflags "-s -w -X main.version=${tag}" -o "$dir/$out" "$rel") \
        || die "${out} is missing, because go build of ${pkg} for ${goos}/${goarch} failed. ${tag} is not published without it."
      (cd "$dir" && sha256sum "$out" >"$out.sha256")
      built+=("$out")
      # Per target, because a module can be linked on one system alone.
      (cd "$BUILD_TREE/$mod" && CGO_ENABLED=0 GOOS="$goos" GOARCH="$goarch" \
        sh "$TOOLS/../configs/collect-licenses.sh" --name "$name" --out "$TEXTS" "$rel") \
        || die "${LICENSE_TEXTS} is missing, because the license texts of ${out} could not be collected. ${tag} is not published without it."
    done
  done
  # SOURCE-CODE.txt is about images.
  (cd "$TEXTS" && find . -type f ! -path ./SOURCE-CODE.txt | LC_ALL=C sort | while IFS= read -r out; do
    printf '======== %s ========\n\n' "${out#./}"
    cat "$out"
    printf '\n\n'
  done) >"$dir/$LICENSE_TEXTS"
  (cd "$dir" && sha256sum "$LICENSE_TEXTS" >"$LICENSE_TEXTS.sha256")
  built+=("$LICENSE_TEXTS")
  printf '%s\n' "${built[@]}" >"$dir/$BINARY_LIST"
}

binaries_in() { # <tag> <dir> -> the binary names the build step listed, one per line
  [ -f "$2/$BINARY_LIST" ] || die "${BINARY_LIST} is missing, so the binaries ${1} carries are unknown. ${1} is not published without it."
  cat "$2/$BINARY_LIST"
}

cmd_sign() { # <tag> <dir>
  local tag=$1 dir=$2 tree_names binaries name
  local files=("$SBOM")
  [ -s "$dir/$SBOM" ] || die "${SBOM} is missing. ${tag} is not published without it."
  tree_names=$(staged_names "$dir")
  binaries=$(binaries_in "$tag" "$dir")
  while IFS= read -r name; do
    [ ! -e "$dir/$name" ] || files+=("$name")
  done <<<"$tree_names"
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    [ -s "$dir/$name" ] || die "${name} is missing. ${tag} is not published without it."
    files+=("$name")
  done <<<"$binaries"
  cd "$dir"
  for name in "${files[@]}"; do
    # cosign v3 requires --bundle: its one .sigstore.json carries the
    # signature, certificate and Rekor inclusion proof
    # (https://github.com/sigstore/cosign/blob/main/CHANGELOG.md, v3.0.0).
    retry cosign sign-blob --yes "$name" --bundle "$name.sigstore.json" \
      || die "${name}.sigstore.json is missing, because cosign could not sign ${name}. ${tag} is not published without it."
  done
}

cmd_names() { # <tag> <dir>
  local tag=$1 dir=$2 tree_names binaries name f
  local names=("$SBOM" "$SBOM.sigstore.json")
  tree_names=$(staged_names "$dir")
  binaries=$(binaries_in "$tag" "$dir")
  while IFS= read -r name; do
    for f in "$name" "$name.sha256" "$name.sigstore.json"; do
      if [ -e "$dir/$f" ]; then
        names+=("$name" "$name.sha256" "$name.sigstore.json")
        break
      fi
    done
  done <<<"$tree_names"
  while IFS= read -r name; do
    [ -z "$name" ] || names+=("$name" "$name.sha256" "$name.sigstore.json")
  done <<<"$binaries"
  for f in "${names[@]}"; do
    [ -s "$dir/$f" ] || die "${f} is missing. ${tag} is not published without it."
  done
  printf '%s\n' "${names[@]}"
}

cmd_check() { # <tag> <name...>
  local tag=$1 have f
  shift
  [ "$#" -gt 0 ] || die "usage: release-assets.sh check TAG NAME..."
  # REST, not gh release view: GraphQL's secondary rate limit reads as "release not found".
  have=$(gh_api "repos/${GITHUB_REPOSITORY:?}/releases/tags/${tag}" --jq '.assets[].name') \
    || die "could not read the assets of Release ${tag}"
  for f; do
    grep -qxF "$f" <<<"$have" || die "Release ${tag} is missing asset ${f}"
  done
}

# gh release create with assets drafts, uploads, then publishes (cli/cli v2.96.0
# pkg/cmd/release/create/create.go), so an upload that died leaves a draft the
# by-tag read does not return.
cmd_cleanup_drafts() { # <tag>
  local tag=$1 rows id
  rows=$(gh_walk "repos/${GITHUB_REPOSITORY:?}/releases" --cap 50) \
    || die "could not list the releases of ${GITHUB_REPOSITORY}, so no orphaned draft of ${tag} is deleted"
  jq -r --arg v "$tag" 'select(.draft and .tag_name == $v) | .id' <<<"$rows" \
    | while IFS= read -r id; do
      gha_annotate notice 'deleting orphaned draft release %s for %s' "${id}" "${tag}"
      gh_api -X DELETE "repos/${GITHUB_REPOSITORY}/releases/${id}"
    done
}

case "${1:-}" in
  stage) cmd_stage "${2:?usage: release-assets.sh stage TREE-ISH DIR}" "${3:?usage: release-assets.sh stage TREE-ISH DIR}" ;;
  build) cmd_build "${2:?usage: release-assets.sh build TREE-ISH TAG DIR}" "${3:?usage: release-assets.sh build TREE-ISH TAG DIR}" "${4:?usage: release-assets.sh build TREE-ISH TAG DIR}" ;;
  sign) cmd_sign "${2:?usage: release-assets.sh sign TAG DIR}" "${3:?usage: release-assets.sh sign TAG DIR}" ;;
  names) cmd_names "${2:?usage: release-assets.sh names TAG DIR}" "${3:?usage: release-assets.sh names TAG DIR}" ;;
  check) cmd_check "${2:?usage: release-assets.sh check TAG NAME...}" "${@:3}" ;;
  cleanup-drafts) cmd_cleanup_drafts "${2:?usage: release-assets.sh cleanup-drafts TAG}" ;;
  *) die "usage: release-assets.sh stage|build|sign|names|check|cleanup-drafts ..." ;;
esac
