#!/usr/bin/env bash
# Probe for scripts/render-notes.sh against the pinned git-cliff and the synced
# cliff config: states N1 to N29 pin the explicit-range notes, their
# dependency and system-package parts, and the embedded files' lines.
# CLIFF_BIN=/path/to/git-cliff skips the download.
# shellcheck disable=SC2016 # the expected notes carry literal markdown backticks
set -euo pipefail
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@ci.local
export GIT_COMMITTER_NAME=probe GIT_COMMITTER_EMAIL=probe@ci.local
unset GITHUB_TOKEN GH_TOKEN

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$ROOT/scripts/render-notes.sh"
CFG="$ROOT/configs/cliff-stable.toml"
WORK="$(mktemp -d /tmp/render-notes-probe.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
CHECKS=0

fail() {
  echo "FAIL: $*" >&2
  exit 1
}
ok() {
  CHECKS=$((CHECKS + 1))
  echo "ok: $1"
}

if [ -n "${CLIFF_BIN:-}" ]; then
  CLIFF="$CLIFF_BIN"
else
  PIN="$ROOT/.github/workflows/release.yaml"
  VERSION=$(grep -m1 -oE 'CLIFF_VERSION=v[0-9.]+' "$PIN" | cut -d= -f2)
  SHA256=$(grep -m1 -oE 'CLIFF_SHA256=[a-f0-9]{64}' "$PIN" | cut -d= -f2)
  [ -n "$VERSION" ] && [ -n "$SHA256" ] || fail "no git-cliff pin found in $PIN"
  curl -fsSL --retry 7 --retry-max-time 150 --retry-all-errors -o "$WORK/git-cliff.tgz" \
    "https://github.com/orhun/git-cliff/releases/download/${VERSION}/git-cliff-${VERSION#v}-x86_64-unknown-linux-gnu.tar.gz"
  echo "${SHA256}  ${WORK}/git-cliff.tgz" | sha256sum -c -
  tar xzf "$WORK/git-cliff.tgz" -C "$WORK" --strip-components=1 "git-cliff-${VERSION#v}/git-cliff"
  CLIFF="$WORK/git-cliff"
fi
"$CLIFF" --version >/dev/null || fail "git-cliff binary unusable"

new_repo() { # <dir>: a repo carrying the synced stable cliff config
  git init -q -b main "$1"
  cp "$CFG" "$1/cliff.toml"
  printf 'cliff.toml\n' >"$1/.gitignore"
}
c() { # <repo> <path> <message>
  mkdir -p "$1/$(dirname "$2")"
  echo "x$RANDOM" >>"$1/$2"
  git -C "$1" add -A
  git -C "$1" commit -qm "$3"
}
rn() { # <repo> <render-notes args...>: renders to $WORK/out
  local repo=$1
  shift
  (cd "$repo" && CLIFF_BIN="$CLIFF" bash "$SCRIPT" "$@" --out "$WORK/out") >"$WORK/rn.log" 2>&1 \
    || fail "render-notes $* failed: $(cat "$WORK/rn.log")"
}
expect() { # <label>: $WORK/out must equal stdin byte for byte
  cat >"$WORK/want"
  cmp -s "$WORK/want" "$WORK/out" || {
    diff -u "$WORK/want" "$WORK/out" >&2 || true
    fail "$1"
  }
  ok "$1"
}
refused() { # <label> <message fragment> <repo> <render-notes args...>
  local label=$1 want=$2 repo=$3 rc=0
  shift 3
  (cd "$repo" && CLIFF_BIN="$CLIFF" bash "$SCRIPT" "$@") >"$WORK/refused.log" 2>&1 || rc=$?
  [ "$rc" -ne 0 ] || fail "$label: render-notes accepted it"
  grep -qF -- "$want" "$WORK/refused.log" || fail "$label: refusal does not say '$want': $(cat "$WORK/refused.log")"
  ok "$label (rc $rc)"
}

# ── Two-branch: a promotion R over main's patch, lanes, SBOMs ───────────────
T="$WORK/two-branch"
new_repo "$T"
gomod() { # <repo> <dep version>
  printf 'module example.com/app\n\ngo 1.26\n\nrequire example.com/dep %s\n' "$2" >"$1/go.mod"
}
gomod "$T" v1.0.0
mkdir -p "$T/yamlenv"
printf 'module example.com/app/yamlenv\n\ngo 1.26\n' >"$T/yamlenv/go.mod"
c "$T" yamlenv/y.go "feat: initial"
git -C "$T" tag v1.0.0
git -C "$T" tag yamlenv/v1.0.0
git -C "$T" branch dev
gomod "$T" v1.0.1
git -C "$T" add -A
git -C "$T" commit -qm "fix(deps): update module example.com/dep to v1.0.1 (#10)"
git -C "$T" tag v1.0.1
git -C "$T" checkout -q dev
gomod "$T" v1.0.1
git -C "$T" add -A
git -C "$T" commit -qm "fix(deps): update module example.com/dep to v1.0.1 (#11)"
c "$T" src/h.go "sec: escape the header (#12)"
c "$T" src/x.go "feat: add export (#13)"
git -C "$T" tag v1.1.0-dev.1
c "$T" src/s.go "perf: faster scan (#14)"
c "$T" src/p.go "refactor: split parser (#15)"
c "$T" src/e.go "fix: handle empty input (#16)"
c "$T" src/v.go "chore(devdeps): update vitest (#17)"
gomod "$T" v1.2.0
git -C "$T" add -A
git -C "$T" commit -qm "chore(deps): update module example.com/dep to v1.2.0 (#18)"
DEP_SHA=$(git -C "$T" rev-parse HEAD)
c "$T" src/c.go "feat!: drop v1 config (#19)

BREAKING CHANGE: rename A to B"
c "$T" src/f.go "fix!: footerless break (#20)"
c "$T" yamlenv/o.go "feat: lane option (#21)"
git -C "$T" checkout -q main
R=$(git -C "$T" commit-tree "dev^{tree}" -p main -p dev -m "release: promote dev into main")
git -C "$T" merge -q --ff-only "$R"
STRAY=$(git -C "$T" commit-tree "$R^{tree}" -p "$R" -m "fix: a commit no release reaches")
git -C "$T" tag v3.0.0 "$STRAY"

LANES='["yamlenv"]'
TB=(--repo owner/app --release-commit "$R")
PROMOTED='Promoted from `v2.0.0-dev.3`'
ROOT_V3='Promoted from `v2.0.0-dev.3`

### Breaking changes

#### Drop v1 config (#19)

Rename A to B

### Security

- Escape the header (#12)

### Added

- Add export (#13)

### Fixed

- Handle empty input (#16)
- [**breaking**] Footerless break (#20)

### Performance

- Faster scan (#14)

### Changed

- Split parser (#15)

**Full changelog**: https://github.com/owner/app/compare/v1.0.1...v2.0.0

<details>
<summary>Dependencies: 1 change (example.com/dep)</summary>

- `example.com/dep` v1.0.1 to v1.2.0 (Go)

</details>
'
rn "$T" "${TB[@]}" --site go --version v2.0.0 --go-lanes "$LANES" --kind-note "$PROMOTED"
expect "N1 promotion at a merge HEAD: kind line first, sections Security to Changed, Renovate lines hidden, breaking once, compare link, Dependencies" < <(printf '%s' "$ROOT_V3")
rn "$T" "${TB[@]}" --site ts --version v2.0.0 --go-lanes "$LANES" --kind-note "$PROMOTED"
expect "N2 the ts site renders the same explicit range" < <(printf '%s' "$ROOT_V3")
git -C "$T" tag v2.0.0 "$R"
git -C "$T" tag yamlenv/v1.1.0 "$R"
rn "$T" "${TB[@]}" --site go --version v2.0.0 --go-lanes "$LANES" --kind-note "$PROMOTED"
expect "N3 a tag at the release commit and a dev tag inside the range split nothing" < <(printf '%s' "$ROOT_V3")
rn "$T" "${TB[@]}" --site lane --lane yamlenv --version yamlenv/v1.1.0
expect "N4 lane: its own commits, its own previous tag, beside a co-located root tag" <<'EOF'
### Added

- Lane option (#21)

**Full changelog**: https://github.com/owner/app/compare/yamlenv/v1.0.0...yamlenv/v1.1.0
EOF
printf '%s\n' "${DEP_SHA:0:12}" >"$WORK/security-shas"
rn "$T" "${TB[@]}" --site go --version v2.0.0 --go-lanes "$LANES" --security-shas "$WORK/security-shas"
grep -qxF -- '- `example.com/dep` v1.0.1 to v1.2.0 (Go, security update)' "$WORK/out" \
  || fail "N5 an update merged from a security PR is not marked: $(cat "$WORK/out")"
grep -qiE 'GHSA-|CVE-' "$WORK/out" && fail "N5 an advisory ID was rendered"
ok "N5 an update from a security PR is marked, with no advisory ID"

# A later main commit over the untagged promotion still renders all of it.
git -C "$T" tag -d v2.0.0 yamlenv/v1.1.0 >/dev/null
c "$T" go.sum "fix(deps): update module example.com/other to v1.0.1 (#23)"
S=$(git -C "$T" rev-parse HEAD)
rn "$T" --repo owner/app --release-commit "$S" --site go \
  --version v2.0.0 --go-lanes "$LANES" --kind-note "$PROMOTED"
expect "N7 a later S over an untagged R: the same notes, its own Renovate line hidden" < <(printf '%s' "$ROOT_V3")

# Hidden lines still count for the version: the template hides them, the parser keeps them.
git -C "$T" tag -d v3.0.0 >/dev/null
git -C "$T" tag v2.0.0 "$R"
bumped=$(cd "$T" && "$CLIFF" --tag-pattern '^v[0-9]+\.[0-9]+\.[0-9]+$' --unreleased --bumped-version 2>/dev/null)
[ "$bumped" = v2.0.1 ] || fail "N8 a fix(deps)-only range must still bump a patch, got '$bumped'"
rn "$T" --repo owner/app --release-commit "$S" --site go --version v2.0.1 --go-lanes "$LANES"
expect "N8 a Renovate-only range bumps a patch and renders only its compare link" <<'EOF'
**Full changelog**: https://github.com/owner/app/compare/v2.0.0...v2.0.1
EOF

# System packages: the diff of two SPDX documents, the image itself excluded.
sbom() { # <file> <image digest> <name@version...>
  local f=$1 digest=$2
  shift 2
  jq -n --arg d "$digest" --args '{
    spdxVersion: "SPDX-2.3",
    documentDescribes: ["SPDXRef-DocumentRoot-Image"],
    packages: ([{SPDXID: "SPDXRef-DocumentRoot-Image", name: "ghcr.io/owner/app", versionInfo: $d}]
      + [$ARGS.positional | to_entries[] | (.value | split("@")) as [$n, $v]
         | {SPDXID: "SPDXRef-Package-\(.key)", name: $n, versionInfo: $v,
            externalRefs: [{referenceType: "purl", referenceLocator: "pkg:apk/alpine/\($n)@\($v)?arch=x86_64"}]}])
  }' "$@" >"$f"
}
sbom "$WORK/prev.spdx.json" sha256:aaaa busybox@1.37.0-r29 musl@1.2.5-r10 zlib@1.3.1-r2 ssl_client@1.37.0-r29
sbom "$WORK/new.spdx.json" sha256:bbbb busybox@1.37.0-r30 musl@1.2.5-r10 libssl3@3.5.4-r0 ssl_client@1.37.0-r30
git -C "$T" commit -q --allow-empty -m "fix(deps): rebuild for base packages (#24)"
RB=$(git -C "$T" rev-parse HEAD)
rn "$T" --repo owner/app --release-commit "$RB" --site docker --version v2.0.1 \
  --kind-note 'Built from `main` for dependency and system-package updates' \
  --sbom-prev "$WORK/prev.spdx.json" --sbom-new "$WORK/new.spdx.json"
expect "N9 a rebuild-only image release renders its packages, never the subjects" <<'EOF'
Built from `main` for dependency and system-package updates

**Full changelog**: https://github.com/owner/app/compare/v2.0.0...v2.0.1

<details>
<summary>System packages: 4 changes (busybox, libssl3, ssl_client)</summary>

- `busybox` 1.37.0-r29 to 1.37.0-r30
- Added `libssl3` 3.5.4-r0
- `ssl_client` 1.37.0-r29 to 1.37.0-r30
- Removed `zlib` 1.3.1-r2

</details>
EOF
grep -q 'ghcr.io/owner/app' "$WORK/out" && fail "N9 the image's own SPDX root package was diffed"
N9_LINES=$(grep -c '^- ' "$WORK/out")

# The count the rebuild gate reads: the System packages block's own diff.
changes() { # <prev> <new> -> stdout, or EXIT=n with stderr in $WORK/changes.err
  (bash "$SCRIPT" --sbom-changes --sbom-prev "$1" --sbom-new "$2") 2>"$WORK/changes.err" || echo "EXIT=$?"
}
jq '.name = "other" | .packages |= reverse' "$WORK/prev.spdx.json" >"$WORK/same-a.json"
sbom "$WORK/same-b.spdx.json" sha256:cccc ssl_client@1.37.0-r29 zlib@1.3.1-r2 busybox@1.37.0-r29 musl@1.2.5-r10
[ "$(changes "$WORK/same-a.json" "$WORK/same-b.spdx.json")" = 0 ] \
  || fail "N15 equal package sets must count 0, got '$(changes "$WORK/same-a.json" "$WORK/same-b.spdx.json")'"
ok "N15 --sbom-changes counts 0 for equal package sets whose roots, names and order differ"
sbom "$WORK/one.spdx.json" sha256:dddd busybox@1.37.0-r30 musl@1.2.5-r10 zlib@1.3.1-r2 ssl_client@1.37.0-r29
[ "$(changes "$WORK/prev.spdx.json" "$WORK/one.spdx.json")" = 1 ] || fail "N16 one changed version must count 1"
n9=$(changes "$WORK/prev.spdx.json" "$WORK/new.spdx.json")
[ "$n9" = 4 ] && [ "$n9" = "$N9_LINES" ] || fail "N16 the N9 pair must count ${N9_LINES} like its block, got '${n9}'"
ok "N16 --sbom-changes counts one changed version, and the N9 pair as its block lists it"
echo '{}' >"$WORK/empty.json"
echo 'not json' >"$WORK/text.json"
for bad in "$WORK/empty.json" "$WORK/text.json"; do
  [ "$(changes "$bad" "$WORK/new.spdx.json")" = EXIT=2 ] || fail "N17 ${bad} must exit 2"
  grep -qxF -- "- render-notes: ${bad} is not an SPDX document" "$WORK/changes.err" \
    || fail "N17 the refusal must name ${bad}: $(cat "$WORK/changes.err")"
done
ok "N17 --sbom-changes refuses a file that is not an SPDX document, naming it"

# Previous tag by version, numerically; bootstrap has neither link nor diff.
B="$WORK/boot"
new_repo "$B"
c "$B" src/main.go "feat: initial (#1)"
git -C "$B" tag v1.2.0
c "$B" src/a.go "fix: two to nine (#2)"
git -C "$B" tag v1.9.0
c "$B" src/b.go "fix: after nine (#3)"
rn "$B" --repo owner/boot --release-commit HEAD --site go --version v1.10.0
expect "N10 the previous stable tag is chosen by version, not by name" <<'EOF'
### Fixed

- After nine (#3)

**Full changelog**: https://github.com/owner/boot/compare/v1.9.0...v1.10.0
EOF
F="$WORK/first"
new_repo "$F"
c "$F" src/main.go "feat: initial (#1)"
rn "$F" --repo owner/first --release-commit HEAD --site go --version v1.0.0
expect "N11 a first release has no compare link and no dependency diff" <<'EOF'
### Added

- Initial (#1)
EOF

# A commit whose only change is a file a non-test //go:embed names ships, so
# its line belongs in the notes though the cliff config's **/*.md drops it.
EM="$WORK/embedded"
new_repo "$EM"
printf 'module example.com/em\n\ngo 1.26\n' >"$EM/go.mod"
mkdir -p "$EM/cli" "$EM/lane"
printf 'package cli\n\nimport _ "embed"\n\n//go:embed manual.md\nvar Manual string\n' >"$EM/cli/manual.go"
printf 'package cli\n\n//go:embed testonly.md\nvar t string\n' >"$EM/cli/x_test.go"
printf 'module example.com/em/lane\n\ngo 1.26\n' >"$EM/lane/go.mod"
printf 'package lane\n\nimport _ "embed"\n\n//go:embed README.md\nvar R string\n' >"$EM/lane/lane.go"
printf 'package main\n\nimport _ "embed"\n\n//go:embed help.md\nvar help string\n' >"$EM/help.go"
c "$EM" cli/manual.md "feat: initial (#1)"
git -C "$EM" tag v1.0.0
git -C "$EM" tag lane/v1.0.0
c "$EM" cli/manual.md "fix: reword the manual (#2)

BREAKING CHANGE: the help text changes"
c "$EM" README.md "fix: reword the readme (#3)"
c "$EM" cli/testonly.md "fix: reword a test fixture (#4)"
c "$EM" cli/manual.md "docs: typo in the manual (#5)"
c "$EM" lane/README.md "fix(lane): reword the lane readme (#6)"
c "$EM" help.md "fix: reword the root help (#8)"
c "$EM" cli/c.go "feat: add a command (#7)"
rn "$EM" --repo owner/em --release-commit HEAD --site go --version v2.0.0 --go-lanes '["lane"]'
expect "N18 an embedded file's commit is in the root's notes; an unembedded, test-only, docs or lane one is not" <<'EOF'
### Breaking changes

#### Reword the manual (#2)

The help text changes

### Added

- Add a command (#7)

### Fixed

- Reword the root help (#8)

**Full changelog**: https://github.com/owner/em/compare/v1.0.0...v2.0.0
EOF
rn "$EM" --repo owner/em --release-commit HEAD --site lane --lane lane --version lane/v1.0.1
expect "N18 and the lane's notes take its own embedded file" <<'EOF'
### Fixed

- Reword the lane readme (#6)

**Full changelog**: https://github.com/owner/em/compare/lane/v1.0.0...lane/v1.0.1
EOF

# Embedded lines reach git-cliff as --with-commit commits in a release of their
# own; the merged section keeps the range's order, as a direct render would.
EO="$WORK/embedded-order"
new_repo "$EO"
printf 'module example.com/eo\n\ngo 1.26\n' >"$EO/go.mod"
printf 'package main\n\nimport _ "embed"\n\n//go:embed help.md\nvar help string\n' >"$EO/help.go"
c "$EO" main.go "feat: initial (#1)"
git -C "$EO" tag v1.0.0
c "$EO" main.go "fix: one, kept (#2)"
c "$EO" help.md "fix: two, embedded (#3)"
c "$EO" help.md "fix: three, embedded (#4)"
c "$EO" main.go "fix: four, kept (#5)"
rn "$EO" --repo owner/eo --release-commit HEAD --site go --version v1.0.1
expect "N19 embedded lines keep the range's order among the kept ones" <<'EOF'
### Fixed

- One, kept (#2)
- Two, embedded (#3)
- Three, embedded (#4)
- Four, kept (#5)

**Full changelog**: https://github.com/owner/eo/compare/v1.0.0...v1.0.1
EOF

refused "N12a an unstable version" "is not a stable version of this lane" "$T" "${TB[@]}" --site go --version v2.0.0-dev.1 --out "$WORK/out"
refused "N12b a lane version without the lane prefix" "is not a stable version of this lane" "$T" "${TB[@]}" --site lane --lane yamlenv --version v1.1.0 --out "$WORK/out"
refused "N12c no --repo" "--repo is required" "$T" --release-commit "$R" --site go --version v2.0.0 --out "$WORK/out"
refused "N12d no --release-commit" "--release-commit is required" "$T" --repo owner/app --site go --version v2.0.0 --out "$WORK/out"
refused "N12e SBOMs off the docker site" "only valid with --site docker" "$T" "${TB[@]}" --site go --version v2.0.0 --sbom-new "$WORK/new.spdx.json" --out "$WORK/out"
refused "N12f --release-model is not an argument" "unknown argument: --release-model" "$T" --release-model two-branch "${TB[@]}" --site go --version v2.0.0 --out "$WORK/out"
refused "N12g an unknown site" "--site must be" "$T" "${TB[@]}" --site npm --version v2.0.0 --out "$WORK/out"
rc=0
(cd "$T" && GH_TOKEN=x bash "$SCRIPT" "${TB[@]}" --site go --version v2.0.0 --out "$WORK/out") >"$WORK/refused.log" 2>&1 || rc=$?
if [ "$rc" -eq 0 ] || ! grep -qF "refusing to run with GITHUB_TOKEN or GH_TOKEN set" "$WORK/refused.log"; then
  fail "N12h a token in the environment was not refused: $(cat "$WORK/refused.log")"
fi
ok "N12h a token in the environment (rc $rc)"
# A config whose command dumps the environment it runs in sees no OIDC request pair.
sed -e '/^\[changelog\]/a postprocessors = [{ pattern = "^", replace_command = "env >>'"$WORK"'/cliff-env; cat" }]' \
  "$CFG" >"$WORK/hostile.toml"
grep -q "replace_command = \"env >>$WORK/cliff-env" "$WORK/hostile.toml" || fail "N12l the hostile config was not written"
rm -f "$WORK/cliff-env"
(cd "$T" && CLIFF_BIN="$CLIFF" ACTIONS_ID_TOKEN_REQUEST_URL=https://oidc.invalid ACTIONS_ID_TOKEN_REQUEST_TOKEN=probe-oidc \
  bash "$SCRIPT" "${TB[@]}" --site go --version v2.0.0 --config "$WORK/hostile.toml" --out "$WORK/out") \
  >"$WORK/rn.log" 2>&1 || fail "N12l render-notes failed: $(cat "$WORK/rn.log")"
[ -s "$WORK/cliff-env" ] || fail "N12l the config's command never ran"
if grep -q '^ACTIONS_ID_TOKEN_REQUEST_' "$WORK/cliff-env"; then
  fail "N12l the cliff config read the OIDC request pair"
fi
ok "N12l a cliff command runs without the OIDC request pair"
refused "N12j malformed go lanes" "--go-lanes must be a JSON array" "$T" "${TB[@]}" --site go --version v2.0.0 --go-lanes '{"a":1}' --out "$WORK/out"
refused "N12k a lane dir off the lane site" "--lane is only valid" "$T" "${TB[@]}" --site go --lane yamlenv --version v2.0.0 --out "$WORK/out"

# The range start the docker caller needs for the previous SBOM, from the same rule.
prev_of() { # <repo> <args...> -> the printed previous tag, or EXIT=n
  local repo=$1
  shift
  (cd "$repo" && CLIFF_BIN=/nonexistent bash "$SCRIPT" --print-previous "$@") 2>/dev/null || echo "EXIT=$?"
}
[ "$(prev_of "$B" --site docker --version v1.10.0)" = v1.9.0 ] || fail "N13a --print-previous must pick v1.9.0 by version"
ok "N13a --print-previous picks the previous stable tag by version, running no git-cliff"
[ "$(prev_of "$F" --site docker --version v1.0.0)" = "" ] || fail "N13b a first release must print nothing"
ok "N13b a first release prints no previous tag"
[ "$(prev_of "$T" --site lane --lane yamlenv --version yamlenv/v1.1.0)" = yamlenv/v1.0.0 ] \
  || fail "N13c the lane's previous tag must be its own"
ok "N13c a lane's previous tag is its own"
[ "$(prev_of "$B" --site docker --version v1.10.0-dev.1)" = "EXIT=2" ] || fail "N13d an unstable version must be refused"
ok "N13d --print-previous refuses a version that is not the lane's"

printf '#!/bin/sh\nexit 3\n' >"$WORK/cliff-fails"
chmod +x "$WORK/cliff-fails"
for args in "--site go --version v2.0.0" "--site docker --version v2.0.0" "--site lane --lane yamlenv --version yamlenv/v1.1.0"; do
  # shellcheck disable=SC2086 # word-split on purpose
  if (cd "$T" && CLIFF_BIN="$WORK/cliff-fails" bash "$SCRIPT" "${TB[@]}" $args --out "$WORK/out") >/dev/null 2>&1; then
    fail "N14 a git-cliff error must fail the $args render"
  fi
done
ok "N14 a git-cliff error fails every site's render"

# A path belongs to its nearest ancestor go.mod's module: a commit or manifest
# under a nested module that is no lane is neither its container lane's nor
# the root's.
NM="$WORK/nested-module"
new_repo "$NM"
mkdir -p "$NM/chartdata/internal/gen" "$NM/internal/gen"
printf 'module example.com/nm\n\ngo 1.26\n' >"$NM/go.mod"
printf 'module example.com/nm/chartdata\n\ngo 1.26\n' >"$NM/chartdata/go.mod"
gen_mod() { # <dir> <wiregen version>
  printf 'module example.com/nm/%s\n\ngo 1.26\n\nrequire example.com/wiregen %s\n' "$1" "$2" >"$NM/$1/go.mod"
}
gen_mod chartdata/internal/gen v1.0.0
gen_mod internal/gen v1.0.0
c "$NM" chartdata/c.go "feat: initial (#1)"
git -C "$NM" tag v1.0.0
git -C "$NM" tag chartdata/v1.0.0
gen_mod chartdata/internal/gen v1.1.0
c "$NM" chartdata/internal/gen/gen.go "fix(chartdata): regenerate with wiregen v1.1.0 (#2)"
gen_mod internal/gen v1.1.0
c "$NM" internal/gen/gen.go "fix: regenerate the root tool (#3)"
c "$NM" chartdata/c.go "fix(chartdata): a lane fix (#4)"
c "$NM" main.go "fix: a root fix (#5)"
rn "$NM" --repo owner/nm --release-commit HEAD --site lane --lane chartdata --version chartdata/v1.0.1
expect "N20 a lane's notes leave out the commits and manifests of a module nested in it" <<'EOF'
### Fixed

- A lane fix (#4)

**Full changelog**: https://github.com/owner/nm/compare/chartdata/v1.0.0...chartdata/v1.0.1
EOF
rn "$NM" --repo owner/nm --release-commit HEAD --site go --version v1.0.1 --go-lanes '["chartdata"]'
expect "N20 and a go root's notes leave out every nested module" <<'EOF'
### Fixed

- A root fix (#5)

**Full changelog**: https://github.com/owner/nm/compare/v1.0.0...v1.0.1
EOF
mkdir -p "$WORK/nm-stub"
printf '#!/usr/bin/env bash\n[[ "$*" != *ls-tree\\ -r* ]] || exit 92\nexec %q "$@"\n' "$(command -v git)" >"$WORK/nm-stub/git"
chmod 755 "$WORK/nm-stub/git"
PATH="$WORK/nm-stub:$PATH" refused "N20 a tree go-modules.sh cannot read fails the render" \
  "cannot tell which commits of chartdata/v1.0.0.." "$NM" --repo owner/nm --release-commit HEAD --site lane \
  --lane chartdata --version chartdata/v1.0.1 --out "$WORK/out"

# The commit that carves a nested module out of a lane changes the lane's
# module zip, so the lane's notes list it.
CO="$WORK/carve-out"
new_repo "$CO"
mkdir -p "$CO/chartdata/internal/gen"
printf 'module example.com/co\n\ngo 1.26\n' >"$CO/go.mod"
printf 'module example.com/co/chartdata\n\ngo 1.26\n' >"$CO/chartdata/go.mod"
c "$CO" chartdata/internal/gen/gen.go "feat: initial (#1)"
c "$CO" chartdata/c.go "feat: the lane (#2)"
git -C "$CO" tag chartdata/v1.0.0
printf 'module example.com/co/chartdata/internal/gen\n\ngo 1.26\n' >"$CO/chartdata/internal/gen/go.mod"
c "$CO" chartdata/internal/gen/go.mod "feat(chartdata)!: move gen into its own module (#3)"
rn "$CO" --repo owner/co --release-commit HEAD --site lane --lane chartdata --version chartdata/v2.0.0
expect "N21 a lane's notes list the commit that carves a nested module out of it" <<'EOF'
### Added

- [**breaking**] Move gen into its own module (#3)

**Full changelog**: https://github.com/owner/co/compare/chartdata/v1.0.0...chartdata/v2.0.0
EOF
git -C "$CO" tag chartdata/v2.0.0
c "$CO" chartdata/internal/gen/gen.go "fix(chartdata): regenerate (#4)"
c "$CO" chartdata/c.go "fix(chartdata): a lane fix (#5)"
rn "$CO" --repo owner/co --release-commit HEAD --site lane --lane chartdata --version chartdata/v2.0.1
expect "N21 and the next notes leave out the module, once carved out" <<'EOF'
### Fixed

- A lane fix (#5)

**Full changelog**: https://github.com/owner/co/compare/chartdata/v2.0.0...chartdata/v2.0.1
EOF

# Ownership is read per commit: notes from a stable tag older than a carve-out
# list the carve-out and leave out a later commit confined to the new module.
PC="$WORK/carve-then-nested"
new_repo "$PC"
mkdir -p "$PC/chartdata/internal/gen"
printf 'module example.com/pc\n\ngo 1.26\n' >"$PC/go.mod"
printf 'module example.com/pc/chartdata\n\ngo 1.26\n' >"$PC/chartdata/go.mod"
printf 'package gen\n' >"$PC/chartdata/internal/gen/gen.go"
c "$PC" chartdata/c.go "feat(chartdata): initial (#1)"
git -C "$PC" tag chartdata/v1.0.0
printf 'module example.com/pc/chartdata/internal/gen\n\ngo 1.26\n' >"$PC/chartdata/internal/gen/go.mod"
c "$PC" chartdata/internal/gen/go.mod "fix(chartdata): move gen into its own module (#2)"
c "$PC" chartdata/internal/gen/gen.go "feat(chartdata)!: regenerate the generator (#3)"
rn "$PC" --repo owner/pc --release-commit HEAD --site lane --lane chartdata --version chartdata/v1.0.1
expect "N22 a lane's notes over a carve-out leave out a later commit confined to the new module" <<'EOF'
### Fixed

- Move gen into its own module (#2)

**Full changelog**: https://github.com/owner/pc/compare/chartdata/v1.0.0...chartdata/v1.0.1
EOF

# With no earlier tag, a breaking carve-out is still the lane's.
FT="$WORK/carve-out-first"
new_repo "$FT"
mkdir -p "$FT/chartdata/internal/gen"
printf 'module example.com/ft\n\ngo 1.26\n' >"$FT/go.mod"
printf 'module example.com/ft/chartdata\n\ngo 1.26\n' >"$FT/chartdata/go.mod"
printf 'package gen\n' >"$FT/chartdata/internal/gen/gen.go"
c "$FT" chartdata/c.go "feat(chartdata): initial (#1)"
printf 'module example.com/ft/chartdata/internal/gen\n\ngo 1.26\n' >"$FT/chartdata/internal/gen/go.mod"
c "$FT" chartdata/internal/gen/go.mod "feat(chartdata)!: move gen into its own module (#2)"
rn "$FT" --repo owner/ft --release-commit HEAD --site lane --lane chartdata --version chartdata/v1.0.0
expect "N22 a lane's first notes list a breaking carve-out" <<'EOF'
### Added

- Initial (#1)
- [**breaking**] Move gen into its own module (#2)
EOF

# A break belongs to the lane its conventional scope names, in the notes as in
# the version: the lane it does not name lists the commit under its own type,
# in the range's order, and the lane it names keeps the break. One commit over
# both lanes is the shape, a generator and the module whose files it generates.
SA="$WORK/scope-attribution"
new_repo "$SA"
mkdir -p "$SA/wiregen" "$SA/chartdata"
printf 'module example.com/sa/wiregen\n\ngo 1.26\n' >"$SA/wiregen/go.mod"
printf 'module example.com/sa/chartdata\n\ngo 1.26\n' >"$SA/chartdata/go.mod"
echo w >"$SA/wiregen/a.go"
c "$SA" chartdata/a.go "feat: initial (#1)"
git -C "$SA" tag wiregen/v1.4.0
git -C "$SA" tag chartdata/v1.1.0
c "$SA" chartdata/b.go "feat(chartdata): an earlier capability (#2)"
echo w >>"$SA/wiregen/w.go"
echo g >>"$SA/chartdata/contract.go"
git -C "$SA" add -A
git -C "$SA" commit -qm "feat(wiregen)!: generate the contract (#3)

BREAKING CHANGE: wiregen takes its routes from a table"
c "$SA" chartdata/d.go "feat(chartdata): a later capability (#4)"
SA_LANES='["wiregen","chartdata"]'
rn "$SA" --repo owner/sa --release-commit HEAD --site lane --lane chartdata \
  --version chartdata/v1.2.0 --go-lanes "$SA_LANES"
expect "N23 the lane the scope does not name lists the break's commit under its own type, in the range's order" <<'EOF'
### Added

- An earlier capability (#2)
- Generate the contract (#3)
- A later capability (#4)

**Full changelog**: https://github.com/owner/sa/compare/chartdata/v1.1.0...chartdata/v1.2.0
EOF
rn "$SA" --repo owner/sa --release-commit HEAD --site lane --lane wiregen \
  --version wiregen/v2.0.0 --go-lanes "$SA_LANES"
expect "N24 and the lane it names renders the break, footer and all" <<'EOF'
### Breaking changes

#### Generate the contract (#3)

Wiregen takes its routes from a table

**Full changelog**: https://github.com/owner/sa/compare/wiregen/v1.4.0...wiregen/v2.0.0
EOF

# A lane that owns nothing of such a commit but a document it embeds already
# reaches git-cliff as a re-handed message, so the withheld break travels that
# path too and the merge has to find the commit's place in the range by the
# message its stripped subject replaced.
SE="$WORK/scope-embedded"
new_repo "$SE"
mkdir -p "$SE/wiregen" "$SE/chartdata"
printf 'module example.com/se/wiregen\n\ngo 1.26\n' >"$SE/wiregen/go.mod"
printf 'module example.com/se/chartdata\n\ngo 1.26\n' >"$SE/chartdata/go.mod"
printf 'package chartdata\n\nimport _ "embed"\n\n//go:embed contract.md\nvar C string\n' >"$SE/chartdata/chartdata.go"
c "$SE" chartdata/contract.md "feat: initial (#1)"
git -C "$SE" tag chartdata/v1.1.0
c "$SE" chartdata/a.go "feat(chartdata): an earlier capability (#2)"
echo w >>"$SE/wiregen/b.go"
echo g >>"$SE/chartdata/contract.md"
git -C "$SE" add -A
git -C "$SE" commit -qm "feat(wiregen)!: regenerate the contract document (#3)

BREAKING CHANGE: wiregen takes its routes from a table"
c "$SE" chartdata/d.go "feat(chartdata): a later capability (#4)"
rn "$SE" --repo owner/se --release-commit HEAD --site lane --lane chartdata \
  --version chartdata/v1.2.0 --go-lanes "$SA_LANES"
expect "N25 a withheld break on an embedded doc's commit is listed under its own type, in the range's order" <<'EOF'
### Added

- An earlier capability (#2)
- Regenerate the contract document (#3)
- A later capability (#4)

**Full changelog**: https://github.com/owner/se/compare/chartdata/v1.1.0...chartdata/v1.2.0
EOF

# Where the scope names a lane the commit changes no file of, the break stays
# in the notes of a lane it did change, as it stays in that lane's version: the
# named lane publishes nothing from the commit, so withholding the break here
# would drop it from every lane's notes.
SU="$WORK/scope-untouched"
new_repo "$SU"
mkdir -p "$SU/wiregen" "$SU/chartdata"
printf 'module example.com/su/wiregen\n\ngo 1.26\n' >"$SU/wiregen/go.mod"
printf 'module example.com/su/chartdata\n\ngo 1.26\n' >"$SU/chartdata/go.mod"
echo w >"$SU/wiregen/a.go"
c "$SU" chartdata/a.go "feat: initial (#1)"
git -C "$SU" tag chartdata/v1.1.0
c "$SU" chartdata/contract.go "feat(wiregen)!: generate the contract (#2)

BREAKING CHANGE: wiregen takes its routes from a table"
rn "$SU" --repo owner/su --release-commit HEAD --site lane --lane chartdata \
  --version chartdata/v2.0.0 --go-lanes "$SA_LANES"
expect "N26 a break scoped to a lane the commit changes no file of stays in the notes of a lane it did change" <<'EOF'
### Breaking changes

#### Generate the contract (#2)

Wiregen takes its routes from a table

**Full changelog**: https://github.com/owner/su/compare/chartdata/v1.1.0...chartdata/v2.0.0
EOF

# The lane a scope names takes the break only where that lane's own release
# counts the commit: a commit changing wiregen/README.md and
# chartdata/contract.go ships nothing from wiregen, so withholding the break
# from chartdata would drop it from every lane's notes, and the run says which
# commit it kept it for.
SD="$WORK/scope-doc-only"
new_repo "$SD"
mkdir -p "$SD/wiregen" "$SD/chartdata"
printf 'module example.com/sd/wiregen\n\ngo 1.26\n' >"$SD/wiregen/go.mod"
printf 'module example.com/sd/chartdata\n\ngo 1.26\n' >"$SD/chartdata/go.mod"
echo w >"$SD/wiregen/a.go"
c "$SD" chartdata/a.go "feat: initial (#1)"
git -C "$SD" tag chartdata/v1.1.0
echo d >>"$SD/wiregen/README.md"
c "$SD" chartdata/contract.go "feat(wiregen)!: generate the contract (#2)

BREAKING CHANGE: wiregen takes its routes from a table"
rn "$SD" --repo owner/sd --release-commit HEAD --site lane --lane chartdata \
  --version chartdata/v2.0.0 --go-lanes "$SA_LANES"
expect "N27 a break scoped to a lane that releases nothing from the commit stays in the notes of the lane that counts it" <<'EOF'
### Breaking changes

#### Generate the contract (#2)

Wiregen takes its routes from a table

**Full changelog**: https://github.com/owner/sd/compare/chartdata/v1.1.0...chartdata/v2.0.0
EOF
grep -qF 'counts no change from it, so these notes keep the break' "$WORK/rn.log" \
  || fail "N27 the run says nothing about the break these notes kept"
ok "N27 and the run names the commit whose break it kept"

# The scope's lane is asked by the walks its own run makes, so a notes run that
# cannot make them refuses rather than picking an arm. The lane's own walk is
# the first git call of that shape, the scope's lane the second.
mkdir -p "$WORK/sd-stub"
cat >"$WORK/sd-stub/git" <<SH
#!/usr/bin/env bash
if [[ "\$*" == *"log --no-merges --root --no-renames"* ]]; then
  n=\$((\$(cat "$WORK/sd-stub/n" 2>/dev/null || echo 0) + 1))
  echo "\$n" >"$WORK/sd-stub/n"
  [ "\$n" -ne 2 ] || exit 92
fi
exec "$(command -v git)" "\$@"
SH
chmod 755 "$WORK/sd-stub/git"
rm -f "$WORK/sd-stub/n"
PATH="$WORK/sd-stub:$PATH" refused "N28 a notes run that cannot ask whether the scope's lane counts the commit" \
  "is a change wiregen counts" "$SD" --repo owner/sd --release-commit HEAD --site lane \
  --lane chartdata --version chartdata/v2.0.0 --go-lanes "$SA_LANES" --out "$WORK/out"
[ "$(cat "$WORK/sd-stub/n" 2>/dev/null || echo 0)" -ge 2 ] \
  || fail "N28 the scope's lane was never walked, so the second call never failed"

# The root takes the same rule: --site go, docker and ts render the root as the
# unit, so a commit the root ships whose scope names a lane is listed under its
# own type here too, and only a lane's own notes carry the break.
SR="$WORK/scope-root"
new_repo "$SR"
mkdir -p "$SR/wiregen"
printf 'module example.com/sr\n\ngo 1.26\n' >"$SR/go.mod"
printf 'module example.com/sr/wiregen\n\ngo 1.26\n' >"$SR/wiregen/go.mod"
c "$SR" root.go "feat: initial (#1)"
git -C "$SR" tag v1.0.0
echo w >>"$SR/wiregen/b.go"
c "$SR" root.go "feat(wiregen)!: generate the contract (#2)

BREAKING CHANGE: wiregen takes its routes from a table"
rn "$SR" --repo owner/sr --release-commit HEAD --site go --version v1.1.0 --go-lanes '["wiregen"]'
expect "N29 the root lists a break its scope gives a lane under the commit's own type" <<'EOF'
### Added

- Generate the contract (#2)

**Full changelog**: https://github.com/owner/sr/compare/v1.0.0...v1.1.0
EOF

# The rest of the range is read from git too, so a run that cannot read those
# messages refuses rather than rendering notes that may carry another lane's
# break, as compute.sh refuses the version.
mkdir -p "$WORK/ml-stub"
cat >"$WORK/ml-stub/git" <<SH
#!/usr/bin/env bash
[[ "\$*" != *"log -z --reverse --format=%H%n%B"* ]] || exit 92
exec "$(command -v git)" "\$@"
SH
chmod 755 "$WORK/ml-stub/git"
PATH="$WORK/ml-stub:$PATH" refused "N30 a notes run whose commit messages git cannot read" \
  "cannot read the commit messages of" "$SR" --repo owner/sr --release-commit HEAD --site go \
  --version v1.1.0 --go-lanes '["wiregen"]' --out "$WORK/out"

echo "PASS: render-notes ($CHECKS checks)"
