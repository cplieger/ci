#!/usr/bin/env bash
# Probe configs/image-smoke.sh's SMOKE_LICENSE_TREE=1 block. The harness runs whole
# and unmodified under sh, beside a .conf that enables the block, against a stub
# docker that reports healthy at once and serves `docker cp` from a fixture image
# root, so every case drives the shipped block in place.
# Run: bash scripts/test-image-smoke-license-tree.sh   (SUBJECT=FILE probes a copy)
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SUBJECT="${SUBJECT:-$ROOT/configs/image-smoke.sh}"
WORK="$(mktemp -d /tmp/image-smoke-license-probe.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

PASS=0
fail() {
  echo "FAIL: $*" >&2
  exit 1
}
chk() {
  if [ "$2" = "$3" ]; then
    PASS=$((PASS + 1))
    echo "ok: $1 -> $2"
  else
    fail "$1: expected '$3', got '$2'"
  fi
}
chk_has() {
  if grep -qxF -- "$3" <<<"$2"; then
    PASS=$((PASS + 1))
    echo "ok: $1"
  else
    fail "$1: no line '$3' in
--- output ---
$2"
  fi
}
chk_lacks() {
  if grep -qF -- "$3" <<<"$2"; then
    fail "$1: unexpected '$3' in
--- output ---
$2"
  fi
  PASS=$((PASS + 1))
  echo "ok: $1"
}

[ -f "$SUBJECT" ] || fail "missing subject: $SUBJECT"
mkdir -p "$WORK/harness" "$WORK/bin"
cp "$SUBJECT" "$WORK/harness/image-smoke.sh"
printf '%s\n' 'SMOKE_APP_NAME=demo' 'SMOKE_TIMEOUT=10' 'SMOKE_LICENSE_TREE=1' \
  >"$WORK/harness/image-smoke.conf"

# Refuses any call the harness is not expected to make, and any `docker cp` from a
# container other than the one `docker run` named.
cat >"$WORK/bin/docker" <<'STUB'
#!/bin/sh
case "$1" in
  run)
    shift
    while [ "$#" -gt 0 ] && [ "$1" != --name ]; do shift; done
    printf '%s\n' "$2" >"$CASE/name"
    ;;
  inspect)
    case "$3" in
      *'.State.Running'*) echo true ;;
      *'.State.Health.Status'*) echo healthy ;;
      *'.State.Health.Log'* | *'.State.ExitCode'*) ;;
      *)
        echo "stub docker: unexpected inspect $*" >&2
        exit 99
        ;;
    esac
    ;;
  cp)
    name=${2%%:*}
    src=${2#*:}
    if [ "$name" != "$(cat "$CASE/name")" ]; then
      echo "stub docker: cp from unknown container $name" >&2
      exit 98
    fi
    printf '%s\n' "$src" >>"$CASE/cp"
    if [ ! -e "$CASE/root$src" ]; then
      printf 'Error response from daemon: Could not find the file %s in container %s\n' "$src" "$name" >&2
      exit 1
    fi
    cp -R "$CASE/root$src" "$3"
    ;;
  logs | rm) ;;
  *)
    echo "stub docker: unexpected $*" >&2
    exit 99
    ;;
esac
STUB
chmod +x "$WORK/bin/docker"

# ── Fixture image roots ─────────────────────────────────────────────────────
new_image() {
  CASE="$WORK/$1"
  mkdir -p "$CASE/root/usr/share/licenses" "$CASE/tmp"
}
own_license() {
  mkdir -p "$CASE/root/usr/share/licenses/demo"
  echo MIT >"$CASE/root/usr/share/licenses/demo/LICENSE"
}
component() {
  mkdir -p "$CASE/root/usr/share/licenses/$1"
  echo text >"$CASE/root/usr/share/licenses/$1/LICENSE"
}
# One apk database stanza per name. The lowercase p: (provides) line is bait for a
# parser that matches the field letter case-insensitively.
apk_db() {
  mkdir -p "$CASE/root/lib/apk/db"
  for p in "$@"; do
    printf 'C:Q1abc=\nP:%s\nV:1.0-r0\nA:x86_64\nL:MIT\no:%s\np:cmd:%s-alias=1.0-r0\n\n' "$p" "$p" "$p"
  done >"$CASE/root/lib/apk/db/installed"
}
manifest() {
  printf '%s\n' "$@" >"$CASE/root/usr/share/licenses/APK-MANIFEST"
}

run_case() {
  RC=0
  export CASE
  OUT="$(TMPDIR="$CASE/tmp" PATH="$WORK/bin:$PATH" \
    sh "$WORK/harness/image-smoke.sh" demo:probe 2>"$CASE/err")" || RC=$?
  ERR="$(cat "$CASE/err")"
  LEFT="$(find "$CASE/tmp" -mindepth 1 -maxdepth 1 | wc -l)"
}

FAIL_LINE='FAIL: demo image has an apk database but its /usr/share/licenses/APK-MANIFEST is missing or does not list the installed packages'

# ── A1: a matching manifest passes, whatever the line order ─────────────────
new_image match
own_license
component go
component busybox
apk_db zlib busybox musl
manifest 'musl 1.2.5-r10 MIT musl' 'busybox 1.37.0-r19 GPL-2.0-only busybox' \
  'zlib 1.3.1-r2 Zlib AND MIT zlib'
run_case
chk "A1 matching manifest: rc" "$RC" "0"
chk_has "A1 names the package count" "$OUT" "demo APK-MANIFEST lists all 3 installed apk packages"
chk_has "A1 existing component line" "$OUT" "demo license tree: own LICENSE plus 2 bundled component(s)"
chk "A1 verdict" "$(grep -c '^demo image smoke: ok (healthy after ' <<<"$OUT")" "1"
chk "A1 copies the tree, then the apk database" "$(tr '\n' ' ' <"$CASE/cp")" \
  "/usr/share/licenses /lib/apk/db/installed "
chk "A1 leaves no copied tree behind" "$LEFT" "0"

# ── A2: a five-column manifest passes too, since only the name is read ──────
new_image five-col
own_license
component go
apk_db musl busybox
manifest 'busybox 1.37.0-r19 GPL-2.0-only busybox aports@0123abcd' \
  'musl 1.2.5-r10 MIT musl aports@0123abcd' ''
run_case
chk "A2 five-column manifest: rc" "$RC" "0"
chk_has "A2 names the package count" "$OUT" "demo APK-MANIFEST lists all 2 installed apk packages"

# ── A3: an apk database with no manifest fails ──────────────────────────────
new_image no-manifest
own_license
component go
apk_db musl busybox
run_case
chk "A3 missing manifest: rc" "$RC" "1"
chk_has "A3 the failure line" "$ERR" "$FAIL_LINE"
chk_has "A3 names an installed package" "$ERR" "  installed but not listed: busybox"
chk_has "A3 names the other one" "$ERR" "  installed but not listed: musl"
chk_lacks "A3 no smoke verdict" "$OUT" "image smoke: ok"
chk "A3 leaves no copied tree behind" "$LEFT" "0"

# An empty database leaves no name to report, so only the missing file fails it.
new_image empty-db
own_license
component go
apk_db
run_case
chk "A3 missing manifest beside an empty database: rc" "$RC" "1"
chk_has "A3 empty database: the failure line" "$ERR" "$FAIL_LINE"

# ── A4: a manifest missing one installed package fails, naming it ───────────
new_image unlisted
own_license
component go
apk_db musl busybox zlib
manifest 'musl 1.2.5-r10 MIT musl' 'busybox 1.37.0-r19 GPL-2.0-only busybox'
run_case
chk "A4 unlisted package: rc" "$RC" "1"
chk_has "A4 the failure line" "$ERR" "$FAIL_LINE"
chk_has "A4 names the missing package" "$ERR" "  installed but not listed: zlib"
chk_lacks "A4 names only that one" "$ERR" "busybox"
chk_lacks "A4 no extra-name line" "$ERR" "listed but not installed"

# ── A5: a manifest with a name the database lacks fails, naming it ──────────
new_image unknown
own_license
component go
apk_db musl busybox
manifest 'musl 1.2.5-r10 MIT musl' 'busybox 1.37.0-r19 GPL-2.0-only busybox' \
  'ghost 1.0-r0 MIT ghost'
run_case
chk "A5 extra name: rc" "$RC" "1"
chk_has "A5 the failure line" "$ERR" "$FAIL_LINE"
chk_has "A5 names the extra name" "$ERR" "  listed but not installed: ghost"
chk_lacks "A5 no missing-package line" "$ERR" "installed but not listed"
chk "A5 leaves no copied tree behind" "$LEFT" "0"

# ── A6: a long gap names five per side and counts the rest ──────────────────
new_image many
own_license
component go
apk_db a1 a2 a3 a4 a5 a6 a7
manifest 'a1 1 MIT a1'
run_case
chk "A6 long gap: rc" "$RC" "1"
chk_has "A6 fifth name shown" "$ERR" "  installed but not listed: a6"
chk_lacks "A6 sixth name held back" "$ERR" "listed: a7"
chk_has "A6 the rest counted" "$ERR" "  installed but not listed: and 1 more"

# ── A7: an image with no apk database skips the manifest check ──────────────
new_image no-apk
own_license
component go
run_case
chk "A7 no apk database: rc" "$RC" "0"
chk_has "A7 says why it skipped" "$OUT" \
  "demo has no apk database, so no APK-MANIFEST to check: Error response from daemon: Could not find the file /lib/apk/db/installed in container $(cat "$CASE/name")"
chk_has "A7 existing component line" "$OUT" "demo license tree: own LICENSE plus 1 bundled component(s)"
chk "A7 verdict" "$(grep -c '^demo image smoke: ok (healthy after ' <<<"$OUT")" "1"
chk "A7 leaves no copied tree behind" "$LEFT" "0"

# ── E1-E4: the existing tree checks fail as before ──────────────────────────
new_image no-tree
rm -rf "$CASE/root/usr/share/licenses"
apk_db musl
run_case
chk "E1 no licence tree: rc" "$RC" "1"
chk_has "E1 the failure line" "$ERR" \
  "FAIL: demo image has no readable /usr/share/licenses tree: Error response from daemon: Could not find the file /usr/share/licenses in container $(cat "$CASE/name")"

new_image no-own
component go
apk_db musl
manifest 'musl 1.2.5-r10 MIT musl'
run_case
chk "E2 no own LICENSE: rc" "$RC" "1"
chk_has "E2 the failure line" "$ERR" "FAIL: demo image lacks /usr/share/licenses/demo/LICENSE"
chk "E2 leaves no copied tree behind" "$LEFT" "0"

new_image only-own
own_license
run_case
chk "E3 no bundled component: rc" "$RC" "1"
chk_has "E3 the failure line" "$ERR" \
  "FAIL: demo license tree holds only the image's own files; no bundled component"

# The manifest is a file, so it never counts as a bundled component.
new_image only-own-apk
own_license
apk_db musl
manifest 'musl 1.2.5-r10 MIT musl'
run_case
chk "E4 no bundled component beside a matching manifest: rc" "$RC" "1"
chk_has "E4 the manifest check passed first" "$OUT" "demo APK-MANIFEST lists all 1 installed apk packages"
chk_has "E4 the failure line" "$ERR" \
  "FAIL: demo license tree holds only the image's own files; no bundled component"
chk "E4 leaves no copied tree behind" "$LEFT" "0"

echo "PASS ($PASS checks)"
