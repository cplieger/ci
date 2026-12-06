#!/usr/bin/env bash
# Usage: go-workspace.sh <dir>...    (probed by scripts/test_go_sibling_heads.py)
# Writes a go.work in the current directory, the repository root, naming those module
# dirs, so each one builds against the others' checked-out source instead of the
# versions its go.mod names. A committed go.work is removed first, because `go work
# init` refuses to overwrite one. The caller sets GOTOOLCHAIN=auto: the workspace's go
# line is the highest module's, which can sit above the toolchain setup-go installed
# from one module's go.mod.
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

[ "$#" -ge 1 ] || {
  echo "usage: $(basename -- "$0") <dir>..." >&2
  exit 2
}

rm -f go.work go.work.sum
go work init "$@"
gha_say 'go.work: %s' "$*"
