#!/usr/bin/env bash
# Regression probe for release.yaml's `Verify published artifacts` step. The
# body is EXTRACTED from the workflow at runtime and executed against stub
# registries, never copied: a signature change to `probe` once left `probe_ts`
# on the old arity, so `url=$3` was unset and every npm/JSR read died under
# `set -u` with the linters clean. Runs in the ci repo's scripts CI job, where
# PyYAML is present by step order (the yamllint install depends on it). Local
# run: scripts/test-verify-publish.sh
set -euo pipefail

# Hermetic git, same rationale as the sibling probes: a workstation
# `tag.gpgsign true` turns the lane fixture's bare `git tag` into an
# editor-opening signed tag and hangs the run, while CI stays green.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null

PASS=0
fail() {
  echo "FAIL: $*" >&2
  exit 1
}
chk() { # label actual expected
  if [ "$2" = "$3" ]; then
    PASS=$((PASS + 1))
    echo "ok: $1 -> $2"
  else
    fail "$1: expected '$3', got '$2'"
  fi
}
chk_has() { # label haystack needle
  case "$2" in
    *"$3"*)
      PASS=$((PASS + 1))
      echo "ok: $1"
      ;;
    *) fail "$1: output does not contain '$3'
--- output ---
$2" ;;
  esac
}
chk_lacks() { # label haystack needle
  case "$2" in
    *"$3"*) fail "$1: output unexpectedly contains '$3'
--- output ---
$2" ;;
    *)
      PASS=$((PASS + 1))
      echo "ok: $1"
      ;;
  esac
}

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RELEASE_YAML="$ROOT/.github/workflows/release.yaml"
WORK="$(mktemp -d /tmp/verify-publish.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

# ── Extract the subject ──────────────────────────────────────────────────────
# The YAML parser dedents the block scalar, so `run` is directly runnable.
python3 - "$RELEASE_YAML" "$WORK/step.sh" "$WORK/env-keys" <<'PY'
import sys, yaml

wf, out, keys = sys.argv[1], sys.argv[2], sys.argv[3]
job = yaml.safe_load(open(wf))["jobs"]["verify-publish"]
step = next(s for s in job["steps"] if s.get("name") == "Verify published artifacts")
open(out, "w").write(step["run"])
open(keys, "w").write("\n".join(sorted(step.get("env", {}))) + "\n")
PY

# ── Pre-flight: a failed extraction makes every negative case vacuous ────────
STEP_BODY=$(cat "$WORK/step.sh")
chk "V-P1 extracted body is substantial" \
  "$([ "$(wc -c <"$WORK/step.sh")" -ge 500 ] && echo yes || echo no)" "yes"
chk_has "V-P2 body defines probe()" "$STEP_BODY" 'probe() {'
chk_has "V-P3 body defines probe_go()" "$STEP_BODY" 'probe_go() {'
chk_has "V-P4 body defines probe_ts()" "$STEP_BODY" 'probe_ts() {'
chk_has "V-P5 body is strict-mode" "$STEP_BODY" 'set -euo pipefail'
# The needle is the literal source line, unexpanded.
# shellcheck disable=SC2016
chk_has "V-P6 body waits through the shared registry helper" "$STEP_BODY" '. "$CI_TOOLS/retry.sh"'
# shellcheck disable=SC2016
chk_has "V-P7 body discovers lane tags at HEAD" "$STEP_BODY" 'release_tags_at "$CHANNEL" "$1" HEAD'
chk "V-P8 body parses under bash" \
  "$(bash -n "$WORK/step.sh" 2>/dev/null && echo ok || echo bad)" "ok"
# Guard against another env var arriving later: the cases would leave it
# unset, it would die under set -u, and that reads as a real refusal.
chk "V-P9 step env is exactly the twelve the cases populate" \
  "$(cat "$WORK/env-keys")" \
  "CHANNEL
CI_TOOLS
GH_TOKEN
GO_LANES_JSON
GO_NESTED_RESULT
GO_RESULT
HALVES_JSON
HALVES_RESULT
SUBPACKAGES_JSON
SUBPACKAGE_RESULT
TS_RESULT
VERSION"

# ── Stubs: no network, no waiting ────────────────────────────────────────────
# jq, git, awk, sed and tr stay REAL — the body needs them, and stubbing them
# would test the stub.
BIN="$WORK/bin"
mkdir -p "$BIN"
export CURL_SPEC="$WORK/curl.spec" CURL_LOG="$WORK/curl.log" SLEEP_LOG="$WORK/sleep.log"

# Records each wait instead of taking it, so the schedule is assertable.
cat >"$BIN/sleep" <<'SH'
#!/bin/sh
printf '%s\n' "$1" >>"$SLEEP_LOG"
exit 0
SH

# Honours -o, because `probe` passes -o /dev/null and a body on stdout would
# land in the captured output the assertions grep. With -w '%{http_code}' an
# entry's rc 0 answers 200 and any other 404, and curl itself exits 0.
cat >"$BIN/curl" <<'SH'
#!/bin/sh
OUT=
URL=
CODE=0
take_out=0
take_w=0
for a in "$@"; do
  if [ "$take_out" = 1 ]; then
    OUT=$a
    take_out=0
    continue
  fi
  if [ "$take_w" = 1 ]; then
    [ "$a" = '%{http_code}' ] || { printf 'stub: unexpected -w %s\n' "$a" >&2 && exit 22; }
    CODE=1
    take_w=0
    continue
  fi
  case $a in
    -o) take_out=1 ;;
    -w) take_w=1 ;;
    http*) URL=$a ;;
  esac
done
printf '%s\n' "$URL" >>"$CURL_LOG"
# CURL_SERVE_FROM=<n>: URLs matching CURL_SERVE_PAT answer 200 from their
# n-th request on, the shape of a registry that is still propagating.
if [ -n "${CURL_SERVE_PAT:-}" ]; then
  case "$URL" in
    $CURL_SERVE_PAT)
      if [ "$(grep -cxF "$URL" "$CURL_LOG")" -ge "$CURL_SERVE_FROM" ]; then
        [ -n "$OUT" ] && printf '{}\n' >"$OUT"
        exit 0
      fi
      ;;
  esac
fi
# `while read -r pat rc body`, never `while IFS= read -r ...`: IFS= disables
# exactly the field splitting the three variables need, so the whole line
# lands in pat, nothing ever matches, and every case reports the success path.
while read -r pat rc body; do
  case "$URL" in
    $pat)
      if [ -n "$OUT" ]; then
        printf '%s\n' "$body" >"$OUT"
      else
        printf '%s\n' "$body"
      fi
      if [ "$CODE" = 1 ]; then
        [ "$rc" = 0 ] && printf 200 || printf 404
        exit 0
      fi
      exit "$rc"
      ;;
  esac
done <"$CURL_SPEC"
# Deliberately free of `unknown revision`, so a mis-specified case cannot
# silently take the warn path.
printf 'stub: no spec entry for %s\n' "$URL"
exit 22
SH
# The branch head the handoff check reads; GH_HEAD empty is an unreadable head.
cat >"$BIN/gh" <<'SH'
#!/bin/sh
case "$*" in
  "api repos/cplieger/probe/git/ref/heads/dev --jq .object.sha")
    [ -n "${GH_HEAD:-}" ] || { echo "gh: HTTP 401" >&2; exit 1; }
    printf '%s\n' "$GH_HEAD"
    exit 0
    ;;
esac
echo "gh stub: unexpected $*" >&2
exit 64
SH
chmod 755 "$BIN/sleep" "$BIN/curl" "$BIN/gh"
python3 "$ROOT/scripts/gh_stub.py" "$BIN"

# ── Case plumbing ────────────────────────────────────────────────────────────
defaults() { # every case starts fully populated; an unset var dies under set -u
  export CHANNEL=stable VERSION=v1.2.3 SUBPACKAGES_JSON='[]' GO_LANES_JSON='[]'
  export GO_RESULT=skipped TS_RESULT=skipped SUBPACKAGE_RESULT=skipped GO_NESTED_RESULT=skipped
  export HALVES_JSON='[]' HALVES_RESULT=skipped
  export CI_TOOLS="$ROOT/scripts" GH_TOKEN=probe-token
  export GITHUB_REPOSITORY=cplieger/probe GITHUB_REF_NAME=dev GITHUB_SHA=cccccccccccccccccccccccccccccccccccccccc
  export GH_HEAD="$GITHUB_SHA"
  unset CURL_SERVE_PAT CURL_SERVE_FROM
}
spec() { # <line>...
  printf '%s\n' "$@" >"$CURL_SPEC"
  : >"$CURL_LOG"
  : >"$SLEEP_LOG"
}
# The curl log with the packument's per-read cache-busting query dropped.
packument_log() { sed 's/?t=[0-9]\{1,\}$//' "$CURL_LOG"; }
casedir() { # <name> -> path of a fresh fixture dir
  rm -rf "$WORK/case-$1"
  mkdir -p "$WORK/case-$1"
  printf '%s\n' "$WORK/case-$1"
}
gomod() { printf 'module github.com/cplieger/probe\n\ngo 1.26.5\n' >"$1/go.mod"; }
pkgjson() { printf '{"name":"@cplieger/probe","version":"1.2.3"}\n' >"$1/package.json"; }
# The body begins `set -euo pipefail`, so each case runs in a child bash; an
# in-process run would let a case's exit kill the suite.
run_step() { # <cwd> -> sets RC and OUT
  RC=0
  OUT=$(cd "$1" && PATH="$BIN:$PATH" bash "$WORK/step.sh" 2>&1) || RC=$?
}
lines() { awk 'END{print NR}' "$1"; }

PROXY_URL="https://proxy.golang.org/github.com/cplieger/probe/@v/v1.2.3.info"
LANE_URL="https://proxy.golang.org/github.com/cplieger/probe/yamlenv/@v/v1.1.0.info"
NPM_URL="https://registry.npmjs.org/@cplieger/probe/1.2.3"
JSR_URL="https://jsr.io/@cplieger/probe/1.2.3_meta.json"

# ── V-A: the Go proxy, one case per classification ───────────────────────────
D=$(casedir a1)
gomod "$D"
defaults
export GO_RESULT=success
spec "*proxy.golang.org* 22 github.com/cplieger/probe@v1.2.3: invalid version: unknown revision v1.2.3"
run_step "$D"
chk "V-A1 proxy negative cache keeps the release green" "$RC" "0"
chk_has "V-A1 proxy negative cache warns" "$OUT" \
  "::warning::proxy.golang.org github.com/cplieger/probe@v1.2.3"
chk_lacks "V-A1 proxy negative cache does not error" "$OUT" "::error::"

D=$(casedir a2)
gomod "$D"
defaults
export GO_RESULT=success
spec "*proxy.golang.org* 22 github.com/cplieger/probe@v1.2.3: invalid version: go.mod has post-v3 module path \"github.com/cplieger/probe/v3\" at revision v1.2.3"
run_step "$D"
chk "V-A2 wrong module path stays red" "$RC" "1"
chk_has "V-A2 wrong module path errors" "$OUT" "::error::proxy.golang.org"
chk_lacks "V-A2 wrong module path does not warn" "$OUT" "::warning::"
chk "V-A2 the proxy is tried through the whole wait" "$(lines "$CURL_LOG")" "14"

D=$(casedir a3)
gomod "$D"
defaults
export GO_RESULT=success
spec "*proxy.golang.org* 22 github.com/cplieger/probe@v1.2.3: invalid version: git ls-remote -q origin in /tmp/x: exit status 128"
run_step "$D"
chk "V-A3 unfetchable module stays red" "$RC" "1"
chk_has "V-A3 unfetchable module errors" "$OUT" "::error::proxy.golang.org"
chk_lacks "V-A3 unfetchable module does not warn" "$OUT" "::warning::"

D=$(casedir a4)
gomod "$D"
defaults
export GO_RESULT=success
spec '*proxy.golang.org* 0 {"Version":"v1.2.3","Time":"2026-01-01T00:00:00Z"}'
run_step "$D"
chk "V-A4 mirrored module passes" "$RC" "0"
chk_has "V-A4 mirrored module reports ok" "$OUT" \
  "ok: proxy.golang.org github.com/cplieger/probe@v1.2.3"
chk "V-A4 proxy URL is the module info endpoint" "$(cat "$CURL_LOG")" "$PROXY_URL"

# ── V-B: npm and JSR ─────────────────────────────────────────────────────────
D=$(casedir b1)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-B1 absent npm package fails the run" "$RC" "1"
chk_has "V-B1 absent npm package errors" "$OUT" \
  "::error::npm @cplieger/probe@1.2.3 is not published"
chk_has "V-B1 JSR still reported ok" "$OUT" "ok: jsr @cplieger/probe@1.2.3"

D=$(casedir b2)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 22 {}"
run_step "$D"
chk "V-B2 absent JSR package fails the run" "$RC" "1"
chk_has "V-B2 absent JSR package errors" "$OUT" \
  "::error::jsr @cplieger/probe@1.2.3 is not published"
chk_has "V-B2 npm still reported ok" "$OUT" "ok: npm @cplieger/probe@1.2.3"
chk "V-B2 and JSR keeps the default 600 s, not npm's scan bound" \
  "$(grep -c jsr.io "$CURL_LOG")|$(awk '{ s += $1 } END { print s }' "$SLEEP_LOG")" "14|600"

D=$(casedir b3)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-B3 both registries published passes" "$RC" "0"
chk_has "V-B3 npm ok" "$OUT" "ok: npm @cplieger/probe@1.2.3"
chk_has "V-B3 jsr ok" "$OUT" "ok: jsr @cplieger/probe@1.2.3"
chk_lacks "V-B3 no error on a clean run" "$OUT" "::error::"

# ── V-C: a warning must not mask a real failure ──────────────────────────────
D=$(casedir c1)
gomod "$D"
pkgjson "$D"
defaults
export GO_RESULT=success TS_RESULT=success
spec "*proxy.golang.org* 22 github.com/cplieger/probe@v1.2.3: invalid version: unknown revision v1.2.3" \
  "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-C1 npm failure fails the run despite the proxy warning" "$RC" "1"
chk_has "V-C1 proxy only warns" "$OUT" "::warning::proxy.golang.org"
chk_has "V-C1 npm carries the error" "$OUT" "::error::npm"
chk_lacks "V-C1 proxy contributes no error" "$OUT" "::error::proxy.golang.org"

# ── V-S: the wait's schedule and budget ──────────────────────────────────────
D=$(casedir s1)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-S1 an absent artifact backs off 5 s doubling to a 60 s cap" \
  "$(tr '\n' ' ' <"$SLEEP_LOG")" "5 10 20 40 $(printf '60 %.0s' $(seq 18))45 "
chk "V-S1 and gives up after exactly npm's 1200 s scan bound" "$(awk '{ s += $1 } END { print s }' "$SLEEP_LOG")" "1200"
chk "V-S1 and fails closed" "$RC" "1"

# npm served a published version two minutes after its publish succeeded:
# the seventh request lands past a six-try, 100 s window.
D=$(casedir s2)
pkgjson "$D"
defaults
export TS_RESULT=success CURL_SERVE_PAT="*registry.npmjs.org*" CURL_SERVE_FROM=7
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-S2 a version npm serves on the seventh request passes" "$RC" "0"
chk "V-S2 after 195 s of waiting" "$(awk '{ s += $1 } END { print s }' "$SLEEP_LOG")" "195"
chk_has "V-S2 the late answer is a notice" "$OUT" \
  "::notice::npm @cplieger/probe@1.2.3 was served on attempt 7, after 195s of waiting"
chk_lacks "V-S2 and no error" "$OUT" "::error::"

# One budget for the step: a second absent artifact gets one try, so two
# missing registries cannot outlast the job timeout.
D=$(casedir s3)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 22 {}"
run_step "$D"
chk "V-S3 the first absent artifact spends the budget" "$(grep -c registry.npmjs.org "$CURL_LOG")" "24"
chk "V-S3 the second gets one try" "$(grep -c jsr.io "$CURL_LOG")" "1"
chk "V-S3 and the step waits 1200 s in all" "$(awk '{ s += $1 } END { print s }' "$SLEEP_LOG")" "1200"
chk_has "V-S3 both are refused" "$OUT" "::error::jsr @cplieger/probe@1.2.3 is not published"

# npm and the Go proxy share the clock, each to its own bound: npm waits past
# the proxy's 600 s, and the proxy then gets one try.
D=$(casedir s4)
gomod "$D"
pkgjson "$D"
defaults
export GO_RESULT=success TS_RESULT=success CURL_SERVE_PAT="*registry.npmjs.org*" CURL_SERVE_FROM=14
spec "*proxy.golang.org* 22 github.com/cplieger/probe@v1.2.3: invalid version: unknown revision v1.2.3" \
  "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-S4 a version npm serves after 615 s passes" "$RC|$(grep -c registry.npmjs.org "$CURL_LOG")" "0|14"
chk "V-S4 and the proxy, past its bound, gets one try" "$(grep -c proxy.golang.org "$CURL_LOG")" "1"
chk "V-S4 so the step waits only npm's 615 s" "$(awk '{ s += $1 } END { print s }' "$SLEEP_LOG")" "615"

D=$(casedir s5)
gomod "$D"
pkgjson "$D"
defaults
export GO_RESULT=success TS_RESULT=success CURL_SERVE_PAT="*registry.npmjs.org*" CURL_SERVE_FROM=7
spec "*proxy.golang.org* 22 github.com/cplieger/probe@v1.2.3: invalid version: unknown revision v1.2.3" \
  "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-S5 npm served after 195 s leaves the proxy the rest of its 600 s" "$(grep -c proxy.golang.org "$CURL_LOG")" "11"
chk "V-S5 so the proxy stops at 600 s on the shared clock" "$(awk '{ s += $1 } END { print s }' "$SLEEP_LOG")" "600"
chk "V-S5 and only warns" "$RC" "0"

# ── V-D: nested Go lanes ─────────────────────────────────────────────────────
# The lane loop reads `git tag --points-at HEAD`, so this needs a real repo
# with a real lane tag, not a stub.
LANE="$WORK/lane"
mkdir -p "$LANE/yamlenv"
git -C "$LANE" init -q -b main
git -C "$LANE" config user.email probe@ci.local
git -C "$LANE" config user.name probe
git -C "$LANE" config commit.gpgsign false
printf 'module github.com/cplieger/probe\n\ngo 1.26.5\n' >"$LANE/go.mod"
printf 'module github.com/cplieger/probe/yamlenv\n\ngo 1.26.5\n' >"$LANE/yamlenv/go.mod"
git -C "$LANE" add -A
git -C "$LANE" commit -qm "feat: lane fixture"
git -C "$LANE" tag yamlenv/v1.1.0
# A fixture that produced no tag makes both cases pass with the loop never
# entering, so the tag is a precondition assertion.
chk "V-D0 lane fixture tag points at HEAD" \
  "$(git -C "$LANE" tag --points-at HEAD --list 'yamlenv/v[0-9]*')" "yamlenv/v1.1.0"

defaults
export GO_NESTED_RESULT=success GO_LANES_JSON='["yamlenv"]'
spec "*proxy.golang.org* 22 github.com/cplieger/probe/yamlenv@v1.1.0: invalid version: unknown revision yamlenv/v1.1.0"
run_step "$LANE"
chk "V-D1 lane negative cache keeps the release green" "$RC" "0"
chk_has "V-D1 lane negative cache warns" "$OUT" \
  "::warning::proxy.golang.org github.com/cplieger/probe/yamlenv@v1.1.0"
chk "V-D1 lane version is the tag with its dir prefix stripped" \
  "$(sort -u "$CURL_LOG")" "$LANE_URL"
chk "V-D1 the lane is tried through the whole wait" "$(lines "$CURL_LOG")" "14"

defaults
export GO_NESTED_RESULT=success GO_LANES_JSON='["yamlenv"]'
spec '*proxy.golang.org* 0 {"Version":"v1.1.0"}'
run_step "$LANE"
chk "V-D2 mirrored lane passes" "$RC" "0"
chk_has "V-D2 mirrored lane reports ok" "$OUT" \
  "ok: proxy.golang.org github.com/cplieger/probe/yamlenv@v1.1.0"
# A failed go-nested leg makes the job's result failure, and the lane tags at
# this commit still say which lanes published: `other`'s leg failed before it
# tagged, so only yamlenv is read.
defaults
export GO_NESTED_RESULT=failure GO_LANES_JSON='["yamlenv","other"]'
spec '*proxy.golang.org* 0 {"Version":"v1.1.0"}'
run_step "$LANE"
chk "V-D3 after a failed leg the lane tagged here is still read back, alone" "$RC|$(sort -u "$CURL_LOG")" "0|$LANE_URL"
chk_has "V-D3 and reported" "$OUT" "ok: proxy.golang.org github.com/cplieger/probe/yamlenv@v1.1.0"
chk_lacks "V-D3 with no nothing-read notice" "$OUT" "Nothing was read back"
defaults
export GO_NESTED_RESULT=failure GO_LANES_JSON='["yamlenv","other"]'
spec "*proxy.golang.org* 22 github.com/cplieger/probe/yamlenv@v1.1.0: not found"
run_step "$LANE"
chk "V-D4 and one the proxy cannot resolve still fails the job" "$RC" "1"
chk_has "V-D4 naming it" "$OUT" "::error::proxy.golang.org github.com/cplieger/probe/yamlenv@v1.1.0 is not resolvable"
# `other`'s leg failed before it tagged and no other lane tagged: nothing is
# read, and the step says so instead of passing silently.
defaults
export GO_NESTED_RESULT=failure GO_LANES_JSON='["other"]'
spec '*proxy.golang.org* 0 {"Version":"v1.1.0"}'
run_step "$LANE"
chk "V-D5 a failed leg that never tagged reads nothing" "$RC|$(lines "$CURL_LOG")" "0|0"
chk_has "V-D5 and says so" "$OUT" "::notice::Nothing was read back: this run published nothing to a registry."

# ── V-M: a list from detect that is not a JSON array fails the step ─────────
# Read inside the loop's process substitution, jq's failure would go unseen
# and the list would read as no item, passing with nothing checked.
for bad in '{}' 'not json' ''; do
  for list in SUBPACKAGES_JSON:SUBPACKAGE_RESULT=success HALVES_JSON:HALVES_RESULT=failure GO_LANES_JSON:GO_NESTED_RESULT=failure; do
    defaults
    export "${list#*:}" "${list%%:*}=$bad"
    spec '*proxy.golang.org* 0 {"Version":"v1.1.0"}' "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
    run_step "$LANE"
    chk "V-M1 ${list%%:*}='$bad' fails the step, reading nothing" "$RC|$(lines "$CURL_LOG")" "1|0"
    chk_has "V-M1 ${list%%:*}='$bad' named" "$OUT" "::error::${list%%:*} is not a JSON array: $bad"
  done
done

# ── V-E: the arity invariant the file exists for ─────────────────────────────
# With `probe` on a stale arity, `url` is unset, the function dies under set -u
# and NO url is ever requested — so asserting the argv names that failure
# instead of leaving it to a generic red.
D=$(casedir e1)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-E1 probe/probe_ts arity agrees: both registries reached, in order" \
  "$(cat "$CURL_LOG")" "$NPM_URL
$JSR_URL"
chk "V-E1 nothing else was requested" "$(lines "$CURL_LOG")" "2"
chk "V-E1 the run passes" "$RC" "0"
chk_lacks "V-E1 with no nothing-read notice" "$OUT" "Nothing was read back"

# ── V-F: the two channels ────────────────────────────────────────────────────
D=$(casedir f1)
pkgjson "$D"
defaults
export CHANNEL=dev VERSION=v1.3.0-dev.7 TS_RESULT=success
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-F1 dev build probes npm at the dev version" \
  "$(cat "$CURL_LOG")" "https://registry.npmjs.org/@cplieger/probe/1.3.0-dev.7"
chk "V-F1 dev build never calls JSR" "$(grep -c jsr.io "$CURL_LOG" || true)" "0"
chk "V-F1 the run passes" "$RC" "0"

D=$(casedir f2)
pkgjson "$D"
defaults
export CHANNEL=stable TS_RESULT=success
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-F2 stable build probes npm then JSR, as before the channels" \
  "$(cat "$CURL_LOG")" "$NPM_URL
$JSR_URL"
chk "V-F2 the run passes" "$RC" "0"

# A promoted commit carries both a stable and a dev lane tag; each channel
# must read back only its own.
git -C "$LANE" tag yamlenv/v1.1.0-dev.2
chk "V-F0 lane fixture carries both tag shapes at HEAD" \
  "$(git -C "$LANE" tag --points-at HEAD --list 'yamlenv/v[0-9]*' | sort | tr '\n' ' ')" \
  "yamlenv/v1.1.0 yamlenv/v1.1.0-dev.2 "
defaults
export CHANNEL=dev GO_NESTED_RESULT=success GO_LANES_JSON='["yamlenv"]'
spec '*proxy.golang.org* 0 {"Version":"v1.1.0-dev.2"}'
run_step "$LANE"
chk "V-F3 dev lane probes only the dev lane tag" \
  "$(sort -u "$CURL_LOG")" "https://proxy.golang.org/github.com/cplieger/probe/yamlenv/@v/v1.1.0-dev.2.info"
chk "V-F3 the dev lane run passes" "$RC" "0"
defaults
export CHANNEL=stable GO_NESTED_RESULT=success GO_LANES_JSON='["yamlenv"]'
spec '*proxy.golang.org* 0 {"Version":"v1.1.0"}'
run_step "$LANE"
chk "V-F4 stable lane probes only the stable lane tag" "$(sort -u "$CURL_LOG")" "$LANE_URL"
chk "V-F4 the stable lane run passes" "$RC" "0"

# ── V-H: a lane's TS half, read back at its lane's version ──────────────────
HALF="$WORK/half"
mkdir -p "$HALF/alpha/web"
git -C "$HALF" init -q -b main
printf 'module github.com/cplieger/probe/alpha\n\ngo 1.26.5\n' >"$HALF/alpha/go.mod"
printf '{"name":"@cplieger/alpha","version":"0.0.0"}\n' >"$HALF/alpha/web/package.json"
git -C "$HALF" add alpha
git -C "$HALF" -c user.email=probe@ci.local -c user.name=probe -c commit.gpgsign=false commit -qm "feat: half fixture"
git -C "$HALF" tag alpha/v1.4.0
git -C "$HALF" tag alpha/v1.4.0-dev.3
HALF_NPM="https://registry.npmjs.org/@cplieger/alpha/1.4.0"
defaults
export HALVES_RESULT=success HALVES_JSON='["alpha"]'
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$HALF"
chk "V-H1 a stable half is read back on npm then JSR at the lane's version, not the root's" \
  "$RC|$(cat "$CURL_LOG")" "0|$HALF_NPM
https://jsr.io/@cplieger/alpha/1.4.0_meta.json"
defaults
export CHANNEL=dev HALVES_RESULT=success HALVES_JSON='["alpha"]'
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$HALF"
chk "V-H2 a dev half on npm only, at the lane's dev tag" "$RC|$(cat "$CURL_LOG")" \
  "0|https://registry.npmjs.org/@cplieger/alpha/1.4.0-dev.3"
defaults
export HALVES_RESULT=success HALVES_JSON='["alpha"]'
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$HALF"
chk "V-H3 a half npm does not serve fails the run" "$RC" "1"
chk_has "V-H3 naming it at the lane's version" "$OUT" "::error::npm @cplieger/alpha@1.4.0 is not published"
defaults
export HALVES_JSON='["alpha"]'
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$HALF"
chk "V-H4 a half this run did not publish is not read" "$RC|$(lines "$CURL_LOG")" "0|0"
defaults
export HALVES_RESULT=success HALVES_JSON='["alpha"]' GO_NESTED_RESULT=success GO_LANES_JSON='["alpha"]'
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}" '*proxy.golang.org* 0 {"Version":"v1.4.0"}'
run_step "$HALF"
chk "V-H5 the half's npm read waits before the lane's proxy read, as npm's bound is the longest" \
  "$RC|$(head -1 "$CURL_LOG")|$(tail -1 "$CURL_LOG")" \
  "0|$HALF_NPM|https://proxy.golang.org/github.com/cplieger/probe/alpha/@v/v1.4.0.info"
# After failed legs of both matrices the lane tags here still say what
# published: beta's go-nested leg failed before it tagged, so lane-halves
# failed its half too, and neither is read; alpha's half and module are.
defaults
export HALVES_RESULT=failure HALVES_JSON='["alpha","beta"]' GO_NESTED_RESULT=failure GO_LANES_JSON='["alpha","beta"]'
HALF_HEAD=$(git -C "$HALF" rev-parse HEAD)
export GITHUB_SHA="$HALF_HEAD" GH_HEAD="$HALF_HEAD"
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}" '*proxy.golang.org* 0 {"Version":"v1.4.0"}'
run_step "$HALF"
chk "V-H9 after failed legs the tagged lane's half and module are read back, the untagged lane's are not" \
  "$RC|$(cat "$CURL_LOG")" "0|$HALF_NPM
https://jsr.io/@cplieger/alpha/1.4.0_meta.json
https://proxy.golang.org/github.com/cplieger/probe/alpha/@v/v1.4.0.info"
# A half that failed after its lane tagged is read too, and reported, while a
# sibling half that published is read back beside it.
HALF2="$WORK/half2"
mkdir -p "$HALF2/alpha/web" "$HALF2/gamma/web"
git -C "$HALF2" init -q -b main
for l in alpha gamma; do
  printf 'module github.com/cplieger/probe/%s\n\ngo 1.26.5\n' "$l" >"$HALF2/$l/go.mod"
  printf '{"name":"@cplieger/%s","version":"0.0.0"}\n' "$l" >"$HALF2/$l/web/package.json"
done
git -C "$HALF2" add alpha gamma
git -C "$HALF2" -c user.email=probe@ci.local -c user.name=probe -c commit.gpgsign=false commit -qm "feat: two halves"
git -C "$HALF2" tag alpha/v1.4.0
git -C "$HALF2" tag gamma/v2.0.0
defaults
export HALVES_RESULT=failure HALVES_JSON='["alpha","gamma"]'
HALF2_HEAD=$(git -C "$HALF2" rev-parse HEAD)
export GITHUB_SHA="$HALF2_HEAD" GH_HEAD="$HALF2_HEAD"
spec "*registry.npmjs.org/@cplieger/alpha* 22 {}" "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$HALF2"
chk "V-H10 a tagged half that failed to publish fails the read-back" "$RC" "1"
chk_has "V-H10 naming it" "$OUT" "::error::npm @cplieger/alpha@1.4.0 is not published"
chk_has "V-H10 and the half that published is still read back" "$OUT" "ok: npm @cplieger/gamma@2.0.0"

# A later dev tag of the lane on a child with the same tree: the half lane-halves
# publishes here is read back, unless npm's dev already names a later build,
# which lane-halves skipped (tag-ref.sh package_handed_off).
HALF_SHA=$(git -C "$HALF" rev-parse HEAD)
HALF_LATER=$(git -C "$HALF" -c user.email=probe@ci.local -c user.name=probe commit-tree "HEAD^{tree}" -p HEAD -m "fix: later")
git -C "$HALF" tag alpha/v1.4.0-dev.4 "$HALF_LATER"
git -C "$HALF" update-ref refs/remotes/origin/dev "$HALF_LATER"
PACKUMENT="https://registry.npmjs.org/@cplieger/alpha"
defaults
export CHANNEL=dev HALVES_RESULT=success HALVES_JSON='["alpha"]' VERSION="" GITHUB_SHA=$HALF_SHA
spec "${PACKUMENT}[?]t=* 0 {\"dist-tags\":{\"dev\":\"1.4.0-dev.2\"}}" "*registry.npmjs.org* 0 {}"
run_step "$HALF"
chk "V-H8 a dev half tagged here under a later lane dev tag, npm's dev below it, is read back" \
  "$RC|$(packument_log)" "0|$PACKUMENT
https://registry.npmjs.org/@cplieger/alpha/1.4.0-dev.3"
chk "V-H8 and its dist-tag read carries a query past npm's CDN cache" \
  "$(grep -c '^https://registry.npmjs.org/@cplieger/alpha?t=[0-9]\{1,\}$' "$CURL_LOG" || true)" "1"
defaults
export CHANNEL=dev HALVES_RESULT=success HALVES_JSON='["alpha"]' VERSION="" GITHUB_SHA=$HALF_SHA
spec "${PACKUMENT}[?]t=* 0 {\"dist-tags\":{\"dev\":\"1.4.0-dev.4\"}}" "*registry.npmjs.org* 22 {}"
run_step "$HALF"
chk "V-H6 one npm's dev already names a later build of is not awaited" "$RC|$(packument_log)" "0|$PACKUMENT"
chk_has "V-H6 saying this run did not publish it" "$OUT" "skip: alpha/web at alpha/v1.4.0-dev.3 is not published by this run"
git -C "$HALF" tag -d alpha/v1.4.0-dev.4 >/dev/null
git -C "$HALF" tag v1.4.0-dev.4 "$HALF_LATER"
defaults
export CHANNEL=dev HALVES_RESULT=success HALVES_JSON='["alpha"]' VERSION="" GITHUB_SHA=$HALF_SHA
spec "*registry.npmjs.org* 0 {}"
run_step "$HALF"
chk "V-H7 one beside only a later root dev tag is read back, with no dist-tag read" "$RC|$(cat "$CURL_LOG")" \
  "0|https://registry.npmjs.org/@cplieger/alpha/1.4.0-dev.3"
git -C "$HALF" tag -d v1.4.0-dev.4 >/dev/null
git -C "$HALF" update-ref -d refs/remotes/origin/dev

# ── V-K: a private package is dry-run, so no registry holds it ──────────────
printf '{"name":"@cplieger/alpha","version":"0.0.0","private":true}\n' >"$HALF/alpha/web/package.json"
mkdir -p "$HALF/web"
printf '{"name":"@cplieger/web","version":"0.0.0","private":true}\n' >"$HALF/web/package.json"
defaults
export HALVES_RESULT=success HALVES_JSON='["alpha"]' SUBPACKAGE_RESULT=success SUBPACKAGES_JSON='["web"]'
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 22 {}"
run_step "$HALF"
chk "V-K1 a private half and a private subpackage are not read back" "$RC|$(lines "$CURL_LOG")" "0|0"
chk_has "V-K1 saying why" "$OUT" "@cplieger/alpha is private, so no registry holds it"
mkdir -p "$HALF/pub"
pkgjson "$HALF/pub"
defaults
export SUBPACKAGE_RESULT=success SUBPACKAGES_JSON='["web","pub"]'
spec "*registry.npmjs.org* 0 {}" "*jsr.io* 0 {}"
run_step "$HALF"
chk "V-K2 a public subpackage beside a private one still is" "$RC|$(cat "$CURL_LOG")" "0|$NPM_URL
$JSR_URL"

# ── V-R: a root handed off to a newer push ───────────────────────────────────
# tag_ref_or_handoff leaves no root tag when the branch moved past the run, and
# the run on the new head publishes and verifies the root.
moved=dddddddddddddddddddddddddddddddddddddddd
D=$(casedir r1)
pkgjson "$D"
gomod "$D"
defaults
export TS_RESULT=success GO_RESULT=success GH_HEAD=$moved
spec "*registry.npmjs.org* 22 {}" "*proxy.golang.org* 22 x"
run_step "$D"
chk "V-R1 a handed-off root keeps the run green" "$RC" "0"
chk_has "V-R1 the handoff is warned" "$OUT" \
  "::warning::v1.2.3 is not tagged at $GITHUB_SHA and dev advanced past it (now $moved)"
chk "V-R1 no root artifact is awaited" "$(lines "$CURL_LOG")" "0"

D=$(casedir r2)
pkgjson "$D"
defaults
export TS_RESULT=success
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-R2 an untagged root with the branch still here is verified, and fails" "$RC" "1"
chk_lacks "V-R2 no handoff is claimed" "$OUT" "advanced past"

D=$(casedir r3)
pkgjson "$D"
defaults
export TS_RESULT=success GH_HEAD=""
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$D"
chk "V-R3 an unreadable head is no handoff" "$RC" "1"

# The root tagged before the branch moved: its artifacts are owed here.
TAGGED="$WORK/tagged"
mkdir -p "$TAGGED"
git -C "$TAGGED" init -q -b main
git -C "$TAGGED" config user.email probe@ci.local
git -C "$TAGGED" config user.name probe
git -C "$TAGGED" config commit.gpgsign false
pkgjson "$TAGGED"
git -C "$TAGGED" add -A
git -C "$TAGGED" commit -qm "feat: tagged root fixture"
git -C "$TAGGED" tag v1.2.3
defaults
export TS_RESULT=success GITHUB_SHA
GITHUB_SHA=$(git -C "$TAGGED" rev-parse HEAD)
export GH_HEAD=$moved
spec "*registry.npmjs.org* 22 {}" "*jsr.io* 0 {}"
run_step "$TAGGED"
chk "V-R4 a root tagged here is verified though the branch moved" "$RC" "1"
chk_lacks "V-R4 no handoff is claimed" "$OUT" "advanced past"
# A dev claim reused here under a later dev tag on dev published nothing
# (tag-ref.sh claim_version), so the later version's run verifies the root.
TAGGED_SHA=$GITHUB_SHA
git -C "$TAGGED" tag v1.2.3-dev.1
git -C "$TAGGED" commit -q --allow-empty -m "fix: later"
git -C "$TAGGED" tag v1.2.3-dev.2
git -C "$TAGGED" update-ref refs/remotes/origin/dev HEAD
git -C "$TAGGED" checkout -q --detach "$TAGGED_SHA"
defaults
export CHANNEL=dev VERSION=v1.2.3-dev.1 TS_RESULT=success GH_HEAD=$moved GITHUB_SHA=$TAGGED_SHA
spec "*registry.npmjs.org* 22 {}"
run_step "$TAGGED"
chk "V-R5 a dev root whose reused claim a later dev tag supersedes is not awaited" "$RC|$(lines "$CURL_LOG")" "0|0"
chk_has "V-R5 naming that tag" "$OUT" "v1.2.3-dev.1 at $GITHUB_SHA was handed off to v1.2.3-dev.2 at"
# A subpackage of that root, tagged here: the later tag's range starts at it,
# so the subpackage job published it unless npm's dev names a later build.
mkdir -p "$TAGGED/web"
printf '{"name":"@cplieger/web","version":"0.0.0"}\n' >"$TAGGED/web/package.json"
WEB_PACKUMENT="https://registry.npmjs.org/@cplieger/web"
defaults
export CHANNEL=dev VERSION=v1.2.3-dev.1 SUBPACKAGE_RESULT=success SUBPACKAGES_JSON='["web"]' GH_HEAD=$moved GITHUB_SHA=$TAGGED_SHA
spec "*registry.npmjs.org* 0 {}"
run_step "$TAGGED"
chk "V-R7 a dev subpackage tagged here under a later dev tag, npm's dev absent, is read back" \
  "$RC|$(packument_log)" "0|$WEB_PACKUMENT
https://registry.npmjs.org/@cplieger/web/1.2.3-dev.1"
defaults
export CHANNEL=dev VERSION=v1.2.3-dev.1 SUBPACKAGE_RESULT=success SUBPACKAGES_JSON='["web"]' GH_HEAD=$moved GITHUB_SHA=$TAGGED_SHA
spec "${WEB_PACKUMENT}[?]t=* 0 {\"dist-tags\":{\"dev\":\"1.2.3-dev.2\"}}" "*registry.npmjs.org* 22 {}"
run_step "$TAGGED"
chk "V-R7 one npm's dev already names a later build of is not awaited" "$RC|$(packument_log)" "0|$WEB_PACKUMENT"
chk_has "V-R7 saying this run did not publish it" "$OUT" "skip: web at v1.2.3-dev.1 is not published by this run"
rm -rf "$TAGGED/web"
git -C "$TAGGED" update-ref -d refs/remotes/origin/dev
defaults
export CHANNEL=dev VERSION=v1.2.3-dev.1 TS_RESULT=success GH_HEAD=$moved GITHUB_SHA=$TAGGED_SHA
spec "*registry.npmjs.org* 22 {}"
run_step "$TAGGED"
chk "V-R6 one whose branch git cannot walk is verified, and fails" "$RC" "1"

# ── V-J: the job's gate, and the receipts behind it ─────────────────────────
# Both `if:`s are evaluated as GitHub reads them (workflow_replay.job_condition).
# A failed job leaves the rest to read back, and the failed job keeps the run
# red; receipts still need each job they wait on to pass or skip.
gate() { # <job> <need=result>|channel=<c>... -> true|false; detect succeeded on stable, every other need skipped
  python3 - "$RELEASE_YAML" "$ROOT/scripts" "$@" <<'PY'
import sys, yaml
sys.path.insert(0, sys.argv[2])
import workflow_replay
wf, job = yaml.safe_load(open(sys.argv[1])), sys.argv[3]
needs = {n: {"result": "skipped"} for n in wf["jobs"][job]["needs"]}
needs["detect"].update(result="success", outputs={"channel": "stable"})
for kv in sys.argv[4:]:
    name, result = kv.split("=")
    if name == "channel":
        needs["detect"]["outputs"]["channel"] = result
    else:
        needs[name]["result"] = result
print(str(workflow_replay.job_condition(wf, job, {"needs": needs}, [])).lower())
PY
}
chk "V-J1 a failed lane leg still reads back its siblings" "$(gate verify-publish go-nested=failure)" "true"
chk "V-J1 as does a failed half" "$(gate verify-publish go-nested=success lane-halves=failure)" "true"
chk "V-J1 or a failed root beside lanes that published" "$(gate verify-publish go=failure go-nested=success)" "true"
chk "V-J1 or a failed subpackage beside a root that published" "$(gate verify-publish go=success subpackage=failure)" "true"
chk "V-J2 a run that published reads back" \
  "$(gate verify-publish go=success)|$(gate verify-publish ts=success)|$(gate verify-publish subpackage=success)|$(gate verify-publish go-nested=success)" \
  "true|true|true|true"
chk "V-J3 nothing published, nothing is read" \
  "$(gate verify-publish)|$(gate verify-publish go=failure)|$(gate verify-publish docker=success)" "false|false|false"
for need in detect docker go ts subpackage go-nested lane-halves; do
  chk "V-J4 a cancelled $need stops it" "$(gate verify-publish go=success go-nested=success "$need=cancelled")" "false"
done
chk "V-L1 receipts follow a clean read-back" \
  "$(gate receipts go=success go-nested=success lane-halves=success verify-publish=success)" "true"
for need in detect docker go ts subpackage go-nested lane-halves; do
  chk "V-L2 a failed $need records no receipt, though the read-back passed" \
    "$(gate receipts go=success go-nested=success "$need=failure" verify-publish=success)" "false"
  chk "V-L2 nor a cancelled $need" \
    "$(gate receipts go=success go-nested=success "$need=cancelled" verify-publish=success)" "false"
done
chk "V-L3 a dev run records no receipt" \
  "$(gate receipts channel=dev go=success go-nested=success verify-publish=success)" "false"
chk "V-L4 nor does a read-back that did not pass" "$(gate receipts go=success verify-publish=failure)" "false"

echo "PASS: verify-publish probe contract holds (${PASS} checks)"
