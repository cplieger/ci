#!/usr/bin/env bash
# An image's Release assets in one directory: the SBOM, each tree file (the tree's dashboards, then
# TREE_FILES) and any opted-in client binaries, each with a cosign bundle and, but the SBOM, a .sha256.
#   stage <tree-ish> <dir>  writes each tree file the tree holds into an existing <dir>, with its checksum; reads git in the working directory
#   build <tree-ish> <tag> <dir>  with BINARIES=<name>=<package>, builds the package at the tree for each binary_targets entry as <name>-<goos>-<goarch>[.exe] with its checksum, stamped -X main.version=<tag>, and lists them in <dir>/binary-assets.txt; nothing without BINARIES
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
# Not an asset: sign and names read it to know which binaries the build step made.
BINARY_LIST=binary-assets.txt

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

# binary_targets <package>, run in the tree's worktree with a package cmd_build
# accepted: linux/amd64 and linux/arm64, then amd64 and arm64 of each system the
# package's module (the nearest go.mod at or above it) declares in .go-os, one
# per line. On status 1 stdout is the reason.
binary_targets() {
  local mod=$1 oses goos
  until [ -f "$mod/go.mod" ]; do
    if [ "$mod" = . ]; then
      printf 'no go.mod is at or above %s' "$1"
      return 1
    fi
    mod=${mod%/*}
  done
  oses=$(go_os_list "${mod#./}") || {
    printf '%s' "$oses"
    return 1
  }
  for goos in linux $oses; do
    printf '%s/amd64\n%s/arm64\n' "$goos" "$goos"
  done
}

cmd_build() { # <tree-ish> <tag> <dir>
  local tree=$1 tag=$2 dir=$3 name pkg src list target goos goarch out targets
  [ -n "${BINARIES:-}" ] || return 0
  case "$BINARIES" in
    *=*) name=${BINARIES%%=*} pkg=${BINARIES#*=} ;;
    *) die "BINARIES must be <name>=<package>, got '${BINARIES}'" ;;
  esac
  case "$name" in
    '' | .* | *[!a-z0-9._-]*) die "the binary name in BINARIES must be lowercase letters, digits, '.', '_' or '-', got '${name}'" ;;
  esac
  case "$pkg" in
    . | ./*[!/]) ;;
    *) die "the package in BINARIES must be . or ./<dir>, got '${pkg}'" ;;
  esac
  case "/$pkg/" in
    */../*) die "the package in BINARIES must stay inside the repository, got '${pkg}'" ;;
  esac
  # A worktree of the tree, so the binary is the release commit's whatever the
  # job checked out.
  src=$(mktemp -d)
  git worktree add --quiet --detach "$src" "$tree" || die "git cannot check out ${tree} to build ${name}"
  if ! list=$(cd "$src" && binary_targets "$pkg"); then
    git worktree remove --force "$src"
    die "${name} cannot be built from ${tree}: ${list}. ${tag} is not published without it."
  fi
  mapfile -t targets <<<"$list"
  : >"$dir/$BINARY_LIST"
  for target in "${targets[@]}"; do
    goos=${target%/*} goarch=${target#*/}
    out="${name}-${goos}-${goarch}"
    [ "$goos" != windows ] || out="${out}.exe"
    if ! (cd "$src" && CGO_ENABLED=0 GOOS="$goos" GOARCH="$goarch" \
      go build -trimpath -ldflags "-s -w -X main.version=${tag}" -o "$dir/$out" "$pkg"); then
      git worktree remove --force "$src"
      die "${out} is missing, because go build of ${pkg} for ${target} failed. ${tag} is not published without it."
    fi
    (cd "$dir" && sha256sum "$out" >"$out.sha256")
    printf '%s\n' "$out" >>"$dir/$BINARY_LIST"
  done
  git worktree remove --force "$src"
}

binaries_in() { # <dir> -> the binary names the build step listed, one per line
  [ ! -e "$1/$BINARY_LIST" ] || cat "$1/$BINARY_LIST"
}

cmd_sign() { # <tag> <dir>
  local tag=$1 dir=$2 tree_names name
  local files=("$SBOM")
  [ -s "$dir/$SBOM" ] || die "${SBOM} is missing. ${tag} is not published without it."
  tree_names=$(staged_names "$dir")
  while IFS= read -r name; do
    [ ! -e "$dir/$name" ] || files+=("$name")
  done <<<"$tree_names"
  while IFS= read -r name; do
    [ -n "$name" ] || continue
    [ -s "$dir/$name" ] || die "${name} is missing. ${tag} is not published without it."
    files+=("$name")
  done < <(binaries_in "$dir")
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
  local tag=$1 dir=$2 tree_names name f
  local names=("$SBOM" "$SBOM.sigstore.json")
  tree_names=$(staged_names "$dir")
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
  done < <(binaries_in "$dir")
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
