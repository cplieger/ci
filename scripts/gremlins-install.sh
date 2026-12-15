#!/usr/bin/env bash
# Installs the pinned gremlins release asset as DEST/gremlins, checking the
# archive against the sha256 pinned below before anything reads it: a release
# tag can move (https://github.com/go-gremlins/gremlins/issues/326), so the
# version alone does not fix what runs. A DEST already holding an executable
# gremlins is kept.
# Usage: gremlins-install.sh DEST
# Env: GREMLINS_VERSION (v-prefixed), pinned in .github/workflows/mutation-gremlins-repo.yaml.
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

# The trailer is the release tag the digest was taken from;
# scripts/test-gremlins-scripts.py fails one that differs from GREMLINS_VERSION.
# renovate: datasource=github-release-attachments depName=go-gremlins/gremlins
GREMLINS_SHA256_LINUX_AMD64=c5004325455c346d154167a3b5c0a8f107e5cae417616147f8564d13416f0f88 # v0.9.0

dest="${1:?destination directory}"
: "${GREMLINS_VERSION:?}"
if [[ ! ${GREMLINS_VERSION} =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  gha_annotate error 'GREMLINS_VERSION %s is not a vMAJOR.MINOR.PATCH release tag, so no gremlins is installed' "${GREMLINS_VERSION}"
  exit 1
fi
[ ! -x "${dest}/gremlins" ] || exit 0

asset="gremlins_${GREMLINS_VERSION#v}_linux_amd64.tar.gz"
# The archive is fetched and extracted in a directory of this process's own and
# published by one rename, so a killed install leaves nothing at DEST.
tmp="${dest}.tmp-$$"
trap 'rm -rf "${tmp}"' EXIT
trap 'exit 143' TERM
rm -rf "${tmp}"
mkdir -p "${tmp}"

# said COMMAND...: COMMAND with both streams replayed through gha_say_lines and
# its own status returned. curl's and tar's diagnostics are text no character
# rule constrains, so none reaches the log raw.
said() {
  local rc=0
  "$@" >"${tmp}/said.log" 2>&1 || rc=$?
  gha_say_lines <"${tmp}/said.log"
  return "${rc}"
}

said curl -fsSL --connect-timeout 10 --max-time 120 --retry 7 --retry-max-time 150 --retry-all-errors \
  -o "${tmp}/${asset}" "https://github.com/go-gremlins/gremlins/releases/download/${GREMLINS_VERSION}/${asset}"
if ! printf '%s  %s\n' "${GREMLINS_SHA256_LINUX_AMD64}" "${tmp}/${asset}" | sha256sum --check --status -; then
  gha_annotate error '%s of gremlins %s does not match the pinned sha256 %s, so it is neither extracted nor run' \
    "${asset}" "${GREMLINS_VERSION}" "${GREMLINS_SHA256_LINUX_AMD64}"
  exit 1
fi
said tar -xzf "${tmp}/${asset}" -C "${tmp}" gremlins
if [ ! -x "${tmp}/gremlins" ]; then
  gha_annotate error '%s of gremlins %s holds no executable gremlins' "${asset}" "${GREMLINS_VERSION}"
  exit 1
fi
rm -f "${tmp}/${asset}" "${tmp}/said.log"
rm -rf "${dest}"
mv -T "${tmp}" "${dest}"
