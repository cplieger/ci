#!/usr/bin/env bash
# Fails when the module in the current directory requires modernc.org/sqlite and takes another
# modernc.org/libc than sqlite's own go.mod names. sqlite is translated from C against that
# one libc, and its authors ask for exactly that version:
# https://pkg.go.dev/modernc.org/sqlite#hdr-Fragile_modernc_org_libc_dependency
# go.mod lists sqlite also when only a build tag, a test, a tool or another module brings it.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR
. "$(dirname "${BASH_SOURCE[0]}")/gha-log.sh"

if ! go mod edit -json | jq -e 'any(.Require[]?; .Path == "modernc.org/sqlite")' >/dev/null; then
  echo "sqlite and libc: this module does not require modernc.org/sqlite"
  exit 0
fi
sqlite=$(go list -m -json modernc.org/sqlite)
version=$(jq -r .Version <<<"$sqlite")
want=$(go mod edit -json "$(jq -r .GoMod <<<"$sqlite")" | jq -r '.Require[]? | select(.Path == "modernc.org/libc").Version')
if [ -z "$want" ]; then
  gha_annotate error "modernc.org/sqlite %s names no modernc.org/libc, so this check has nothing to compare" "$version"
  exit 1
fi
have=$(go list -m -json modernc.org/libc | jq -r '.Version + if .Replace then ", replaced by \(.Replace.Path) \(.Replace.Version // "")" else "" end')
if [ "$have" != "$want" ]; then
  gha_annotate error "modernc.org/sqlite %s needs modernc.org/libc %s, and this module takes %s. Remove any replace of libc. 'go mod graph' shows a module that asks for the newer libc: choose a version of it, or of sqlite, that fits. If none asks for it, run 'go get modernc.org/libc@%s'" \
    "$version" "$want" "$have" "$want"
  exit 1
fi
printf 'sqlite and libc: sqlite %s takes the libc it names, %s\n' "$version" "$want"
