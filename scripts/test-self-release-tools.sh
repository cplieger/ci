#!/usr/bin/env bash
# The fixtures write workflow text holding a literal $CI_TOOLS, which must not expand here.
# shellcheck disable=SC2016
# Probe self-release.yaml's "List the scripts consumers run" step and the gate's scripts/ match.
# The step body is extracted from the workflow and run in fixture trees, so what is tested ships.
# Run: bash scripts/test-self-release-tools.sh   (exit 0 = pass)
set -uo pipefail

ROOT=$(cd -- "$(dirname -- "$0")/.." && pwd)
WORKFLOW=${SELF_RELEASE_WORKFLOW:-$ROOT/.github/workflows/self-release.yaml}
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

failures=0
pass() { printf '  PASS  %s\n' "$1"; }
fail() {
  printf '  FAIL  %s: %s\n' "$1" "$2"
  failures=$((failures + 1))
}

python3 - "$WORKFLOW" "$WORK/tools.sh" "$WORK/gate.sh" <<'PY' || exit 1
import sys, yaml
wf, tools_out, gate_out = sys.argv[1:4]
steps = yaml.safe_load(open(wf))['jobs']['release']['steps']
by_id = {s.get('id'): s for s in steps}
open(tools_out, 'w').write(by_id['tools']['run'])
open(gate_out, 'w').write(by_id['gate']['run'])
PY

# fixture <name>: a tree with one shell tool, one it sources, one Go module tool and an action.
fixture() {
  local d="$WORK/$1"
  mkdir -p "$d/scripts/gomod" "$d/.github/workflows" "$d/actions/a"
  cp "$ROOT/scripts/gha-log.sh" "$d/scripts/gha-log.sh"
  printf '. "$(dirname "$0")/lib.sh"\n' >"$d/scripts/run.sh"
  printf 'true\n' >"$d/scripts/lib.sh"
  printf 'module example.com/gomod\n' >"$d/scripts/gomod/go.mod"
  printf 'jobs:\n  a:\n    steps:\n      - run: bash "$CI_TOOLS/run.sh"\n      - run: go build -C "$CI_TOOLS/gomod" .\n' \
    >"$d/.github/workflows/w.yaml"
  printf 'runs:\n  steps:\n    - run: bash ../../scripts/gha-log.sh\n' >"$d/actions/a/action.yml"
  printf '%s\n' "$d"
}

run_tools() { # run_tools <dir>: sets rc, out and the step's scripts output
  : >"$WORK/out"
  out=$(cd "$1" && GITHUB_WORKSPACE="$1" GITHUB_OUTPUT="$WORK/out" bash -e "$WORK/tools.sh" 2>&1)
  rc=$?
  scripts=$(sed -n 's/^scripts=//p' "$WORK/out")
}

d=$(fixture ok)
run_tools "$d"
if [ "$rc" -eq 0 ]; then pass 'a Go module tool directory is accepted'; else fail 'a Go module tool directory is accepted' "rc=$rc: $out"; fi
case " $scripts " in *" gomod/ "*) pass 'the module directory is listed as gomod/' ;; *) fail 'the module directory is listed as gomod/' "scripts=$scripts" ;; esac
case " $scripts " in *" lib.sh "*) pass 'a sourced script is followed' ;; *) fail 'a sourced script is followed' "scripts=$scripts" ;; esac

d=$(fixture missing)
printf '      - run: bash "$CI_TOOLS/gone.sh"\n' >>"$d/.github/workflows/w.yaml"
run_tools "$d"
case "$rc:$out" in [1-9]*'runs scripts/gone.sh, which does not exist'*) pass 'a missing script still fails' ;; *) fail 'a missing script still fails' "rc=$rc: $out" ;; esac

d=$(fixture plaindir)
mkdir -p "$d/scripts/notmod"
printf '      - run: ls "$CI_TOOLS/notmod"\n' >>"$d/.github/workflows/w.yaml"
run_tools "$d"
case "$rc:$out" in [1-9]*'runs scripts/notmod, which does not exist'*) pass 'a directory with no go.mod still fails' ;; *) fail 'a directory with no go.mod still fails' "rc=$rc: $out" ;; esac

# The gate's scripts/ arm, run on the pattern the workflow ships.
arm=$(awk '/^ *scripts\/\*\)$/{f=1;next} f&&/^ *case " \$TOOL_SCRIPTS " in$/{getline; print; exit}' "$WORK/gate.sh")
pattern=${arm%)}
pattern=${pattern#"${pattern%%[![:space:]]*}"}
[ -n "$pattern" ] || fail 'the gate arm is found' 'no case pattern after scripts/*) in the gate step'
matches() { # matches <changed path>
  # rel and TOOL_SCRIPTS are read by the shipped pattern through eval.
  # shellcheck disable=SC2034
  local rel="${1#scripts/}" TOOL_SCRIPTS=" run.sh lib.sh gomod/ "
  eval "case \" \$TOOL_SCRIPTS \" in $pattern) return 0 ;; esac"
  return 1
}
for f in scripts/run.sh scripts/gomod/main.go scripts/gomod/go.sum; do
  if matches "$f"; then pass "the gate counts $f"; else fail "the gate counts $f" "pattern: $pattern"; fi
done
for f in scripts/other.sh scripts/gomodx/main.go scripts/test-run.sh; do
  if matches "$f"; then fail "the gate ignores $f" "pattern: $pattern"; else pass "the gate ignores $f"; fi
done

if [ "$failures" -ne 0 ]; then
  printf 'FAILED: %d check(s)\n' "$failures" >&2
  exit 1
fi
printf 'all self-release tools checks passed\n'
