#!/usr/bin/env bash
# Regression probe for the shell semantics release.yaml and ci.yaml embed
# inline: nested-Go-module lanes (release.yaml detect and go-nested, ci.yaml's
# nested validation discovery), ci.yaml's web-frontend probe, its go-os
# runner detection and its pull-request module scoping. A snippet not
# extracted below is MIRRORED, so editing either side updates the other in
# the same change. Runs in the ci repo's `scripts` CI job (opt-in by file
# presence).
set -euo pipefail

# Hermetic git, same rationale as test-cliff-bump-semantics.sh: a global
# `tag.gpgsign true` (or any other workstation config) must not reach the
# throwaway repos this probe builds.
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

WORK="$(mktemp -d /tmp/lane-semantics.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

# ── The mirrored snippets ────────────────────────────────────────────────────

# release.yaml detect/gomodules: RELEASE-lane discovery (full eligibility).
discover_release() { # run in a repo; prints JSON array or fails
  local LANES="[]" f d modpath a b mods
  mods=$(bash "$ROOT/scripts/go-modules.sh" list HEAD 2>/dev/null) || {
    echo "LIST_FAILED"
    return 0
  }
  while IFS= read -r d; do
    [ -z "$d" ] && continue
    f="$d/go.mod"
    case "$d" in
      *[!A-Za-z0-9._/-]*)
        echo "CHARSET_ERROR"
        return 0
        ;;
    esac
    case "/$d/" in
      */internal/*) continue ;;
    esac
    modpath=$(awk '$1=="module"{print $2; exit}' "$f")
    case "${modpath%%/*}" in
      *.*) : ;;
      *) continue ;;
    esac
    if [ -z "$(git ls-files -- "$d/*.go" | head -1)" ]; then
      continue
    fi
    LANES=$(echo "$LANES" | jq -c --arg v "$d" '. + [$v]')
  done <<<"$mods"
  while IFS= read -r a; do
    [ -z "$a" ] && continue
    while IFS= read -r b; do
      [ -z "$b" ] && continue
      if [ "$a" != "$b" ] && [ "${b#"$a"/}" != "$b" ]; then
        echo "OVERLAP_ERROR"
        return 0
      fi
    done < <(echo "$LANES" | jq -r '.[]')
  done < <(echo "$LANES" | jq -r '.[]')
  echo "$LANES"
}

# ci.yaml detect's nested validation dirs, by go-modules.sh validated, which it
# runs at the head and at a pull request's base: a JSON array, or rc=<status>.
validated() { # [rev] run in a repo
  local out rc=0
  out=$(bash "$ROOT/scripts/go-modules.sh" validated "${1:-HEAD}" 2>/dev/null) || rc=$?
  if [ "$rc" -ne 0 ]; then
    printf 'rc=%s' "$rc"
  else
    jq -cR '[., inputs | select(. != "")]' <<<"$out"
  fi
}

# release.yaml detect/changes, ci.yaml's web-frontend probe loop and its go-os
# block are EXTRACTED and executed: the classification reads git tags and diffs
# a mirror could only fake, and a mirrored folder list or file rule would pass
# after ci.yaml's changed.
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RELEASE_YAML="$ROOT/.github/workflows/release.yaml"
CI_YAML="$ROOT/.github/workflows/ci.yaml"
python3 - "$RELEASE_YAML" "$CI_YAML" "$WORK" <<'PY'
import sys, textwrap, yaml

release, ci, out = sys.argv[1], sys.argv[2], sys.argv[3]
jobs = yaml.safe_load(open(release))["jobs"]
step = next(s for s in jobs["detect"]["steps"] if s.get("name") == "Detect changed paths")
open(f"{out}/changes.sh", "w").write(step["run"])

jobs = yaml.safe_load(open(ci))["jobs"]
lines = next(s for s in jobs["detect"]["steps"] if s.get("name") == "Detect repo surfaces")["run"].splitlines()
start = next(i for i, l in enumerate(lines) if l.strip().startswith("# Probe known nested web-frontend locations"))
end = next(i for i in range(start, len(lines)) if lines[i].strip() == "done")
open(f"{out}/web-probe.sh", "w").write(textwrap.dedent("\n".join(lines[start : end + 1])) + "\n")

start = next(i for i, l in enumerate(lines) if l.strip().startswith("# A module gets a darwin or windows leg only for an OS its .go-os file"))
end = next(i for i in range(start, len(lines)) if lines[i].strip() == 'done <<< "$mod_dirs"')
open(f"{out}/go-os.sh", "w").write(textwrap.dedent("\n".join(lines[start : end + 1])) + "\n")

start = next(i for i, l in enumerate(lines) if l.strip().startswith("# A module requiring a sibling by version"))
end = next(i for i in range(start, len(lines)) if lines[i].strip() == 'done <<< "$mod_dirs"')
open(f"{out}/go-work.sh", "w").write(textwrap.dedent("\n".join(lines[start : end + 1])) + "\n")

start = next(i for i, l in enumerate(lines) if l.strip().startswith("# On a pull request in a repository of modules"))
indent = lines[start][: len(lines[start]) - len(lines[start].lstrip())]
end = next(i for i in range(start + 1, len(lines)) if lines[i] == indent + "fi")
open(f"{out}/module-scope.sh", "w").write(textwrap.dedent("\n".join(lines[start : end + 1])) + "\n")
PY
classify() { # <channel> <anchor> <head> -> root=<bool> lanes=<json>; env SUBPACKAGES_JSON GO_LANES_JSON; run in a repo
  : >"$WORK/out"
  : >"$WORK/summary"
  CI_TOOLS="$ROOT/scripts" CHANNEL="$1" BEFORE="$2" ANCHOR_SHA="$2" HEAD="$3" REPO_TYPE=go \
    GITHUB_OUTPUT="$WORK/out" GITHUB_STEP_SUMMARY="$WORK/summary" \
    bash "$WORK/changes.sh" >"$WORK/changes.log" 2>&1 || echo "EXIT=$?"
  echo "root=$(sed -n 's/^root_changed=//p' "$WORK/out") lanes=$(sed -n 's/^go_modules_to_release=//p' "$WORK/out")"
}

# go-nested, go and ts: module-path verification. The three release.yaml steps source
# scripts/go-module-path.sh, so this probe runs that file rather than a copy of it.
# shellcheck source=SCRIPTDIR/go-module-path.sh
. "$ROOT/scripts/go-module-path.sh"
verify_modfile() { # DIR VERSION <go.mod text> GITHUB_REPOSITORY -> ok|err; the annotations land in $WORK/modpath.log
  local dir="$1" version="$2" text="$3" repo="$4" root="$WORK/modpath" file ver rc=0
  rm -rf "$root"
  file=go.mod
  [ -z "$dir" ] || file="${dir}/go.mod"
  mkdir -p "$(dirname -- "$root/$file")"
  printf '%s' "$text" >"$root/$file"
  ver="${version#"${dir}"/}"
  ver="${ver#v}"
  (
    cd "$root" || exit 2
    verify_module_path "$file" "github.com/${repo}${dir:+/$dir}" "$version" "${ver%%.*}"
  ) >"$WORK/modpath.log" 2>&1 || rc=$?
  [ "$rc" -eq 0 ] && echo ok || echo err
}
verify_modpath() { # DIR VERSION modpath GITHUB_REPOSITORY -> ok|err
  verify_modfile "$1" "$2" "$(printf 'module %s\n\ngo 1.27\n' "$3")" "$4"
}
read_modpath() { # <go.mod text> -> "ok <module path>" | "err <refusal code>"
  local out
  printf '%s' "$1" >"$WORK/modpath.in"
  if out="$(go_module_path <"$WORK/modpath.in")"; then
    printf 'ok %s\n' "$out"
  else
    printf 'err %s\n' "${out%%$'\t'*}"
  fi
}
modpath_log_has() { # needle -> yes|no
  case "$(cat "$WORK/modpath.log")" in
    *"$1"*) echo yes ;;
    *) echo no ;;
  esac
}

# go-nested / detect-lanes: version-string guards.
lane_guard() {
  case "$1" in
    "$2"/v[0-9]*) echo ok ;;
    *) echo refuse ;;
  esac
}
root_guard() {
  case "$1" in
    v[0-9]*) echo ok ;;
    *) echo refuse ;;
  esac
}

# go-nested: regex escaping for --tag-pattern.
esc() { printf '%s' "$1" | sed -e 's/[][\.|(){}?+*^$]/\\&/g'; }

# ── Discovery states ─────────────────────────────────────────────────────────
mkrepo() { # name -> $R
  R="$WORK/$1"
  mkdir -p "$R"
  git -C "$R" init -q -b main
  git -C "$R" config user.email probe@ci.local
  git -C "$R" config user.name probe
  git -C "$R" config commit.gpgsign false
}
put() { # path content...
  mkdir -p "$R/$(dirname -- "$1")"
  printf '%s\n' "${@:2}" >"$R/$1"
}

mkrepo full
put go.mod "module github.com/cplieger/repo" "go 1.26.5"
put src/main.go "package main"
put yamlenv/go.mod "module github.com/cplieger/repo/yamlenv" "go 1.26.5"
put yamlenv/y.go "package yamlenv"
put web/go.mod "module web-ignore" "go 1.26.5" # sentinel: dotless, no .go
put tools/gen/go.mod "module github.com/cplieger/repo/tools/gen" "go 1.26.5"
put tools/gen/main.go "package main"
put internal/mod/go.mod "module github.com/cplieger/repo/internal/mod" "go 1.26.5"
put internal/mod/m.go "package mod"
put empty/go.mod "module github.com/cplieger/repo/empty" "go 1.26.5" # no .go files
put node_modules/flatted/go.mod "module github.com/vendored/flatted" "go 1.0"
put node_modules/flatted/f.go "package flatted"
git -C "$R" add -A
git -C "$R" commit -qm init
chk "L-A1 release discovery: lanes only (sentinel, internal, empty, vendored excluded)" \
  "$(cd "$R" && discover_release)" '["tools/gen","yamlenv"]'
chk "L-A2 ci discovery: adds internal/ (has code), still skips sentinel/empty/vendored" \
  "$(cd "$R" && validated)" '["internal/mod","tools/gen","yamlenv"]'
boundaries() { # <repo type> -> go-modules.sh's boundaries for the release lanes, space-separated; run in a repo
  GO_LANES_JSON="$(discover_release)" REPO_TYPE="$1" bash "$ROOT/scripts/go-modules.sh" boundaries HEAD | tr '\n' ' '
}
chk "L-A10 a go root's module owners: every dir holding a go.mod, as its zip leaves each out" \
  "$(cd "$R" && boundaries go)" 'empty internal/mod node_modules/flatted tools/gen web yamlenv '
chk "L-A10 a docker root's: its lanes alone, the image built from the rest of the tree" \
  "$(cd "$R" && boundaries docker)" 'tools/gen yamlenv '

mkrepo single
put go.mod "module github.com/cplieger/single" "go 1.26.5"
put main.go "package main"
git -C "$R" add -A
git -C "$R" commit -qm init
chk "L-A3 single-module repo: no lanes (release)" "$(cd "$R" && discover_release)" "[]"
chk "L-A4 single-module repo: no nested validation (ci)" "$(cd "$R" && validated)" "[]"

mkrepo overlap
put go.mod "module github.com/cplieger/overlap" "go 1.26.5"
put a/go.mod "module github.com/cplieger/overlap/a" "go 1.26.5"
put a/a.go "package a"
put a/b/go.mod "module github.com/cplieger/overlap/a/b" "go 1.26.5"
put a/b/b.go "package b"
git -C "$R" add -A
git -C "$R" commit -qm init
chk "L-A5 overlapping lanes rejected (release)" "$(cd "$R" && discover_release)" "OVERLAP_ERROR"
chk "L-A6 overlapping modules both validated (ci; sorted)" "$(cd "$R" && validated)" '["a","a/b"]'

mkrepo untracked
put go.mod "module github.com/cplieger/u" "go 1.26.5"
put m.go "package main"
git -C "$R" add -A
git -C "$R" commit -qm init
put scratch/go.mod "module github.com/cplieger/u/scratch" "go 1.26.5"
put scratch/s.go "package scratch"
chk "L-A7 untracked go.mod is not a lane" "$(cd "$R" && discover_release)" "[]"

mkrepo dash
put go.mod "module github.com/cplieger/dash" "go 1.26.5"
put m.go "package main"
put -h/go.mod "module github.com/cplieger/dash/-h" "go 1.26.5"
put -h/h.go "package h"
git -C "$R" add -A
git -C "$R" commit -qm init
chk "L-A8 a module dir starting with a dash is a lane, not an option (release)" \
  "$(cd "$R" && discover_release)" '["-h"]'
chk "L-A9 a module dir starting with a dash is validated (ci)" "$(cd "$R" && validated)" '["-h"]'

mkrepo names
put go.mod "module github.com/cplieger/names" "go 1.26.5"
put lib/go.mod "module github.com/cplieger/names/lib" "go 1.26.5"
put lib/café.go "package lib"
put deep/go.mod "module github.com/cplieger/names/deep" "go 1.26.5"
put deep/cmd/x/main.go "package main"
put outer/go.mod "module github.com/cplieger/names/outer" "go 1.26.5"
put outer/inner/go.mod "module github.com/cplieger/names/outer/inner" "go 1.26.5"
put outer/inner/i.go "package inner"
for x in vendor/v static/s dist/d lib/vendor/w; do
  put "$x/go.mod" "module example.com/$x" "go 1.26.5"
  put "$x/x.go" "package x"
done
put testdata/café/go.mod "module fixture" "go 1.26.5"
put testdata/café/f.go "package fixture"
put node_modules/é/go.mod "module vendored" "go 1.0"
put node_modules/é/v.go "package v"
git -C "$R" add -A
git -C "$R" commit -qm init
chk "L-A11 a module whose only Go file has a non-ASCII name or sits deeper is validated, a fixture is not" \
  "$(cd "$R" && validated)" '["deep","lib","outer","outer/inner"]'
chk "L-A11 and a revision git cannot read fails" "$(cd "$R" && validated nope)" 'rc=2'
n=0
for bad in 'a b' 'a\b' 'a"b' $'a\nb' 'café' $'b\xffd'; do
  n=$((n + 1))
  mkrepo "charset$n"
  put "$bad/go.mod" "module github.com/cplieger/charset/x" "go 1.26.5"
  put "$bad/x.go" "package x"
  git -C "$R" add -A
  git -C "$R" commit -qm init
  chk "L-A12 a module dir '${bad//$'\n'/\\n}' outside [A-Za-z0-9._/-] fails ci's discovery" \
    "$(cd "$R" && validated)" 'rc=2'
  if [ "$bad" = $'a\nb' ]; then
    chk "L-A12 and the release's, whose list cannot print it" "$(cd "$R" && discover_release)" 'LIST_FAILED'
  else
    chk "L-A12 and the release's" "$(cd "$R" && discover_release)" 'CHARSET_ERROR'
  fi
done
git -C "$R" rm -q --cached "$bad/x.go"
git -C "$R" commit -qm 'a sentinel'
chk "L-A12 and a sentinel so named fails ci's discovery too" "$(cd "$R" && validated)" 'rc=2'

# ── Web-frontend probe states ────────────────────────────────────────────────
web_probe() {
  local web_dir="" run_web=false d
  cd "$1" || exit 1
  # shellcheck source=/dev/null
  . "$WORK/web-probe.sh"
  echo "web_dir=$web_dir run_web=$run_web"
}
mkweb() {
  W="$WORK/web-$1"
  local p
  for p in "${@:2}"; do
    mkdir -p "$W/$(dirname "$p")"
    echo '{}' >"$W/$p"
  done
}
mkweb client internal/webui/static-src/package.json
chk "L-W1 internal/webui/static-src/package.json is the web frontend" \
  "$(web_probe "$W")" "web_dir=internal/webui/static-src run_web=true"
mkweb both internal/webui/static-src/package.json static-src/package.json
chk "L-W2 static-src is probed first" "$(web_probe "$W")" "web_dir=static-src run_web=true"
mkweb jsr internal/webui/static-src/jsr.json
chk "L-W4 a jsr.json alone marks the frontend" \
  "$(web_probe "$W")" "web_dir=internal/webui/static-src run_web=true"
mkweb bare internal/webui/static-src/app.ts
chk "L-W3 a folder with neither package.json nor jsr.json is no frontend" \
  "$(web_probe "$W")" "web_dir= run_web=false"

# ── go-os leg declarations ───────────────────────────────────────────────────
# A module gets a darwin or windows leg only for an OS its tracked .go-os file
# declares. mod_dirs is ci.yaml detect's: go-modules.sh validated plus the
# root go.mod. The block runs in a fresh bash with the
# runner's options (bash -e, no pipefail) and locale (C.UTF-8), because a
# command substitution here would run it with errexit off.
cat >"$WORK/go-os-run.sh" <<'SH'
mod_dirs=$1
go_os_matrix="[]"
# shellcheck source=/dev/null
. "$CI_TOOLS/gha-log.sh" # as the detect step does before the block
# shellcheck source=/dev/null
. "$CI_TOOLS/go-opt-in-files.sh"
# shellcheck source=/dev/null
. "$2"
if [ "${3:-}" = json ]; then
  printf '%s\n' "$go_os_matrix"
else
  jq -r 'sort_by([.dir, .runner]) | map("\(.dir)=\(.runner):\(.goos)") | join(" ")' <<<"$go_os_matrix"
fi
SH
os_run() { # [json] -> the go-os block's output for the repo at $R; its exit status is the block's
  local mod_dirs
  mod_dirs=$(cd "$R" && bash "$ROOT/scripts/go-modules.sh" validated HEAD) || return 2
  if [ -f "$R/go.mod" ]; then mod_dirs=$(printf '.\n%s' "$mod_dirs"); fi
  # STUB names a dir of failing tools put first on the block's PATH.
  (cd "$R" && PATH="${STUB:+$STUB:}$PATH" LC_ALL=C.UTF-8 CI_TOOLS="$ROOT/scripts" \
    bash -e "$WORK/go-os-run.sh" "$mod_dirs" "$WORK/go-os.sh" "${1:-}")
}
os_rows() { # sets rows to <dir>=<runner>:<goos>... for the repo at $R
  rows=$(os_run) || fail "ci.yaml's go-os block failed in $R"
}
commit_all() {
  git -C "$R" add -A
  git -C "$R" commit -qm init
}
gomods() { # <dir>...: a module with one Go file in each dir
  local d
  for d in "$@"; do
    put "$d/go.mod" "module github.com/cplieger/goos/$d" "go 1.26.5"
    put "$d/x.go" "package x"
  done
}

mkrepo goos-none
put go.mod "module github.com/cplieger/goos" "go 1.26.5"
put main.go "package main"
put main_windows.go "//go:build windows" "" "package main"
gomods mac
put mac/m_darwin.go "package mac"
commit_all
os_rows
chk "L-O1 no .go-os: no leg, whatever the module's files build for" "$rows" ""

mkrepo goos-declared
put go.mod "module github.com/cplieger/goos" "go 1.26.5"
put main.go "package main"
put .go-os "windows,darwin"
gomods win mac linux nested nested/deep
put win/.go-os "windows"
put mac/.go-os "darwin"
put nested/deep/.go-os "windows"
commit_all
os_rows
chk "L-O2 each declared OS gets its leg and only those, a nested module's file staying its own" "$rows" \
  ".=macos-latest:darwin,windows .=windows-latest:darwin,windows mac=macos-latest:darwin nested/deep=windows-latest:windows win=windows-latest:windows"

mkrepo goos-spacing
gomods lead crlf blank
printf '  darwin \t\n' >"$R/lead/.go-os"
printf 'darwin,windows\r\n' >"$R/crlf/.go-os"
printf '\n\nwindows\n\n' >"$R/blank/.go-os"
commit_all
os_rows
chk "L-O3 blank lines, the line's outer whitespace and a CRLF ending are ignored" "$rows" \
  "blank=windows-latest:windows crlf=macos-latest:darwin,windows crlf=windows-latest:darwin,windows lead=macos-latest:darwin"

mkrepo goos-elsewhere
gomods mod late
put mod/sub/.go-os "windows"
put hack/.go-os "darwin"
put mod/testdata/m/go.mod "module github.com/cplieger/goos/fixture" "go 1.26.5"
put mod/testdata/m/x.go "package m"
put mod/testdata/m/.go-os "linux"
commit_all
put late/.go-os "windows"
os_rows
chk "L-O4 a .go-os below a module, under no module, in a pruned module or untracked gains no leg" "$rows" ""

os_fail() { # <label> <.go-os bytes, printf format> -> checks the block fails naming the file and echoing none of it
  local out rc=0
  mkrepo "goos-bad-$PASS"
  gomods mod
  # shellcheck disable=SC2059 # the fixture bytes are the format
  printf "$2" >"$R/mod/.go-os"
  commit_all
  out=$(os_run 2>&1) || rc=$?
  chk "$1 fails detect" "$rc" "1"
  chk "$1 names the file" "$out" \
    "::error file=mod/.go-os::mod/.go-os must hold one line of comma-separated GOOS names, each darwin or windows and none twice, such as windows or darwin,windows"
}
os_fail "L-O5 an empty file" ''
os_fail "L-O5 a file of blank lines" '\n \t\n'
os_fail "L-O5 linux, the default" 'linux\n'
os_fail "L-O5 an OS with no leg" 'freebsd\n'
os_fail "L-O5 a capitalised name" 'Windows\n'
os_fail "L-O5 a space-separated list" 'darwin windows\n'
os_fail "L-O5 a trailing comma" 'windows,\n'
os_fail "L-O5 an empty name" 'darwin,,windows\n'
os_fail "L-O5 a space inside the list" 'darwin, windows\n'
os_fail "L-O5 two lines" 'darwin\nwindows\n'
os_fail "L-O6 a duplicate" 'windows,darwin,windows\n'
os_fail "L-O6 a workflow command, never echoed" '::warning::injected\n'
os_fail "L-O6 a line that is not UTF-8 after a valid one" 'windows\n\377\376\n'
os_fail "L-O6 a NUL byte" 'windows\000\n'
os_fail "L-O6 a control byte" 'windows\033\n'

mkrepo goos-symlink
gomods mod
put goos.txt "windows"
ln -s ../goos.txt "$R/mod/.go-os"
commit_all
rc=0
out=$(os_run 2>&1) || rc=$?
chk "L-O7 a symlinked .go-os fails detect" "$rc" "1"
chk "L-O7 and names the file" "$out" "::error file=mod/.go-os::mod/.go-os must be a regular file, not a symlink"

mkrepo goos-exec
gomods mod
put mod/.go-os "darwin"
chmod +x "$R/mod/.go-os"
commit_all
os_rows
chk "L-O7 an executable .go-os is still a regular file" "$rows" "mod=macos-latest:darwin"

# A tool that fails while an opt-in file is read or split refuses the file.
for t in sort awk grep; do
  mkdir -p "$WORK/$t-fails"
  printf '#!/bin/sh\nexit 2\n' >"$WORK/$t-fails/$t"
  chmod +x "$WORK/$t-fails/$t"
done
mkdir -p "$WORK/show-fails"
printf '#!/bin/sh\ncase " $* " in *" show "*) exit 128 ;; esac\nexec %s "$@"\n' "$(command -v git)" >"$WORK/show-fails/git"
chmod +x "$WORK/show-fails/git"
mkdir -p "$WORK/ls-files-fails"
printf '#!/bin/sh\ncase " $* " in *" ls-files -s "*) exit 128 ;; esac\nexec %s "$@"\n' "$(command -v git)" >"$WORK/ls-files-fails/git"
chmod +x "$WORK/ls-files-fails/git"
os_tool_fail() { # <label> <failing tools dir> <annotation> -> the block fails naming the file
  local out rc=0
  mkrepo "goos-tool-$PASS"
  gomods mod
  put mod/.go-os "darwin,windows"
  commit_all
  out=$(STUB=$2 os_run 2>&1) || rc=$?
  chk "$1 fails detect" "$rc" "1"
  chk "$1 names the file" "$out" "$3"
}
OS_BAD='::error file=mod/.go-os::mod/.go-os must hold one line of comma-separated GOOS names, each darwin or windows and none twice, such as windows or darwin,windows'
os_tool_fail "L-O8 a failing sort" "$WORK/sort-fails" "$OS_BAD"
os_tool_fail "L-O8 a failing grep" "$WORK/grep-fails" "$OS_BAD"
os_tool_fail "L-O8 a failing awk" "$WORK/awk-fails" '::error file=mod/.go-os::mod/.go-os could not be read from the index'
os_tool_fail "L-O8 a failing git show" "$WORK/show-fails" '::error file=mod/.go-os::mod/.go-os could not be read from the index'
os_tool_fail "L-O8 a failing git ls-files" "$WORK/ls-files-fails" '::error file=mod/.go-os::mod/.go-os could not be read from the index'
tags_rule() { # [failing tools dir] -> <status>|<stdout> of go_test_tags over a valid .go-test-tags
  local d out rc=0
  d=$(mktemp -d "$WORK/tags.XXXXXX")
  printf 'integration\n' >"$d/.go-test-tags"
  # shellcheck disable=SC2016 # the script expands its own arguments
  out=$(cd "$d" && PATH="${1:+$1:}$PATH" bash -c '. "$1"; go_test_tags .' _ "$ROOT/scripts/go-opt-in-files.sh") || rc=$?
  printf '%s|%s' "$rc" "$out"
}
TAGS_BAD="1|.go-test-tags must hold one line of comma-separated Go build tags (letters, digits, '_' and '.'), such as integration"
chk "L-O9 a .go-test-tags reads its tags" "$(tags_rule)" '0|integration'
chk "L-O9 and a failing awk refuses it" "$(tags_rule "$WORK/awk-fails")" "$TAGS_BAD"
chk "L-O9 and a failing grep refuses it" "$(tags_rule "$WORK/grep-fails")" "$TAGS_BAD"

# ── Classification states ────────────────────────────────────────────────────
# No lane carries a tag yet. On stable every lane is judged on the root range:
# its first release is owed by whatever that range shows under it. On dev a lane
# with no tag is owed its first release by every run (L-B9).
commit() { # <message> <path>... -> sha; touches each path with a fresh line
  local p
  for p in "${@:2}"; do
    mkdir -p "$R/$(dirname "$p")"
    echo "$1" >>"$R/$p"
  done
  git -C "$R" add -A
  git -C "$R" commit -qm "$1"
  git -C "$R" rev-parse HEAD
}
mkrepo classify
put go.mod "module github.com/cplieger/envx" "go 1.26.5"
put yamlenv/go.mod "module github.com/cplieger/envx/yamlenv" "go 1.26.5"
put tools/gen/go.mod "module github.com/cplieger/envx/tools/gen" "go 1.26.5"
put yamlenv/internal/gen/go.mod "module github.com/cplieger/envx/yamlenv/internal/gen" "go 1.26.5"
put internal/gen/go.mod "module github.com/cplieger/envx/internal/gen" "go 1.26.5"
put web/jsr.json '{"name":"@o/web","version":"1.0.0"}'
export SUBPACKAGES_JSON='["web"]'
export GO_LANES_JSON='["yamlenv","tools/gen"]'
K0=$(commit "feat: initial" envx.go yamlenv/yamlenv.go tools/gen/x.go web/index.ts yamlenv2/file.go \
  yamlenv/internal/gen/g.go internal/gen/g.go)
git -C "$R" tag v1.0.0 "$K0"
K1=$(commit "fix: lane" yamlenv/yamlenv.go)
K2=$(commit "fix: root" envx.go)
K3=$(commit "fix: mixed" envx.go yamlenv/go.mod tools/gen/x.go)
K4=$(commit "fix: web" web/index.ts)
K5=$(commit "fix: root sibling" yamlenv2/file.go)
K6=$(commit "docs: readme" README.md)
K7=$(commit "chore(deps): a lane's nested module" yamlenv/internal/gen/go.mod yamlenv/internal/gen/g.go)
K8=$(commit "chore(deps): the root's nested module" internal/gen/go.mod internal/gen/g.go)
cd "$R" || exit 1
chk "L-B1 lane-only change" "$(classify stable "$K0" "$K1")" 'root=false lanes=["yamlenv"]'
chk "L-B2 root-only change" "$(classify stable "$K1" "$K2")" 'root=true lanes=[]'
chk "L-B3 mixed change" "$(classify stable "$K2" "$K3")" 'root=true lanes=["yamlenv","tools/gen"]'
chk "L-B4 subpackage change is neither root nor lane" "$(classify stable "$K3" "$K4")" 'root=false lanes=[]'
chk "L-B5 lane prefix is dir-anchored (yamlenv2/ is root)" "$(classify stable "$K4" "$K5")" 'root=true lanes=[]'
chk "L-B6 empty significant set" "$(classify stable "$K5" "$K6")" 'root=false lanes=[]'
chk "L-B7 a nested module inside a lane is neither the lane nor the root" "$(classify stable "$K6" "$K7")" 'root=false lanes=[]'
chk "L-B8 a nested module outside every lane is not a go root's" "$(classify stable "$K7" "$K8")" 'root=false lanes=[]'
chk "L-B9 on dev a lane with no tag is owed by every run" "$(classify dev "$K5" "$K6")" 'root=false lanes=["yamlenv","tools/gen"]'
cd "$WORK" || exit 1

# ── Lane anchor states ───────────────────────────────────────────────────────
# A lane with a tag on this channel is measured from that tag, not from the
# root anchor, which ignores lane tags and so still predates a lane-only
# release. compute.sh's nearest_tag is extracted and run on the same fixture,
# so the lane job's anchor and detect's cannot disagree.
awk '/^nearest_tag\(\) \{/,/^}/' "$ROOT/actions/git-cliff-version/compute.sh" >"$WORK/nearest_tag.sh"
lane_anchor_of_compute() { # <channel> <lane> -> compute.sh's anchor_sha for the lane at HEAD; run in a repo
  local esc pattern dev_pattern tag
  # shellcheck disable=SC2034 # read by the sourced nearest_tag
  local UNPROVEN=""
  esc=$(printf '%s' "$2" | sed -e 's/[][\.|(){}?+*^$]/\\&/g')
  pattern="^${esc}/v[0-9]+\\.[0-9]+\\.[0-9]+\$"
  dev_pattern="${pattern%\$}-dev\\.[0-9]+\$"
  # The function body extracted above, not a script of its own; compute.sh
  # defaults UNPROVEN (the root's unproven claims) to empty, so a lane has none.
  # shellcheck source=/dev/null
  . "$WORK/nearest_tag.sh"
  if [ "$1" = dev ]; then
    tag=$(nearest_tag "${pattern}|${dev_pattern}")
  else
    tag=$(nearest_tag "$pattern")
  fi
  [ -n "$tag" ] && git rev-list -n1 "$tag"
}
detect_lane_anchor() { # <lane> -> the anchor detect's notice line names for the lane
  sed -n "s/^::notice::lane $1: deriving changed paths from \([0-9a-f]*\)\.\.HEAD.*/\1/p" "$WORK/changes.log"
}
mkrepo anchored
put go.mod "module github.com/cplieger/envx" "go 1.26.5"
put yamlenv/go.mod "module github.com/cplieger/envx/yamlenv" "go 1.26.5"
export SUBPACKAGES_JSON='[]'
export GO_LANES_JSON='["yamlenv"]'
G_A=$(commit "feat: initial" main.go yamlenv/y.go README.md)
git -C "$R" tag v1.0.0 "$G_A"
git -C "$R" tag yamlenv/v1.0.0 "$G_A"
G_B=$(commit "feat(yamlenv): lane change" yamlenv/y.go)
cd "$R" || exit 1
chk "L-G1 the lane change since its own tag is owed on dev" "$(classify dev "$G_A" "$G_B")" 'root=false lanes=["yamlenv"]'
git tag yamlenv/v1.1.0-dev.1 "$G_B"
G_C=$(commit "docs: readme only" README.md)
chk "L-G2 a later docs-only commit does not republish the tagged lane" "$(classify dev "$G_A" "$G_C")" 'root=false lanes=[]'
chk "L-G2 detect measured the lane from its own dev tag" "$(detect_lane_anchor yamlenv)" "$G_B"
chk "L-G2 compute.sh's lane anchor is the same commit" "$(lane_anchor_of_compute dev yamlenv)" "$G_B"
G_D=$(commit "fix: root only" main.go)
chk "L-G3 a root-only commit above the lane tag releases the root alone" "$(classify dev "$G_A" "$G_D")" 'root=true lanes=[]'
G_E=$(commit "fix(yamlenv): second lane change" yamlenv/y.go)
chk "L-G4 a new lane change since the lane tag is owed again" "$(classify dev "$G_A" "$G_E")" 'root=true lanes=["yamlenv"]'
chk "L-G5 on stable the dev tag is no anchor: the lane is owed since yamlenv/v1.0.0" "$(classify stable "$G_A" "$G_C")" 'root=false lanes=["yamlenv"]'
chk "L-G5 compute.sh agrees on the stable anchor" "$(lane_anchor_of_compute stable yamlenv)" "$G_A"
git tag yamlenv/v1.1.0-dev.2 "$G_E"
G_F=$(commit "docs(yamlenv): lane readme" yamlenv/README.md)
chk "L-G6 an excluded path under the lane is not a lane change" "$(classify dev "$G_A" "$G_F")" 'root=true lanes=[]'
git tag yamlenv/v1.1.0 "$G_F"
chk "L-G7 on stable a lane tag at this commit is emitted for the Release repair" "$(classify stable "$G_A" "$G_F")" 'root=true lanes=["yamlenv"]'
chk "L-G7 on dev a lane tag at this commit has nothing to do" "$(classify dev "$G_A" "$G_F")" 'root=true lanes=[]'
cd "$WORK" || exit 1

# ── Module-path verification states ──────────────────────────────────────────
chk "L-C1 v1 exact path ok" "$(verify_modpath yamlenv yamlenv/v1.2.3 github.com/cplieger/envx/yamlenv cplieger/envx)" "ok"
chk "L-C2 v2 without /v2 rejected" "$(verify_modpath yamlenv yamlenv/v2.0.0 github.com/cplieger/envx/yamlenv cplieger/envx)" "err"
chk "L-C2 the refusal is the rule's one sentence, under the code a consumer keys on" \
  "$(modpath_log_has "[module-path.major-outside] yamlenv/go.mod module path 'github.com/cplieger/envx/yamlenv' must end in /v2 to release yamlenv/v2.0.0 (Go semantic import versioning). Add the /v2 suffix to the module directive and rewrite internal imports")" "yes"
chk "L-C3 v2 with /v2 ok" "$(verify_modpath yamlenv yamlenv/v2.0.0 github.com/cplieger/envx/yamlenv/v2 cplieger/envx)" "ok"
chk "L-C4 copy-pasted module path rejected" "$(verify_modpath yamlenv yamlenv/v1.0.0 github.com/cplieger/envx cplieger/envx)" "err"
chk "L-C4 and a path naming another module carries the other class's code" \
  "$(modpath_log_has "[module-path.mismatch] yamlenv/go.mod module path 'github.com/cplieger/envx' must be 'github.com/cplieger/envx/yamlenv' to release yamlenv/v1.0.0")" "yes"
chk "L-C5 deep lane path ok" "$(verify_modpath tools/gen tools/gen/v1.0.0 github.com/cplieger/x/tools/gen cplieger/x)" "ok"
# A factored block is one of the forms a path is read out of, so a parser taking its `(` as the
# path would refuse a correct module and quote `(` at its author.
chk "L-C6 a factored module block declares the path on its own line" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (\n\t"github.com/cplieger/envx/yamlenv/v2"\n)\n\ngo 1.27\n')" cplieger/envx)" "ok"
chk "L-C7 a go.mod with no module directive is refused, not read as an empty path" \
  "$(verify_modfile yamlenv yamlenv/v1.0.0 "$(printf 'go 1.27\n')" cplieger/envx)" "err"
chk "L-C7 and the refusal names the file, the version it stops and the line to add" \
  "$(modpath_log_has "[manifest.no-directive] yamlenv/go.mod cannot release yamlenv/v1.0.0: it carries no module directive. Add a 'module <path>' line naming the import path of this module, then re-release.")" "yes"
# Each shape below is outside the forms a path is read out of, so no release can be numbered
# against it. Each carries its own code and its own sentence, because the edit differs: the author
# of a file with no directive at all has nothing in common with the author of a quoted path.
chk "L-C10 the paren of a block on its own line is no path, so the module line declares none" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module\n(\n\t"github.com/cplieger/envx/yamlenv/v2"\n)\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C10 and the refusal names the newline before the paren, which is this author's mistake" \
  "$(modpath_log_has "[manifest.block-opened-below] yamlenv/go.mod cannot release yamlenv/v2.0.0: it writes a bare 'module' directive and opens its factored block on the line below. A factored block ends its module line with the '(': write 'module (' and keep the path on its own line inside the block, then re-release.")" "yes"
chk "L-C11 a parenthesised one-line path declares none either" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (github.com/cplieger/envx/yamlenv/v2)\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C11 and that refusal names the parentheses and both ways to write the path" \
  "$(modpath_log_has "[manifest.path-parenthesised] yamlenv/go.mod cannot release yamlenv/v2.0.0: it wraps its module path in parentheses on the module line, as 'module (github.com/cplieger/envx/yamlenv/v2)'. Write 'module <path>' with no parentheses, or leave the '(' as the last token on the line and put the path on its own line inside the block, then re-release.")" "yes"
chk "L-C12 spacing the parentheses out is the same shape, not a path" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module ( github.com/cplieger/envx/yamlenv/v2 )\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C12 and it is named as the parentheses too, with the whole line quoted" \
  "$(modpath_log_has "[manifest.path-parenthesised] yamlenv/go.mod cannot release yamlenv/v2.0.0: it wraps its module path in parentheses on the module line, as 'module ( github.com/cplieger/envx/yamlenv/v2 )'")" "yes"
chk "L-C13 a path carrying a parenthesis is refused" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module github.com/cplieger/envx/yamlenv(v2\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C13 and the refusal quotes the field declared and says no path holds one" \
  "$(modpath_log_has "[manifest.path-has-paren] yamlenv/go.mod cannot release yamlenv/v2.0.0: it declares the module path 'github.com/cplieger/envx/yamlenv(v2', which carries a parenthesis: no module path holds one. Write the path without it, then re-release.")" "yes"
chk "L-C14 a module line carrying more than the path is refused" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module github.com/cplieger/envx/yamlenv/v2 v2.0.0\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C14 and the refusal says the directive takes the path alone" \
  "$(modpath_log_has "[manifest.extra-tokens] yamlenv/go.mod cannot release yamlenv/v2.0.0: it writes the module directive 'module github.com/cplieger/envx/yamlenv/v2 v2.0.0', which carries more than the module path. A module line carries the path alone: write 'module <path>', then re-release.")" "yes"
chk "L-C15 a block that closes with no path inside it declares none" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (\n)\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C15 and the refusal names the block and both ways to declare the path" \
  "$(modpath_log_has "[manifest.block-no-path] yamlenv/go.mod cannot release yamlenv/v2.0.0: it opens a factored 'module (' block that declares no path before it closes, so it declares no module path at all. Write the path on its own line inside the block, or replace the block with a single 'module <path>' line, then re-release.")" "yes"
chk "L-C31 an empty block above a module line declaring the path is refused, not read past" \
  "$(read_modpath "$(printf 'module (\n)\nmodule github.com/cplieger/envx/yamlenv/v2\n\ngo 1.27\n')")" "err manifest.block-no-path"
chk "L-C32 and so is an empty block below one" \
  "$(read_modpath "$(printf 'module github.com/cplieger/envx/yamlenv/v2\nmodule (\n)\n\ngo 1.27\n')")" "err manifest.block-no-path"
chk "L-C16 a block that never closes is refused, path inside it or not" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (\n\tgithub.com/cplieger/envx/yamlenv/v2\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C16 and the refusal names the paren to add rather than the line inside the block" \
  "$(modpath_log_has "[manifest.block-unterminated] yamlenv/go.mod cannot release yamlenv/v2.0.0: it opens a factored 'module (' block it never closes. Close the block with ')' on its own line, then re-release.")" "yes"
chk "L-C17 a second module path is refused rather than resolved to the first" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (\n\tgithub.com/cplieger/envx/yamlenv/v2\n\tgithub.com/cplieger/envx/yamlenv\n)\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C17 and the refusal names the repetition and which path to keep" \
  "$(modpath_log_has "[manifest.repeated-directive] yamlenv/go.mod cannot release yamlenv/v2.0.0: it declares more than one module path. Keep the one path this module is imported by, delete the rest, then re-release.")" "yes"
chk "L-C18 a bare module line declares no path, the block it never opens aside" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C18 and its refusal asks for the path rather than for a paren on the line" \
  "$(modpath_log_has "[manifest.bare-directive] yamlenv/go.mod cannot release yamlenv/v2.0.0: it writes a bare 'module' directive with no path on the line. Write 'module <path>' naming the import path of this module, then re-release.")" "yes"
chk "L-C19 a line inside the block that is no path is refused, the path alone being read there" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (\ngo 1.27\n)\n')" cplieger/envx)" "err"
chk "L-C19 and the refusal names where that line sits, not a field after a path" \
  "$(modpath_log_has "[manifest.block-line-not-a-path] yamlenv/go.mod cannot release yamlenv/v2.0.0: it writes the line 'go 1.27' inside its factored 'module (' block, where the path alone is read. Close the block above that line, or move the line out of the block, then re-release.")" "yes"
chk "L-C20 a quoted path carrying whitespace is refused" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module "github.com/cplieger/envx/yamlenv v2"\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C20 and the refusal quotes the path between the quotes and names the fetch that fails on it" \
  "$(modpath_log_has "[manifest.path-has-space] yamlenv/go.mod cannot release yamlenv/v2.0.0: it declares the quoted module path 'github.com/cplieger/envx/yamlenv v2', which carries whitespace. No import path holds whitespace, so nothing can fetch this module: write the path without it, then re-release.")" "yes"
chk "L-C21 a quoted path whose quote never closes is refused, not read up to the newline" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module "github.com/cplieger/envx/yamlenv/v2\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C21 and the refusal names the quote to close" \
  "$(modpath_log_has "[manifest.quote-unclosed] yamlenv/go.mod cannot release yamlenv/v2.0.0: it opens a quoted module path it never closes, as '\"github.com/cplieger/envx/yamlenv/v2'. Close the quote on the same line, then re-release.")" "yes"
# The quoting cases. read_modpath asserts the parser's own answer, since verify_modfile refuses
# any path that does not match the expected one whatever the parser read.
# shellcheck disable=SC2016 # the backtick is the fixture's own character, not a substitution
MOD_BACKTICK=$(printf 'module `github.com/cplieger/envx/yamlenv/v2`\n\ngo 1.27\n')
chk "L-C25 a backtick-quoted path is read as no path, rather than as one carrying its quotes" \
  "$(read_modpath "$MOD_BACKTICK")" "err manifest.quoting-backtick"
chk "L-C25 and the check refuses it, naming the quoting and the one form to write" \
  "$(
    verify_modfile yamlenv yamlenv/v2.0.0 "$MOD_BACKTICK" cplieger/envx >/dev/null
    modpath_log_has "[manifest.quoting-backtick] yamlenv/go.mod cannot release yamlenv/v2.0.0: it opens its module path with a backtick quote, which is read as part of no path. The path is read unquoted or in double quotes and in no other quoting: write 'module <path>' unquoted on one line, then re-release."
  )" "yes"
MOD_SINGLE=$(printf "module 'github.com/cplieger/envx/yamlenv/v2'\n\ngo 1.27\n")
chk "L-C26 a single-quoted path is read as no path either, under a code of its own" \
  "$(read_modpath "$MOD_SINGLE")" "err manifest.quoting-single"
chk "L-C26 and the refusal names which quoting it carries" \
  "$(
    verify_modfile yamlenv yamlenv/v2.0.0 "$MOD_SINGLE" cplieger/envx >/dev/null
    modpath_log_has "[manifest.quoting-single] yamlenv/go.mod cannot release yamlenv/v2.0.0: it opens its module path with a single quote, which is read as part of no path."
  )" "yes"
# The parser interprets no escape, so reading `module "github.com/o/r\"x"` as either the text
# before the backslash or the text with it would answer a path it cannot tell the file declares.
MOD_ESCAPE='module "github.com/cplieger/envx/yamlenv/v2\"x"'$'\n\ngo 1.27\n'
chk "L-C27 a quoted path carrying a backslash escape is read as no path, not as the text before it" \
  "$(read_modpath "$MOD_ESCAPE")" "err manifest.quoted-escape"
chk "L-C27 and the refusal quotes the whole token and names the escape" \
  "$(
    verify_modfile yamlenv yamlenv/v2.0.0 "$MOD_ESCAPE" cplieger/envx >/dev/null
    modpath_log_has "[manifest.quoted-escape] yamlenv/go.mod cannot release yamlenv/v2.0.0: it declares the quoted module path '\"github.com/cplieger/envx/yamlenv/v2\\\"x\"', which carries a backslash escape. The parser interprets no escape, so it reads no path out of this line rather than guessing which path it means: write 'module <path>' unquoted on one line, then re-release."
  )" "yes"
# Any backslash inside the quotes lands in the same arm, `\"` being one case of it, so
# `module "github.com/o/r\\x"` is read as no path rather than as one of its two readings.
MOD_ESCAPE_PLAIN='module "github.com/cplieger/envx/yamlenv/v2\\x"'$'\n\ngo 1.27\n'
chk "L-C30 a quoted path carrying a backslash before an ordinary character is read as no path too" \
  "$(read_modpath "$MOD_ESCAPE_PLAIN")" "err manifest.quoted-escape"
MOD_EMPTY=$(printf 'module ""\n\ngo 1.27\n')
chk "L-C28 an empty quoted path is read as no path, rather than answered as an empty one" \
  "$(read_modpath "$MOD_EMPTY")" "err manifest.path-empty"
chk "L-C28 and the refusal asks for the import path instead of quoting nothing back" \
  "$(
    verify_modfile yamlenv yamlenv/v2.0.0 "$MOD_EMPTY" cplieger/envx >/dev/null
    modpath_log_has "[manifest.path-empty] yamlenv/go.mod cannot release yamlenv/v2.0.0: it declares an empty quoted module path, so it declares no module path at all. Write 'module <path>' naming the import path of this module, then re-release."
  )" "yes"
MOD_PATHQUOTE=$(printf 'module github.com/cplieger/envx/yamlenv/v2"x\n\ngo 1.27\n')
chk "L-C29 an unquoted path carrying a quote character is read as no path" \
  "$(read_modpath "$MOD_PATHQUOTE")" "err manifest.path-has-quote"
chk "L-C29 and the refusal quotes the field and says no path holds one" \
  "$(
    verify_modfile yamlenv yamlenv/v2.0.0 "$MOD_PATHQUOTE" cplieger/envx >/dev/null
    modpath_log_has "[manifest.path-has-quote] yamlenv/go.mod cannot release yamlenv/v2.0.0: it declares the module path 'github.com/cplieger/envx/yamlenv/v2\"x', which carries a quote character: no module path holds one. Write the path without it, then re-release."
  )" "yes"
# CRLF endings are part of every supported form, so the release a CRLF manifest numbers is this
# path's own: a parser keeping the carriage return instead refuses a path that already carries the
# major it is told to add.
chk "L-C22 a CRLF manifest declares the path its module line carries" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module github.com/cplieger/envx/yamlenv/v2\r\n\r\ngo 1.27\r\n')" cplieger/envx)" "ok"
chk "L-C22 and the path it matches carries no carriage return" \
  "$(modpath_log_has "ok: yamlenv/go.mod module path 'github.com/cplieger/envx/yamlenv/v2' matches 'github.com/cplieger/envx/yamlenv/v2' (yamlenv/v2.0.0)")" "yes"
chk "L-C23 a CRLF factored block declares its path too, the '(' still ending the module line" \
  "$(verify_modfile yamlenv yamlenv/v2.0.0 "$(printf 'module (\r\n\t"github.com/cplieger/envx/yamlenv/v2"\r\n)\r\n')" cplieger/envx)" "ok"
# `//` opens a comment outside a quoted path alone, and a path truncated at its own double slash
# reads as the expected one, so the lane releases against a path its go.mod does not declare.
chk "L-C24 a quoted path carrying '//' is read whole rather than cut at the double slash" \
  "$(verify_modfile yamlenv yamlenv/v1.0.0 "$(printf 'module "github.com/cplieger/envx/yamlenv//v2"\n\ngo 1.27\n')" cplieger/envx)" "err"
chk "L-C24 and the refusal quotes the path the file declares" \
  "$(modpath_log_has "[module-path.mismatch] yamlenv/go.mod module path 'github.com/cplieger/envx/yamlenv//v2' must be 'github.com/cplieger/envx/yamlenv' to release yamlenv/v1.0.0")" "yes"
# The root step of the go and ts jobs runs the same function, which is what binds a hybrid root
# cutting the same vX.Y.Z tag Go resolves against its module path.
chk "L-C8 a root on the plain path releases v1" "$(verify_modpath "" v1.4.0 github.com/cplieger/envx cplieger/envx)" "ok"
chk "L-C9 a root on the plain path cannot release v2" "$(verify_modpath "" v2.0.0 github.com/cplieger/envx cplieger/envx)" "err"
chk "L-C9 the root refusal is the same sentence and code with no lane prefix" \
  "$(modpath_log_has "[module-path.major-outside] go.mod module path 'github.com/cplieger/envx' must end in /v2 to release v2.0.0")" "yes"

# ── Version-guard states ─────────────────────────────────────────────────────
chk "L-D1 lane guard accepts own version" "$(lane_guard yamlenv/v1.0.1 yamlenv)" "ok"
chk "L-D2 lane guard refuses root version" "$(lane_guard v1.0.1 yamlenv)" "refuse"
chk "L-D3 lane guard refuses other lane" "$(lane_guard other/v1.0.0 yamlenv)" "refuse"
chk "L-D4 root guard accepts root" "$(root_guard v1.2.3)" "ok"
chk "L-D5 root guard refuses lane-prefixed" "$(root_guard yamlenv/v1.2.3)" "refuse"

# ── Escaping states ──────────────────────────────────────────────────────────
chk "L-E1 plain dir unchanged" "$(esc yamlenv)" "yamlenv"
chk "L-E2 dots escaped" "$(esc 'v2.pkg')" 'v2\.pkg'
chk "L-E3 deep path unchanged" "$(esc tools/gen)" "tools/gen"
# shellcheck disable=SC2016 # literal $ is the point of the test
chk "L-E4 dollar escaped" "$(esc 'a$b')" 'a\$b'

# ── Workflow plumbing contract (lane-aware docker release notes) ─────────────
# The cliff probe (states J/L in test-cliff-bump-semantics.sh) pins the FLAG
# semantics; these checks pin the PLUMBING that delivers the flags to the
# docker pipeline — a later edit that stops forwarding go_modules or drops
# the LANE_ARGS expansion would keep every cliff state green while silently
# unscoping image release notes.
DOCKER_YAML="$ROOT/.github/workflows/docker-release.yaml"
# shellcheck disable=SC2016 # the ${{ }} is a literal GitHub expression, not shell
chk "L-F1 release.yaml forwards detect's go_modules to docker-release" \
  "$(grep -c 'go-modules: ${{ needs.detect.outputs.go_modules }}' "$RELEASE_YAML")" "1"
chk "L-F2 docker-release go-modules input defaults to '[]'" \
  "$(awk '/^      go-modules:$/ { f = 1; next }
    f && /^      [a-z-]+:$/ { exit }
    f && $1 == "default:" { print $2; exit }' "$DOCKER_YAML")" '"[]"'
# shellcheck disable=SC2016 # literal single-quoted grep pattern, no expansion wanted
chk "L-F3 the docker notes step hands the lanes to render-notes.sh" \
  "$(grep -c -- '--go-lanes "$GO_LANES_JSON"' "$DOCKER_YAML")" "1"
# shellcheck disable=SC2016 # literal single-quoted grep pattern, no expansion wanted
chk "L-F3 and render-notes.sh scopes each git-cliff read of the range by them" \
  "$(grep -c '"$CLIFF" --tag-pattern' "$ROOT/scripts/render-notes.sh")|$(grep '"$CLIFF" --tag-pattern' "$ROOT/scripts/render-notes.sh" | grep -vc '"\${skip\[@\]}"')" "3|0"
# An empty lane array must contribute ZERO argv words, keeping every
# no-lane docker repo's git-cliff command argument-identical (same
# expansion form the renderer uses; bash >= 4.4 drops the empty array
# under set -u).
LANE_ARGS=()
set -- git-cliff --unreleased --tag v1.2.3 "${LANE_ARGS[@]}" --strip header
chk "L-F4 empty LANE_ARGS contributes zero argv words" "$#" "6"

# ── the sibling require graph ───────────────────────────────────────────────
# ci.yaml's detect records one <dir> TAB <required dir> edge per in-repo require,
# replaced or not, which is the graph go_sibling_heads.py walks for go-work's
# report and the module scoping below. run_go_work ignores a replaced sibling,
# which already builds from disk.
cat >"$WORK/edges-run.sh" <<'SH'
go_nested_dirs='["filesafe","httpclient","keyenc","measure","ssrf"]'
run_go_work=false
sibling_replaced=false
# shellcheck source=/dev/null
. "$CI_TOOLS/gha-log.sh" # as the detect step does before the block
# shellcheck source=/dev/null
. "$CI_TOOLS/go-opt-in-files.sh"
# shellcheck source=/dev/null
. "$1" >/dev/null
printf 'edges=%s work=%s\n' \
  "$(printf '%s' "$mod_edges" | grep -v '^[[:space:]]*$' | tr '\t' ':' | paste -sd, -)" "$run_go_work"
SH
edges() { # required|replaced -> the recorded edges and whether go-work runs
  local d m
  d=$(mktemp -d "$WORK/edges.XXXXXX")
  git -C "$d" init -q
  for m in filesafe httpclient keyenc measure ssrf; do
    mkdir -p "$d/$m"
    printf 'module example.com/r/%s\n' "$m" >"$d/$m/go.mod"
  done
  printf 'require example.com/r/ssrf v0.1.0\n' >>"$d/measure/go.mod"
  if [ "$1" = replaced ]; then
    printf 'replace example.com/r/ssrf => ../ssrf\n' >>"$d/measure/go.mod"
  fi
  (cd "$d" && CI_TOOLS="$ROOT/scripts" bash -eo pipefail "$WORK/edges-run.sh" "$WORK/go-work.sh") \
    || fail "ci.yaml's sibling block failed for '$1'"
}
chk "G-E1 a sibling required by version is recorded as an edge and runs go-work" \
  "$(edges required)" 'edges=measure:ssrf work=true'
chk "G-E2 a replaced sibling is recorded as an edge too and runs no go-work" \
  "$(edges replaced)" 'edges=measure:ssrf work=false'

# ── module scoping on a pull request ─────────────────────────────────────────
# ci.yaml's detect narrows go-nested, go-os and ts-nested to the modules a
# changed path belongs to and the modules reaching one, on a pull request in a
# repo with no root go.mod. go_sibling_heads.py is the walk. Any non-doc path
# outside every module, a replace naming no module dir, of a sibling or by a
# folder a change counts for another module or for none, or a symlink leaving its
# module keeps them all, as does a push.
cat >"$WORK/scope-run.sh" <<'SH'
scope_modules=$1
changed=$2
sibling_replaced=false
go_nested_dirs=${NESTED:-'["filesafe","httpclient","keyenc","measure","ssrf"]'}
if [ "$4" = true ]; then
  # shellcheck source=/dev/null
  . "$CI_TOOLS/gha-log.sh"
  # shellcheck source=/dev/null
  . "$CI_TOOLS/go-opt-in-files.sh"
  # shellcheck source=/dev/null
  . "$(dirname "$3")/go-work.sh"
fi
go_os_matrix=${OSM:-'[{"dir":"filesafe","runner":"windows-latest","goos":"windows"},{"dir":"measure","runner":"macos-latest","goos":"darwin"}]'}
ts_nested_dirs='["keyenc/web"]'
run_go_nested=true
run_go_os=true
run_ts_nested=true
# The base holds the same modules, and also those BASE_EXTRA names, unless
# PR_BASE names another revision.
blob=$(git hash-object -w --stdin </dev/null)
base_index=$(mktemp -u)
while IFS= read -r m; do
  if [ -n "$m" ]; then
    GIT_INDEX_FILE=$base_index git update-index --add --cacheinfo "100644,$blob,$m/go.mod" \
      --cacheinfo "100644,$blob,$m/x.go"
  fi
done < <(
  jq -r '.[]' <<<"$go_nested_dirs"
  printf '%s\n' "${BASE_EXTRA:-}"
)
pr_base=${PR_BASE:-$(GIT_INDEX_FILE=$base_index git write-tree)}
rm -f "$base_index"
# shellcheck source=/dev/null
. "$CI_TOOLS/gha-log.sh" # as the detect step does before the block
# shellcheck source=/dev/null
. "$3" >/dev/null
printf 'nested=%s os=%s ts=%s run=%s,%s,%s\n' "$go_nested_dirs" "$(jq -c 'map(.dir)' <<<"$go_os_matrix")" \
  "$ts_nested_dirs" "$run_go_nested" "$run_go_os" "$run_ts_nested"
SH
gomod() { # <repo> <dir> <module path> [go.mod line]...
  mkdir -p "$1/$2"
  printf 'module example.com/go/%s\n' "$3" >"$1/$2/go.mod"
  printf '%s\n' "${@:4}" >>"$1/$2/go.mod"
}
# The module graph of a repository shaped like cplieger/go: two internal modules
# replace the module above them, and one replaces a sibling folder.
goshape() { # <repo> <chartdata/internal/gen's replace of wiregen/v3>
  gomod "$1" ownersock ownersock 'require example.com/go/filesafe v1.0.0' 'require example.com/go/textsafe v1.0.0'
  gomod "$1" filesafe filesafe
  gomod "$1" textsafe textsafe
  gomod "$1" masked masked
  gomod "$1" envx envx/v3 'require example.com/go/masked v1.0.0'
  gomod "$1" measure measure/v2
  gomod "$1" chartdata chartdata/v2 'require example.com/go/measure/v2 v2.0.0'
  gomod "$1" chartdata/internal/gen chartdata/v2/internal/gen 'require (' \
    $'\texample.com/go/chartdata/v2 v2.0.0-00010101000000-000000000000' \
    $'\texample.com/go/wiregen/v3 v3.0.0-00010101000000-000000000000' ')' \
    'replace example.com/go/chartdata/v2 => ../..' "replace example.com/go/wiregen/v3 => $2"
  gomod "$1" wiregen wiregen/v3 'require example.com/go/filesafe v1.0.0' 'require example.com/go/httpwire v1.0.0'
  gomod "$1" httpwire httpwire 'require example.com/go/textsafe v1.0.0'
  gomod "$1" sse sse/v3 'require example.com/go/textsafe v1.0.0'
  gomod "$1" sse/internal/ssefixture sse/v3/internal/ssefixture \
    'require example.com/go/sse/v3 v3.0.0-00010101000000-000000000000' 'replace example.com/go/sse/v3 => ../..'
}
scope() { # <scope_modules> <changed paths, one per line> [root|symlink|inside|absolute|loop|quoted|replaced|required|unrequired|crlf|reads|reads-chain|go|go-outside|go-folder|go-external|go-nested-folder]
  local d
  d=$(mktemp -d "$WORK/scope.XXXXXX")
  git -C "$d" init -q
  case "${3:-}" in
    root) : >"$d/go.mod" ;;
    symlink)
      mkdir -p "$d/measure" "$d/ssrf"
      : >"$d/ssrf/a.go"
      ln -s ../ssrf/a.go "$d/measure/a.go"
      git -C "$d" add -A
      ;;
    reads | reads-chain)
      for m in filesafe httpclient keyenc measure ssrf; do
        mkdir -p "$d/$m"
        printf 'module example.com/r/%s\n' "$m" >"$d/$m/go.mod"
      done
      # measure's tests read a fixture of httpclient's; ssrf requires measure.
      printf 'httpclient\n' >"$d/measure/.go-test-reads"
      if [ "$3" = reads-chain ]; then printf 'require example.com/r/measure v0.1.0\nreplace example.com/r/measure => ../measure\n' >>"$d/ssrf/go.mod"; fi
      git -C "$d" add -A
      ;;
    replaced | required | unrequired)
      for m in filesafe httpclient keyenc measure ssrf; do
        mkdir -p "$d/$m"
        printf 'module example.com/r/%s\n' "$m" >"$d/$m/go.mod"
      done
      if [ "$3" != unrequired ]; then printf 'require example.com/r/ssrf v0.1.0\n' >>"$d/measure/go.mod"; fi
      if [ "$3" != required ]; then printf 'replace example.com/r/ssrf => ../ssrf\n' >>"$d/measure/go.mod"; fi
      ;;
    go) goshape "$d" ../../../wiregen ;;
    go-outside) goshape "$d" ../../../../wiregen ;;
    go-folder) goshape "$d" ../../../wiregen/cmd ;;
    go-external)
      goshape "$d" ../../../wiregen
      printf 'replace example.com/fake => ../filesafe/testdata/fake\n' >>"$d/masked/go.mod"
      ;;
    go-nested-folder)
      goshape "$d" ../../../wiregen
      printf 'replace example.com/fake => ./internal/gen/testdata/fake\n' >>"$d/chartdata/go.mod"
      ;;
    crlf)
      for m in filesafe httpclient keyenc measure ssrf; do
        mkdir -p "$d/$m"
        printf 'module example.com/r/%s\r\n' "$m" >"$d/$m/go.mod"
      done
      printf 'replace (\r\n\texample.com/r/ssrf => ../ssrf\r\n)\r\n' >>"$d/measure/go.mod"
      ;;
    absolute)
      mkdir -p "$d/measure" "$d/ssrf"
      : >"$d/ssrf/a.go"
      ln -s "$d/ssrf/a.go" "$d/measure/a.go"
      git -C "$d" add -A
      ;;
    loop)
      mkdir -p "$d/measure"
      ln -s loop "$d/measure/loop"
      git -C "$d" add -A
      ;;
    quoted)
      mkdir -p "$d/measure" "$d/ssrf"
      : >"$d/ssrf/a.go"
      ln -s ../ssrf/a.go "$d/measure/é.go"
      git -C "$d" add -A
      ;;
    inside)
      mkdir -p "$d/measure/sub"
      : >"$d/measure/a.go"
      ln -s ../a.go "$d/measure/sub/b.go"
      git -C "$d" add -A
      ;;
  esac
  local replaced=false
  case "${3:-}" in replaced | required | unrequired | crlf | reads* | go*) replaced=true ;; esac
  # RUNNER_E runs the block as the runner does, bash -e without pipefail.
  local -a opts=(-eo pipefail)
  if [ -n "${RUNNER_E:-}" ]; then opts=(-e); fi
  (cd "$d" && CI_TOOLS="$ROOT/scripts" bash "${opts[@]}" "$WORK/scope-run.sh" "$1" "$2" "$WORK/module-scope.sh" "$replaced") \
    || fail "ci.yaml's module-scope block failed for '$2'"
}
ALL='nested=["filesafe","httpclient","keyenc","measure","ssrf"] os=["filesafe","measure"] ts=["keyenc/web"] run=true,true,true'
chk "M-S1 a change inside one module validates that module alone" \
  "$(scope true 'measure/exposition.go')" 'nested=["measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S2 a doc file outside every module does not widen the scope" \
  "$(scope true $'measure/exposition.go\nREADME.md\nLICENSE')" 'nested=["measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S3 a non-doc path outside every module keeps every module" \
  "$(scope true $'measure/exposition.go\n.golangci.yaml')" "$ALL"
chk "M-S4 a change to a module's web half validates the module and the half" \
  "$(scope true 'keyenc/web/src/keyenc.ts')" 'nested=["keyenc"] os=[] ts=["keyenc/web"] run=true,false,true'
chk "M-S5 a package below a module belongs to that module" \
  "$(scope true $'httpclient/certtest/certtest.go\nssrf/README.md')" 'nested=["httpclient","ssrf"] os=[] ts=[] run=true,false,false'
chk "M-S6 a path in a folder that is no longer a module keeps every module" \
  "$(scope true 'oldmod/old.go')" "$ALL"
chk "M-S7 a push keeps every module" "$(scope false 'measure/exposition.go')" "$ALL"
chk "M-S8 a repo with a root go.mod keeps every module" "$(scope true 'measure/exposition.go' root)" "$ALL"
chk "M-S9 detect lists both sides of a rename, so a moved file's old module is validated" \
  "$(grep -c 'git -c core.quotePath=false diff --name-only --no-renames' "$CI_YAML")" "2"
chk "M-S10 a module replacing a sibling by a local path is kept when the sibling changes" \
  "$(scope true 'ssrf/ssrf.go' replaced)" 'nested=["measure","ssrf"] os=["measure"] ts=[] run=true,true,false'
chk "M-S10 and a change to the replacing module alone keeps the scope" \
  "$(scope true 'measure/exposition.go' replaced)" 'nested=["measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S11 a symlink into another module keeps every module" \
  "$(scope true 'ssrf/a.go' symlink)" "$ALL"
chk "M-S12 a symlink inside its own module keeps the scope" \
  "$(scope true 'measure/a.go' inside)" 'nested=["measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S13 a web half that is itself a module keeps its ts-nested leg" \
  "$(NESTED='["filesafe","keyenc","keyenc/web","measure"]' scope true 'keyenc/web/src/keyenc.ts')" \
  'nested=["keyenc/web"] os=[] ts=["keyenc/web"] run=true,false,true'
# shellcheck disable=SC2016 # literal single-quoted grep pattern, no expansion wanted
chk "M-S9 and self-release lists both sides of a rename since the last tag" \
  "$(grep -c 'git -c core.quotePath=false diff --name-only --no-renames "\${LAST_TAG}..HEAD"' "$ROOT/.github/workflows/self-release.yaml")" "1"
chk "M-S10 and a sibling required by version alone keeps the scope" \
  "$(scope true 'measure/exposition.go' required)" 'nested=["measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S14 a symlink loop does not fail detect" "$(scope true 'measure/a.go' loop | wc -l)" "1"
# A realpath that fails, as uutils' does on a loop, keeps every module on any host.
mkdir -p "$WORK/realpath-fails"
printf '#!/bin/sh\nexit 1\n' >"$WORK/realpath-fails/realpath"
chmod +x "$WORK/realpath-fails/realpath"
chk "M-S14 and a realpath failure keeps every module" \
  "$(PATH="$WORK/realpath-fails:$PATH" scope true 'measure/a.go' inside)" "$ALL"
chk "M-S15 a symlink whose name git quotes still keeps every module" \
  "$(scope true 'ssrf/a.go' quoted)" "$ALL"
chk "M-S16 an absolute symlink into another module keeps every module" \
  "$(scope true 'ssrf/a.go' absolute)" "$ALL"
chk "M-S10 and a replaced sibling the module does not require still keeps the module" \
  "$(scope true 'ssrf/ssrf.go' unrequired)" 'nested=["measure","ssrf"] os=["measure"] ts=[] run=true,true,false'
chk "M-S10 and a replace block in a CRLF go.mod still keeps the module" \
  "$(scope true 'ssrf/ssrf.go' crlf)" 'nested=["measure","ssrf"] os=["measure"] ts=[] run=true,true,false'

GO_NESTED='["chartdata","chartdata/internal/gen","envx","filesafe","httpwire","masked","measure","ownersock","sse","sse/internal/ssefixture","textsafe","wiregen"]'
GO_OSM='[{"dir":"envx","runner":"windows-latest","goos":"windows"},{"dir":"filesafe","runner":"windows-latest","goos":"windows"},{"dir":"ownersock","runner":"windows-latest","goos":"windows"}]'
goscope() { NESTED=$GO_NESTED OSM=$GO_OSM scope true "$1" "${2:-go}"; }
chk "M-S17 a module no other module reaches is validated alone beside internal replaces" \
  "$(goscope 'ownersock/ownersock.go')" 'nested=["ownersock"] os=["ownersock"] ts=[] run=true,true,false'
chk "M-S17 and an internal module replacing the module above it is kept with it" \
  "$(goscope 'chartdata/chartdata.go')" 'nested=["chartdata","chartdata/internal/gen"] os=[] ts=[] run=true,false,false'
chk "M-S17 and a module replacing a sibling folder is kept with that sibling" \
  "$(goscope 'wiregen/wiregen.go')" 'nested=["chartdata/internal/gen","wiregen"] os=[] ts=[] run=true,false,false'
chk "M-S17 and a fixture module replacing its parent is kept with it" \
  "$(goscope 'sse/sse.go')" 'nested=["sse","sse/internal/ssefixture"] os=[] ts=[] run=true,false,false'
chk "M-S17 and a module reaching a change through a replace and a require is kept" \
  "$(goscope 'httpwire/httpwire.go')" 'nested=["chartdata/internal/gen","httpwire","wiregen"] os=[] ts=[] run=true,false,false'
GO_ALL='nested='"$GO_NESTED"' os=["envx","filesafe","ownersock"] ts=["keyenc/web"] run=true,true,true'
chk "M-S18 a sibling replaced from outside the repository keeps every module" \
  "$(goscope 'ownersock/ownersock.go' go-outside)" "$GO_ALL"
chk "M-S18 and a sibling replaced from a folder that is no module keeps every module" \
  "$(goscope 'ownersock/ownersock.go' go-folder)" "$GO_ALL"
chk "M-S18 and a module replaced from a repository folder that is no module keeps every module" \
  "$(goscope 'filesafe/testdata/fake/fake.go' go-external)" "$GO_ALL"
chk "M-S18 and a module replaced from a folder inside a module nested in it keeps every module" \
  "$(goscope 'chartdata/internal/gen/testdata/fake/fake.go' go-nested-folder)" "$GO_ALL"

# The go-os block's own matrix, scoped: only a changed module, or one reaching
# it, keeps the legs it declares.
mkrepo goos-scope
gomods envx filesafe ownersock
put envx/.go-os "darwin,windows"
put filesafe/.go-os "windows"
commit_all
OS_JSON=$(os_run json) || fail "ci.yaml's go-os block failed in $R"
osscope() { NESTED='["envx","filesafe","ownersock"]' OSM=$OS_JSON scope "$@"; }
chk "M-S19 a changed module that declares no OS gets no leg, nor do unchanged ones that declare" \
  "$(osscope true 'ownersock/x.go')" 'nested=["ownersock"] os=[] ts=[] run=true,false,false'
chk "M-S19 and a changed module keeps each leg it declares" \
  "$(osscope true 'envx/x.go')" 'nested=["envx"] os=["envx","envx"] ts=[] run=true,true,false'
chk "M-S19 and a push keeps every declared leg" \
  "$(osscope false 'envx/x.go')" 'nested=["envx","filesafe","ownersock"] os=["envx","envx","filesafe"] ts=["keyenc/web"] run=true,true,true'

# A pull request that changes the set of modules, by go-modules.sh's rule at its
# base and at its head, keeps every module, as does a base the rule cannot read.
chk "M-S20 a module the base held and the head does not keeps every module" \
  "$(BASE_EXTRA=gone scope true 'measure/exposition.go')" "$ALL"
NO_BASE=0000000000000000000000000000000000000000
chk "M-S20 and a base go-modules.sh cannot read keeps every module" \
  "$(PR_BASE=$NO_BASE scope true 'measure/exposition.go')" "$ALL"
chk "M-S20 and so under the runner's bash -e" \
  "$(PR_BASE=$NO_BASE RUNNER_E=1 scope true 'measure/exposition.go')" "$ALL"

# A module whose tests read another module's files declares it in .go-test-reads:
# a reader -> provider edge for the scoping walk only.
chk "M-S21 a change to a module whose files another's tests read keeps the reader, with its legs" \
  "$(scope true 'httpclient/testdata/table.json' reads)" 'nested=["httpclient","measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S21 and a change to the reader alone does not keep what it reads" \
  "$(scope true 'measure/exposition.go' reads)" 'nested=["measure"] os=["measure"] ts=[] run=true,true,false'
chk "M-S21 and a module reaching the reader is kept with it" \
  "$(scope true 'httpclient/testdata/table.json' reads-chain)" 'nested=["httpclient","measure","ssrf"] os=["measure"] ts=[] run=true,true,false'
chk "M-S21 and a push keeps every module" "$(scope false 'httpclient/testdata/table.json' reads)" "$ALL"
chk "M-S21 and the edge feeds no go-work report" \
  "$(cd "$(mktemp -d "$WORK/rd.XXXXXX")" && git init -q && for m in filesafe httpclient keyenc measure ssrf; do mkdir -p $m && printf 'module example.com/r/%s\n' $m >$m/go.mod; done \
    && printf 'httpclient\n' >measure/.go-test-reads && git add -A && CI_TOOLS="$ROOT/scripts" bash -eo pipefail "$WORK/edges-run.sh" "$WORK/go-work.sh")" \
  'edges= work=false'

# A walk that fails names no module: detect fails rather than keep the changed
# ones alone. The block runs as the runner runs it, bash -e without pipefail.
mkdir -p "$WORK/walker"
# shellcheck disable=SC2016 # the stub expands its own variables
printf '#!/bin/sh\nprintf "%%b" "$WALK_OUT"\nexit "$WALK_RC"\n' >"$WORK/walker/python3"
chmod +x "$WORK/walker/python3"
walk() { # <walker stdout> <walker status> -> rc=<status> <annotation>|<scope line>
  local d out rc=0
  d=$(mktemp -d "$WORK/walk.XXXXXX")
  git -C "$d" init -q
  # scope-run.sh drops the block's stdout, which carries the annotation.
  # shellcheck disable=SC2016 # the pattern and the replacement are literal
  sed 's|^\. "\$3" >/dev/null$|. "$3"|' "$WORK/scope-run.sh" >"$WORK/scope-run-loud.sh"
  out=$(cd "$d" && PATH="$WORK/walker:$PATH" WALK_OUT=$1 WALK_RC=$2 CI_TOOLS="$ROOT/scripts" \
    bash -e "$WORK/scope-run-loud.sh" true 'measure/exposition.go' "$WORK/module-scope.sh" false 2>&1) || rc=$?
  printf 'rc=%s %s|%s' "$rc" "$(grep -o '::error::.*' <<<"$out")" "$(grep '^nested=' <<<"$out")"
}
WALK_FAILED='rc=1 ::error::the module walk failed, so the modules reaching a changed one are unknown|'
chk "M-S22 a module walk that fails with no output fails detect" "$(walk '' 1)" "$WALK_FAILED"
chk "M-S22 and one that prints a result but fails" "$(walk '{}\n' 1)" "$WALK_FAILED"
chk "M-S22 and one that succeeds with no output" "$(walk '' 0)" "$WALK_FAILED"
chk "M-S22 and one that prints more than one value" "$(walk '{}\n{\n' 0)" "$WALK_FAILED"
chk "M-S22 and one that prints two objects" "$(walk '{}\n{}\n' 0)" "$WALK_FAILED"
chk "M-S22 and one that prints no object" "$(walk '[]\n' 0)" "$WALK_FAILED"
chk "M-S22 and a walk reaching nothing keeps the changed module alone" \
  "$(walk '{}\n' 0)" 'rc=0 |nested=["measure"] os=["measure"] ts=[] run=true,true,false'

# The rule of the .go-test-reads file, read from the index as detect reads it.
reads_rule() { # <file content, or @link or @none> -> <status>|<stdout>; STUB: failing tools first on PATH
  local d out rc=0
  d=$(mktemp -d "$WORK/reads.XXXXXX")
  git -C "$d" init -q
  mkdir -p "$d/lib" "$d/reader"
  if [ "$1" = @link ]; then
    printf 'lib\n' >"$d/list.txt"
    ln -s ../list.txt "$d/reader/.go-test-reads"
  elif [ "$1" != @none ]; then
    printf '%b' "$1" >"$d/reader/.go-test-reads"
  fi
  git -C "$d" add -A
  # shellcheck disable=SC2016 # the script expands its own arguments
  out=$(cd "$d" && PATH="${STUB:+$STUB:}$PATH" bash -c '. "$1"; go_test_reads reader "$2"' _ "$ROOT/scripts/go-opt-in-files.sh" $'lib\nlib/sub\nreader') || rc=$?
  printf '%s|%s' "$rc" "${out//$'\n'/,}"
}
READS_BAD='1|reader/.go-test-reads must hold one line of comma-separated module dirs, each named once, such as httpclient or httpclient,secretscan'
READS_NOT='1|reader/.go-test-reads names a dir that is not another module of this repository'
READS_UNREAD='1|reader/.go-test-reads could not be read from the index'
chk "M-S23 no .go-test-reads names nothing" "$(reads_rule @none)" '0|'
chk "M-S23 and a declaration names its modules, sorted" "$(reads_rule 'lib/sub,lib\n')" '0|lib,lib/sub'
chk "M-S23 and blank lines, outer whitespace and CRLF are ignored" "$(reads_rule '\n  lib \t\r\n\r\n')" '0|lib'
for bad in '' 'lib,lib\n' 'lib,\n' ',lib\n' 'lib,,lib/sub\n' 'lib\nlib/sub\n' 'l\xc3\xa9b\n' 'lib\000\n' 'lib reader\n'; do
  chk "M-S23 and '${bad}' is refused, the file not echoed" "$(reads_rule "$bad")" "$READS_BAD"
done
for bad in 'reader\n' 'nope\n' '../lib\n' '/lib\n' 'lib/\n' '.\n'; do
  chk "M-S23 and '${bad}' names no other module" "$(reads_rule "$bad")" "$READS_NOT"
done
chk "M-S23 and a symlinked .go-test-reads is refused" "$(reads_rule @link)" '1|reader/.go-test-reads must be a regular file, not a symlink'
chk "M-S23 and a failing sort refuses it" "$(STUB=$WORK/sort-fails reads_rule 'lib\n')" "$READS_BAD"
chk "M-S23 and a failing grep refuses it" "$(STUB=$WORK/grep-fails reads_rule 'lib\n')" "$READS_BAD"
chk "M-S23 and with a failing awk it cannot be read" "$(STUB=$WORK/awk-fails reads_rule 'lib\n')" "$READS_UNREAD"
chk "M-S23 and with a failing git show it cannot be read" "$(STUB=$WORK/show-fails reads_rule 'lib\n')" "$READS_UNREAD"
chk "M-S23 and with a failing git ls-files it cannot be read" "$(STUB=$WORK/ls-files-fails reads_rule 'lib\n')" "$READS_UNREAD"

echo "PASS: nested-module lane, web-probe, go-os detection and module-scope shell semantics match the pinned contract (${PASS} checks)"
