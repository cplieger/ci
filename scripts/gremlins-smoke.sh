#!/usr/bin/env bash
# Run the pinned gremlins release the way the weekly runner does: the release asset,
# mounted read-only into an OLDER consumer image against a module that image can
# build, where it must report a killed mutant and print it in the line shape the
# cost model prices mutants from. Nothing else runs that pairing until a weekly
# cron fires (.github/workflows/self-tests.yaml gremlins-smoke).
#
# Usage (from the ci checkout root): gremlins-smoke.sh
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
# shellcheck source=SCRIPTDIR/gremlins-cid.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gremlins-cid.sh"

# The status a container this run could not be shown to have stopped gives, and
# the longest one of them may take: the gremlins-smoke job's own cap would otherwise end
# the step with a measured pass still running behind its killed client.
CID_UNREAPED=123
SMOKE_TIMEOUT=1800

# The version every annotation names, read out of the installer this run calls,
# which pins it.
INSTALL_TOOL="$(dirname -- "${BASH_SOURCE[0]}")/install-tool.sh"
GREMLINS_VERSION=$(grep -oP '^GREMLINS_VERSION=\K\S+' "${INSTALL_TOOL}" | head -1) || GREMLINS_VERSION=''
[ -n "${GREMLINS_VERSION}" ] || {
  gha_annotate error 'GREMLINS_VERSION is not pinned in scripts/install-tool.sh'
  exit 1
}

# Read once: assert_completion_line loads gremlins-shard.py from here, and a test
# driving that function alone names the directory itself.
SCRIPTS_DIR="${SCRIPTS_DIR:-$(dirname -- "${BASH_SOURCE[0]}")}"

# The oldest Go the binary must keep starting under, read out of the fallback
# gremlins-prepare.sh records for a go.mod naming none: a copy here would prove a
# pairing it moved off.
prepare="$(dirname -- "${BASH_SOURCE[0]}")/gremlins-prepare.sh"
floor=$(grep -oP 'gover:-\K[0-9]+\.[0-9]+(\.[0-9]+)?' "${prepare}" | head -1) || floor=''
[ -n "${floor}" ] || {
  gha_annotate error 'gremlins-prepare.sh names no fallback Go version, so there is no consumer floor to run'
  exit 1
}
CONSUMER_IMAGE="golang:${floor}"

work=$(mktemp -d)
trap 'rm -rf "${work}"' EXIT
CID_DIR="${work}"
CID_BOUND=(timeout -k 60 "${SMOKE_TIMEOUT}")
bin="${work}/bin"
src="${work}/src"
cross="${work}/cross"
mkdir -p "${bin}" "${src}" "${cross}"

rc=0
# curl's and tar's diagnostics are text no character rule constrains, so none
# reaches the log raw.
timeout -k 60 600 bash "${INSTALL_TOOL}" "${bin}" gremlins 2>&1 \
  | gha_say_lines || rc=${PIPESTATUS[0]}
# install-tool.sh exits 1 on its refusals, which reach the log escaped, not annotated.
if [ "${rc}" -eq 1 ]; then
  gha_annotate error 'install-tool.sh refused or could not write gremlins %s (exit 1), as the line above says' \
    "${GREMLINS_VERSION}"
  exit 1
elif [ "${rc}" -ne 0 ]; then
  gha_annotate error 'gremlins %s did not install (exit %s)' "${GREMLINS_VERSION}" "${rc}"
  exit 1
fi

cat >"${src}/go.mod" <<'EOF'
module smoke

go 1.26
EOF
mkdir -p "${cross}/lib" "${cross}/app"
# The fixture of the pinned release's cross-package verdict: Add in lib is
# exercised by app's test alone, so -coverpkg ./... admits the ARITHMETIC_BASE
# mutant of lib/add.go and the executor then runs lib, which has no test.
cat >"${cross}/go.mod" <<'EOF'
module example.com/m

go 1.26
EOF
cat >"${cross}/lib/add.go" <<'EOF'
package lib

func Add(a, b int) int { return a + b }
EOF
cat >"${cross}/app/sum.go" <<'EOF'
package app

import "example.com/m/lib"

func Sum(a, b int) int { return lib.Add(a, b) }
EOF
cat >"${cross}/app/sum_test.go" <<'EOF'
package app

import "testing"

func TestSum(t *testing.T) {
	if got := Sum(2, 3); got != 5 {
		t.Fatalf("Sum(2, 3) = %d, want 5", got)
	}
}
EOF
# One CONDITIONALS_BOUNDARY mutant (`>` to `>=`) the test below catches, so a run
# that reports no KILLED mutant measured nothing.
cat >"${src}/calc.go" <<'EOF'
package smoke

func Over(n int) bool { return n > 10 }
EOF
cat >"${src}/calc_test.go" <<'EOF'
package smoke

import "testing"

func TestOver(t *testing.T) {
	for n, want := range map[int]bool{10: false, 11: true} {
		if got := Over(n); got != want {
			t.Fatalf("Over(%d) = %v, want %v", n, got, want)
		}
	}
}
EOF

# emit_pass prints the consumer's two runs, in gremlins-run.sh's shape: gremlins
# times the suite per package and saves the profile with that record beside it,
# and the mutation run reuses it, deriving each mutant's budget from its package.
# Both carry the one --coverpkg, which the saved profile's fingerprint records.
# gremlins writes the profile 0600 as the container's root
# (https://github.com/go-gremlins/gremlins/blob/v0.10.2/internal/coverage/fingerprint.go#L139),
# and assert_cross_package_admitted reads it from the host as the runner's user.
emit_pass() {
  cat <<'EOF'
set -euo pipefail
gremlins unleash --dry-run --coverpkg ./... --test-selection=false \
  --coverage-profile-out /src/cover.profile --output /src/inv.json .
chmod 0644 /src/cover.profile
gremlins unleash --workers 1 --timeout-coefficient 3 --timeout-min 60s --coverpkg ./... \
  --test-selection=false --coverage-profile /src/cover.profile --output /src/out.json .
EOF
}

# assert_package_timed LOG: the mutation run must have read the per-package test
# times the dry run saved, or every mutant fell back to the whole run's timeout
# (https://github.com/go-gremlins/gremlins/blob/v0.10.2/internal/coverage/coverage.go#L346-L357).
assert_package_timed() {
  if grep -q 'brings no package test times' "$1"; then
    gha_annotate error 'gremlins %s read no per-package test times from the saved profile, so every mutant ran under the whole run timeout' \
      "${GREMLINS_VERSION}"
    return 1
  fi
}

# assert_killed FILE: the result document must show this fixture's planted mutant
# killed. A log line reading "KILLED: 0" passes a grep for KILLED and any byte
# passes a size test, so the document is parsed instead: an integral
# mutants_killed equal to the KILLED mutations it lists, at least one of them in
# calc.go itself, which is where the fixture's own mutant is.
assert_killed() {
  local doc counts killed listed in_calc line
  if [ ! -s "$1" ] || ! doc=$(<"$1"); then
    gha_annotate error 'gremlins %s wrote no result document under %s' \
      "${GREMLINS_VERSION}" "${CONSUMER_IMAGE}"
    return 1
  fi
  if ! counts=$(jq -er '
    (.mutants_killed | select(type == "number" and . >= 0 and . == floor)) as $k
    | [.files[]? | ((.file_name // "") | ltrimstr("./")) as $f
      | .mutations[]? | select((.status // "") == "KILLED") | $f] as $kills
    | "\($k) \($kills | length) \([$kills[] | select(. == "calc.go")] | length)"
  ' <<<"${doc}" 2>&1); then
    gha_say_lines <<<"${counts}"
    gha_annotate error 'the result document of gremlins %s carries no integral mutants_killed count' \
      "${GREMLINS_VERSION}"
    return 1
  fi
  read -r killed listed in_calc <<<"${counts}"
  # A string comparison: jq prints a large integral count in a form test's -ne
  # cannot parse, and a failed -ne would read as equal.
  if [ "${killed}" != "${listed}" ] || [ "${listed}" -lt 1 ]; then
    gha_annotate error 'gremlins %s reports %s killed mutant(s) and lists %s of them, so its run measured nothing' \
      "${GREMLINS_VERSION}" "${killed}" "${listed}"
    return 1
  fi
  if [ "${in_calc}" -lt 1 ]; then
    gha_annotate error 'gremlins %s killed no mutant of calc.go, the one file the fixture plants a mutant in' \
      "${GREMLINS_VERSION}"
    return 1
  fi
}

# assert_cross_package_admitted PROFILE: the pass must credit lib/add.go with an
# executed block, which is what admits the mutant the verdict assertion is about;
# without -coverpkg ./... Go selects the tested package alone, so that assertion
# would read an unjudged mutant as a moved verdict. The grammar is cover's parseLine.
assert_cross_package_admitted() {
  local state
  if [ ! -s "$1" ]; then
    gha_annotate error 'the cross-package pass under %s wrote no coverage profile, so it admits no mutant of lib/add.go' \
      "${CONSUMER_IMAGE}"
    return 1
  fi
  state=$(awk '
    NR == 1 {
      if ($0 !~ /^mode: [^[:space:]]+$/) { bad = 1; exit }
      next
    }
    {
      if ($0 !~ /^.+:[0-9]+\.[0-9]+,[0-9]+\.[0-9]+ [0-9]+ [0-9]+$/) { bad = 1; exit }
      id = $0
      sub(/[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+$/, "", id)
      sub(/:[0-9]+\.[0-9]+,[0-9]+\.[0-9]+$/, "", id)
      if (id ~ /(^|\/)lib\/add\.go$/ && $NF + 0 > 0) { admitted = 1 }
    }
    END {
      if (bad) { print "unparsable" } else if (admitted) { print "admitted" } else { print "absent" }
    }
  ' "$1" 2>/dev/null) || state=unreadable
  if [ "${state}" != admitted ]; then
    gha_annotate error 'the coverage profile of the cross-package pass is %s: it admits no mutant of lib/add.go, so gremlins %s judged nothing the verdict assertion is about' \
      "${state}" "${GREMLINS_VERSION}"
    return 1
  fi
}

# add_position FILE prints "<line>:<column>" of the + in the fixture's Add body,
# where gremlins reports its mutant (upstream/h3's observed.log: lib/add.go:5:11).
add_position() {
  awk 'match($0, /return a \+ b/) { printf "%d:%d\n", FNR, RSTART + 9; exit }' "$1"
}

# assert_cross_package_lived DOC FIXTURE: the pinned release reports the
# ARITHMETIC_BASE mutant at FIXTURE's own position in lib/add.go as LIVED and kills
# nothing, because whole-module coverage admits it while the executor runs its own
# package alone: packages() adds a mutant's dependents only under --cross-package,
# which defaults to false while this script passes no such flag
# (https://github.com/go-gremlins/gremlins/blob/v0.10.2/internal/engine/executor.go#L790-L798).
# Every weekly score of a repository whose tests live beside the code rests on it.
assert_cross_package_lived() {
  local doc at counts lived listed in_lib killed
  at=$(add_position "$2")
  if [ -z "${at}" ]; then
    gha_annotate error 'the cross-package fixture %s carries no Add body of the shape a + b, so there is no mutant position to assert' \
      "${2##*/}"
    return 1
  fi
  if [ ! -s "$1" ] || ! doc=$(<"$1"); then
    gha_annotate error 'gremlins %s wrote no result document for the cross-package fixture under %s' \
      "${GREMLINS_VERSION}" "${CONSUMER_IMAGE}"
    return 1
  fi
  if ! counts=$(jq -er --arg at "lib/add.go:${at}" '
    (.mutants_lived | select(type == "number" and . >= 0 and . == floor)) as $l
    | (.mutants_killed | select(type == "number" and . >= 0 and . == floor)) as $k
    | [.files[]? | ((.file_name // "") | ltrimstr("./")) as $f
      | .mutations[]? | select((.status // "") == "LIVED")
      | "\($f):\(.line // 0):\(.column // 0) \(.type // "")"] as $lives
    | "\($l) \($lives | length) \([$lives[] | select(. == "\($at) ARITHMETIC_BASE")] | length) \($k)"
  ' <<<"${doc}" 2>&1); then
    gha_say_lines <<<"${counts}"
    gha_annotate error 'the cross-package result document of gremlins %s carries no integral mutant counts' \
      "${GREMLINS_VERSION}"
    return 1
  fi
  read -r lived listed in_lib killed <<<"${counts}"
  # String comparisons, as assert_killed's are, and for the same reason.
  if [ "${lived}" != "${listed}" ] || [ "${in_lib}" -lt 1 ] || [ "${killed}" != 0 ]; then
    gha_annotate error 'gremlins %s reports %s lived mutant(s), lists %s, %s of them ARITHMETIC_BASE at lib/add.go:%s, and %s killed: the cross-package verdict of the pinned release moved, so every weekly score rebases' \
      "${GREMLINS_VERSION}" "${lived}" "${listed}" "${in_lib}" "${at}" "${killed}"
    return 1
  fi
}

# emit_completion_probe prints the program assert_completion_line runs. It loads
# scripts/gremlins-shard.py by file spec, so the pattern that prices every mutant
# keeps its one owner, and reads the log the release itself wrote.
emit_completion_probe() {
  cat <<'EOF'
import importlib.util
import sys
from pathlib import Path

scripts, log = Path(sys.argv[1]).resolve(), Path(sys.argv[2])
sys.path.insert(0, str(scripts))
spec = importlib.util.spec_from_file_location('gremlins_shard', scripts / 'gremlins-shard.py')
shard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(shard)
lines = log.read_text(errors='replace').splitlines()
hits = [
    line.strip()
    for line in lines
    if (m := shard.COMPLETION.match(line))
    and m['file'].rsplit('/', 1)[-1] == 'calc.go'
    and line.split()[0] == 'KILLED'
]
if not hits:
    near = [line.strip() for line in lines if 'calc.go' in line][:3]
    print(f'no KILLED calc.go line of this run matches COMPLETION; nearest lines: {near}')
    raise SystemExit(1)
print(f'COMPLETION matches the release own per-mutant line: {hits[0]}')
EOF
}

# assert_completion_line LOG: the per-mutant line the pinned release printed for
# the fixture's killed mutant must match scripts/gremlins-shard.py COMPLETION,
# which is where every mutant's wall time is read from. Everything else that
# pins that format is a fixture this repository writes itself, so a release that
# renames a status or moves the position past the pattern would otherwise zero
# the cost model with no test turning red.
assert_completion_line() {
  local out
  if ! out=$(python3 -c "$(emit_completion_probe)" "${SCRIPTS_DIR}" "$1" 2>&1); then
    gha_say_lines <<<"${out}"
    gha_annotate error 'the per-mutant lines of gremlins %s do not match scripts/gremlins-shard.py COMPLETION, so the cost model prices none of its mutants' \
      "${GREMLINS_VERSION}"
    return 1
  fi
  gha_say_lines <<<"${out}"
}

# consumer_pass DIR LOG: one pass of the mounted binary over the module in DIR,
# run the way gremlins-run.sh runs it. Both fixtures go through this one call, so
# a verdict either of them asserts came from the same binary in the same image.
consumer_pass() {
  local rc=0
  cid_launch pass \
    -v "$1":/src \
    -v "${bin}/gremlins":/usr/local/bin/gremlins:ro \
    -w /src \
    -e GOTOOLCHAIN=local \
    -e GOFLAGS= \
    "${CONSUMER_IMAGE}" \
    bash -c "$(emit_pass)" >"$2" 2>&1 || rc=$?
  gha_say_lines <"$2"
  settle pass "${rc}"
  if [ "${SETTLE_RC}" -eq "${CID_UNREAPED}" ]; then
    gha_annotate error 'the pass over %s is not established as stopped (exit %s), so no later pass runs beside it' \
      "${1##*/}" "${rc}"
    exit "${CID_UNREAPED}"
  fi
  if [ "${rc}" -ne 0 ]; then
    gha_annotate error 'gremlins %s did not run over %s under %s (exit %s)' \
      "${GREMLINS_VERSION}" "${1##*/}" "${CONSUMER_IMAGE}" "${rc}"
    return 1
  fi
}

consumer_pass "${src}" "${work}/unleash.log" || exit 1
assert_package_timed "${work}/unleash.log" || exit 1
assert_killed "${src}/out.json" || exit 1
assert_completion_line "${work}/unleash.log" || exit 1
consumer_pass "${cross}" "${work}/cross.log" || exit 1
assert_package_timed "${work}/cross.log" || exit 1
assert_cross_package_admitted "${cross}/cover.profile" || exit 1
assert_cross_package_lived "${cross}/out.json" "${cross}/lib/add.go" || exit 1
gha_say 'gremlins %s killed its in-package mutant and left the cross-package one LIVED under %s' \
  "${GREMLINS_VERSION}" "${CONSUMER_IMAGE}"
