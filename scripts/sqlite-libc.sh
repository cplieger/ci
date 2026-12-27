#!/usr/bin/env bash
# Fails when the module in the current directory builds modernc.org/sqlite with another
# modernc.org/libc than sqlite's own go.mod names. sqlite is translated from C against that
# one libc, and its authors ask for exactly that version:
# https://pkg.go.dev/modernc.org/sqlite#hdr-Fragile_modernc_org_libc_dependency
# Go picks the highest version any module asks for, so another module, a `go get -u` or a
# vulnerability update can raise libc past it while the build still succeeds.
set -euo pipefail
# shellcheck source-path=SCRIPTDIR
. "$(dirname "${BASH_SOURCE[0]}")/gha-log.sh"

built=$(go list -deps -test -f '{{with .Module}}{{.Path}}{{end}}' ./...)
if ! grep -qx 'modernc.org/sqlite' <<<"$built"; then
  echo "sqlite and libc: this module builds without modernc.org/sqlite"
  exit 0
fi
sqlite=$(go list -m -json modernc.org/sqlite)
want=$(go mod edit -json "$(jq -r .GoMod <<<"$sqlite")" | jq -r '.Require[]? | select(.Path == "modernc.org/libc").Version')
libc=$(go list -m -json modernc.org/libc)
have=$(jq -r 'if .Replace then "a replacement of " else "" end + .Version' <<<"$libc")
version=$(jq -r .Version <<<"$sqlite")
if [ -z "$want" ]; then
  gha_annotate error "modernc.org/sqlite %s names no modernc.org/libc, so this check has nothing to compare" "$version"
  exit 1
fi
if [ "$have" != "$want" ]; then
  gha_annotate error "modernc.org/sqlite %s needs modernc.org/libc %s, and this module builds it with %s. Run 'go get modernc.org/libc@%s'. If 'go mod tidy' raises it again, 'go mod graph' shows which module asks for the newer one" \
    "$version" "$want" "$have" "$want"
  exit 1
fi
echo "sqlite and libc: sqlite $version runs on the libc it names, $want"
