#!/usr/bin/env bash
# Runs each test file named as an argument by itself, as many at once as the
# machine has cores. A failed one prints its whole output, a passed one its last
# lines. All of them run; the exit is 1 when one failed.
set -euo pipefail

here=$(dirname -- "${BASH_SOURCE[0]}")
# shellcheck source=scripts/gha-log.sh
. "$here/gha-log.sh"

run_one() {
  local file=$1 log rc=0 start=$SECONDS
  log=$(mktemp)
  # So a file that hangs until the job is stopped has left its name.
  gha_say '%s started' "$file"
  case ${file##*/} in
    test_*.py) python3 -m unittest discover -s "$(dirname -- "$file")" -p "${file##*/}" -v ;;
    *.py) python3 "$file" ;;
    *) bash "$file" ;;
  esac >"$log" 2>&1 </dev/null || rc=$?
  {
    flock 9
    if [ "$rc" -eq 0 ]; then
      gha_say '%s passed after %s s' "$file" "$((SECONDS - start))"
      tail -n 4 "$log"
    else
      gha_say '%s failed after %s s' "$file" "$((SECONDS - start))"
      cat "$log"
      gha_annotate error '%s failed with exit %s' "$file" "$rc"
    fi
  } 9>>"$LOCK"
  rm -f "$log"
  [ "$rc" -eq 0 ]
}

if [ "${1:-}" = --one ]; then
  # A plain call: errexit does not reach inside a function left of `||`.
  run_one "$2"
  exit
fi

[ "$#" -gt 0 ] || {
  gha_annotate error '%s' 'run-tests.sh was given no test file'
  exit 1
}
LOCK=$(mktemp)
export LOCK
trap 'rm -f "$LOCK"' EXIT
# The largest file first, so a long one does not start when the rest is done.
stat -c '%s %n' -- "$@" | sort -rn | cut -d' ' -f2- | tr '\n' '\0' \
  | xargs -0 -n 1 -P "$(nproc)" bash "${BASH_SOURCE[0]}" --one || exit 1
echo "all $# test files passed"
