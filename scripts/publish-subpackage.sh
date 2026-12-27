#!/usr/bin/env bash
# Publishes the TS package in the working directory at VERSION, a root
# version (vX.Y.Z) or a lane tag (<lane>/vX.Y.Z): npm under the `dev` dist-tag
# on the dev channel, npm then JSR (CLI JSR_VERSION) on stable. A registry that
# already serves the version is skipped, so a rerun completes a partial
# publish. A `"private": true` package is a dry run on both, checking neither.
# OIDC only: trusted publishers at npmjs.com and jsr.io.
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
: "${VERSION:?}" "${CHANNEL:?}"

ver="${VERSION##*/}"
ver="${ver#v}"
pkg="$(npm pkg get name | tr -d '\"')"
npm pkg set version="$ver"
# jsr takes no dependency younger than a day (deno's minimumDependencyAge), which would
# hold back each package for a day after a stable version of a sibling it imports. The
# packages of its own scope are excepted.
node -e "const fs=require('fs'),f='jsr.json',j=JSON.parse(fs.readFileSync(f));j.version='${ver}';j.minimumDependencyAge??={age:'P1D',exclude:['jsr:'+j.name.split('/')[0]+'/*']};fs.writeFileSync(f,JSON.stringify(j,null,2)+'\n')"
NPM_TAG_ARGS=()
if [ "$CHANNEL" != "stable" ]; then
  NPM_TAG_ARGS=(--tag dev)
fi
DRY_RUN=()
if [ "$(jq -r '.private // false' package.json)" = true ]; then
  DRY_RUN=(--dry-run)
  gha_annotate notice '%s is private, so its publish is a dry run' "$pkg"
  npm publish --dry-run --access public "${NPM_TAG_ARGS[@]}"
elif npm view "$pkg@$ver" version >/dev/null 2>&1; then
  gha_annotate notice 'npm: %s@%s is already published, so it is skipped' "$pkg" "$ver"
else
  npm publish --access public "${NPM_TAG_ARGS[@]}"
fi
if [ "$CHANNEL" != "stable" ]; then
  echo "dev channel: JSR not published"
  exit 0
fi
: "${JSR_VERSION:?}"
if [ "${#DRY_RUN[@]}" -eq 0 ] && curl -fsSL "https://jsr.io/${pkg}/meta.json" \
  | jq -e --arg v "$ver" '.versions[$v]' >/dev/null 2>&1; then
  gha_annotate notice 'jsr: %s@%s is already published, so it is skipped' "$pkg" "$ver"
else
  # deno's `jsr publish` uses BYONM, so runtime dependencies (e.g.
  # @cplieger/actions -> @cplieger/reactive) must already be in node_modules,
  # which the npm publish above does not install.
  npm install --no-save
  npx -y "jsr@${JSR_VERSION}" publish "${DRY_RUN[@]}" --allow-dirty
fi
