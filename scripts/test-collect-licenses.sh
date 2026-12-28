#!/usr/bin/env bash
# Probe configs/collect-licenses.sh. Nothing in this repo builds an image, so without
# this its two failure directions (a module silently skipped, a false refusal) are
# only ever measured in a consumer's release. Network-free: the Alpine mode reads
# file:// fixtures and a curl stub's https:// ones, the Go mode runs with GOPROXY=off
# and local replace directives.
# Run: bash scripts/test-collect-licenses.sh   (exit 0 = pass; SUBJECT=FILE probes a copy)
set -uo pipefail

HERE=$(cd -- "$(dirname -- "$0")" && pwd)
SUBJECT=${SUBJECT:-"$HERE/../configs/collect-licenses.sh"}

failures=0

pass() { printf '  PASS  %s\n' "$1"; }
fail() {
  printf '  FAIL  %s: %s\n' "$1" "$2"
  failures=$((failures + 1))
}

expect_file() { # expect_file <label> <path>
  if [ -f "$2" ]; then pass "$1"; else fail "$1" "missing $2"; fi
}

expect_absent() { # expect_absent <label> <path>
  if [ ! -e "$2" ]; then pass "$1"; else fail "$1" "unexpected $2"; fi
}

if [ ! -f "$SUBJECT" ]; then
  printf 'missing subject: %s\n' "$SUBJECT"
  exit 1
fi

root=$(mktemp -d)
trap 'rm -rf "$root"' EXIT

# === Alpine mode (--apk) ==========================================================
# A fixture image root, aports tree, SPDX folder, distfiles mirror, upstream host
# (example.org) and commit history (history.test), reached through the APK_LICENSES_*
# overrides: aports over file://, the three hosts through the curl stub below.
apk="$root/apk"
aports="$apk/aports"
net="$apk/net"
dist="$net/distfiles.test/distfiles/v3.25"
up="$net/example.org"
spdx="$apk/spdx"
tree="$apk/tree"
mkdir -p "$aports" "$dist" "$spdx" "$tree"
export APK_LICENSES_APORTS="file://$aports" APK_LICENSES_DISTFILES="https://distfiles.test/distfiles"
export APK_LICENSES_SPDX="$spdx" APK_LICENSES_HISTORY="https://history.test/commits"
for id in MIT BSD-2-Clause GPL-2.0-only OLDAP-2.8 blessing Classpath-exception-2.0; do
  printf 'the %s text\n' "$id" >"$spdx/$id.txt"
done
c1=1111111111111111111111111111111111111111
c2=2222222222222222222222222222222222222222
c3=3333333333333333333333333333333333333333

# A curl stub: a file:// URL goes to the real curl; an https:// URL is served from
# $net/<host>/<path>, where a <path>.status file answers that HTTP status instead and a
# host with no folder cannot be resolved, so no fetch reaches the network. It logs each
# call's arguments.
mkdir -p "$apk/bin" "$up" "$net/history.test"
REAL_CURL=$(command -v curl)
CURL_LOG="$apk/curl.log"
export REAL_CURL CURL_LOG CURL_NET="$net" CURL_APORTS="$aports"
cat >"$apk/bin/curl" <<'SH'
#!/usr/bin/env bash
printf '%s\t' "$@" >>"$CURL_LOG" && printf '\n' >>"$CURL_LOG"
[ "$1" = -q ] || { echo "stub: curl without -q first: $*" >&2 && exit 2; }
args=("$@") out="" url="" w=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out=$2 && shift ;;
    -w) w=$2 && shift ;;
    --) url=$2 && shift ;;
  esac
  shift
done
case "$url" in
  "file://$CURL_APORTS/"*) exec "$REAL_CURL" "${args[@]}" ;;
  https://*) ;;
  *) echo "stub: no URL after --: $*" >&2 && exit 2 ;;
esac
[ -z "$w" ] || [ "$w" = '%{http_code}' ] || { echo "stub: unexpected -w $w" >&2 && exit 2; }
rest=${url#https://} && host=${rest%%/*} && path=${rest#*/}
if [ ! -d "$CURL_NET/$host" ]; then
  [ -z "$w" ] || printf '000'
  echo "curl: (6) Could not resolve host: $host" >&2
  exit 6
fi
if [ -f "$CURL_NET/$host/$path.status" ]; then
  code=$(cat "$CURL_NET/$host/$path.status")
elif [ -f "$CURL_NET/$host/$path" ]; then
  code=200 && { cp "$CURL_NET/$host/$path" "$out" || exit 23; }
else
  code=404
fi
[ -z "$w" ] || printf '%s' "$code"
if [ "$code" -ge 400 ]; then echo "curl: (22) The requested URL returned error: $code" >&2 && exit 22; fi
[ "$code" = 200 ] || printf 'a %s body\n' "$code" >"$out"
SH
chmod 755 "$apk/bin/curl"
export PATH="$apk/bin:$PATH"

# srcfile <path under the tree> <text>: one file of an upstream source tree.
srcfile() {
  mkdir -p "$(dirname -- "$tree/$1")"
  printf '%s\n' "$2" >"$tree/$1"
}

# tarball <distfile> <top dir>: pack the tree's <top dir> into the distfiles mirror.
tarball() {
  tar -czf "$dist/$1" -C "$tree" "$2"
}

# upball <path> <top dir>: pack the tree's <top dir> at https://example.org/<path> only, a
# source the distfiles mirror lacks.
upball() {
  mkdir -p "$(dirname -- "$up/$1")"
  tar -czf "$up/$1" -C "$tree" "$2"
}

# zipball <distfile> <path under the tree ...>: zip each path under its last component.
zipball() {
  local zip=$1 p args=()
  shift
  for p in "$@"; do args+=("$tree/$p"); done
  python3 -m zipfile -c "$dist/$zip" "${args[@]}"
}

# apkbuild <main|community> <commit> <origin> <pkgver> <pkgrel> <builddir> <source ...>:
# an APKBUILD with the sha512sums of the archives on the mirror or the upstream host,
# each named as abuild names it; an empty builddir leaves abuild's default.
apkbuild() {
  local repo=$1 commit=$2 origin=$3 ver=$4 rel=$5 bd=$6 s f a sums=''
  shift 6
  for s in "$@"; do
    f=${s%%::*} && f=${f##*/}
    a=$dist/$f
    if [ ! -f "$a" ]; then
      a=${s#*::}
      a=$up/${a#https://example.org/}
    fi
    [ -f "$a" ] || continue
    sums="$sums$(sha512sum "$a" | cut -d' ' -f1)  $f
"
  done
  mkdir -p "$aports/$commit/$repo/$origin"
  {
    printf 'pkgname=%s\npkgver=%s\npkgrel=%s\nlicense="see L:"\n' "$origin" "$ver" "$rel"
    printf 'source="%s"\n' "$*"
    [ -z "$bd" ] || printf 'builddir="%s"\n' "$bd"
    printf 'sha512sums="\n%s"\n' "$sums"
  } >"$aports/$commit/$repo/$origin/APKBUILD"
}

# history <origin> <commit ...>: the feed of the commits that touched main/<origin>'s
# APKBUILD, newest first, as GitHub serves it at the newest.
history() {
  local origin=$1 dir="$net/history.test/commits/$2/main/$1" c
  shift
  mkdir -p "$dir"
  {
    printf '<feed>\n  <id>tag:github.com,2008:/alpinelinux/aports/commits/%s/main/%s/APKBUILD</id>\n' "$1" "$origin"
    for c in "$@"; do
      printf '  <entry>\n    <id>tag:github.com,2008:Grit::Commit/%s</id>\n  </entry>\n' "$c"
    done
    printf '</feed>\n'
  } >"$dir/APKBUILD.atom"
}

# stanza <name> <version> <license> <origin> <commit> [arch]: one installed-db entry.
stanza() {
  printf 'C:Q1fixture=\nP:%s\nV:%s\nA:%s\nS:1\nI:1\nT:fixture\nU:https://example.org\n' "$1" "$2" "${6:-aarch64}"
  printf 'L:%s\no:%s\nm:fixture\nt:1\nc:%s\nF:usr/share/doc\nR:%s\nZ:Q1fixture=\n' "$3" "$4" "$5" "$1"
}

# image <dir> <stanza ...>: an aarch64 image root installing the stanzas, and
# <dir>.manifest listing their names.
image() {
  local dir=$1
  shift
  mkdir -p "$dir/lib/apk/db" "$dir/etc/apk"
  printf '3.25.0\n' >"$dir/etc/alpine-release"
  printf 'aarch64\n' >"$dir/etc/apk/arch"
  printf '%s\n\n' "$@" >"$dir/lib/apk/db/installed"
  sed -n 's/^P://p' "$dir/lib/apk/db/installed" >"$dir.manifest"
}

apk_run() { # apk_run <image dir> <out dir> [args...]; sets $out $rc
  local dir=$1 dest=$2
  shift 2
  out=$(sh "$SUBJECT" --apk "$dir" --manifest "$dir.manifest" --out "$dest" "$@" 2>&1)
  rc=$?
}

expect_refusal() { # expect_refusal <label> <rc> <text> <out dir>, after apk_run
  if [ "$rc" -eq "$2" ]; then pass "$1: exits $2"; else fail "$1: exits $2" "rc=$rc: $out"; fi
  case "$out" in
    *"$3"*) pass "$1: the error says $3" ;;
    *) fail "$1: the error says $3" "$out" ;;
  esac
  expect_absent "$1: writes nothing" "$4"
}

# alpha: the root, deep, LICENSES/ and COPYRIGHT shapes, a renamed source, a local
# patch and remote signatures (none is fetched); its pkgrel depends on CARCH, which
# must come from the image's arch, not its first package's noarch A:.
srcfile alpha-1.0/LICENSE 'alpha license'
chmod 600 "$tree/alpha-1.0/LICENSE"
srcfile alpha-1.0/lib/LICENSE 'alpha lib license'
srcfile alpha-1.0/TLS_LICENSE 'alpha TLS license'
srcfile alpha-1.0/docs/Apache-2.0-license.txt 'alpha Apache license'
srcfile alpha-1.0/tools/check-license-headers 'not a license'
srcfile alpha-1.0/LICENSES/MIT.txt 'alpha MIT text'
srcfile alpha-1.0/COPYRIGHT 'alpha copyright'
srcfile alpha-1.0/license.c 'int alpha;'
srcfile alpha-1.0/docs/COPYING.in 'alpha template'
srcfile alpha-1.0/src/main.c 'int main(void) { return 0; }'
tarball alpha-1.0.tar.gz alpha-1.0
apkbuild main "$c1" alpha 1.0 0 '' alpha-1.0.tar.gz::https://example.org/archive/v1.0.tar.gz fix.patch \
  alpha-1.0.tar.gz.asc::https://example.org/archive/v1.0.tar.gz.asc https://example.org/alpha-1.0.tar.gz.sig
# shellcheck disable=SC2016  # $CARCH expands when the collector sources the APKBUILD
printf 'case "$CARCH" in aarch64) ;; *) pkgrel=99 ;; esac\n' >>"$aports/$c1/main/alpha/APKBUILD"

# deep: builddir is a subfolder (icu, lmdb), and a second tarball unpacks beside it.
srcfile deep-2.0/LICENSE 'deep top license'
srcfile deep-2.0/libraries/libdeep/LICENSE 'libdeep license'
srcfile deep-2.0/libraries/libdeep/COPYRIGHT 'libdeep copyright'
tarball deep-2.0.tgz deep-2.0
srcfile deep-extra-1.0/COPYING 'deep extra copying'
tarball deep-extra-1.0.tar.xz deep-extra-1.0
# shellcheck disable=SC2016  # $srcdir expands when the collector sources the APKBUILD
apkbuild main "$c1" deep 2.0 1 '$srcdir/deep-2.0/libraries/libdeep' https://example.org/deep-2.0.tgz \
  https://example.org/deep-extra-1.0.tar.xz

# basefs: no remote tarball, only aports-local files (alpine-baselayout); bare: a
# tarball with no license file (sqlite). Both are covered by their SPDX text.
apkbuild main "$c1" basefs 3 2 '' basefs.conf basefs-data.tar.gz
srcfile bare-3.4/src/main.c 'int bare;'
tarball bare-3.4.tar.gz bare-3.4
apkbuild main "$c1" bare 3.4 0 '' https://example.org/bare-3.4.tar.gz

# utils: in community only; Public-Domain has no SPDX text but the source carries
# license files (util-linux).
srcfile utils-2.41/COPYING 'utils copying'
srcfile utils-2.41/Documentation/licenses/COPYING.GPL-2.0-only 'utils GPL text'
tarball utils-2.41.tar.gz utils-2.41
apkbuild community "$c2" utils 2.41 0 '' https://example.org/utils-2.41.tar.gz

# zipped: its only archive is a zip. twin: a tarball and a zip carry the same LICENSE
# bytes, both at twin-1.0/LICENSE and, as icu's data zips do, at the zip's root.
srcfile zipped-1.0/LICENSE 'zipped license'
srcfile zipped-1.0/src/main.c 'int zipped;'
zipball zipped-1.0.zip zipped-1.0
apkbuild main "$c1" zipped 1.0 0 '' https://example.org/zipped-1.0.zip
srcfile twin-1.0/LICENSE 'twin license'
tarball twin-1.0.tar.gz twin-1.0
srcfile twin-zip/twin-1.0/LICENSE 'twin license'
srcfile twin-zip/LICENSE 'twin license'
zipball twin-data.zip twin-zip/twin-1.0 twin-zip/LICENSE
apkbuild main "$c1" twin 1.0 0 '' https://example.org/twin-1.0.tar.gz https://example.org/twin-data.zip

# excepted: no source archive; an exception adds its SPDX text when it has one and is
# never a missing text when it has none.
apkbuild main "$c1" excepted 1 0 '' excepted.conf

alpha=$(stanza alpha 1.0-r0 '(MIT OR BSD-2-Clause)' alpha "$c1" noarch)
alpha_libs=$(stanza alpha-libs 1.0-r0 BSD-2-Clause alpha "$c1")
deep=$(stanza deep 2.0-r1 OLDAP-2.8 deep "$c1")
basefs=$(stanza basefs 3-r2 MIT basefs "$c1")
bare=$(stanza bare 3.4-r0 blessing bare "$c1")
utils=$(stanza utils 2.41-r0 'GPL-2.0-only AND Public-Domain' utils "$c2")
zipped=$(stanza zipped 1.0-r0 MIT zipped "$c1")
twin=$(stanza twin 1.0-r0 MIT twin "$c1")
excepted=$(stanza excepted 1-r0 '(GPL-2.0-only WITH Classpath-exception-2.0) OR (MIT WITH Fixture-exception)' excepted "$c1")

# --- Alpine: every package's text is found -----------------------------------------
img="$apk/img-ok"
image "$img" "$alpha" "$alpha_libs" "$deep" "$basefs" "$bare" "$utils" "$zipped" "$twin" "$excepted"
# Blank lines and surrounding blanks in the manifest are ignored.
printf '\n  utils  \n' >>"$img.manifest"
o="$apk/out-ok"
: >"$CURL_LOG"
out=$(umask 077 && sh "$SUBJECT" --apk "$img" --manifest "$img.manifest" --out "$o" 2>&1)
rc=$?
if [ "$rc" -eq 0 ]; then pass 'apk: an image whose every package has a text exits 0'; else fail 'apk: an image whose every package has a text exits 0' "rc=$rc: $out"; fi
if [ "$(printf '%s\n' "$out" | wc -l)" -eq 1 ]; then pass 'apk: success prints exactly one line'; else fail 'apk: success prints exactly one line' "$out"; fi
case "$out" in
  "collect-licenses: 9 packages, 8 origins, 26 files under $o") pass 'apk: the summary counts packages, origins and files' ;;
  *) fail 'apk: the summary counts packages, origins and files' "$out" ;;
esac
if grep -q '//example.org/' "$CURL_LOG" || ! grep -qF 'https://distfiles.test/distfiles/v3.25/alpha-1.0.tar.gz' "$CURL_LOG"; then
  fail 'apk: a source on the mirror never reaches its own URL' "$(cat "$CURL_LOG")"
else
  pass 'apk: a source on the mirror never reaches its own URL'
fi
for rel in LICENSE lib/LICENSE LICENSES/MIT.txt COPYRIGHT; do
  if cmp -s "$tree/alpha-1.0/$rel" "$o/alpha/$rel"; then
    pass "apk: $rel lands at its source-relative path, byte-identical"
  else
    fail "apk: $rel lands at its source-relative path, byte-identical" "missing or different: $o/alpha/$rel"
  fi
done
if sh "$SUBJECT" --source-text --out "$root/source-only" \
  && [ "$(cd "$root/source-only" && find . -type f)" = ./SOURCE-CODE.txt ]; then
  pass 'source text: --source-text writes that file alone'
else
  fail 'source text: --source-text writes that file alone' "$(find "$root/source-only" 2>&1)"
fi
source_text="$root/source-only/SOURCE-CODE.txt"
if cmp -s "$source_text" "$o/SOURCE-CODE.txt"; then pass 'apk: the tree carries the source text'; else fail 'apk: the tree carries the source text' "missing or different: $o/SOURCE-CODE.txt"; fi
expect_file 'apk: a license with a word before its name is collected' "$o/alpha/TLS_LICENSE"
expect_file 'apk: so is one with several words before it' "$o/alpha/docs/Apache-2.0-license.txt"
expect_absent 'apk: a file that only mentions licenses is not' "$o/alpha/tools"
expect_absent 'apk: a license.c source file is not collected' "$o/alpha/license.c"
expect_absent 'apk: a COPYING.in template is not collected' "$o/alpha/docs/COPYING.in"
expect_absent 'apk: other source files are not collected' "$o/alpha/src"
expect_absent 'apk: a subpackage shares its origin folder' "$o/alpha-libs"
expect_file 'apk: an OR expression yields each id'\''s SPDX text' "$o/alpha/spdx/MIT.txt"
if cmp -s "$spdx/BSD-2-Clause.txt" "$o/alpha/spdx/BSD-2-Clause.txt"; then
  pass 'apk: a subpackage'\''s id adds its SPDX text, byte-identical'
else
  fail 'apk: a subpackage'\''s id adds its SPDX text, byte-identical' "missing or different: $o/alpha/spdx/BSD-2-Clause.txt"
fi
for rel in LICENSE libraries/libdeep/LICENSE libraries/libdeep/COPYRIGHT; do
  if cmp -s "$tree/deep-2.0/$rel" "$o/deep/$rel"; then
    pass "apk: a subfolder builddir keeps $rel relative to the folder holding it"
  else
    fail "apk: a subfolder builddir keeps $rel relative to the folder holding it" "missing or different: $o/deep/$rel"
  fi
done
if cmp -s "$tree/deep-extra-1.0/COPYING" "$o/deep/deep-extra-1.0/COPYING"; then
  pass 'apk: a second tarball'\''s license lands under its own folder name'
else
  fail 'apk: a second tarball'\''s license lands under its own folder name' "missing or different: $o/deep/deep-extra-1.0/COPYING"
fi
expect_absent 'apk: the builddir folder'\''s own name is not in the path' "$o/deep/deep-2.0"
if [ "$(find "$o/basefs" -type f)" = "$o/basefs/spdx/MIT.txt" ]; then
  pass 'apk: an origin with no remote tarball gets its SPDX text'
else
  fail 'apk: an origin with no remote tarball gets its SPDX text' "$(find "$o/basefs" -type f 2>&1)"
fi
if [ "$(find "$o/bare" -type f)" = "$o/bare/spdx/blessing.txt" ]; then
  pass 'apk: a tarball with no license file gets its SPDX text'
else
  fail 'apk: a tarball with no license file gets its SPDX text' "$(find "$o/bare" -type f 2>&1)"
fi
expect_file 'apk: a community-only APKBUILD is found' "$o/utils/COPYING"
expect_file 'apk: a deep license file is collected' "$o/utils/Documentation/licenses/COPYING.GPL-2.0-only"
expect_file 'apk: an id with an SPDX text is added beside the source files' "$o/utils/spdx/GPL-2.0-only.txt"
expect_absent 'apk: an id with no SPDX text passes on the source'\''s files' "$o/utils/spdx/Public-Domain.txt"
if cmp -s "$tree/zipped-1.0/LICENSE" "$o/zipped/LICENSE"; then
  pass 'apk: a zip-only origin collects its LICENSE'
else
  fail 'apk: a zip-only origin collects its LICENSE' "missing or different: $o/zipped/LICENSE"
fi
expect_absent 'apk: a zip'\''s other files are not collected' "$o/zipped/src"
if [ "$(find "$o/twin" -type f | LC_ALL=C sort | tr '\n' ' ')" = "$o/twin/LICENSE $o/twin/spdx/MIT.txt " ]; then
  pass 'apk: the same license bytes from two archives are one text'
else
  fail 'apk: the same license bytes from two archives are one text' "$(find "$o/twin" -type f 2>&1)"
fi
if [ "$(find "$o/excepted" -type f | LC_ALL=C sort | tr '\n' ' ')" = "$o/excepted/spdx/Classpath-exception-2.0.txt $o/excepted/spdx/GPL-2.0-only.txt $o/excepted/spdx/MIT.txt " ]; then
  pass 'apk: an exception adds its SPDX text, and one with none is not missing'
else
  fail 'apk: an exception adds its SPDX text, and one with none is not missing' "$(find "$o/excepted" -type f 2>&1)"
fi
modes=$(find "$o" \( -type f ! -perm 644 \) -o \( -type d ! -perm 755 \))
if [ -z "$modes" ]; then pass 'apk: files are 0644 and folders 0755 whatever the umask and tarball modes'; else fail 'apk: files are 0644 and folders 0755 whatever the umask and tarball modes' "$modes"; fi
want=$(printf '%s\n' \
  "alpha 1.0-r0 (MIT OR BSD-2-Clause) alpha aports@$c1/main/alpha/APKBUILD" \
  "alpha-libs 1.0-r0 BSD-2-Clause alpha aports@$c1/main/alpha/APKBUILD" \
  "bare 3.4-r0 blessing bare aports@$c1/main/bare/APKBUILD" \
  "basefs 3-r2 MIT basefs aports@$c1/main/basefs/APKBUILD" \
  "deep 2.0-r1 OLDAP-2.8 deep aports@$c1/main/deep/APKBUILD" \
  "excepted 1-r0 (GPL-2.0-only WITH Classpath-exception-2.0) OR (MIT WITH Fixture-exception) excepted aports@$c1/main/excepted/APKBUILD" \
  "twin 1.0-r0 MIT twin aports@$c1/main/twin/APKBUILD" \
  "utils 2.41-r0 GPL-2.0-only AND Public-Domain utils aports@$c2/community/utils/APKBUILD" \
  "zipped 1.0-r0 MIT zipped aports@$c1/main/zipped/APKBUILD")
if [ "$(cat "$o/APK-MANIFEST" 2>&1)" = "$want" ]; then pass 'apk: the APK-MANIFEST index reads name version license origin and source'; else fail 'apk: the APK-MANIFEST index reads name version license origin and source' "$(cat "$o/APK-MANIFEST" 2>&1)"; fi

(cd "$apk" && sh "$SUBJECT" --apk "$img" --manifest "$img.manifest" --out out-rel >/dev/null 2>&1)
rc=$?
if [ "$rc" -eq 0 ]; then pass 'apk: a relative --out runs'; else fail 'apk: a relative --out runs' "rc=$rc"; fi
expect_file 'apk: a relative --out lands under the caller'\''s directory' "$apk/out-rel/APK-MANIFEST"

# --- Alpine: a package with no text fails the build, naming it ---------------------
srcfile nolic-1.0/README 'nolic readme'
tarball nolic-1.0.tar.gz nolic-1.0
apkbuild main "$c1" nolic 1.0 0 '' https://example.org/nolic-1.0.tar.gz
apkbuild main "$c1" oddid 1 0 '' oddid.conf
apkbuild main "$c1" noid 1 0 '' noid.conf
apkbuild main "$c1" exconly 1 0 '' exconly.conf
apkbuild main "$c1" exbare 1 0 '' exbare.conf
img="$apk/img-notext"
image "$img" "$basefs" "$(stanza nolic-libs 1.0-r0 'MIT AND Fixture-Only' nolic "$c1")" \
  "$(stanza oddid 1-r0 ../spdx/MIT oddid "$c1")" "$(stanza noid 1-r0 '()' noid "$c1")" \
  "$(stanza exconly 1-r0 'Fixture-Only WITH Classpath-exception-2.0' exconly "$c1")" \
  "$(stanza exbare 1-r0 'WITH Classpath-exception-2.0' exbare "$c1")"
apk_run "$img" "$apk/out-notext"
expect_refusal 'apk: a package with no text' 1 'nolic (nolic-libs; no SPDX text for: Fixture-Only)' "$apk/out-notext"
case "$out" in
  *'oddid (oddid; no SPDX text for: ../spdx/MIT)'*) pass 'apk: an id that is no SPDX file name has no text' ;;
  *) fail 'apk: an id that is no SPDX file name has no text' "$out" ;;
esac
case "$out" in
  *'noid (noid; no SPDX text for: any id, its license field names no license)'*) pass 'apk: a license field with no id has no text' ;;
  *) fail 'apk: a license field with no id has no text' "$out" ;;
esac
case "$out" in
  *'exconly (exconly; no SPDX text for: Fixture-Only)'*) pass 'apk: an exception'\''s text is not its license'\''s text' ;;
  *) fail 'apk: an exception'\''s text is not its license'\''s text' "$out" ;;
esac
case "$out" in
  *'exbare (exbare; no SPDX text for: any id, its license field names no license)'*) pass 'apk: an exception alone is no license text' ;;
  *) fail 'apk: an exception alone is no license text' "$out" ;;
esac
case "$out" in
  *basefs*) fail 'apk: a covered origin is not named' "$out" ;;
  *) pass 'apk: a covered origin is not named' ;;
esac

# --- Alpine: the manifest must match the installed packages -------------------------
img="$apk/img-unlisted"
image "$img" "$basefs" "$bare"
sed -i '/^bare$/d' "$img.manifest"
apk_run "$img" "$apk/out-unlisted"
expect_refusal 'apk: a package installed but not listed' 1 'installed but not listed: bare' "$apk/out-unlisted"
img="$apk/img-unknown"
image "$img" "$basefs"
printf 'ghost\n' >>"$img.manifest"
apk_run "$img" "$apk/out-unknown"
expect_refusal 'apk: a package listed but not installed' 1 'listed but not installed: ghost' "$apk/out-unknown"
img="$apk/img-empty-manifest"
image "$img" "$basefs"
: >"$img.manifest"
apk_run "$img" "$apk/out-empty-manifest"
expect_refusal 'apk: an empty manifest' 1 'installed but not listed: basefs' "$apk/out-empty-manifest"

# --- Alpine: the source must be the one the APKBUILD names --------------------------
srcfile badsum-1.0/LICENSE 'badsum license'
tarball badsum-1.0.tar.gz badsum-1.0
apkbuild main "$c1" badsum 1.0 0 '' https://example.org/badsum-1.0.tar.gz
sed -i 's/^[0-9a-f]\{128\}  /0123  /' "$aports/$c1/main/badsum/APKBUILD"
img="$apk/img-badsum"
image "$img" "$basefs" "$(stanza badsum 1.0-r0 MIT badsum "$c1")"
apk_run "$img" "$apk/out-badsum"
expect_refusal 'apk: a sha512 mismatch' 1 "badsum: badsum-1.0.tar.gz does not match the APKBUILD's sha512sums" "$apk/out-badsum"

srcfile nosum-1.0/LICENSE 'nosum license'
tarball nosum-1.0.tar.gz nosum-1.0
apkbuild main "$c1" nosum 1.0 0 '' https://example.org/nosum-1.0.tar.gz
sed -i '/  nosum-1.0.tar.gz$/d' "$aports/$c1/main/nosum/APKBUILD"
img="$apk/img-nosum"
image "$img" "$basefs" "$(stanza nosum 1.0-r0 MIT nosum "$c1")"
apk_run "$img" "$apk/out-nosum"
expect_refusal 'apk: a tarball with no sha512sums line' 1 "nosum: nosum-1.0.tar.gz does not match the APKBUILD's sha512sums" "$apk/out-nosum"

apkbuild main "$c1" gone 1.0 0 '' https://example.org/gone-1.0.tar.gz
history gone "$c1"
img="$apk/img-gone"
image "$img" "$basefs" "$(stanza gone 1.0-r0 MIT gone "$c1")"
apk_run "$img" "$apk/out-gone"
expect_refusal 'apk: a new package whose source neither the mirror nor its own URL serves' 1 \
  "gone: cannot fetch gone-1.0.tar.gz: https://distfiles.test/distfiles/v3.25/gone-1.0.tar.gz answered HTTP 404 and https://example.org/gone-1.0.tar.gz HTTP 404, curl exit 22, and none of its earlier versions can stand in; distfiles adds new sources in its nightly sync, about 01:00 to 02:00 UTC, so re-run the job after it" \
  "$apk/out-gone"

# --- Alpine: a source the mirror lacks comes from its own URL -----------------------
# late: the mirror's nightly sync has not added it; renamed: an alias, named as abuild
# names a download, the base name of what precedes "::".
srcfile late-1.0/LICENSE 'late license'
upball late-1.0.tar.gz late-1.0
apkbuild main "$c1" late 1.0 0 '' https://example.org/late-1.0.tar.gz
srcfile renamed-2.0/COPYING 'renamed copying'
upball download/v2.0.tar.gz renamed-2.0
apkbuild main "$c1" renamed 2.0 0 '' dl/renamed-2.0.tar.gz::https://example.org/download/v2.0.tar.gz
img="$apk/img-late"
image "$img" "$basefs" "$(stanza late 1.0-r0 MIT late "$c1")" "$(stanza renamed 2.0-r0 MIT renamed "$c1")"
: >"$CURL_LOG"
apk_run "$img" "$apk/out-late"
if [ "$rc" -eq 0 ]; then pass 'apk: a source the mirror lacks is fetched from its own URL'; else fail 'apk: a source the mirror lacks is fetched from its own URL' "rc=$rc: $out"; fi
for pair in 'late-1.0/LICENSE late/LICENSE' 'renamed-2.0/COPYING renamed/COPYING'; do
  if cmp -s "$tree/${pair% *}" "$apk/out-late/${pair#* }"; then
    pass "apk: ${pair#* } lands as from the mirror"
  else
    fail "apk: ${pair#* } lands as from the mirror" "missing or different: $apk/out-late/${pair#* }"
  fi
done
want="collect-licenses: late: late-1.0.tar.gz is not on distfiles, so it was fetched from its source URL on example.org
collect-licenses: renamed: renamed-2.0.tar.gz is not on distfiles, so it was fetched from its source URL on example.org"
if [ "$(printf '%s\n' "$out" | sed '$d')" = "$want" ] && [ "$(printf '%s\n' "$out" | wc -l)" -eq 3 ]; then
  pass 'apk: a fallback logs one line per archive, then the summary, and nothing else'
else
  fail 'apk: a fallback logs one line per archive, then the summary, and nothing else' "$out"
fi
# calls: each archive fetch's arguments, tab-separated, its output path as OUT.
calls=$(awk -F '\t' -v OFS='\t' '/https:\/\// { for (i = 1; i < NF; i++) if ($i == "-o") $(i + 1) = "OUT"; print }' "$CURL_LOG")
base=$(printf '%s\t' -q -fsS --connect-timeout 10 --max-time 300 --retry 3 --retry-connrefused --retry-delay 5)
mirror=$(printf '%s\t' --globoff -w '%{http_code}' -o OUT --)
source=$(printf '%s\t' -L --max-redirs 5 --proto =https --proto-redir =https --globoff -w '%{http_code}' -o OUT --)
want="${base}${mirror}https://distfiles.test/distfiles/v3.25/late-1.0.tar.gz	
${base}${source}https://example.org/late-1.0.tar.gz	
${base}${mirror}https://distfiles.test/distfiles/v3.25/renamed-2.0.tar.gz	
${base}${source}https://example.org/download/v2.0.tar.gz	"
if [ "$calls" = "$(printf '%b' "$want")" ]; then
  pass 'apk: each missing archive is one mirror call for its file name, then one HTTPS-only source call for the URL after "::"'
else
  fail 'apk: each missing archive is one mirror call for its file name, then one HTTPS-only source call for the URL after "::"' "$calls"
fi

# --- Alpine: an earlier version stands in for a source no server has yet -------------
# fresh: of 1.2 only the first archive is there and of 1.1 none is, so 1.0's texts serve.
srcfile fresh-1.0/LICENSE 'fresh license, 1.0'
tarball fresh-1.0.tar.gz fresh-1.0
srcfile fresh-1.2/LICENSE 'fresh license, 1.2'
srcfile fresh-1.2/COPYING 'fresh copying, 1.2'
tarball fresh-1.2.tar.gz fresh-1.2
apkbuild main "$c3" fresh 1.2 0 '' https://example.org/fresh-1.2.tar.gz https://example.org/fresh-data-1.2.tar.gz
apkbuild main "$c2" fresh 1.1 0 '' https://example.org/fresh-1.1.tar.gz
apkbuild main "$c1" fresh 1.0 4 '' https://example.org/fresh-1.0.tar.gz
history fresh "$c3" "$c2" "$c1"
img="$apk/img-fresh"
image "$img" "$basefs" "$(stanza fresh 1.2-r0 MIT fresh "$c3")"
apk_run "$img" "$apk/out-fresh"
if [ "$rc" -eq 0 ]; then pass 'apk: a new version with no source yet does not stop the build'; else fail 'apk: a new version with no source yet does not stop the build' "rc=$rc: $out"; fi
if cmp -s "$tree/fresh-1.0/LICENSE" "$apk/out-fresh/fresh/LICENSE" \
  && [ "$(find "$apk/out-fresh/fresh" -type f | LC_ALL=C sort | tr '\n' ' ')" = "$apk/out-fresh/fresh/LICENSE $apk/out-fresh/fresh/spdx/MIT.txt " ]; then
  pass 'apk: its texts are those of the last version whose archives are all there, and no other'
else
  fail 'apk: its texts are those of the last version whose archives are all there, and no other' "$(find "$apk/out-fresh/fresh" -type f -exec head {} + 2>&1)"
fi
want="basefs 3-r2 MIT basefs aports@$c1/main/basefs/APKBUILD
fresh 1.2-r0 MIT fresh aports@$c3/main/fresh/APKBUILD (license texts of 1.0-r4, aports@$c1/main/fresh/APKBUILD)"
if [ "$(cat "$apk/out-fresh/APK-MANIFEST" 2>&1)" = "$want" ]; then pass 'apk: the APK-MANIFEST says which version its texts are of, on that row alone'; else fail 'apk: the APK-MANIFEST says which version its texts are of, on that row alone' "$(cat "$apk/out-fresh/APK-MANIFEST" 2>&1)"; fi
case "$out" in
  "collect-licenses: fresh: cannot fetch fresh-data-1.2.tar.gz: "*"; using the license texts of 1.0-r4, aports@$c1/main/fresh/APKBUILD, which names the same licenses
collect-licenses: 2 packages, 2 origins, "*) pass 'apk: and the log says so in one line' ;;
  *) fail 'apk: and the log says so in one line' "$out" ;;
esac

# A license that changed since is refused: the package's own, and one line of a subpackage's.
srcfile relic-1.0/LICENSE 'relic license, 1.0'
tarball relic-1.0.tar.gz relic-1.0
for field in own subpackage; do
  apkbuild main "$c1" relic 1.0 0 '' https://example.org/relic-1.0.tar.gz
  apkbuild main "$c2" relic 1.1 0 '' https://example.org/relic-1.1.tar.gz
  if [ "$field" = own ]; then
    sed -i 's/^license=.*/license="MIT"/' "$aports/$c2/main/relic/APKBUILD"
  else
    printf 'libs() {\n\tlicense="MIT\n\t\tAND BSD-2-Clause"\n}\n' >>"$aports/$c1/main/relic/APKBUILD"
    printf 'libs() {\n\tlicense="MIT\n\t\tAND blessing"\n}\n' >>"$aports/$c2/main/relic/APKBUILD"
  fi
  history relic "$c2" "$c1"
  img="$apk/img-relic-$field"
  image "$img" "$basefs" "$(stanza relic 1.1-r0 MIT relic "$c2")"
  apk_run "$img" "$apk/out-relic-$field"
  expect_refusal "apk: a version with no source yet and a new license ($field)" 1 \
    'curl exit 22, and its license fields differ from those of 1.0-r0 before it; distfiles' "$apk/out-relic-$field"
done

srcfile forged-1.0/LICENSE 'forged license'
upball forged-1.0.tar.gz forged-1.0
apkbuild main "$c1" forged 1.0 0 '' https://example.org/forged-1.0.tar.gz
printf 'other bytes\n' >"$up/forged-1.0.tar.gz"
img="$apk/img-forged"
image "$img" "$basefs" "$(stanza forged 1.0-r0 MIT forged "$c1")"
apk_run "$img" "$apk/out-forged"
expect_refusal 'apk: a source URL serving other bytes' 1 "forged: forged-1.0.tar.gz does not match the APKBUILD's sha512sums" "$apk/out-forged"
case "$out" in
  *"was fetched from"*) fail 'apk: and claims no source for the rejected bytes' "$out" ;;
  *) pass 'apk: and claims no source for the rejected bytes' ;;
esac

apkbuild main "$c1" teapot 1.0 0 '' https://example.org/teapot-1.0.tar.gz
printf '418\n' >"$up/teapot-1.0.tar.gz.status"
img="$apk/img-teapot"
image "$img" "$basefs" "$(stanza teapot 1.0-r0 MIT teapot "$c1")"
apk_run "$img" "$apk/out-teapot"
expect_refusal 'apk: a source host that refuses the runner' 1 \
  "teapot: cannot fetch teapot-1.0.tar.gz: https://distfiles.test/distfiles/v3.25/teapot-1.0.tar.gz answered HTTP 404 and https://example.org/teapot-1.0.tar.gz HTTP 418, curl exit 22, and its history at https://history.test/commits/$c1/main/teapot/APKBUILD.atom cannot be read; distfiles adds new sources in its nightly sync, about 01:00 to 02:00 UTC, so re-run the job after it" \
  "$apk/out-teapot"
if [ "$(printf '%s\n' "$out" | wc -l)" -eq 1 ]; then pass 'apk: and says it in one line'; else fail 'apk: and says it in one line' "$out"; fi

apkbuild main "$c1" nohost 1.0 0 '' https://unknown.test/nohost-1.0.tar.gz
img="$apk/img-nohost"
image "$img" "$basefs" "$(stanza nohost 1.0-r0 MIT nohost "$c1")"
apk_run "$img" "$apk/out-nohost"
expect_refusal 'apk: a source host that does not resolve' 1 \
  "nohost: cannot fetch nohost-1.0.tar.gz: https://distfiles.test/distfiles/v3.25/nohost-1.0.tar.gz answered HTTP 404 and https://unknown.test/nohost-1.0.tar.gz HTTP 000, curl exit 6, and " \
  "$apk/out-nohost"

srcfile down-1.0/LICENSE 'down license'
tarball down-1.0.tar.gz down-1.0
apkbuild main "$c1" down 1.0 0 '' https://example.org/down-1.0.tar.gz
printf '503\n' >"$dist/down-1.0.tar.gz.status"
img="$apk/img-down"
image "$img" "$basefs" "$(stanza down 1.0-r0 MIT down "$c1")"
: >"$CURL_LOG"
apk_run "$img" "$apk/out-down"
expect_refusal 'apk: a mirror failure other than a 404' 1 "down: cannot fetch https://distfiles.test/distfiles/v3.25/down-1.0.tar.gz (HTTP 503, curl exit 22)" "$apk/out-down"
if [ "$(grep -c 'https://' "$CURL_LOG")" = 1 ] && grep -qF 'https://distfiles.test/distfiles/v3.25/down-1.0.tar.gz' "$CURL_LOG"; then
  pass 'apk: and never tries the source URL'
else
  fail 'apk: and never tries the source URL' "$(cat "$CURL_LOG")"
fi
case "$out" in
  *nightly*) fail 'apk: nor names the nightly sync' "$out" ;;
  *) pass 'apk: nor names the nightly sync' ;;
esac

srcfile moved-1.0/LICENSE 'moved license'
tarball moved-1.0.tar.gz moved-1.0
apkbuild main "$c1" moved 1.0 0 '' https://example.org/moved-1.0.tar.gz
printf '302\n' >"$dist/moved-1.0.tar.gz.status"
img="$apk/img-moved"
image "$img" "$basefs" "$(stanza moved 1.0-r0 MIT moved "$c1")"
apk_run "$img" "$apk/out-moved"
expect_refusal 'apk: a mirror redirect is no archive' 1 "moved: cannot fetch https://distfiles.test/distfiles/v3.25/moved-1.0.tar.gz (HTTP 302)" "$apk/out-moved"

img="$apk/img-orphan"
image "$img" "$basefs" "$(stanza orphan 1.0-r0 MIT orphan "$c1")"
apk_run "$img" "$apk/out-orphan"
expect_refusal 'apk: an APKBUILD in neither tree' 1 "orphan: cannot fetch file://$aports/$c1/main/orphan/APKBUILD or file://$aports/$c1/community/orphan/APKBUILD" "$apk/out-orphan"

printf 'not a tarball\n' >"$dist/broken-1.0.tar.gz"
apkbuild main "$c1" broken 1.0 0 '' https://example.org/broken-1.0.tar.gz
img="$apk/img-broken"
image "$img" "$basefs" "$(stanza broken 1.0-r0 MIT broken "$c1")"
apk_run "$img" "$apk/out-broken"
expect_refusal 'apk: a tarball that does not extract' 1 'broken: cannot extract broken-1.0.tar.gz' "$apk/out-broken"
printf 'not a zip\n' >"$dist/brokenzip-1.0.zip"
apkbuild main "$c1" brokenzip 1.0 0 '' https://example.org/brokenzip-1.0.zip
img="$apk/img-brokenzip"
image "$img" "$basefs" "$(stanza brokenzip 1.0-r0 MIT brokenzip "$c1")"
apk_run "$img" "$apk/out-brokenzip"
expect_refusal 'apk: a zip that does not extract' 1 'brokenzip: cannot extract brokenzip-1.0.zip' "$apk/out-brokenzip"

srcfile nodir-1.0/LICENSE 'nodir license'
tarball nodir-1.0.tar.gz nodir-1.0
# shellcheck disable=SC2016  # $srcdir expands when the collector sources the APKBUILD
apkbuild main "$c1" nodir 1.0 0 '$srcdir/elsewhere' https://example.org/nodir-1.0.tar.gz
img="$apk/img-nodir"
image "$img" "$basefs" "$(stanza nodir 1.0-r0 MIT nodir "$c1")"
apk_run "$img" "$apk/out-nodir"
expect_refusal 'apk: a builddir in no archive' 1 'nodir: its builddir elsewhere is in none of its archives' "$apk/out-nodir"
# shellcheck disable=SC2016  # $startdir expands when the collector sources the APKBUILD
apkbuild main "$c1" nodir 1.0 0 '$startdir' https://example.org/nodir-1.0.tar.gz
apk_run "$img" "$apk/out-nodir"
expect_refusal 'apk: a builddir outside srcdir' 1 'nodir: its builddir /' "$apk/out-nodir"

# Two texts for one path: builddir's lib/LICENSE and a second tarball's folder lib/.
srcfile clash-1.0/lib/LICENSE 'clash lib license'
tarball clash-1.0.tar.gz clash-1.0
srcfile lib/LICENSE 'bundled lib license'
tarball clash-lib.tar.gz lib
apkbuild main "$c1" clash 1.0 0 '' https://example.org/clash-1.0.tar.gz https://example.org/clash-lib.tar.gz
img="$apk/img-clash"
image "$img" "$basefs" "$(stanza clash 1.0-r0 MIT clash "$c1")"
apk_run "$img" "$apk/out-clash"
expect_refusal 'apk: two texts for one path' 1 'clash: two texts for clash/lib/LICENSE' "$apk/out-clash"

# Two archives carry twain-1.0/LICENSE with different bytes; unpacked into one folder,
# the later one would replace the earlier one.
srcfile twain-1.0/LICENSE 'twain license, first archive'
tarball twain-1.0.tar.gz twain-1.0
srcfile twain-1.0/LICENSE 'twain license, second archive'
zipball twain-1.0-extra.zip twain-1.0
apkbuild main "$c1" twain 1.0 0 '' https://example.org/twain-1.0.tar.gz https://example.org/twain-1.0-extra.zip
img="$apk/img-twain"
image "$img" "$basefs" "$(stanza twain 1.0-r0 MIT twain "$c1")"
apk_run "$img" "$apk/out-twain"
expect_refusal 'apk: two archives with different bytes at one path' 1 'twain: two texts for twain/LICENSE' "$apk/out-twain"

# --- Alpine: the APKBUILD must build what is installed ------------------------------
img="$apk/img-version"
image "$img" "$basefs" "$(stanza alpha 1.0-r5 MIT alpha "$c1")"
apk_run "$img" "$apk/out-version"
expect_refusal 'apk: an installed version the APKBUILD does not build' 1 "alpha: the APKBUILD at $c1 builds 1.0-r0, but alpha 1.0-r5 is installed" "$apk/out-version"
img="$apk/img-arch"
image "$img" "$basefs" "$(stanza alpha 1.0-r0 MIT alpha "$c1" aarch64)"
printf 'x86_64\n' >"$img/etc/apk/arch"
apk_run "$img" "$apk/out-arch"
expect_refusal 'apk: CARCH comes from the image'\''s arch' 1 "alpha: the APKBUILD at $c1 builds 1.0-r99" "$apk/out-arch"
img="$apk/img-split"
image "$img" "$alpha" "$(stanza alpha-libs 1.0-r0 BSD-2-Clause alpha "$c2")"
apk_run "$img" "$apk/out-split"
expect_refusal 'apk: one origin built from two aports commits' 1 "alpha: alpha-libs $c2" "$apk/out-split"
mkdir -p "$aports/$c1/main/crash"
printf 'pkgname=crash\nexit 3\n' >"$aports/$c1/main/crash/APKBUILD"
img="$apk/img-crash"
image "$img" "$basefs" "$(stanza crash 1.0-r0 MIT crash "$c1")"
apk_run "$img" "$apk/out-crash"
expect_refusal 'apk: an APKBUILD that exits while sourced' 1 "crash: cannot read the APKBUILD at $c1" "$apk/out-crash"
mkdir -p "$aports/$c1/main/quiet"
printf 'pkgname=quiet\nexit 0\n' >"$aports/$c1/main/quiet/APKBUILD"
img="$apk/img-quiet"
image "$img" "$basefs" "$(stanza quiet 1.0-r0 MIT quiet "$c1")"
apk_run "$img" "$apk/out-quiet"
expect_refusal 'apk: an APKBUILD that exits 0 while sourced' 1 "quiet: cannot read the APKBUILD at $c1" "$apk/out-quiet"
mkdir -p "$aports/$c1/main/loud"
printf 'pkgname=loud\nprintf "%%s\\n" "the loud source is gone" >&2\nexit 4\n' >"$aports/$c1/main/loud/APKBUILD"
img="$apk/img-loud"
image "$img" "$basefs" "$(stanza loud 1.0-r0 MIT loud "$c1")"
apk_run "$img" "$apk/out-loud"
expect_refusal 'apk: an APKBUILD that fails while sourced names the shell'\''s cause' 1 "loud: cannot read the APKBUILD at $c1:
  the loud source is gone" "$apk/out-loud"

# --- Alpine: the image root must be readable ----------------------------------------
img="$apk/img-nofield"
image "$img" "$basefs" "$(stanza nocommit 1.0-r0 MIT nocommit "$c1" | sed '/^c:/d')"
apk_run "$img" "$apk/out-nofield"
expect_refusal 'apk: a db package with no field' 1 'nocommit: c:' "$apk/out-nofield"
img="$apk/img-nodb"
image "$img" "$basefs"
: >"$img/lib/apk/db/installed"
apk_run "$img" "$apk/out-nodb"
expect_refusal 'apk: an empty installed db' 1 'lists no packages' "$apk/out-nodb"
rm "$img/lib/apk/db/installed"
apk_run "$img" "$apk/out-nodb"
expect_refusal 'apk: a missing installed db' 1 "$img/lib/apk/db/installed does not exist" "$apk/out-nodb"
img="$apk/img-norelease"
image "$img" "$basefs"
printf 'edge\n' >"$img/etc/alpine-release"
apk_run "$img" "$apk/out-norelease"
expect_refusal 'apk: an alpine-release with no version' 1 "no Alpine release in $img/etc/alpine-release" "$apk/out-norelease"
img="$apk/img-noarch"
image "$img" "$basefs"
: >"$img/etc/apk/arch"
apk_run "$img" "$apk/out-noarch"
expect_refusal 'apk: an apk arch file with no arch' 1 "no arch in $img/etc/apk/arch" "$apk/out-noarch"
img="$apk/img-ok"
out=$(sh "$SUBJECT" --apk "$img" --manifest "$apk/absent.manifest" --out "$apk/out-usage" 2>&1)
rc=$?
expect_refusal 'apk: a missing manifest' 1 "$apk/absent.manifest does not exist" "$apk/out-usage"

# --- Alpine: usage ------------------------------------------------------------------
out=$(sh "$SUBJECT" --apk "$img" --out "$apk/out-usage" 2>&1)
rc=$?
expect_refusal 'apk: --apk without --manifest' 2 '--apk ROOT and --manifest FILE go together' "$apk/out-usage"
out=$(sh "$SUBJECT" --manifest "$img.manifest" --out "$apk/out-usage" 2>&1)
rc=$?
expect_refusal 'apk: --manifest without --apk' 2 '--apk ROOT and --manifest FILE go together' "$apk/out-usage"
apk_run "$img" "$apk/out-usage" --name app
expect_refusal 'apk: --apk with --name' 2 '--apk does not take --name or --src' "$apk/out-usage"
apk_run "$img" "$apk/out-usage" --src .
expect_refusal 'apk: --apk with --src' 2 '--apk does not take --name or --src' "$apk/out-usage"
apk_run "$img" "$apk/out-usage" ./...
expect_refusal 'apk: --apk with package arguments' 2 '--apk takes no package arguments, got: ./...' "$apk/out-usage"

if ! command -v go >/dev/null 2>&1; then
  printf 'go is not installed; cannot build the fixture module\n'
  exit 1
fi

export GOPROXY=off GOFLAGS=-mod=mod GOTOOLCHAIN=local GOWORK=off
export GOMODCACHE="$root/modcache" GOCACHE="$root/gocache"
goversion=$(go env GOVERSION)
goversion=${goversion#go}
goversion=${goversion%%[a-z]*}

# dep <dir> <module path> <package>: a one-package module exporting one func.
dep() {
  mkdir -p "$1"
  printf 'module %s\n\ngo %s\n' "$2" "$goversion" >"$1/go.mod"
  printf 'package %s\n\nfunc Name() string { return "%s" }\n' "$3" "$3" >"$1/$3.go"
}

dep "$root/licensed" example.com/licensed licensed
printf 'the licensed license\n' >"$root/licensed/LICENSE"
printf 'the licensed notice\n' >"$root/licensed/NOTICE"
# mholt/acmez names its notice of copied code THIRD-PARTY.
printf 'the licensed copied code\n' >"$root/licensed/THIRD-PARTY"
printf 'the licensed graph code\n' >"$root/licensed/D3_GRAPH_LICENCE.md"

dep "$root/copying" example.com/copying copying
printf 'the copying license\n' >"$root/copying/COPYING"
# A directory named like a license file is not a license file.
mkdir -p "$root/copying/LICENSES"

# Matching is case-insensitive: josharian/intern ships license.md (measured 2026-09-18
# in the docker-caddy tree), and a case-sensitive glob reported it as unlicensed.
dep "$root/lower" example.com/lower lower
printf 'the lowercase license\n' >"$root/lower/license.md"

dep "$root/bare" example.com/bare bare
# A third-party notice is not the module's own license, so bare still has none.
printf '# bare notices\n' >"$root/bare/THIRD_PARTY_NOTICES.md"
printf 'the bare zlib code\n' >"$root/bare/ZLIB_LICENSE"

# test-only and tool-only modules must NOT be collected: attribution covers what is
# linked into the binary, not the module graph.
dep "$root/testonly" example.com/testonly testonly
printf 'the testonly license\n' >"$root/testonly/LICENSE"

# nested keeps texts below its root: port is a ported upstream with its LICENSE and
# THIRD_PARTY_NOTICES.md, port/deep the package the app links, data embeds a folder whose
# data set keeps its terms one level down, and neither other nor a testdata folder is linked.
mkdir -p "$root/nested/port/deep/testdata" "$root/nested/data/cldr/core" "$root/nested/other"
printf 'module example.com/nested\n\ngo %s\n' "$goversion" >"$root/nested/go.mod"
printf 'the nested license\n' >"$root/nested/LICENSE"
printf '# nested notices\n' >"$root/nested/THIRD_PARTY_NOTICES.md"
printf 'package port\n' >"$root/nested/port/port.go"
printf 'the port upstream license\n' >"$root/nested/port/LICENSE"
printf '# port notices\n' >"$root/nested/port/THIRD_PARTY_NOTICES.md"
printf 'package deep\n\nfunc Name() string { return "deep" }\n' >"$root/nested/port/deep/deep.go"
printf 'a fixture license\n' >"$root/nested/port/deep/testdata/LICENSE"
cat >"$root/nested/data/data.go" <<'EOF'
package data

import "embed"

//go:embed cldr
var CLDR embed.FS

const Likely = "cldr/core/likely.json"
EOF
printf '{}\n' >"$root/nested/data/cldr/core/likely.json"
printf 'the data terms\n' >"$root/nested/data/cldr/core/LICENSE"
printf 'package other\n' >"$root/nested/other/other.go"
printf 'the other license\n' >"$root/nested/other/LICENSE"

app="$root/app"
mkdir -p "$app/cmd/app" "$app/cmd/helper" "$app/internal/lib" "$app/internal/vendored"
cat >"$app/go.mod" <<EOF
module example.com/app

go $goversion

require (
	example.com/bare v0.0.0
	example.com/copying v0.0.0
	example.com/licensed v0.0.0
	example.com/lower v0.0.0
	example.com/nested v0.0.0
	example.com/testonly v0.0.0
)

replace (
	example.com/bare => ../bare
	example.com/copying => ../copying
	example.com/licensed => ../licensed
	example.com/lower => ../lower
	example.com/nested => ../nested
	example.com/testonly => ../testonly
)
EOF
printf 'the app license\n' >"$app/LICENSE"
printf 'app\nCopyright 2026 cplieger\nhttps://github.com/cplieger/app\n' >"$app/NOTICE"
printf '# Third-party notices\n' >"$app/THIRD_PARTY_NOTICES.md"
# A copy of upstream code inside the main module, with its own texts.
printf 'package vendored\n\nfunc Name() string { return "vendored" }\n' >"$app/internal/vendored/vendored.go"
printf 'the vendored upstream license\n' >"$app/internal/vendored/LICENSE"
printf '# vendored notices\n' >"$app/internal/vendored/THIRD_PARTY_NOTICES.md"
cat >"$app/cmd/app/main.go" <<'EOF'
package main

import (
	"example.com/app/internal/lib"
	"example.com/app/internal/vendored"
	"example.com/licensed"
	"example.com/nested/data"
	"example.com/nested/port/deep"
)

func main() { println(lib.Name(), licensed.Name(), vendored.Name(), data.Likely, deep.Name()) }
EOF
cat >"$app/cmd/helper/main.go" <<'EOF'
package main

import (
	"example.com/copying"
	"example.com/lower"
)

func main() { println(copying.Name(), lower.Name()) }
EOF
cat >"$app/internal/lib/lib.go" <<'EOF'
package lib

import "example.com/bare"

func Name() string { return bare.Name() }
EOF
cat >"$app/internal/lib/lib_test.go" <<'EOF'
package lib

import (
	"testing"

	"example.com/testonly"
)

func TestName(t *testing.T) { _ = testonly.Name() }
EOF

run() { # run <out dir> <args...>; sets $out $rc
  local dest=$1
  shift
  out=$(cd "$app" && sh "$SUBJECT" --name app --out "$dest" "$@" 2>&1)
  rc=$?
}

# --- fail closed: the bare module is linked, so the whole run refuses -------------
run "$root/out-fail"
if [ "$rc" -eq 1 ]; then pass 'a linked module with no license file exits 1'; else fail 'a linked module with no license file exits 1' "rc=$rc: $out"; fi
case "$out" in
  *'example.com/bare'*) pass 'the refusal names the module' ;;
  *) fail 'the refusal names the module' "$out" ;;
esac
case "$out" in
  *'licenses/example.com/bare/'*) pass 'the refusal names the override path' ;;
  *) fail 'the refusal names the override path' "$out" ;;
esac

# --- the licenses/<module path>/ override unblocks it -----------------------------
mkdir -p "$app/licenses/example.com/bare"
printf 'the bare license, supplied by the repo\n' >"$app/licenses/example.com/bare/LICENSE.txt"
run "$root/out"
if [ "$rc" -eq 0 ]; then pass 'with the override in place the run exits 0'; else fail 'with the override in place the run exits 0' "rc=$rc: $out"; fi
if [ "$(printf '%s\n' "$out" | wc -l)" -eq 1 ]; then pass 'success prints exactly one line'; else fail 'success prints exactly one line' "$out"; fi
case "$out" in
  'collect-licenses: 7 modules, 21 files under '*) pass 'the summary counts modules and files' ;;
  *) fail 'the summary counts modules and files' "$out" ;;
esac

# release-assets.sh collects every target of a client into one tree.
run "$root/out"
if [ "$rc" -eq 0 ]; then pass 'a second run into the same tree exits 0, the override included'; else fail 'a second run into the same tree exits 0, the override included' "rc=$rc: $out"; fi

o="$root/out"
if cmp -s "$source_text" "$o/SOURCE-CODE.txt"; then pass 'the tree carries the source text'; else fail 'the tree carries the source text' "missing or different: $o/SOURCE-CODE.txt"; fi
expect_file 'the image root carries LICENSE' "$o/app/LICENSE"
expect_file 'the image root carries NOTICE' "$o/app/NOTICE"
expect_file 'the image root carries THIRD_PARTY_NOTICES.md' "$o/app/THIRD_PARTY_NOTICES.md"
expect_absent 'the main module is not duplicated under its module path' "$o/example.com/app"
expect_file 'a dependency LICENSE lands under the module path' "$o/example.com/licensed/LICENSE"
expect_file 'a dependency NOTICE travels with its LICENSE' "$o/example.com/licensed/NOTICE"
expect_file 'a THIRD-PARTY file is a third-party notice' "$o/example.com/licensed/THIRD-PARTY"
expect_file 'a license with a word before its name is a third-party notice' "$o/example.com/licensed/D3_GRAPH_LICENCE.md"
expect_file 'a COPYING file is a license file' "$o/example.com/copying/COPYING"
expect_absent 'a LICENSES directory is not copied as a file' "$o/example.com/copying/LICENSES"
expect_file 'a lowercase license.md is collected' "$o/example.com/lower/license.md"
expect_absent 'a Go source file named like a license is not collected' "$o/example.com/licensed/licensed.go"
expect_file 'the override file lands under the module path' "$o/example.com/bare/LICENSE.txt"
expect_absent 'a test-only module is not collected' "$o/example.com/testonly"
expect_file 'a dependency THIRD_PARTY_NOTICES.md lands under the module path' "$o/example.com/nested/THIRD_PARTY_NOTICES.md"
expect_file 'a license in a linked package'\''s parent lands at its path' "$o/example.com/nested/port/LICENSE"
expect_file 'a THIRD_PARTY_NOTICES.md in a linked package'\''s parent lands at its path' "$o/example.com/nested/port/THIRD_PARTY_NOTICES.md"
expect_file 'the terms beside a file an embedded folder holds land at its path' "$o/example.com/nested/data/cldr/core/LICENSE"
if cmp -s "$root/nested/data/cldr/core/LICENSE" "$o/example.com/nested/data/cldr/core/LICENSE"; then
  pass 'an embedded data set'\''s terms are byte-identical to the source'
else
  fail 'an embedded data set'\''s terms are byte-identical to the source' 'bytes differ'
fi
expect_absent 'a folder with no text gets no folder' "$o/example.com/nested/port/deep"
expect_absent 'an unlinked sibling package'\''s license is not collected' "$o/example.com/nested/other"
expect_file 'a main module package'\''s own license lands under the image root' "$o/app/internal/vendored/LICENSE"
expect_file 'a main module package'\''s notices land under the image root' "$o/app/internal/vendored/THIRD_PARTY_NOTICES.md"
expect_file 'a module root'\''s third-party notice travels with the override' "$o/example.com/bare/THIRD_PARTY_NOTICES.md"
if cmp -s "$root/nested/port/LICENSE" "$o/example.com/nested/port/LICENSE"; then
  pass 'a nested license is byte-identical to the source'
else
  fail 'a nested license is byte-identical to the source' 'bytes differ'
fi
goroot=$(go env GOROOT)
if cmp -s "$goroot/LICENSE" "$o/go/LICENSE"; then
  pass 'the Go standard library license lands under go/, byte-identical'
else
  fail 'the Go standard library license lands under go/, byte-identical' "missing or different: $o/go/LICENSE"
fi
if cmp -s "$goroot/PATENTS" "$o/go/PATENTS"; then
  pass 'the Go PATENTS grant travels with it'
else
  fail 'the Go PATENTS grant travels with it' "missing or different: $o/go/PATENTS"
fi
if cmp -s "$root/licensed/LICENSE" "$o/example.com/licensed/LICENSE"; then
  pass 'a copied license is byte-identical to the source'
else
  fail 'a copied license is byte-identical to the source' 'bytes differ'
fi

# --- package patterns scope the roots --------------------------------------------
run "$root/out-scoped" ./cmd/helper
if [ "$rc" -eq 0 ]; then pass 'a package pattern narrows the root set'; else fail 'a package pattern narrows the root set' "rc=$rc: $out"; fi
expect_file 'a scoped run collects the scoped root'\''s modules' "$root/out-scoped/example.com/copying/COPYING"
expect_absent 'a scoped run leaves out modules only other roots link' "$root/out-scoped/example.com/licensed"
expect_absent 'a scoped run leaves out a main module package it does not link' "$root/out-scoped/app/internal/vendored"

run "$root/out-none" ./internal/...
if [ "$rc" -eq 1 ]; then pass 'a pattern matching no main package exits 1'; else fail 'a pattern matching no main package exits 1' "rc=$rc: $out"; fi

# --- the main module's own LICENSE is required, NOTICE alone does not pass ---------
mv "$app/LICENSE" "$root/"
run "$root/out-nomain"
mv "$root/LICENSE" "$app/"
if [ "$rc" -eq 1 ]; then pass 'a main module with NOTICE but no LICENSE exits 1'; else fail 'a main module with NOTICE but no LICENSE exits 1' "rc=$rc: $out"; fi
case "$out" in
  *'example.com/app has no LICENSE'*) pass 'the refusal names the main module and LICENSE' ;;
  *) fail 'the refusal names the main module and LICENSE' "$out" ;;
esac
expect_absent 'a refused run does not leave a partial image root' "$root/out-nomain/app"

# --- a Go toolchain with no LICENSE fails closed -----------------------------------
fakeroot="$root/fake-goroot"
fakebin="$root/fake-bin"
mkdir -p "$fakeroot" "$fakebin"
realgo=$(command -v go)
cat >"$fakebin/go" <<EOF
#!/bin/sh
if [ "\$*" = 'env GOROOT' ]; then printf '%s\n' '$fakeroot'; exit 0; fi
exec '$realgo' "\$@"
EOF
chmod 755 "$fakebin/go"
out=$(cd "$app" && PATH="$fakebin:$PATH" sh "$SUBJECT" --name app --out "$root/out-nogo" 2>&1)
rc=$?
if [ "$rc" -eq 1 ]; then pass 'a Go toolchain with no LICENSE exits 1'; else fail 'a Go toolchain with no LICENSE exits 1' "rc=$rc: $out"; fi
case "$out" in
  *"the Go toolchain at $fakeroot has no LICENSE"*) pass 'the refusal names the toolchain directory' ;;
  *) fail 'the refusal names the toolchain directory' "$out" ;;
esac

# --- a failed go list fails closed, never reads as no package ----------------------
for call in 'list -f' 'list -deps'; do
  cat >"$fakebin/go" <<EOF
#!/bin/sh
if [ "\$1 \$2" = '$call' ]; then echo 'go: a load error' >&2; exit 1; fi
exec '$realgo' "\$@"
EOF
  out=$(cd "$app" && PATH="$fakebin:$PATH" sh "$SUBJECT" --name app --out "$root/out-golist" 2>&1)
  rc=$?
  if [ "$rc" -eq 1 ]; then pass "a failed go $call exits 1"; else fail "a failed go $call exits 1" "rc=$rc: $out"; fi
  want='go list cannot read the packages ./...'
  [ "$call" = 'list -f' ] || want='go list cannot list what the main packages in ./... link'
  case "$out" in
    *"$want"*'its error is above'*) pass "a failed go $call is named, its error kept" ;;
    *) fail "a failed go $call is named, its error kept" "$out" ;;
  esac
  case "$out" in
    *'go: a load error'*) ;;
    *) fail "a failed go $call keeps go's own message" "$out" ;;
  esac
  expect_absent "a failed go $call leaves no image root" "$root/out-golist/app"
done

# --- a listing go answers with no package, or with a package of no module, fails closed --
for fake in 'empty' 'nomodule'; do
  cat >"$fakebin/go" <<EOF
#!/bin/sh
if [ "\$1 \$2" = 'list -deps' ]; then
  [ '$fake' = empty ] || printf 'm\\texample.com/loose\\n'
  exit 0
fi
exec '$realgo' "\$@"
EOF
  out=$(cd "$app" && PATH="$fakebin:$PATH" sh "$SUBJECT" --name app --out "$root/out-$fake" 2>&1)
  rc=$?
  if [ "$rc" -eq 1 ]; then pass "a $fake listing exits 1"; else fail "a $fake listing exits 1" "rc=$rc: $out"; fi
  want='go list listed no package for ./...'
  [ "$fake" = empty ] || want='example.com/loose belongs to no module'
  case "$out" in
    *"$want"*) pass "a $fake listing is named" ;;
    *) fail "a $fake listing is named" "$out" ;;
  esac
  expect_absent "a $fake listing leaves no image root" "$root/out-$fake/app"
done

# --- a split-out module maps one path twice: the same bytes are one text, others fail -----
# split is module example.com/nested/port, split out of nested, whose port/LICENSE lands at
# the path split's root LICENSE does.
mkdir -p "$root/split/api" "$app/cmd/split"
printf 'module example.com/nested/port\n\ngo %s\n' "$goversion" >"$root/split/go.mod"
printf 'package api\n\nfunc Name() string { return "api" }\n' >"$root/split/api/api.go"
cp "$root/nested/port/LICENSE" "$root/split/LICENSE"
printf 'require example.com/nested/port v0.0.0\n\nreplace example.com/nested/port => ../split\n' >>"$app/go.mod"
cat >"$app/cmd/split/main.go" <<'EOF'
package main

import (
	"example.com/nested/port/api"
	"example.com/nested/port/deep"
)

func main() { println(api.Name(), deep.Name()) }
EOF
run "$root/out-twin" ./cmd/split
if [ "$rc" -eq 0 ]; then pass 'the same bytes at one path are one text'; else fail 'the same bytes at one path are one text' "rc=$rc: $out"; fi
expect_file 'the shared path holds the text' "$root/out-twin/example.com/nested/port/LICENSE"
printf 'the split module license\n' >"$root/split/LICENSE"
run "$root/out-clash" ./cmd/split
if [ "$rc" -eq 1 ]; then pass 'two different texts for one path exit 1'; else fail 'two different texts for one path exit 1' "rc=$rc: $out"; fi
case "$out" in
  *'two texts for example.com/nested/port/LICENSE: '*'/nested/port/LICENSE and '*'/split/LICENSE'*) pass 'the refusal names the path and both texts' ;;
  *) fail 'the refusal names the path and both texts' "$out" ;;
esac
if cmp -s "$root/nested/port/LICENSE" "$root/out-clash/example.com/nested/port/LICENSE"; then
  pass 'the first text is not replaced'
else
  fail 'the first text is not replaced' 'bytes differ'
fi
rm -rf "$app/cmd/split"

# --- --src walks another module directory, --out stays relative to the caller ---------
(cd "$root" && sh "$SUBJECT" --src "$app" --name app --out out-src ./... >/dev/null 2>&1)
rc=$?
if [ "$rc" -eq 0 ]; then pass '--src runs against the named module directory'; else fail '--src runs against the named module directory' "rc=$rc"; fi
expect_file '--src output lands under the caller-relative --out' "$root/out-src/app/LICENSE"

# --- usage -------------------------------------------------------------------------
out=$(cd "$app" && sh "$SUBJECT" --out "$root/out-usage" 2>&1)
rc=$?
if [ "$rc" -eq 2 ]; then pass 'a missing --name exits 2'; else fail 'a missing --name exits 2' "rc=$rc: $out"; fi
out=$(cd "$app" && sh "$SUBJECT" --name 'nested/app' --out "$root/out-usage" 2>&1)
rc=$?
if [ "$rc" -eq 2 ]; then pass 'a --name with a slash exits 2'; else fail 'a --name with a slash exits 2' "rc=$rc: $out"; fi
expect_absent 'a refused --name writes nothing' "$root/out-usage"
out=$(cd "$app" && sh "$SUBJECT" --name go --out "$root/out-usage" 2>&1)
rc=$?
if [ "$rc" -eq 2 ]; then pass 'a --name of go exits 2'; else fail 'a --name of go exits 2' "rc=$rc: $out"; fi
out=$(cd "$app" && sh "$SUBJECT" --name app --bogus 2>&1)
rc=$?
if [ "$rc" -eq 2 ]; then pass 'an unknown option exits 2'; else fail 'an unknown option exits 2' "rc=$rc: $out"; fi

if [ "$failures" -eq 0 ]; then
  printf '\nall collect-licenses checks passed\n'
  exit 0
fi
printf '\n%s failure(s)\n' "$failures"
exit 1
