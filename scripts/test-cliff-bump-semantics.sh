#!/usr/bin/env bash
# Regression probe for the git-cliff behaviours the release gate relies on and
# upstream does not document (issues #816, #1570): exclude_paths globbing, the
# --unreleased --bumped-version base anchoring self-release.yaml runs, the
# stable tag_pattern and the nested-module lane scoping (states A to J), the
# synced notes template (T0 to T4), and the channels and release arithmetic of
# actions/git-cliff-version/compute.sh (M to R, S1 to S19). Runs in the scripts
# CI job, so a git-cliff pin bump re-runs it against the new binary.
# CLIFF_BIN=/path/to/git-cliff skips the download.
set -euo pipefail

# Hermetic git: a global `tag.gpgsign true` turns each bare `git tag` below
# into a signed tag that opens an editor and hangs the probe, so the probe
# reads per-repo config only.
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CFG="$ROOT/configs/cliff-stable.toml"
WORK="$(mktemp -d /tmp/cliff-probe.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

fail() {
  echo "FAIL: $*" >&2
  exit 1
}

# ── Pin consistency: every CLIFF_VERSION and CLIFF_SHA256 must agree ────────
# Each install site pins version and tarball sha256 as a pair. Four checks,
# each blind to the others' drift: uniqueness; site count (an added or removed
# site must bump EXPECTED_SITES, which a symmetric pair removal would pass);
# the `sha256sum -c` gate line per site; and the Renovate manager shape, whose
# regex below mirrors cplieger/.github default.json's custom.git-cliff manager
# (a broken annotation or depName freezes that site). Pin files are
# discovered, so a new site in a new file cannot hide.
EXPECTED_SITES=8
mapfile -t PIN_FILES < <(
  grep -rlE 'CLIFF_VERSION[=:]' "$ROOT/.github" "$ROOT/actions" | sort
)
[ "${#PIN_FILES[@]}" -ge 5 ] || fail "pin-file discovery found only ${#PIN_FILES[@]} files (expected the release/docker-release/self-release/promote workflows + the composite action at minimum)"
mapfile -t pins < <(
  grep -rhoE 'CLIFF_VERSION[=:] *"?v[0-9][0-9.]*' "${PIN_FILES[@]}" \
    | grep -oE 'v[0-9][0-9.]*' | sort -u
)
[ "${#pins[@]}" -eq 1 ] || fail "CLIFF_VERSION pins disagree across workflows/action: ${pins[*]}"
VERSION="${pins[0]}"
mapfile -t shas < <(
  grep -rhoE 'CLIFF_SHA256[=:] *"?[a-f0-9]{64}' "${PIN_FILES[@]}" \
    | grep -oE '[a-f0-9]{64}' | sort -u
)
[ "${#shas[@]}" -eq 1 ] || fail "CLIFF_SHA256 pins disagree across workflows/action: ${shas[*]}"
SHA256="${shas[0]}"
# Per-class counts. N_SHA additionally guards well-formedness: a malformed
# sha (63 hex chars) falls out of the {64} scan while the remaining sites
# still "agree" on uniqueness.
N_VER=$(grep -rhoE 'CLIFF_VERSION[=:] *"?v[0-9][0-9.]*' "${PIN_FILES[@]}" | wc -l)
N_SHA=$(grep -rhoE 'CLIFF_SHA256[=:] *"?[a-f0-9]{64}' "${PIN_FILES[@]}" | wc -l)
N_GATE=$(grep -rh 'CLIFF_SHA256' "${PIN_FILES[@]}" | grep -c 'sha256sum -c' || true)
N_ANNOT=$(grep -rh 'renovate: datasource=custom\.git-cliff depName=orhun/git-cliff' "${PIN_FILES[@]}" | grep -c . || true)
[ "$N_VER" -eq "$EXPECTED_SITES" ] || fail "expected $EXPECTED_SITES CLIFF_VERSION pins, found $N_VER — a site was added or removed; review it, then update EXPECTED_SITES here"
[ "$N_SHA" -eq "$EXPECTED_SITES" ] || fail "expected $EXPECTED_SITES well-formed CLIFF_SHA256 pins, found $N_SHA (a site's sha line is missing or malformed)"
[ "$N_GATE" -eq "$EXPECTED_SITES" ] || fail "expected $EXPECTED_SITES 'sha256sum -c' gate lines referencing CLIFF_SHA256, found $N_GATE (a site installs without verifying)"
[ "$N_ANNOT" -eq "$EXPECTED_SITES" ] || fail "expected $EXPECTED_SITES custom.git-cliff renovate annotations, found $N_ANNOT (a site will not auto-update, and a wrong depName bypasses the digest-only no-automerge rule)"
# Structural check: the annotation and its version/sha lines must be
# ADJACENT in the exact shape the Renovate manager matches — co-located
# counts alone cannot see an annotation separated from its pins.
N_BLOCKS=$(
  python3 - "${PIN_FILES[@]}" <<'PY'
import re, sys
pat = re.compile(
    r"#\s*renovate:\s*datasource=custom\.git-cliff\s+depName=orhun/git-cliff\s*\n"
    r"\s*CLIFF_VERSION[=:]\s*['\"]?[^'\"\s]+['\"]?\s*\n"
    r"\s*CLIFF_SHA256[=:]\s*['\"]?[a-f0-9]{64}"
)
print(sum(len(pat.findall(open(f, encoding="utf-8").read())) for f in sys.argv[1:]))
PY
)
[ "$N_BLOCKS" -eq "$EXPECTED_SITES" ] || fail "expected $EXPECTED_SITES complete annotation+version+sha blocks (Renovate manager shape), found $N_BLOCKS"
echo "pinned git-cliff: $VERSION / sha256 ${SHA256:0:12}… ($EXPECTED_SITES sites: consistent, paired, gated, manager-matched)"

# ── Binary: reuse CLIFF_BIN if provided, else download the pinned release ───
# The download verifies the SAME pinned digest the workflows enforce, so a
# Renovate bump whose digest does not match the actual asset fails here, in
# this repo's own PR gate, before it can reach any consumer.
if [ -n "${CLIFF_BIN:-}" ]; then
  CLIFF="$CLIFF_BIN"
else
  curl -fsSL --retry 7 --retry-max-time 150 --retry-all-errors -o "$WORK/git-cliff.tgz" \
    "https://github.com/orhun/git-cliff/releases/download/${VERSION}/git-cliff-${VERSION#v}-x86_64-unknown-linux-gnu.tar.gz"
  echo "${SHA256}  ${WORK}/git-cliff.tgz" | sha256sum -c -
  tar xzf "$WORK/git-cliff.tgz" -C "$WORK" --strip-components=1 "git-cliff-${VERSION#v}/git-cliff"
  CLIFF="$WORK/git-cliff"
fi
"$CLIFF" --version >/dev/null || fail "git-cliff binary unusable"

bump() { (cd "$1" && "$CLIFF" --config "$CFG" --unreleased --bumped-version 2>/dev/null); }
render() { (cd "$1" && "$CLIFF" --config "$CFG" --unreleased --strip header 2>/dev/null); }

assert_eq() { # actual expected label
  [ "$1" = "$2" ] || fail "$3: expected '$2', got '$1'"
  echo "ok: $3 -> $1"
}

assert_log() { # needle label: the last compute.sh run's own log, stdout and stderr
  case "$(cat "$WORK/compute.log")" in
    *"$1"*) echo "ok: $2" ;;
    *) fail "$2: compute.sh logged no '$1'" ;;
  esac
}

R="$WORK/repo"
mkdir -p "$R"
git -C "$R" init -q -b main
git -C "$R" config user.email probe@ci.local
git -C "$R" config user.name probe
git -C "$R" config commit.gpgsign false

c() { # path message
  mkdir -p "$R/$(dirname "$1")"
  echo "x$RANDOM" >>"$R/$1"
  git -C "$R" add -A
  git -C "$R" commit -qm "$2"
}

# ── Baseline ────────────────────────────────────────────────────────────────
c src/main.go "feat: initial"
git -C "$R" tag v1.0.0

# ── State A: unreleased set fully excluded -> anchor at latest tag ──────────
c .github/workflows/ci.yaml "chore(deps): update ci digest to aaaaaaa"
c README.md "fix: readme-only edit"
c web/package-lock.json "chore(deps): lock file maintenance"
c docs/images/header.webp "fix: refresh the header screenshot"
c docs/detail.png "fix: crop the settings screenshot"
assert_eq "$(bump "$R")" "v1.0.0" "A: excluded-only unreleased set anchors at latest tag"

# ── State B: real changes among excluded ones -> patch bump + clean render ──
c nested/compose.yaml "fix: nested compose is included (bare patterns root-anchored)"
echo "y" >>"$R/.github/workflows/ci.yaml"
echo "y" >>"$R/src/main.go"
git -C "$R" add -A
git -C "$R" commit -qm "fix: mixed excluded plus shipped path stays included"
c src/feature.go "feat: real feature"
c src/sec.go "sec: real hardening"
c Dockerfile "chore(deps): update alpine docker tag to v9.99"
assert_eq "$(bump "$R")" "v1.1.0" "B: feat among filtered commits bumps minor"
OUT="$(render "$R")"
echo "$OUT" | grep -q "Nested compose is included" || fail "B: root-anchored bare pattern wrongly matched nested path"
echo "$OUT" | grep -q "Mixed excluded plus shipped" || fail "B: mixed commit was excluded"
echo "$OUT" | grep -q "Update alpine docker tag" && fail "B: a deps-scoped commit rendered in the notes"
echo "$OUT" | grep -q "Readme-only edit" && fail "B: **/*.md exclusion not applied"
echo "$OUT" | grep -q "ci digest" && fail "B: .github/ exclusion not applied"
echo "$OUT" | grep -q "lock file maintenance" && fail "B: **/package-lock.json exclusion not applied"
echo "$OUT" | grep -q '<!--' && fail "B: sort-key comment residue in rendered notes"
pos() { echo "$OUT" | grep -n "^### $1" | cut -d: -f1; }
P_SEC="$(pos Security)" P_ADD="$(pos Added)" P_FIX="$(pos Fixed)"
[ -n "$P_SEC" ] && [ -n "$P_ADD" ] && [ -n "$P_FIX" ] \
  || fail "B: missing sections (Security=$P_SEC Added=$P_ADD Fixed=$P_FIX)"
{ [ "$P_SEC" -lt "$P_ADD" ] && [ "$P_ADD" -lt "$P_FIX" ]; } \
  || fail "B: section order wrong (Security=$P_SEC Added=$P_ADD Fixed=$P_FIX)"
echo "ok: B render (inclusion, exclusion, mixed commit, ordering, no residue)"

# ── States C to E: the --unreleased anchoring self-release.yaml relies on ────
# ── State C: latest tag's window fully filtered -> still anchors on it ──────
git -C "$R" tag v1.1.0
c .github/workflows/ci.yaml "chore(deps): update ci digest to bbbbbbb"
git -C "$R" tag v1.1.1 # phantom-era artifact: tag whose whole window is excluded
assert_eq "$(bump "$R")" "v1.1.1" "C: anchors on latest tag despite fully-filtered window"

# ── State D: real fix above the filtered-window tag -> next patch, no collision
c src/main.go "fix: real fix above filtered-window tag"
assert_eq "$(bump "$R")" "v1.1.2" "D: bumps past filtered-window tag without collision"

# ── State E: behind an existing newer tag (dispatch/replay shape) ───────────
git -C "$R" tag v1.1.2
git -C "$R" checkout -q v1.1.0
assert_eq "$(bump "$R")" "v1.1.2" "E: behind newer tag anchors on newest repo tag (guard contains it)"
git -C "$R" checkout -q main

# ── State F: bootstrap (no tags) -> initial_tag ─────────────────────────────
B="$WORK/boot"
mkdir -p "$B"
git -C "$B" init -q -b main
git -C "$B" config user.email probe@ci.local
git -C "$B" config user.name probe
git -C "$B" config commit.gpgsign false
echo x >"$B/main.go"
git -C "$B" add -A
git -C "$B" commit -qm "feat: initial"
assert_eq "$(bump "$B")" "v1.0.0" "F: bootstrap falls back to [bump].initial_tag"

# ── State G: prefixed component tag must not poison the version base ────────
# tag_pattern is a REGEX; unanchored ("v[0-9].*") it also matches a prefixed
# tag like "yamlenv/v9.9.9" (a nested Go module / component release), and
# --bumped-version then derives the ROOT next version from it (observed:
# "yamlenv/v9.9.10"). The anchored pattern ("^v[0-9]") must keep such tags
# invisible: the root lane bumps from its own latest vX.Y.Z only.
git -C "$R" tag yamlenv/v9.9.9
c src/main.go "fix: real fix with component tag present"
assert_eq "$(bump "$R")" "v1.1.3" "G: prefixed component tag invisible to root version base"

# ── Nested-module release lanes ─────────────────────────────────────────────
# A lane repo: root module + one nested module dir ("yamlenv"), each with its
# own tag universe. These states pin git-cliff's scoping under the tag
# patterns, path filters and lane initial tag compute.sh and render-notes.sh
# pass.
L="$WORK/lanes"
mkdir -p "$L"
git -C "$L" init -q -b main
git -C "$L" config user.email probe@ci.local
git -C "$L" config user.name probe
git -C "$L" config commit.gpgsign false
lc() { # path message (lane repo commit)
  mkdir -p "$L/$(dirname "$1")"
  echo "x$RANDOM" >>"$L/$1"
  git -C "$L" add -A
  git -C "$L" commit -qm "$2"
}
# The two tag patterns compute.sh passes: stable versions only, anchored at
# both ends, so a lane tag and a -dev.N tag are both invisible to the base.
ROOT_PAT='^v[0-9]+\.[0-9]+\.[0-9]+$'
LANE_PAT='^yamlenv/v[0-9]+\.[0-9]+\.[0-9]+$'
lane_root_bump() { (cd "$L" && "$CLIFF" --config "$CFG" --unreleased --bumped-version --tag-pattern "$ROOT_PAT" --exclude-path 'yamlenv/**' 2>/dev/null); }
lane_bump() { (cd "$L" && GIT_CLIFF__BUMP__INITIAL_TAG='yamlenv/v1.0.0' "$CLIFF" --config "$CFG" --unreleased --bumped-version --tag-pattern "$LANE_PAT" --include-path 'yamlenv/**' 2>/dev/null); }

# ── State H: lane commits never bump the root lane ──────────────────────────
lc src/main.go "feat: initial"
git -C "$L" tag v1.0.0
git -C "$L" tag yamlenv/v1.0.0 # co-located: one push released both lanes
lc yamlenv/y.go "feat: lane-only feature"
assert_eq "$(lane_root_bump)" "v1.0.0" "H1: lane-only commits leave root at latest (release=false analog)"
lc src/main.go "fix: root fix"
assert_eq "$(lane_root_bump)" "v1.0.1" "H2: root bump ignores the lane feat (patch, not minor)"
# Stale-config defense: under a deliberately UNANCHORED config, the explicit
# CLI --tag-pattern must still keep the root version string lane-clean.
sed 's/^tag_pattern = .*/tag_pattern = "v[0-9].*"/' "$CFG" >"$WORK/cliff-unanchored.toml"
# A sed that matched nothing would test the anchored config against itself.
grep -q 'tag_pattern = .v\[0-9\]\.\*.' "$WORK/cliff-unanchored.toml" || fail "H3: the unanchored fixture config was not produced (sed matched no tag_pattern line)"
UNANCH="$(cd "$L" && "$CLIFF" --config "$WORK/cliff-unanchored.toml" --unreleased --bumped-version --tag-pattern "$ROOT_PAT" --exclude-path 'yamlenv/**' 2>/dev/null)"
assert_eq "$UNANCH" "v1.0.1" "H3: CLI --tag-pattern overrides an unanchored stale config"

# ── State I: nested lane computes from its own tag universe ──────────────────
assert_eq "$(lane_bump)" "yamlenv/v1.1.0" "I1: lane bumps minor from its own tag; root commits invisible"
git -C "$L" tag yamlenv/v1.1.0
lc src/main.go "feat: root-only feature"
assert_eq "$(lane_bump)" "yamlenv/v1.1.0" "I2: root-only commits leave lane at latest (release=false analog)"
LB="$WORK/lane-boot"
mkdir -p "$LB"
git -C "$LB" init -q -b main
git -C "$LB" config user.email probe@ci.local
git -C "$LB" config user.name probe
git -C "$LB" config commit.gpgsign false
mkdir -p "$LB/src" "$LB/yamlenv"
echo x >"$LB/src/main.go"
git -C "$LB" add -A
git -C "$LB" commit -qm "feat: initial"
git -C "$LB" tag v1.0.0
echo y >"$LB/yamlenv/y.go"
git -C "$LB" add -A
git -C "$LB" commit -qm "feat: introduce nested module"
BOOT="$(cd "$LB" && GIT_CLIFF__BUMP__INITIAL_TAG='yamlenv/v1.0.0' "$CLIFF" --config "$CFG" --unreleased --bumped-version --tag-pattern "$LANE_PAT" --include-path 'yamlenv/**' 2>/dev/null)"
assert_eq "$BOOT" "yamlenv/v1.0.0" "I3: lane bootstrap via GIT_CLIFF__BUMP__INITIAL_TAG (no lane tag yet)"
# H4 (root lane in a repo with NO tags at all, lane commits only): must fall
# back to the config initial_tag with exit 0, never emit empty or fail.
NOTAG="$WORK/notag"
mkdir -p "$NOTAG/yamlenv"
git -C "$NOTAG" init -q -b main
git -C "$NOTAG" config user.email probe@ci.local
git -C "$NOTAG" config user.name probe
git -C "$NOTAG" config commit.gpgsign false
echo y >"$NOTAG/yamlenv/y.go"
git -C "$NOTAG" add -A
git -C "$NOTAG" commit -qm "feat: introduce lane in tagless repo"
NOTAG_ROOT="$(cd "$NOTAG" && "$CLIFF" --config "$CFG" --unreleased --bumped-version --tag-pattern "$ROOT_PAT" --exclude-path 'yamlenv/**' 2>/dev/null)"
assert_eq "$NOTAG_ROOT" "v1.0.0" "H4: tagless repo with lanes falls back to initial_tag (never empty)"

# ── State J: notes are cross-lane clean, config excludes still merged ───────
lc yamlenv/y.go "feat: lane feature for notes"
lc src/main.go "fix: root fix for notes"
lc README.md "fix: readme-only edit for notes"
LNOTES="$(cd "$L" && "$CLIFF" --config "$CFG" --unreleased --tag 'yamlenv/v9.9.9' --tag-pattern "$LANE_PAT" --include-path 'yamlenv/**' --strip header 2>/dev/null)"
echo "$LNOTES" | grep -q "Lane feature for notes" || fail "J: lane notes missing the lane commit"
echo "$LNOTES" | grep -q "Root fix for notes" && fail "J: lane notes leaked a root commit"
RNOTES="$(cd "$L" && "$CLIFF" --config "$CFG" --unreleased --tag 'v9.9.9' --tag-pattern "$ROOT_PAT" --exclude-path 'yamlenv/**' --strip header 2>/dev/null)"
echo "$RNOTES" | grep -q "Root fix for notes" || fail "J: root notes missing the root commit"
echo "$RNOTES" | grep -q "Lane feature for notes" && fail "J: root notes leaked a lane commit"
echo "$RNOTES" | grep -q "Readme-only edit" && fail "J: config exclude_paths not merged under CLI path flags"
echo "ok: J notes cross-lane hygiene (lane/root separation + config excludes merged)"

# ── Template states: the synced notes body ──────────────────────────────────
# Both tier configs must render identically; only [bump] may differ.
cmp -s <(sed '1,/^\[changelog\]/d' "$CFG") <(sed '1,/^\[changelog\]/d' "$ROOT/configs/cliff-alpha.toml") \
  || fail "T0: cliff-stable.toml and cliff-alpha.toml differ outside [bump]"
echo "ok: T0 both tier configs share [changelog] and [git]"
N="$WORK/notes"
mkdir -p "$N"
git -C "$N" init -q -b main
git -C "$N" config user.email probe@ci.local
git -C "$N" config user.name probe
git -C "$N" config commit.gpgsign false
nc() { # path message (notes repo commit)
  mkdir -p "$N/$(dirname "$1")"
  echo "x$RANDOM" >>"$N/$1"
  git -C "$N" add -A
  git -C "$N" commit -qm "$2"
}
nc src/main.go "feat: initial"
git -C "$N" tag v1.0.0
nc src/a.go "fix: handle empty input (#2)"
nc src/b.go "perf: faster scan (#3)"
nc src/c.go "sec: escape the header (#4)"
nc Dockerfile "chore(deps): update alpine docker tag to v3.24 (#5)"
nc go.mod "fix(deps): update module example.com/dep to v1.2.0 (#6)"
nc src/d.go "feat!: footerless break (#7)"
nc src/e.go "feat(api)!: drop the v1 route (#8)

BREAKING CHANGE: call /v2 instead"
nc src/f.go "an unconventional subject (#9)"
notes() { (cd "$N" && "$CLIFF" --config "$CFG" --unreleased --tag v2.0.0 --strip header 2>/dev/null); }
want_notes='
### Breaking changes

#### Drop the v1 route (#8)

Call /v2 instead

### Security

- Escape the header (#4)

### Added

- [**breaking**] Footerless break (#7)

### Fixed

- Handle empty input (#2)

### Performance

- Faster scan (#3)

### Changed

- An unconventional subject (#9)'
assert_eq "$(notes)" "$want_notes" "T1: deps-scoped commits stay out, sections run Security to Changed, a footer-bearing breaking commit renders once"
git -C "$N" tag v2.0.0
nc go.mod "fix(deps): update module example.com/dep to v1.2.1 (#10)"
assert_eq "$(cd "$N" && "$CLIFF" --config "$CFG" --unreleased --bumped-version 2>/dev/null)" "v2.0.1" "T3: a fix(deps) commit still bumps a patch"
nc src/g.go "feat!: only a footer-bearing feature (#11)

BREAKING CHANGE: migrate first"
assert_eq "$(notes)" '
### Breaking changes

#### Only a footer-bearing feature (#11)

Migrate first' "T4: a group left holding only a footer-bearing commit renders no heading"

# ── Channel states: the action's compute.sh, run in fixture repos ────────────
# compute.sh is the one owner of the tag universe and the dev counter, so
# these states execute it rather than restate its arithmetic.
ACTION="$ROOT/actions/git-cliff-version/compute.sh"
[ -f "$ACTION" ] || fail "compute.sh not found at $ACTION"
# The fixtures' roots version as a go root unless a state says otherwise.
export REPO_TYPE=go
compute_tb() { # <repo> <channel> <pending-version> <pending-in-range> <pending-commit> [lane] [go-lanes]
  local repo="$1" channel="$2" outfile
  outfile="$(mktemp "$WORK/compute-out.XXXXXX")"
  (
    cd "$repo" && GIT_CLIFF_CONFIG="$CFG" CLIFF_BIN="$CLIFF" GITHUB_OUTPUT="$outfile" \
      CHANNEL="$channel" PENDING_VERSION="$3" PENDING_IN_RANGE="$4" PENDING_COMMIT="$5" \
      LANE="${6:-}" GO_LANES_JSON="${7:-[]}" bash "$ACTION" >"$WORK/compute.log" 2>&1
  ) || fail "compute.sh failed in $repo (channel=$channel pending=${3:-<none>} in-range=$4 pending-commit=${5:-<none>} lane=${6:-<none>}): $(cat "$WORK/compute.log")"
  read_outputs "$outfile"
  [ -n "$OUT_BASE" ] || fail "compute.sh wrote no base output in $repo"
}
compute() { # <repo> <channel> [lane] [go-lanes]: nothing pending
  compute_tb "$1" "$2" "" false "" "${3:-}" "${4:-}"
}
read_outputs() { # <GITHUB_OUTPUT file> -> OUT_* variables
  local line
  OUT_BASE="" OUT_DEV="" OUT_LATEST="" OUT_ANCHOR="" OUT_RELEASE=""
  OUT_H_TAG="" OUT_FROM="" OUT_LEVEL="" OUT_REFUSAL="" OUT_REFUSAL_CODE=""
  OUT_FILE="$1"
  while IFS= read -r line; do
    case "$line" in
      base=*) OUT_BASE="${line#base=}" ;;
      dev_version=*) OUT_DEV="${line#dev_version=}" ;;
      latest=*) OUT_LATEST="${line#latest=}" ;;
      anchor_sha=*) OUT_ANCHOR="${line#anchor_sha=}" ;;
      release=*) OUT_RELEASE="${line#release=}" ;;
      h_tag=*) OUT_H_TAG="${line#h_tag=}" ;;
      range_from=*) OUT_FROM="${line#range_from=}" ;;
      change_level=*) OUT_LEVEL="${line#change_level=}" ;;
      declared_refusal=*) OUT_REFUSAL="${line#declared_refusal=}" ;;
      declared_refusal_code=*) OUT_REFUSAL_CODE="${line#declared_refusal_code=}" ;;
    esac
  done <"$1"
}
mkfixture() { # <name> -> path
  local d="$WORK/$1"
  mkdir -p "$d"
  git -C "$d" init -q -b main
  git -C "$d" config user.email probe@ci.local
  git -C "$d" config user.name probe
  git -C "$d" config commit.gpgsign false
  printf '%s\n' "$d"
}
fc() { # <repo> <path> <message>
  mkdir -p "$1/$(dirname "$2")"
  echo "x$RANDOM" >>"$1/$2"
  git -C "$1" add -A
  git -C "$1" commit -qm "$3"
}
fcm() { # <repo> <message> <path>...: one commit changing every path
  local repo="$1" message="$2" p
  shift 2
  for p in "$@"; do
    mkdir -p "$repo/$(dirname "$p")"
    echo "x$RANDOM" >>"$repo/$p"
  done
  git -C "$repo" add -A
  git -C "$repo" commit -qm "$message"
}
# refs/remotes/origin/main stands in for the remote-tracking ref a fetch-depth 0
# checkout carries, which a dev run needs.
publish_main() { git -C "$1" update-ref refs/remotes/origin/main refs/heads/main; }
promote() { # <repo> <dev commit T> -> R: tree T, parents [main, T], main fast-forwarded to it
  local r
  r=$(git -C "$1" commit-tree "$2^{tree}" -p "$(git -C "$1" rev-parse main)" -p "$2" -m "release: promote dev into main")
  git -C "$1" checkout -q main
  git -C "$1" merge -q --ff-only "$r"
  publish_main "$1"
  printf '%s\n' "$r"
}
refused() { # <label> <expected message fragment> <repo> <compute.sh args and env...>
  local label="$1" want="$2" repo="$3" rc=0
  shift 3
  : >"$WORK/refused.out"
  (cd "$repo" && env GIT_CLIFF_CONFIG="$CFG" CLIFF_BIN="$CLIFF" GITHUB_OUTPUT="$WORK/refused.out" \
    "$@" >"$WORK/refused.log" 2>&1) || rc=$?
  [ "$rc" -ne 0 ] || fail "$label: compute.sh accepted it"
  grep -qF -- "$want" "$WORK/refused.log" || fail "$label: refusal does not say '$want': $(cat "$WORK/refused.log")"
  echo "ok: $label -> refused (rc $rc)"
}
assert_refused_output() { # <expected output line> <label>: the last refused run's $GITHUB_OUTPUT
  grep -qxF -- "$1" "$WORK/refused.out" \
    || fail "$2: the aborted run's outputs carry no '$1': $(cat "$WORK/refused.out")"
  echo "ok: $2 -> $1"
}
# An empty output is read as an empty line and not as a missing one, so the line itself is
# asserted: a variable the suite initialises to "" answers the same on a run that wrote nothing.
assert_output_has() { # <expected output line> <label>: the last computed run's $GITHUB_OUTPUT
  grep -qxF -- "$1" "$OUT_FILE" \
    || fail "$2: the run's outputs carry no '$1': $(cat "$OUT_FILE")"
  echo "ok: $2 -> $1"
}

# ── State ZM: the major the module path declares decides the version's major ─
# A lane whose go.mod declares /vN publishes inside vN: Go resolves that path at vN tags alone, so
# a version numbered outside it is a tag `go get` refuses on sight. Reproduced from cplieger/go's
# own failing run: httpserver declares /v2 with httpserver/v1.5.0 as its only stable tag, and a
# major-level range numbered httpserver/v1.5.1.
ZM=$(mkfixture chan-zm)
mkdir -p "$ZM/httpserver"
printf 'module github.com/cplieger/go/httpserver/v2\n\ngo 1.25\n' >"$ZM/httpserver/go.mod"
mkdir -p "$ZM/envx"
printf 'module github.com/cplieger/go/envx/v2\n\ngo 1.25\n' >"$ZM/envx/go.mod"
fc "$ZM" httpserver/a.go "feat: initial"
git -C "$ZM" tag httpserver/v1.5.0
git -C "$ZM" tag envx/v1.2.0
fc "$ZM" httpserver/b.go "feat!: drop the old constructor"
fc "$ZM" envx/b.go "feat!: rename the loader"
publish_main "$ZM"
compute "$ZM" stable httpserver '["httpserver","envx"]'
assert_eq "$OUT_LEVEL" "major" "ZM1: the range's change level is major"
assert_eq "$OUT_BASE" "httpserver/v2.0.0" \
  "ZM2: the first stable inside the declared /v2 is v2.0.0, not a patch of the v1 tag"
assert_eq "$OUT_RELEASE" "true" "ZM3: and it is a release, since it is not the latest tag"
compute "$ZM" stable envx '["httpserver","envx"]'
assert_eq "$OUT_BASE" "envx/v2.0.0" "ZM4: the second lane of the same run is numbered the same way"
compute "$ZM" dev httpserver '["httpserver","envx"]'
assert_eq "$OUT_DEV" "httpserver/v2.0.0-dev.1" "ZM5: the dev build is numbered inside the declared major too"
assert_eq "$OUT_REFUSAL" "" "ZM6: a version the declared path can carry is no refusal"
assert_output_has "declared_refusal_code=" \
  "ZM6: and the code output is written empty beside it, so a consumer reads the pair as one"
# The clamp is the rule's other half and binds every root: a root declaring /vN whose stable tags
# are all below it releases inside it. An app's root is exempt from the refusal alone, so the
# exemption cannot stop the clamp from raising such a root into the major its own path declares.
ZMR=$(mkfixture chan-zm-root)
printf 'module github.com/cplieger/app/v2\n\ngo 1.25\n' >"$ZMR/go.mod"
fc "$ZMR" main.go "feat: initial"
git -C "$ZMR" tag v1.5.0
fc "$ZMR" cmd.go "feat!: rename the flag"
publish_main "$ZMR"
compute "$ZMR" stable "" '[]'
assert_eq "$OUT_BASE" "v2.0.0" "ZM7: a go root declaring /v2 above its stable tags releases inside it"
assert_eq "$OUT_REFUSAL" "" "ZM8: and the clamp refuses nothing, the version being inside the declared major"
REPO_TYPE=docker compute "$ZMR" stable "" '[]'
assert_eq "$OUT_BASE" "v2.0.0" "ZM9: an app's root is clamped the same way, its exemption covering the refusal alone"
assert_eq "$OUT_REFUSAL" "" "ZM10: and nothing is refused there either"

# ── State ZN: a version outside the declared major is refused, not renumbered ─
# Once a lane's stable tag already sits inside the declared /vN, a major-level range computes
# vN+1, which that path cannot carry. Both alternatives publish a lie: numbering the break inside
# vN calls it a minor, and tagging vN+1 on a /vN path is a tag `go get` refuses on sight. So the
# version stands and the condition travels as its own output, for each channel's caller to refuse.
ZN=$(mkfixture chan-zn)
mkdir -p "$ZN/envx"
printf 'module github.com/cplieger/go/envx/v2\n\ngo 1.25\n' >"$ZN/envx/go.mod"
fc "$ZN" envx/a.go "feat: initial"
git -C "$ZN" tag envx/v2.0.0
publish_main "$ZN"
git -C "$ZN" branch dev
git -C "$ZN" checkout -q dev
fc "$ZN" envx/b.go "feat!: drop the old loader"
MAJOR_CODE="module-path.major-outside"
ZN_REFUSAL="envx/go.mod module path 'github.com/cplieger/go/envx/v2' must end in /v3 to release envx/v3.0.0 (Go semantic import versioning). Add the /v3 suffix to the module directive and rewrite internal imports, then re-release. A breaking marker whose conventional-commit scope names no lane, or names a lane whose own release counts no change from that commit, raises this version too, and where that is the subject in the range, this module's own API may be unchanged and the path move is not the fix."
# A prerelease numbered on that same base is outside the declared path too, so the dev channel
# carries the refusal rather than leaving it for the promotion to discover. A lane whose stable
# tag is still below the declared major hides it (ZM5), which is why the stable channel alone
# would have missed this.
compute_tb "$ZN" dev "" false "" envx '["envx"]'
assert_eq "$OUT_DEV" "envx/v3.0.0-dev.1" "ZN1: the dev build is numbered on the v3 base"
assert_eq "$OUT_REFUSAL" "$ZN_REFUSAL" "ZN2: and the dev channel carries the refusal"
assert_eq "$OUT_REFUSAL_CODE" "$MAJOR_CODE" \
  "ZN2: with the code of its class beside it, which a consumer keys on instead of the sentence"
assert_log "::warning::[${MAJOR_CODE}] ${ZN_REFUSAL}" "ZN3: the dev run annotates both, so its author reads it in the run"
ZNR=$(promote "$ZN" "$(git -C "$ZN" rev-parse dev)")
[ -n "$ZNR" ] || fail "ZN: the promotion built no R"
compute_tb "$ZN" stable "" true "" envx '["envx"]'
assert_eq "$OUT_LEVEL" "major" "ZN4: the promoted range's change level is major"
assert_eq "$OUT_BASE" "envx/v3.0.0" "ZN5: the computed version stands, since clamping it into /v2 would publish a break as a minor"
assert_eq "$OUT_REFUSAL" "$ZN_REFUSAL" \
  "ZN6: the refusal names the file, the declared path, the major it must end in, the import rewrite, and the two cases where a breaking marker not scoped to this lane still raises this version"
assert_eq "$OUT_REFUSAL_CODE" "$MAJOR_CODE" "ZN6: and the stable channel carries the same code"
assert_log "::warning::[${MAJOR_CODE}] ${ZN_REFUSAL}" "ZN7: the stable run annotates it too, rather than leaving the log silent until the tag step"

# ── State ZQ: a module path with no suffix carries v0 and v1 alone ──────────
# The same rule read the other way round. Go resolves a path with no /vN suffix at v0 and v1 tags
# only, so a library lane already tagged v1 whose range computes v2 is outside its own path for
# the same reason a /v2 lane computing v3 is. An app keeps the plain repository path at every
# major (docker-release.yaml's root check), so a `docker` root is the rule's one exemption and
# every other root type is bound as a lane is, whichever job cuts its vX.Y.Z tag.
ZQ=$(mkfixture chan-zq)
printf 'module github.com/cplieger/app\n\ngo 1.25\n' >"$ZQ/go.mod"
mkdir -p "$ZQ/chartdata"
printf 'module github.com/cplieger/app/chartdata\n\ngo 1.25\n' >"$ZQ/chartdata/go.mod"
fc "$ZQ" main.go "feat: initial"
fc "$ZQ" chartdata/a.go "feat: initial lane"
git -C "$ZQ" tag v1.0.0
git -C "$ZQ" tag chartdata/v1.0.0
publish_main "$ZQ"
git -C "$ZQ" branch dev
git -C "$ZQ" checkout -q dev
fc "$ZQ" chartdata/b.go "feat!: drop the old series type"
fc "$ZQ" main.go "feat!: rename the flag"
ZQ_LANE_REFUSAL="chartdata/go.mod module path 'github.com/cplieger/app/chartdata' must end in /v2 to release chartdata/v2.0.0 (Go semantic import versioning). Add the /v2 suffix to the module directive and rewrite internal imports, then re-release. A breaking marker whose conventional-commit scope names no lane, or names a lane whose own release counts no change from that commit, raises this version too, and where that is the subject in the range, this module's own API may be unchanged and the path move is not the fix."
ZQ_ROOT_REFUSAL="go.mod module path 'github.com/cplieger/app' must end in /v2 to release v2.0.0 (Go semantic import versioning). Add the /v2 suffix to the module directive and rewrite internal imports, then re-release. A breaking marker whose conventional-commit scope names no lane, or names a lane whose own release counts no change from that commit, raises this version too, and where that is the subject in the range, this module's own API may be unchanged and the path move is not the fix."
compute_tb "$ZQ" dev "" false "" chartdata '["chartdata"]'
assert_eq "$OUT_DEV" "chartdata/v2.0.0-dev.1" "ZQ1: the dev build is numbered on the v2 base"
assert_eq "$OUT_REFUSAL" "$ZQ_LANE_REFUSAL" "ZQ2: and the dev channel carries the refusal the plain path earns"
ZQR=$(promote "$ZQ" "$(git -C "$ZQ" rev-parse dev)")
[ -n "$ZQR" ] || fail "ZQ: the promotion built no R"
compute_tb "$ZQ" stable "" true "" chartdata '["chartdata"]'
assert_eq "$OUT_BASE" "chartdata/v2.0.0" "ZQ3: the computed version stands, as it does for a declared /vN"
assert_eq "$OUT_REFUSAL" "$ZQ_LANE_REFUSAL" "ZQ4: and the refusal names the /v2 suffix the path lacks"
compute_tb "$ZQ" stable "" true "" "" '["chartdata"]'
assert_eq "$OUT_BASE" "v2.0.0" "ZQ5: the root's own range computes v2.0.0 too"
assert_eq "$OUT_REFUSAL" "$ZQ_ROOT_REFUSAL" "ZQ6: a go root on a plain path is refused like a lane, with no lane prefix"
assert_eq "$OUT_REFUSAL_CODE" "$MAJOR_CODE" \
  "ZQ6: under the same code as a declared /vN, both being one path that cannot carry the major"
REPO_TYPE=docker compute_tb "$ZQ" stable "" true "" "" '["chartdata"]'
assert_eq "$OUT_REFUSAL" "" "ZQ7: an app's root keeps the plain path at every major, so nothing is refused"
assert_output_has "declared_refusal_code=" "ZQ7: and the code output is written empty with it"
REPO_TYPE=ts compute_tb "$ZQ" stable "" true "" "" '["chartdata"]'
assert_eq "$OUT_REFUSAL" "$ZQ_ROOT_REFUSAL" \
  "ZQ8: a ts root carrying a go.mod is refused too, since its release cuts the same vX.Y.Z tag Go resolves against that path"

# ── State ZR: a go.mod whose module path cannot be read stops the run ───────
# The rule reads the declared major out of the module directive, so a go.mod without one leaves
# it unknown. That is not a lane holding no module: continuing would number the release as if
# nothing were declared, and name an empty path in the refusal.
ZR=$(mkfixture chan-zr)
mkdir -p "$ZR/nomodule"
printf 'go 1.25\n' >"$ZR/nomodule/go.mod"
fc "$ZR" nomodule/a.go "feat: initial"
git -C "$ZR" tag nomodule/v1.0.0
fc "$ZR" nomodule/b.go "feat!: drop the old entry point"
publish_main "$ZR"
refused "ZR1: a go.mod with no module directive stops the run, rather than passing as no module" \
  "nomodule/go.mod at HEAD declares no module path the rule can read" "$ZR" \
  CHANNEL=stable LANE=nomodule GO_LANES_JSON='["nomodule"]' bash "$ACTION"
# The promotion reads this output of the failed step (scripts/promote.py's run_tool), so one lane
# whose manifest it cannot number is held with its condition rendered and every other lane keeps
# its priced plan, rather than the preview printing nothing at all.
assert_refused_output \
  "unnumberable=nomodule/go.mod at HEAD declares no module path the rule can read, so the major it publishes inside is unknown: it carries no module directive. Add a 'module <path>' line naming the import path of this module, then re-release." \
  "ZR2: and the aborted run writes that condition as its unnumberable output, the lane's own result"
assert_refused_output "unnumberable_code=manifest.no-directive" \
  "ZR3: with the shape's code beside it, which tells this class from a path that cannot carry the major"

# ── State ZS: the factored `module ( path )` block declares the same path ───
# go.mod's grammar allows the factored form, so the parser reads the path on its own line rather
# than the `(` the directive line ends with. Taking that `(` as the path reads the declared major
# as 0, which both refuses a module whose path is correct and quotes `(` at its author.
zs_fixture() { # <name> <module directive text> [tag] [commit subject] -> path: a tagged lane promoting a change
  local d tag="${3:-envx/v2.0.0}" subject="${4:-feat!: drop the old loader}"
  d=$(mkfixture "$1")
  mkdir -p "$d/envx"
  printf '%s\n\ngo 1.25\n' "$2" >"$d/envx/go.mod"
  fc "$d" envx/a.go "feat: initial"
  git -C "$d" tag "$tag"
  publish_main "$d"
  git -C "$d" branch dev
  git -C "$d" checkout -q dev
  fc "$d" envx/b.go "$subject"
  promote "$d" "$(git -C "$d" rev-parse dev)" >/dev/null
  printf '%s\n' "$d"
}
ZS=$(zs_fixture chan-zs "$(printf 'module (\n\tgithub.com/cplieger/go/envx/v2\n)')")
compute_tb "$ZS" stable "" true "" envx '["envx"]'
assert_eq "$OUT_BASE" "envx/v3.0.0" "ZS1: a factored block is numbered like any other declaration"
assert_eq "$OUT_REFUSAL" "$ZN_REFUSAL" "ZS2: and its refusal quotes the path it declares, not the block's '('"
ZSV=$(zs_fixture chan-zs-v3 "$(printf 'module (\n\t"github.com/cplieger/go/envx/v3"\n)')")
compute_tb "$ZSV" stable "" true "" envx '["envx"]'
assert_eq "$OUT_BASE" "envx/v3.0.0" "ZS3: a quoted factored path carries the v3 release"
assert_eq "$OUT_REFUSAL" "" "ZS4: and nothing is refused, where a parser reading '(' would have refused it"
ZSC=$(zs_fixture chan-zs-comment "$(printf 'module ( // the path moved to /v2 in 2026\n\tgithub.com/cplieger/go/envx/v2\n)')")
compute_tb "$ZSC" stable "" true "" envx '["envx"]'
assert_eq "$OUT_REFUSAL" "$ZN_REFUSAL" \
  "ZS5: a comment on the block's own line is no directive, so the path is read past it rather than quoted as '//'"
ZSU=$(zs_fixture chan-zs-unterminated "$(printf 'module (')")
refused "ZS6: a block that never closes declares no path, so the run stops instead of reading the next directive as one" \
  "envx/go.mod at HEAD declares no module path the rule can read" "$ZSU" \
  CHANNEL=stable LANE=envx GO_LANES_JSON='["envx"]' bash "$ACTION"
assert_refused_output \
  "unnumberable=envx/go.mod at HEAD declares no module path the rule can read, so the major it publishes inside is unknown: it opens a factored 'module (' block it never closes. Close the block with ')' on its own line, then re-release." \
  "ZS7: and that condition is this lane's own output too, with the shape that left the path unreadable and the edit it asks for"
assert_refused_output "unnumberable_code=manifest.block-unterminated" \
  "ZS7: under its own code, so two unreadable manifests are told apart without reading either sentence"
# CRLF endings are part of every supported form, and lane discovery keeps such a lane, so the rule
# has to read the path the module line carries: a carriage return left on it reads as a path
# carrying no major, which refuses a correct v3 release by asking its author for the /v3 suffix the
# path already has.
ZSR=$(zs_fixture chan-zs-crlf "$(printf 'module github.com/cplieger/go/envx/v3\r')")
compute_tb "$ZSR" stable "" true "" envx '["envx"]'
assert_eq "$OUT_BASE" "envx/v3.0.0" "ZS8: a CRLF manifest numbers the release the path on its module line carries"
assert_eq "$OUT_REFUSAL" "" "ZS9: and nothing is refused, a carriage return being no part of the path"
# A backtick-quoted path is a manifest lane discovery keeps, its first path element carrying a
# dot, so the run must stop on the shape at any version rather than number the path as one
# carrying v1.
# shellcheck disable=SC2016 # the backtick is the fixture's own character, not a substitution
ZSB=$(zs_fixture chan-zs-backtick 'module `github.com/cplieger/go/envx/v2`')
refused "ZS10: a backtick-quoted path is no form a path is read out of, so the run stops rather than numbering one" \
  "[manifest.quoting-backtick] envx/go.mod at HEAD declares no module path the rule can read" "$ZSB" \
  CHANNEL=stable LANE=envx GO_LANES_JSON='["envx"]' bash "$ACTION"
assert_refused_output \
  "unnumberable=envx/go.mod at HEAD declares no module path the rule can read, so the major it publishes inside is unknown: it opens its module path with a backtick quote, which is read as part of no path. The path is read unquoted or in double quotes and in no other quoting: write 'module <path>' unquoted on one line, then re-release." \
  "ZS11: and the output names the quoting and the one form to write, rather than pricing a release"
assert_refused_output "unnumberable_code=manifest.quoting-backtick" \
  "ZS12: under this shape's own code"
# The same manifest at a v1 range, the version a path with no readable major would be priced at.
# shellcheck disable=SC2016 # the backtick is the fixture's own character, not a substitution
ZSB1=$(zs_fixture chan-zs-backtick-v1 'module `github.com/cplieger/go/envx`' envx/v1.0.0 "feat: add a loader")
refused "ZS15: the shape stops a v1 range too, where the version itself was inside what the path carries" \
  "[manifest.quoting-backtick] envx/go.mod at HEAD declares no module path the rule can read" "$ZSB1" \
  CHANNEL=stable PENDING_IN_RANGE=true LANE=envx GO_LANES_JSON='["envx"]' bash "$ACTION"
assert_refused_output "unnumberable_code=manifest.quoting-backtick" \
  "ZS16: under the same code, the shape and not the version deciding it"
# The parser interprets no escape, so it reads no path out of this line rather than one of its
# two readings.
ZSE=$(zs_fixture chan-zs-escape 'module "github.com/cplieger/go/envx/v2\"x"')
refused "ZS13: a quoted path carrying a backslash escape stops the run under the escape's own code" \
  "[manifest.quoted-escape] envx/go.mod at HEAD declares no module path the rule can read" "$ZSE" \
  CHANNEL=stable LANE=envx GO_LANES_JSON='["envx"]' bash "$ACTION"
assert_refused_output "unnumberable_code=manifest.quoted-escape" \
  "ZS14: under the escape shape's own code, told apart from every other quoting shape"

# ── State ZO: inside the declared major, the change level still decides ──────
ZO=$(mkfixture chan-zo)
mkdir -p "$ZO/httpserver"
printf 'module github.com/cplieger/go/httpserver/v2\n\ngo 1.25\n' >"$ZO/httpserver/go.mod"
fc "$ZO" httpserver/a.go "feat: initial"
git -C "$ZO" tag httpserver/v2.1.0
fc "$ZO" httpserver/b.go "feat: another capability"
publish_main "$ZO"
compute "$ZO" stable httpserver '["httpserver"]'
assert_eq "$OUT_BASE" "httpserver/v2.1.1" \
  "ZO1: inside the declared major the channel's own arithmetic stands, a patch above the stable tag"
assert_eq "$OUT_REFUSAL" "" "ZO2: and nothing is refused, since the version sits inside the declared path"

# ── State ZP: a root with no go.mod is numbered as before ───────────────────
ZP=$(mkfixture chan-zp)
fc "$ZP" src/a.ts "feat: initial"
git -C "$ZP" tag v1.5.0
fc "$ZP" src/b.ts "feat: another capability"
publish_main "$ZP"
REPO_TYPE=ts compute "$ZP" stable
assert_eq "$OUT_BASE" "v1.5.1" \
  "ZP1: a lane that declares no module keeps the channel's own arithmetic untouched"

# ── State M: a -dev.N tag is invisible to the stable base ───────────────────
M=$(mkfixture chan-m)
fc "$M" src/main.go "feat: initial"
git -C "$M" tag v1.2.0
fc "$M" src/a.go "feat: first dev build"
git -C "$M" tag v1.3.0-dev.1
fc "$M" src/b.go "feat: second change"
publish_main "$M"
compute "$M" stable
assert_eq "$OUT_BASE" "v1.2.1" "M1: the stable base is the patch above v1.2.0, the v1.3.0-dev.1 tag ignored"
assert_eq "$OUT_LATEST" "v1.2.0" "M2: latest is the stable tag, not the dev tag"

# ── State N: the dev counter continues from the existing <base>-dev.* tags ──
git -C "$M" tag v1.3.0-dev.2
git -C "$M" tag v1.4.0-dev.9 # decoy on another base
compute "$M" dev
assert_eq "$OUT_DEV" "v1.3.0-dev.3" "N1: dev version is base-dev.<count+1>, decoys on other bases ignored"
assert_eq "$OUT_BASE" "v1.3.0" "N2: the dev base is the next minor above the stable tag"

# ── State P: the anchor follows the channel's tag universe ──────────────────
compute "$M" dev
assert_eq "$OUT_ANCHOR" "$(git -C "$M" rev-list -n1 v1.3.0-dev.2)" "P1: dev anchor is the newest reachable tag of any kind"
compute "$M" stable
assert_eq "$OUT_ANCHOR" "$(git -C "$M" rev-list -n1 v1.2.0)" "P2: stable anchor is the newest reachable stable tag"

# ── State Q: a lane computes its own dev version ────────────────────────────
Q=$(mkfixture chan-q)
fc "$Q" src/main.go "feat: initial"
mkdir -p "$Q/yamlenv"
echo y >"$Q/yamlenv/y.go"
echo 'module example.com/q/yamlenv' >"$Q/yamlenv/go.mod"
git -C "$Q" add -A
git -C "$Q" commit -qm "feat: introduce nested module"
git -C "$Q" tag v1.0.0
git -C "$Q" tag yamlenv/v1.0.0
fc "$Q" yamlenv/y.go "feat: lane feature"
publish_main "$Q"
compute "$Q" dev yamlenv
assert_eq "$OUT_DEV" "yamlenv/v1.1.0-dev.1" "Q1: lane dev version carries the lane prefix"
assert_eq "$OUT_LATEST" "yamlenv/v1.0.0" "Q2: lane latest is the lane's own stable tag"
# A docker root builds from its whole tree, so only the go-lanes input keeps
# the lane's commits out of it; a go root's zip leaves out any nested module.
REPO_TYPE=docker compute "$Q" stable "" '["yamlenv"]'
assert_eq "$OUT_LEVEL" "none" "Q3: with yamlenv a lane, the lane feat is no root change"
REPO_TYPE=docker compute "$Q" stable
assert_eq "$OUT_LEVEL" "minor" "Q4: without the lane the same feat is a docker root minor (the go-lanes input is load-bearing)"
compute "$Q" stable
assert_eq "$OUT_LEVEL" "none" "Q4: on a go root a nested module that is no lane is still left out"

# ── State R: an rc tag at HEAD is outside both channels' tag universes ───────
# A glob-shaped tag filter (v[0-9]*.[0-9]*.[0-9]*) admits v1.3.0-rc.1; it then
# becomes the anchor at HEAD, the changed-path range is empty and the stable
# release is suppressed while cliff still proposes v1.3.0.
fc "$M" src/c.go "feat: third change"
git -C "$M" tag v1.3.0-rc.1
publish_main "$M"
compute "$M" stable
assert_eq "$OUT_BASE" "v1.2.1" "R1: stable base ignores the rc tag at HEAD"
assert_eq "$OUT_LATEST" "v1.2.0" "R2: latest is still the exact stable tag, not the rc tag"
assert_eq "$OUT_ANCHOR" "$(git -C "$M" rev-list -n1 v1.2.0)" "R3: stable anchor stays at v1.2.0 with an rc tag at HEAD"
assert_eq "$OUT_RELEASE" "true" "R4: the stable release is not suppressed by the rc tag"
compute "$M" dev
assert_eq "$OUT_ANCHOR" "$(git -C "$M" rev-list -n1 v1.3.0-dev.2)" "R5: dev anchor skips the rc tag at HEAD for the newest dev tag"
git -C "$M" tag v1.3.0-beta.2 "$(git -C "$M" rev-list -n1 v1.3.0-dev.2)"
compute "$M" stable
assert_eq "$OUT_LATEST" "v1.2.0" "R6: a beta tag beside the dev tag is invisible too"

# ── Release states: main and dev branches, promotions, lanes ────────────────
pending_of() { # <repo> <commit> [lane] [go-lanes] -> the pending promotion's version
  (
    cd "$1" && GIT_CLIFF_CONFIG="$CFG" CLIFF_BIN="$CLIFF" GO_LANES_JSON="${4:-[]}" \
      bash "$ACTION" pending-version "$2" ${3:+"$3"} 2>"$WORK/pending.log"
  ) || fail "compute.sh pending-version $2 failed in $1: $(cat "$WORK/pending.log")"
}
tb_fixture() { # <name> -> path; main holds "feat: initial" at v1.2.0, dev branches there
  local d
  d=$(mkfixture "$1")
  # The states below commit a dependency bump to go.mod; a go.mod declares a module path, which
  # the declared-major rule reads, so the fixture's own is seeded here rather than left junk.
  printf 'module example.com/%s\n\ngo 1.26\n' "$1" >"$d/go.mod"
  fc "$d" src/main.go "feat: initial"
  git -C "$d" tag v1.2.0
  git -C "$d" branch dev
  printf '%s\n' "$d"
}
commit_of() { git -C "$1" rev-list -n1 "$2"; }

# The action forwards every input compute.sh reads; an input it drops is inert.
for pair in channel:CHANNEL go-lanes:GO_LANES_JSON repo-type:REPO_TYPE lane:LANE \
  pending-version:PENDING_VERSION pending-commit:PENDING_COMMIT pending-in-range:PENDING_IN_RANGE; do
  grep -qE "^  ${pair%%:*}:\$" "$ROOT/actions/git-cliff-version/action.yml" \
    || fail "action.yml declares no '${pair%%:*}' input"
  grep -qF "${pair#*:}: \${{ inputs.${pair%%:*} }}" "$ROOT/actions/git-cliff-version/action.yml" \
    || fail "action.yml does not forward input '${pair%%:*}' as ${pair#*:}"
done
echo "ok: action.yml forwards every compute.sh input"
refused "Q5: the root version needs the repo type" "repo-type must be docker, go, ts or none" "$Q" \
  REPO_TYPE= CHANNEL=stable bash "$ACTION"

# ── State L: <lane>/.first-version seeds a lane with no stable tag ──────────
L=$(mkfixture chan-seed)
fc "$L" README.md "docs: root only"
git -C "$L" branch dev
LB=$(git -C "$L" rev-parse main)
git -C "$L" checkout -q dev
fc "$L" beta/b.go "feat(beta): an unseeded lane"
fc "$L" sse/s.go "feat(sse): move the library"
printf 'v1.5.0\n' >"$L/sse/.first-version"
git -C "$L" add sse/.first-version
git -C "$L" commit -qm "feat(sse): continue npm's numbering"
publish_main "$L"
compute "$L" dev sse
assert_eq "$OUT_BASE|$OUT_DEV" "sse/v1.5.0|sse/v1.5.0-dev.1" "L1: a seeded lane's first dev build starts at its seed"
compute "$L" dev beta
assert_eq "$OUT_BASE|$OUT_DEV" "beta/v1.0.0|beta/v1.0.0-dev.1" "L2: an unseeded lane starts at v1.0.0"
git -C "$L" tag sse/v1.5.0-dev.1
fc "$L" sse/s.go "feat(sse): a dev feature on the seed"
compute "$L" dev sse
assert_eq "$OUT_DEV" "sse/v1.5.0-dev.2" "L3: dev builds before the first promotion count on the seed"
LT=$(git -C "$L" rev-parse dev)
LR=$(promote "$L" "$LT")
git -C "$L" checkout -q --detach "$LB"
assert_eq "$(pending_of "$L" "$LR" sse)" "sse/v1.5.0" "L4: the promotion publishes the seed, read at the promotion, not at HEAD"
git -C "$L" checkout -q main
compute "$L" stable sse
assert_eq "$OUT_BASE" "sse/v1.5.0" "L5: the stable run publishes the seed"
git -C "$L" tag sse/v1.5.0
git -C "$L" checkout -q dev
fc "$L" sse/s.go "feat(sse): after the first stable"
compute "$L" dev sse
assert_eq "$OUT_DEV" "sse/v1.6.0-dev.1" "L6: once the lane has a stable tag the seed is inert"
mkdir -p "$L/gamma"
echo g >"$L/gamma/g.go"
printf '1.5\n' >"$L/gamma/.first-version"
git -C "$L" add gamma
git -C "$L" commit -qm "feat(gamma): a malformed seed"
refused "L7: a seed that is not vX.Y.Z is refused, naming the file" "gamma/.first-version" "$L" \
  CHANNEL=dev LANE=gamma bash "$ACTION"

# ── State S2: a dev build numbers above a main patch it cannot reach ─────────
F=$(tb_fixture tb-floor)
git -C "$F" checkout -q dev
fc "$F" src/a.go "fix: a dev-only fix"
git -C "$F" checkout -q main
fc "$F" go.mod "fix(deps): update a module"
git -C "$F" tag v1.2.1
fc "$F" src/m.go "feat: a feature that reached main"
publish_main "$F"
git -C "$F" checkout -q dev
! git -C "$F" merge-base --is-ancestor v1.2.1 dev || fail "S2 precondition: v1.2.1 must be unreachable from dev"
compute_tb "$F" dev "" false ""
assert_eq "$OUT_BASE" "v1.3.0" "S2a: a fixes-only dev build takes the next minor above the unreachable H"
assert_eq "$OUT_DEV" "v1.3.0-dev.1" "S2b: the dev counter runs on that base"
assert_eq "$OUT_H_TAG" "v1.2.1" "S2c: H is the highest stable tag over all refs"
assert_eq "$OUT_LATEST" "v1.2.1" "S2d: latest is H's tag"
assert_eq "$OUT_FROM" "$(commit_of "$F" v1.2.1)" "S2e: with no promotion yet the range starts at H's commit"
assert_eq "$OUT_LEVEL" "patch" "S2f: the range holds only the dev fix"

# ── State S3: the patch cap on a main run with nothing pending ───────────────
git -C "$F" checkout -q main
compute_tb "$F" stable "" false ""
assert_eq "$OUT_BASE" "v1.2.2" "S3a: a feat on main with nothing pending publishes the next patch only"
assert_eq "$OUT_LEVEL" "minor" "S3b: the cap holds against the minor git-cliff read"
assert_eq "$OUT_RELEASE" "true" "S3c: base differs from latest"
git -C "$F" tag v1.2.2
compute_tb "$F" stable "" false ""
assert_eq "$OUT_BASE" "v1.2.2" "S3d: a stable run at a tagged commit repairs that version"
assert_eq "$OUT_RELEASE" "false" "S3e: the repair run reads release=false"

# ── States S6, S4, S7, S1: a breaking promotion through its lifecycle ────────
P=$(tb_fixture tb-promo)
git -C "$P" checkout -q dev
fc "$P" src/api.go "feat!: drop the v1 flags"
fc "$P" src/b.go "fix: a dev fix"
T=$(git -C "$P" rev-parse dev)
git -C "$P" checkout -q main
fc "$P" go.mod "fix(deps): update b module"
git -C "$P" tag v1.2.1
PR=$(promote "$P" "$T")
compute_tb "$P" stable "" true ""
assert_eq "$OUT_BASE" "v2.0.0" "S6a: a promoted feat! at R reserves the next major"
assert_eq "$OUT_FROM" "$(commit_of "$P" v1.2.1)" "S6b: the promotion's range starts at the highest existing stable tag"
assert_eq "$OUT_LEVEL" "major" "S6c: git-cliff read the breaking change"
compute_tb "$P" stable "" false ""
assert_eq "$OUT_BASE" "v1.2.2" "S6d: the same commit with nothing pending is a patch (pending-in-range is load-bearing)"
assert_eq "$(pending_of "$P" "$PR")" "v2.0.0" "S4a: an untagged R's version is the promotion arithmetic over P..R"

git -C "$P" checkout -q dev
fc "$P" src/c.go "fix: a dev fix after the promotion"
compute_tb "$P" dev "v2.0.0" false "$PR"
assert_eq "$OUT_BASE" "v2.1.0" "S4b: a dev build numbers above the untagged pending promotion"
assert_eq "$OUT_DEV" "v2.1.0-dev.1" "S4c: its dev version"
assert_eq "$OUT_FROM" "$PR" "S4d: the range starts at the pending promotion"
assert_eq "$OUT_LEVEL" "patch" "S4e: the promoted feat! is not recounted"
compute_tb "$P" dev "" false ""
assert_eq "$OUT_BASE|$OUT_FROM" "v2.0.0|$(commit_of "$P" v1.2.1)" "S4f: with nothing pending, the floor is H's commit, so a reconciliation newer than H does not hide the feat! it promoted"

git -C "$P" checkout -q main
fc "$P" Dockerfile "fix(deps): update alpine docker tag"
publish_main "$P"
compute_tb "$P" stable "" true ""
assert_eq "$OUT_BASE" "v2.0.0" "S7a: a later S over an untagged R publishes the promoted major"
assert_eq "$OUT_FROM" "$(commit_of "$P" v1.2.1)" "S7b: S's range still starts at the highest existing stable tag"

git -C "$P" tag v2.0.0 "$PR"
git -C "$P" checkout -q dev
compute_tb "$P" dev "" false ""
assert_eq "$OUT_BASE" "v2.1.0" "S1a: once R is tagged, the next dev build does not recount its feat!"
assert_eq "$OUT_FROM" "$PR" "S1b: the range starts at R"
git -C "$P" tag v2.0.1 main
compute_tb "$P" dev "" false ""
assert_eq "$OUT_FROM" "$(git -C "$P" rev-parse main)" "S1c: a main patch tagged after R moves the range start to it"
assert_eq "$OUT_BASE" "v2.1.0" "S1d: the next minor above v2.0.1"

# ── State S5: R tagged before its receipt keeps its tag's version ────────────
V=$(tb_fixture tb-receipt)
git -C "$V" checkout -q dev
fc "$V" src/a.go "fix: a dev fix"
VT=$(git -C "$V" rev-parse dev)
git -C "$V" checkout -q main
fc "$V" go.mod "fix(deps): update a module"
git -C "$V" tag v1.2.1
VR=$(promote "$V" "$VT")
# The tag is authoritative where today's arithmetic would say v1.3.0: the
# version was published, so it is never recomputed.
git -C "$V" tag v2.0.0 "$VR"
fc "$V" go.mod "fix(deps): update a module again"
git -C "$V" tag v2.0.1
publish_main "$V"
assert_eq "$(pending_of "$V" "$VR")" "v2.0.0" "S5a: the lowest stable tag on R or a descendant is the pending version"
git -C "$V" checkout -q dev
fc "$V" src/b.go "fix: a dev fix after the promotion"
compute_tb "$V" dev "v2.0.0" false "$VR"
assert_eq "$OUT_BASE" "v2.1.0" "S5b: the dev build numbers above it"

# ── State S8: a fixes-only promotion publishes the next minor ───────────────
X8=$(tb_fixture tb-fixes)
git -C "$X8" checkout -q dev
fc "$X8" src/a.go "fix: only a fix"
X8T=$(git -C "$X8" rev-parse dev)
X8R=$(promote "$X8" "$X8T")
compute_tb "$X8" stable "" true ""
assert_eq "$OUT_BASE" "v1.3.0" "S8a: a fixes-only promotion publishes the next minor"
assert_eq "$OUT_LEVEL" "patch" "S8b: although git-cliff read a patch"
assert_eq "$(pending_of "$X8" "$X8R")" "v1.3.0" "S8c: the pending helper agrees with the stable run at R"

# ── State S9: each lane computes from its own H ─────────────────────────────
L9=$(mkfixture tb-lanes)
fc "$L9" src/main.go "feat: initial"
mkdir -p "$L9/yamlenv"
echo 'module example.com/l9/yamlenv' >"$L9/yamlenv/go.mod"
fc "$L9" yamlenv/y.go "feat: introduce nested module"
git -C "$L9" tag v1.0.0
git -C "$L9" tag yamlenv/v1.0.0
git -C "$L9" branch dev
git -C "$L9" checkout -q dev
fc "$L9" src/root.go "feat: a root-only feature"
L9T=$(git -C "$L9" rev-parse dev)
git -C "$L9" checkout -q main
fc "$L9" yamlenv/go.mod "fix(deps): update a lane dependency"
git -C "$L9" tag yamlenv/v1.0.1
L9R=$(promote "$L9" "$L9T")
compute_tb "$L9" stable "" true "" "" '["yamlenv"]'
assert_eq "$OUT_BASE" "v1.1.0" "S9a: the root lane publishes the promotion's minor"
compute_tb "$L9" stable "" false "" yamlenv
assert_eq "$OUT_BASE" "yamlenv/v1.0.2" "S9b: the lane a root-only promotion left alone publishes its next patch"
assert_eq "$OUT_H_TAG" "yamlenv/v1.0.1" "S9c: the lane's H is its own tag"
git -C "$L9" checkout -q dev
fc "$L9" yamlenv/y.go "fix: a lane fix on dev"
compute_tb "$L9" dev "" false "" yamlenv
assert_eq "$OUT_BASE" "yamlenv/v1.1.0" "S9d: a lane dev build takes the next minor above the lane's H"
compute_tb "$L9" dev "v1.1.0" false "$L9R" "" '["yamlenv"]'
assert_eq "$OUT_BASE" "v1.2.0" "S9e: the root dev build numbers above the root's pending promotion"
assert_eq "$OUT_LEVEL" "none" "S9f: the lane fix is outside the root range"

# ── State S11: refusals ─────────────────────────────────────────────────────
refused "S11a: malformed pending version" "is not of the form" "$P" CHANNEL=dev PENDING_VERSION=2.1.0 bash "$ACTION"
refused "S11b: pending-in-range on a dev run" "describes a stable run" "$P" CHANNEL=dev PENDING_IN_RANGE=true bash "$ACTION"
refused "S11c: pending-in-range not a boolean" "must be 'true' or 'false'" "$P" CHANNEL=stable PENDING_IN_RANGE=yes bash "$ACTION"
refused "S11e: pending-version of a commit that is not a reconciliation" "is not a reconciliation commit" "$P" bash "$ACTION" pending-version "$T"
refused "S11f: unknown command" "unknown compute.sh command" "$P" bash "$ACTION" pending-versions "$PR"
git -C "$X8" tag v1.1.9 "$X8T"
refused "S11g: a stable tag inside the range" "sit inside" "$X8" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
refused "S11h: pending-commit on a stable run" "but this run is on the stable channel" "$P" CHANNEL=stable PENDING_COMMIT="$PR" bash "$ACTION"
refused "S11i: pending-commit that is not a promotion" "is not a promotion commit, so it is no range floor" "$P" CHANNEL=dev PENDING_VERSION=v2.0.0 PENDING_COMMIT="$T" bash "$ACTION"
refused "S11j: pending-version without pending-commit" "both or neither are set" "$P" CHANNEL=dev PENDING_VERSION=v2.0.0 bash "$ACTION"
refused "S11k: pending-commit without pending-version" "both or neither are set" "$P" CHANNEL=dev PENDING_COMMIT="$PR" bash "$ACTION"
refused "S11l: pending-commit not a commit id" "is not a 40-character commit id" "$P" CHANNEL=dev PENDING_VERSION=v2.0.0 PENDING_COMMIT=main bash "$ACTION"

# ── State S12: a stable run older than H is refused (a re-run, say) ─────────
Z=$(tb_fixture tb-stale)
fc "$Z" go.mod "fix(deps): update a module"
git -C "$Z" tag v1.2.1
fc "$Z" src/a.go "fix: c1"
ZC1=$(git -C "$Z" rev-parse HEAD)
fc "$Z" src/b.go "fix: c2"
git -C "$Z" tag v1.2.2
git -C "$Z" checkout -q --detach "$ZC1"
refused "S12a: a stable run at a commit H's commit is not an ancestor of" "which HEAD does not contain" \
  "$Z" CHANNEL=stable bash "$ACTION"
refused "S12b: the same with a promotion in range" "which HEAD does not contain" \
  "$Z" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git -C "$Z" checkout -q main
compute_tb "$Z" stable "" false ""
assert_eq "$OUT_BASE" "v1.2.2" "S12c: at H's own commit the run repairs H"

# ── State S13: a tagless pending promotion is read up to R, never past it ────
N13=$(mkfixture tb-tagless)
fc "$N13" src/main.go "fix: initial"
git -C "$N13" branch dev
git -C "$N13" checkout -q dev
fc "$N13" src/a.go "fix: a dev fix"
N13R=$(promote "$N13" "$(git -C "$N13" rev-parse dev)")
fc "$N13" src/b.go "feat!: a break after the promotion"
cat >"$WORK/cliff-argv" <<SH
#!/usr/bin/env bash
printf '%s\n' "\$*" >>"$WORK/cliff-argv.log"
exec "$CLIFF" "\$@"
SH
chmod 755 "$WORK/cliff-argv"
: >"$WORK/cliff-argv.log"
N13_AHEAD=$(cd "$N13" && GIT_CLIFF_CONFIG="$CFG" CLIFF_BIN="$WORK/cliff-argv" bash "$ACTION" pending-version "$N13R" 2>"$WORK/pending.log") \
  || fail "S13: pending-version failed: $(cat "$WORK/pending.log")"
assert_eq "$(grep -c -- "--bump --context .* ${N13R}\$" "$WORK/cliff-argv.log")" "1" \
  "S13a: with no stable tag git-cliff is still bounded by R"
assert_eq "$(grep -c -- " --context ${N13R}\$" "$WORK/cliff-argv.log")" "1" \
  "S13a: and the read of which commits declare a break takes R last too"
git -C "$N13" checkout -q --detach "$N13R"
assert_eq "$N13_AHEAD" "$(pending_of "$N13" "$N13R")" "S13b: the version does not depend on how far the checkout is past R"
compute_tb "$N13" stable "" true ""
assert_eq "$OUT_BASE|$OUT_H_TAG|$OUT_RELEASE" "v1.0.0||true" "S13c: the tagless stable run at R publishes the initial tag"
compute_tb "$N13" stable "" false ""
assert_eq "$OUT_BASE|$OUT_H_TAG|$OUT_RELEASE|$OUT_FROM" "v1.0.0||true|" "S13d: a tagless stable run with nothing in range reads the whole history"

# ── State S14: below 1.0.0 on cliff-alpha a breaking range reserves a minor ──
CFG_STABLE="$CFG"
CFG="$ROOT/configs/cliff-alpha.toml"
A14=$(mkfixture tb-alpha)
printf 'module example.com/tb-alpha\n\ngo 1.26\n' >"$A14/go.mod"
fc "$A14" src/main.go "feat: initial"
git -C "$A14" tag v0.3.0
git -C "$A14" branch dev
git -C "$A14" checkout -q dev
fc "$A14" src/api.go "feat!: drop the old flags"
A14T=$(git -C "$A14" rev-parse dev)
git -C "$A14" checkout -q main
fc "$A14" go.mod "fix(deps): update a module"
git -C "$A14" tag v0.3.1
publish_main "$A14"
git -C "$A14" checkout -q dev
compute_tb "$A14" dev "" false ""
assert_eq "$OUT_BASE|$OUT_LEVEL" "v0.4.0|minor" "S14a: a breaking 0.x dev build takes the next minor, not 1.0.0"
A14R=$(promote "$A14" "$A14T")
compute_tb "$A14" stable "" true ""
assert_eq "$OUT_BASE|$OUT_LEVEL" "v0.4.0|minor" "S14b: a breaking 0.x promotion publishes the next minor"
assert_eq "$(pending_of "$A14" "$A14R")" "v0.4.0" "S14c: the pending helper agrees"
CFG="$CFG_STABLE"
compute_tb "$A14" stable "" true ""
assert_eq "$OUT_BASE" "v1.0.0" "S14d: the same promotion on cliff-stable reserves the major (the config is load-bearing)"

# ── State S15: a git read that fails stops the run ──────────────────────────
# Fails only the FAIL_GIT_N-th call whose argv matches the glob FAIL_GIT, with
# 128: merge-base --is-ancestor answers with 0 or 1 only.
GIT_FAIL="$WORK/git-fail"
mkdir -p "$GIT_FAIL"
cat >"$GIT_FAIL/git" <<SH
#!/usr/bin/env bash
if [[ "\$*" == \${FAIL_GIT:?} ]]; then
  n=\$((\$(cat "$GIT_FAIL/n" 2>/dev/null || echo 0) + 1))
  echo "\$n" >"$GIT_FAIL/n"
  [ "\$n" -ne "\${FAIL_GIT_N:?}" ] || { echo "stub: git \$* fails" >&2; exit 128; }
fi
exec "$(command -v git)" "\$@"
SH
chmod 755 "$GIT_FAIL/git"
git_refused() { # <label> <argv glob> <N> <expected message fragment> <repo> <compute.sh args and env...>
  local label="$1" glob="$2" n="$3" calls
  shift 3
  rm -f "$GIT_FAIL/n"
  FAIL_GIT="$glob" FAIL_GIT_N="$n" PATH="$GIT_FAIL:$PATH" refused "$label" "$@"
  calls="$(cat "$GIT_FAIL/n" 2>/dev/null || echo 0)"
  [ "$calls" -ge "$n" ] || fail "$label: only $calls git calls matched '$glob', so call $n never failed"
}
G=$(tb_fixture tb-gitfail)
git -C "$G" checkout -q dev
fc "$G" src/a.go "fix: a dev fix"
GR=$(promote "$G" "$(git -C "$G" rev-parse dev)")
compute_tb "$G" stable "" true ""
assert_eq "$OUT_BASE|$OUT_FROM" "v1.3.0|$(commit_of "$G" v1.2.0)" "S15 precondition: the stable run at R reads v1.2.0..R"
TAG_LIST='for-each-ref refs/tags *'
git_refused "S15a: a stable run whose tags git cannot list for the anchor" "$TAG_LIST" 1 \
  "so the nearest stable tag is unknown" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15b: a stable run whose history git cannot walk for the anchor" 'rev-list --topo-order HEAD' 1 \
  "so the nearest stable tag is unknown" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15c: a stable run whose tags git cannot list for H" "$TAG_LIST" 2 \
  "so the highest stable tag is unknown" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15d: a stable run whose range git cannot list" 'rev-list *..HEAD' 1 \
  "git cannot list the stable tags or the commits of" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15e: a stable run whose tags git cannot list for the range" "$TAG_LIST" 3 \
  "git cannot list the stable tags or the commits of" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15f: a stable run where git cannot tell whether HEAD contains H" 'merge-base --is-ancestor *' 1 \
  "is an ancestor of HEAD" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15o: a stable run whose anchor tag git cannot resolve" 'rev-list -n1 *' 1 \
  "git cannot resolve the anchor tag v1.2.0 to a commit" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15p: a stable run whose HEAD git cannot resolve" 'rev-parse HEAD' 1 \
  "git cannot resolve HEAD, so the stable tag on HEAD is unknown" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15q: a stable run whose range end git cannot resolve" 'rev-parse --verify HEAD^{commit}' 1 \
  "git cannot resolve HEAD to a commit, so git-cliff has no revision to read" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15r: a stable run whose commit messages git cannot read" 'log -z --reverse --format=%H%n%B *' 1 \
  "git cannot read the commit messages of" "$G" CHANNEL=stable PENDING_IN_RANGE=true bash "$ACTION"
git_refused "S15g: pending-version where git cannot list the tags" "$TAG_LIST" 1 \
  "so the stable tags on ${GR} are unknown" "$G" bash "$ACTION" pending-version "$GR"
git_refused "S15h: pending-version where git cannot tell whether a tag is on R" 'merge-base --is-ancestor *' 1 \
  "git cannot tell whether ${GR} is an ancestor of" "$G" bash "$ACTION" pending-version "$GR"
git_refused "S15i: pending-version where git cannot resolve R" "rev-parse ${GR}^{commit}" 1 \
  "git cannot resolve '${GR}' to a commit" "$G" bash "$ACTION" pending-version "$GR"
NOSUCH=0000000000000000000000000000000000000000
refused "S15j: pending-version of a commit git cannot read" "cannot tell whether '${NOSUCH}' is a promotion commit" \
  "$G" bash "$ACTION" pending-version "$NOSUCH"
git -C "$G" checkout -q dev
fc "$G" src/b.go "fix: a dev fix after the promotion"
compute_tb "$G" dev "" false ""
assert_eq "$OUT_DEV" "v1.3.0-dev.1" "S15 precondition: the dev run counts its dev tags"
refused "S15k: a dev run whose pending commit git cannot read" "cannot tell whether '${NOSUCH}' is a promotion commit" \
  "$G" CHANNEL=dev PENDING_VERSION=v1.3.0 PENDING_COMMIT="$NOSUCH" bash "$ACTION"
git_refused "S15l: a dev run whose tags git cannot list for the anchor" "$TAG_LIST" 2 \
  "so the nearest stable or dev tag is unknown" "$G" CHANNEL=dev bash "$ACTION"
git_refused "S15m: a dev run whose dev tags git cannot list" 'tag --list *' 1 \
  "so the dev counter is unknown" "$G" CHANNEL=dev bash "$ACTION"
ER=$(tb_fixture tb-empty-range)
fc "$ER" go.mod "fix(deps): update a module"
git -C "$ER" tag v1.2.1
publish_main "$ER"
git -C "$ER" checkout -q dev
[ -z "$(git -C "$ER" rev-list v1.2.1..dev)" ] || fail "S15n precondition: v1.2.1..dev must hold no commit"
compute_tb "$ER" dev "" false ""
assert_eq "$OUT_BASE|$OUT_FROM" "v1.3.0|$(commit_of "$ER" v1.2.1)" \
  "S15n: a dev run whose range H..HEAD is empty numbers above H instead of refusing"

# ── S16: a commit that changes only an embedded file sets the bump ──────────
# The config's **/*.md drops a commit that touches only a .md, but a file a
# non-test //go:embed names ships in the binary, so its type counts. A dev
# build is numbered as the next promotion, so it reads the level.
EB=$(tb_fixture emb-bump)
git -C "$EB" checkout -q dev
mkdir -p "$EB/cli" "$EB/lane"
printf 'package cli\n\nimport _ "embed"\n\n//go:embed manual.md\nvar Manual string\n' >"$EB/cli/manual.go"
# The lane declares /v2 with only lane/v1.0.0 tagged, the state a module in the middle of its
# major change is in: a breaking range then publishes inside v2, which is the major its import
# path already names.
printf 'module example.com/eb/lane/v2\n\ngo 1.26\n' >"$EB/lane/go.mod"
printf 'package lane\n\nimport _ "embed"\n\n//go:embed README.md\nvar R string\n' >"$EB/lane/lane.go"
git -C "$EB" add -A
fc "$EB" cli/manual.md "fix: add the embedded manual"
fc "$EB" lane/README.md "fix(lane): add the lane readme"
git -C "$EB" tag lane/v1.0.0
publish_main "$EB"
compute "$EB" dev "" '["lane"]'
assert_eq "$OUT_BASE" "v1.3.0" "S16 precondition: fixes alone number the next minor"
fc "$EB" README.md "feat!: rewrite the readme"
compute "$EB" dev "" '["lane"]'
assert_eq "$OUT_BASE" "v1.3.0" "S16: an unembedded .md sets no level"
fc "$EB" cli/manual.md "feat!: rewrite the help text"
compute "$EB" dev "" '["lane"]'
assert_eq "$OUT_BASE" "v2.0.0" "S16: a breaking change to an embedded file alone is a major"
fc "$EB" lane/README.md "feat(lane)!: rewrite the lane readme"
compute "$EB" dev lane
assert_eq "$OUT_BASE" "lane/v2.0.0" "S16: and a lane reads its own embedded file"

# The config's **/*.md matches a root file too, so an embedded root .md is the
# same case one directory up.
ER2=$(tb_fixture emb-bump-root)
git -C "$ER2" checkout -q dev
printf 'package main\n\nimport _ "embed"\n\n//go:embed help.md\nvar help string\n' >"$ER2/help.go"
git -C "$ER2" add -A
fc "$ER2" help.md "fix: add the root help"
publish_main "$ER2"
fc "$ER2" help.md "feat!: rewrite the root help"
compute "$ER2" dev
assert_eq "$OUT_BASE" "v2.0.0" "S16: a breaking change to an embedded root file alone is a major"

# ── S17: a nested module's commit is not the lane that contains it ─────────
# chartdata's module zip leaves out chartdata/internal/gen, which holds its
# own go.mod, so a commit confined to it sets no level for chartdata.
NM=$(mkfixture nested-lane)
mkdir -p "$NM/chartdata/internal/gen"
printf 'module example.com/nm\n\ngo 1.26\n' >"$NM/go.mod"
printf 'module example.com/nm/chartdata\n\ngo 1.26\n' >"$NM/chartdata/go.mod"
printf 'module example.com/nm/chartdata/internal/gen\n\ngo 1.26\n' >"$NM/chartdata/internal/gen/go.mod"
git -C "$NM" add -A
fc "$NM" chartdata/c.go "feat(chartdata): initial"
git -C "$NM" tag v1.0.0
git -C "$NM" tag chartdata/v1.0.0
fc "$NM" chartdata/internal/gen/gen.go "feat(chartdata)!: regenerate with the new wiregen"
publish_main "$NM"
compute "$NM" stable chartdata
assert_eq "$OUT_LEVEL" "none" "S17a: a breaking commit confined to the nested module sets no level for its lane"
compute "$NM" dev chartdata
assert_eq "$OUT_LEVEL" "none" "S17b: nor for the lane's dev build"
fc "$NM" chartdata/c.go "fix(chartdata): a lane fix"
publish_main "$NM"
compute "$NM" stable chartdata
assert_eq "$OUT_LEVEL" "patch" "S17c: the lane's own fix is a patch, the nested module's breaking commit still left out"
assert_eq "$OUT_BASE" "chartdata/v1.0.1" "S17d: and numbers the next patch"
mkdir -p "$NM/chartdata/web"
printf 'module web-ignore\n' >"$NM/chartdata/web/go.mod"
printf '{"name":"@o/chartdata","version":"0.0.0"}\n' >"$NM/chartdata/web/jsr.json"
git -C "$NM" add -A
fc "$NM" chartdata/web/mod.ts "feat(chartdata): the TS half"
publish_main "$NM"
compute "$NM" stable chartdata
assert_eq "$OUT_LEVEL" "minor" "S17e: the lane's TS half stays the lane's though a sentinel go.mod sits in it"
mkdir -p "$WORK/nm-stub"
printf '#!/usr/bin/env bash\n[[ "$*" != *ls-tree\\ -r* ]] || exit 92\nexec %q "$@"\n' "$(command -v git)" >"$WORK/nm-stub/git"
chmod 755 "$WORK/nm-stub/git"
refused "S17f: a tree go-modules.sh cannot read fails the lane's numbering" \
  "cannot tell which commits of" "$NM" PATH="$WORK/nm-stub:$PATH" CHANNEL=stable LANE=chartdata bash "$ACTION"

# A commit that carves a nested module out of the lane changes the lane's
# module zip, so it is the lane's; the module stays out of later ranges.
CO=$(mkfixture carve-out)
mkdir -p "$CO/chartdata/internal/gen"
printf 'module example.com/co\n\ngo 1.26\n' >"$CO/go.mod"
# The lane declares /v2 ahead of its first v2 tag, as a module carving out a nested one does: the
# breaking range then publishes inside the major its import path already names.
printf 'module example.com/co/chartdata/v2\n\ngo 1.26\n' >"$CO/chartdata/go.mod"
printf 'package gen\n' >"$CO/chartdata/internal/gen/gen.go"
git -C "$CO" add -A
fc "$CO" chartdata/c.go "feat(chartdata): initial"
git -C "$CO" tag v1.0.0
git -C "$CO" tag chartdata/v1.0.0
printf 'module example.com/co/chartdata/internal/gen\n\ngo 1.26\n' >"$CO/chartdata/internal/gen/go.mod"
git -C "$CO" add -A
fc "$CO" chartdata/internal/gen/go.mod "feat(chartdata)!: move gen into its own module"
publish_main "$CO"
compute "$CO" dev chartdata
assert_eq "$OUT_LEVEL" "major" "S17g: a breaking carve-out of a nested module is the lane's major"
assert_eq "$OUT_BASE" "chartdata/v2.0.0" "S17h: and numbers the next major"
git -C "$CO" tag chartdata/v2.0.0
fc "$CO" chartdata/internal/gen/gen.go "feat(chartdata)!: regenerate"
publish_main "$CO"
compute "$CO" dev chartdata
assert_eq "$OUT_LEVEL" "none" "S17i: once carved out, the nested module's commit sets no level"

# Ownership is read per commit: a dev range from a stable tag older than the
# carve-out holds the carve-out, the lane's, and a later breaking commit
# confined to the new module, which is not.
PC=$(mkfixture carve-then-nested)
mkdir -p "$PC/chartdata/internal/gen"
printf 'module example.com/pc\n\ngo 1.26\n' >"$PC/go.mod"
printf 'module example.com/pc/chartdata\n\ngo 1.26\n' >"$PC/chartdata/go.mod"
printf 'package gen\n' >"$PC/chartdata/internal/gen/gen.go"
git -C "$PC" add -A
fc "$PC" chartdata/c.go "feat(chartdata): initial"
git -C "$PC" tag v1.0.0
git -C "$PC" tag chartdata/v1.0.0
printf 'module example.com/pc/chartdata/internal/gen\n\ngo 1.26\n' >"$PC/chartdata/internal/gen/go.mod"
git -C "$PC" add -A
git -C "$PC" commit -qm "fix(chartdata): move gen into its own module"
fc "$PC" chartdata/internal/gen/gen.go "feat(chartdata)!: regenerate the generator"
publish_main "$PC"
compute "$PC" dev chartdata
assert_eq "$OUT_LEVEL" "patch" "S17j: the carve-out's fix sets the lane's level, the later nested-only breaking commit none"
assert_eq "$OUT_BASE" "chartdata/v1.1.0" "S17k: so the lane's dev base is the next minor, not a major"
compute "$PC" stable chartdata
assert_eq "$OUT_BASE" "chartdata/v1.0.1" "S17l: and its stable version the next patch"
git -C "$PC" rm -q chartdata/internal/gen/go.mod
git -C "$PC" commit -qm "fix(chartdata): fold gen back into the lane"
git -C "$PC" tag chartdata/v1.0.1 HEAD~2
fc "$PC" chartdata/internal/gen/gen.go "feat(chartdata): gen grows"
publish_main "$PC"
compute "$PC" stable chartdata
assert_eq "$OUT_LEVEL" "minor" "S17m: past a fold-back, a commit under the folded dir counts for the lane"

# ── S18: the root leaves out every nested module it does not ship ──────────
NR=$(mkfixture nested-root)
mkdir -p "$NR/internal/gen"
printf 'module example.com/nr/v2\n\ngo 1.26\n' >"$NR/go.mod"
printf 'module example.com/nr/internal/gen\n\ngo 1.26\n' >"$NR/internal/gen/go.mod"
git -C "$NR" add -A
fc "$NR" main.go "feat: initial"
git -C "$NR" tag v1.0.0
fc "$NR" internal/gen/gen.go "feat!: regenerate with the new wiregen"
publish_main "$NR"
compute "$NR" stable
assert_eq "$OUT_LEVEL" "none" "S18a: a go root's version leaves out a nested module its module zip does not hold"
REPO_TYPE=docker compute "$NR" stable
assert_eq "$OUT_LEVEL" "major" "S18b: a docker root builds its image from the tree, so the same commit is its major"

# A go root's zip holds a lane's files until the lane has its go.mod, so the
# commit carving a lane out of it is the root's too.
LC=$(mkfixture lane-carve-out)
mkdir -p "$LC/pkg/split"
printf 'module example.com/lc/v2\n\ngo 1.26\n' >"$LC/go.mod"
printf 'package split\n' >"$LC/pkg/split/s.go"
git -C "$LC" add -A
fc "$LC" main.go "feat: initial"
git -C "$LC" tag v1.0.0
printf 'module example.com/lc/pkg/split\n\ngo 1.26\n' >"$LC/pkg/split/go.mod"
git -C "$LC" add -A
git -C "$LC" commit -qm "feat!: move pkg/split into its own module"
publish_main "$LC"
compute "$LC" stable "" '["pkg/split"]'
assert_eq "$OUT_LEVEL" "major" "S18c: carving a lane out of a go root is the root's major"
REPO_TYPE=docker compute "$LC" stable "" '["pkg/split"]'
assert_eq "$OUT_LEVEL" "none" "S18d: a docker root never counted the lane's files"
git -C "$LC" tag v2.0.0
fc "$LC" pkg/split/s.go "feat(split)!: a lane-only break"
publish_main "$LC"
compute "$LC" stable "" '["pkg/split"]'
assert_eq "$OUT_LEVEL" "none" "S18e: a later lane-only commit sets no root level"

# ── S19: a break belongs to the lane its conventional scope names ──────────
# From cplieger/go's `feat(wiregen)!: generate the API document and client from
# an httpwire table`: one commit over both wiregen/ and chartdata/, because
# chartdata's contract is generated by wiregen. The marker breaks wiregen's
# exported surface and not chartdata's, while path ownership alone handed the
# major to both lanes.
SC_LANES='["wiregen","chartdata"]'
SC_BREAK='feat(wiregen)!: generate the client from an httpwire table

BREAKING CHANGE: wiregen takes its routes from an httpwire table only.'
# Each lane keeps a plain module path, so on either channel a major can only
# come from the marker and never from inside_declared_major. At the live commit
# itself the dev channel would prove nothing: wiregen's own module path moved to
# /v3 there, so the clamp carries the major whatever the marker is attributed to.
sc_fixture() { # <name> <message> [root tag] [wiregen tag] [chartdata tag] -> a repo where <message>'s commit, promoted into main, changes both lanes and the root
  local d t
  d=$(mkfixture "$1")
  mkdir -p "$d/wiregen" "$d/chartdata"
  printf 'module example.com/sc/wiregen\n\ngo 1.26\n' >"$d/wiregen/go.mod"
  printf 'module example.com/sc/chartdata\n\ngo 1.26\n' >"$d/chartdata/go.mod"
  fcm "$d" "feat: initial" wiregen/a.go chartdata/a.go root.go
  git -C "$d" tag "${3:-v1.0.0}"
  git -C "$d" tag "${4:-wiregen/v1.4.0}"
  git -C "$d" tag "${5:-chartdata/v1.1.0}"
  git -C "$d" branch dev
  git -C "$d" checkout -q dev
  fcm "$d" "$2" wiregen/b.go chartdata/contract.go root.go
  t=$(git -C "$d" rev-parse dev)
  promote "$d" "$t" >/dev/null
  printf '%s\n' "$d"
}
# A lane's notes withhold a break by the same rule its version is computed
# from, so the two are read together: a published minor headed by a breaking
# section, or a major whose notes drop the break, is the half-fixed state.
sc_notes() { # <repo> <lane> <version> -> "<breaking sections>|<lines listing the generating commit>" in that lane's notes
  local out
  out="$(mktemp "$WORK/sc-notes.XXXXXX")"
  # render-notes refuses a forge token in its environment, which the CI job
  # running this probe carries.
  (cd "$1" && env -u GITHUB_TOKEN -u GH_TOKEN CLIFF_BIN="$CLIFF" \
    bash "$ROOT/scripts/render-notes.sh" --site lane --lane "$2" \
    --version "$3" --release-commit HEAD --repo owner/app --go-lanes "$SC_LANES" \
    --config "$CFG" --out "$out") >"$WORK/sc-notes.log" 2>&1 \
    || fail "render-notes failed for ${2} at ${3}: $(cat "$WORK/sc-notes.log")"
  printf '%s|%s' "$(grep -c '^### Breaking changes$' "$out" || true)" \
    "$(grep -cxF -- '- Generate the client from an httpwire table' "$out" || true)"
}
SCB=$(sc_fixture scope-break "$SC_BREAK")
compute_tb "$SCB" stable "" true "" wiregen "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(sc_notes "$SCB" wiregen "$OUT_BASE")" "major|wiregen/v2.0.0|1|0" \
  "S19a: the lane the scope names takes the break, in its version and in its notes"
compute_tb "$SCB" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(sc_notes "$SCB" chartdata "$OUT_BASE")" "minor|chartdata/v1.2.0|0|1" \
  "S19b: a lane the scope does not name counts the commit as a change, its notes listing it with no breaking section"
compute_tb "$SCB" stable "" true "" "" "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE" "minor|v1.1.0" "S19c: and the root is not the lane the scope names either"

# A scope that names no lane is read as before: no lane is inferred from a
# path, a module name or a package name.
SCN=$(sc_fixture scope-outside "feat(httpwire)!: replace the error envelope")
compute_tb "$SCN" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL" "major" "S19d: a scope naming no lane breaks every lane the commit changed"
SCU=$(sc_fixture scope-none "feat!: replace the error envelope")
compute_tb "$SCU" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL" "major" "S19e: and so does a commit carrying no scope"

# The marker and the footer are the two spellings of a break, so the footer
# alone is attributed the same way.
SCF=$(sc_fixture scope-footer "feat(wiregen): generate the client from an httpwire table

BREAKING CHANGE: wiregen takes its routes from an httpwire table only.")
compute_tb "$SCF" stable "" true "" wiregen "$SC_LANES"
assert_eq "$OUT_LEVEL" "major" "S19f: a break declared in the footer alone still breaks the lane the scope names"
compute_tb "$SCF" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL" "minor" "S19g: and is withheld from the lane it does not name"

# Only the break is withheld, never the commit, so the level is the one the
# commit's type carries on its own.
SCX=$(sc_fixture scope-fix "fix(wiregen)!: drop the untyped route table")
compute_tb "$SCX" stable "" true "" wiregen "$SC_LANES"
assert_eq "$OUT_LEVEL" "major" "S19h: the named lane's break stands whatever the commit's type"
compute_tb "$SCX" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL" "patch" "S19i: elsewhere the commit counts at the level of its type, not at a minor floor"

# The dev channel reads the same level through promotion_version, and it is the
# channel a generated lane's builds fail on until the break is attributed.
SCD=$(sc_fixture scope-dev "$SC_BREAK")
git -C "$SCD" checkout -q dev
compute_tb "$SCD" dev "" false "" chartdata "$SC_LANES"
assert_eq "$OUT_BASE|$OUT_DEV" "chartdata/v1.2.0|chartdata/v1.2.0-dev.1" \
  "S19k: a dev build of the lane the scope does not name is numbered a minor"
compute_tb "$SCD" dev "" false "" wiregen "$SC_LANES"
assert_eq "$OUT_BASE|$OUT_DEV" "wiregen/v2.0.0|wiregen/v2.0.0-dev.1" \
  "S19l: and the lane it names crosses the major on dev too"

# cliff-alpha levels the re-handed subject by its own [bump] rules, neither of
# which bumps for the type alone, so this is where the withheld commit could
# stop counting as a change at all.
CFG_SC="$CFG"
CFG="$ROOT/configs/cliff-alpha.toml"
SCA=$(sc_fixture scope-alpha "$SC_BREAK" v0.1.0 wiregen/v0.4.0 chartdata/v0.2.0)
compute_tb "$SCA" stable "" true "" wiregen "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE" "minor|wiregen/v0.5.0" \
  "S19m: on cliff-alpha the named lane's break takes the next minor, staying inside 0.x"
compute_tb "$SCA" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE" "patch|chartdata/v0.3.0" \
  "S19n: and the lane it does not name takes alpha's level for a feature, a patch rather than nothing"
CFG="$CFG_SC"

# The hyphen spelling of the footer is the same declaration, and git-cliff
# 2.14.2 reads both, so the lane the scope does not name withholds both.
SCH=$(sc_fixture scope-hyphen "feat(wiregen): generate the client from an httpwire table

BREAKING-CHANGE: wiregen takes its routes from an httpwire table only.")
compute_tb "$SCH" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL" "minor" "S19o: a break declared under the hyphen spelling is withheld too"

# Whether a commit declares a break is git-cliff's reading, so a commit it
# reads no break in is never re-handed: were it, the run would announce a break
# withheld from a commit that declares none. Each range holds such a commit
# and then the marked one, both changing both lanes.
sc_pair() { # <name> <first commit's message> -> a repo whose promoted range is that commit, then SC_BREAK's
  local d
  d=$(mkfixture "$1")
  mkdir -p "$d/wiregen" "$d/chartdata"
  printf 'module example.com/%s/wiregen\n\ngo 1.26\n' "$1" >"$d/wiregen/go.mod"
  printf 'module example.com/%s/chartdata\n\ngo 1.26\n' "$1" >"$d/chartdata/go.mod"
  fcm "$d" "feat: initial" wiregen/a.go chartdata/a.go
  git -C "$d" tag v1.0.0
  git -C "$d" tag wiregen/v1.4.0
  git -C "$d" tag chartdata/v1.1.0
  git -C "$d" branch dev
  git -C "$d" checkout -q dev
  fcm "$d" "$2" wiregen/b.go chartdata/contract.go
  fcm "$d" "$SC_BREAK" wiregen/c.go chartdata/series.go
  promote "$d" "$(git -C "$d" rev-parse dev)" >/dev/null
  printf '%s\n' "$d"
}
SCC=$(sc_pair scope-colonless "fix(wiregen): tighten the table parse

BREAKING CHANGE the routes come from an httpwire table")
compute_tb "$SCC" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(grep -c 'marks a break its scope gives wiregen' "$WORK/compute.log" || true)" \
  "minor|chartdata/v1.2.0|1" \
  "S19x: a colonless BREAKING CHANGE line is no footer, so that commit keeps its own level and only the marked commit is withheld"
# A token line inside the body paragraph, with no blank line above it, opens
# no footer to git-cliff 2.14.2.
SCY=$(sc_pair scope-body-line "fix(wiregen): tighten the table parse

The old table goes.
BREAKING CHANGE: the routes come from an httpwire table")
compute_tb "$SCY" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(grep -c 'marks a break its scope gives wiregen' "$WORK/compute.log" || true)" \
  "minor|chartdata/v1.2.0|1" \
  "S19y: a BREAKING CHANGE line inside the body is no footer, so that commit keeps its own level and only the marked commit is withheld"
# With no blank line after the subject git-cliff reads no conventional commit
# at all, so no scope and no break: the commit keeps git-cliff's own level.
SCZ=$(sc_fixture scope-no-blank "feat(wiregen): generate the client from an httpwire table
BREAKING CHANGE: wiregen takes its routes from an httpwire table only.")
compute_tb "$SCZ" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(grep -c 'marks a break its scope gives' "$WORK/compute.log" || true)" \
  "patch|chartdata/v1.2.0|0" \
  "S19z: a message git-cliff reads as unconventional is not withheld and keeps git-cliff's level"
# A footer followed by a later paragraph is still a footer to git-cliff.
SCW=$(sc_fixture scope-later-paragraph "$SC_BREAK

The old route table is gone.")
compute_tb "$SCW" stable "" true "" wiregen "$SC_LANES"
SCW_NAMED="$OUT_LEVEL"
compute_tb "$SCW" stable "" true "" chartdata "$SC_LANES"
assert_eq "$SCW_NAMED|$OUT_LEVEL" "major|minor" \
  "S19w: a break whose footer a later paragraph follows is withheld from the lane the scope does not name, and kept by the one it names"

# A lane that owns nothing of the commit but a document it embeds already
# reaches git-cliff as a re-handed message, so the break is withheld on that
# path too: chartdata's only changed file here is the contract document
# wiregen regenerated, which the cliff config drops as a doc and the embed
# directive puts back.
SCE=$(mkfixture scope-embedded)
mkdir -p "$SCE/wiregen" "$SCE/chartdata"
printf 'module example.com/sce/wiregen\n\ngo 1.26\n' >"$SCE/wiregen/go.mod"
printf 'module example.com/sce/chartdata\n\ngo 1.26\n' >"$SCE/chartdata/go.mod"
printf 'package chartdata\n\nimport _ "embed"\n\n//go:embed contract.md\nvar C string\n' >"$SCE/chartdata/chartdata.go"
fcm "$SCE" "feat: initial" wiregen/a.go chartdata/contract.md
git -C "$SCE" tag v1.0.0
git -C "$SCE" tag chartdata/v1.1.0
git -C "$SCE" branch dev
git -C "$SCE" checkout -q dev
fcm "$SCE" "feat(wiregen)!: regenerate the contract document" wiregen/b.go chartdata/contract.md
promote "$SCE" "$(git -C "$SCE" rev-parse dev)" >/dev/null
compute_tb "$SCE" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE" "minor|chartdata/v1.2.0" \
  "S19p: a break is withheld from a lane that counts the commit through an embedded doc"

# A scope naming a lane the commit changes no file of names no lane the commit
# can release, so the break stays where the paths put it, as for a commit with
# no scope, and the run says which commit and which scope: withholding it there
# would drop the break from every lane's arithmetic.
SCT=$(mkfixture scope-untouched)
mkdir -p "$SCT/wiregen" "$SCT/chartdata"
printf 'module example.com/sct/wiregen\n\ngo 1.26\n' >"$SCT/wiregen/go.mod"
printf 'module example.com/sct/chartdata\n\ngo 1.26\n' >"$SCT/chartdata/go.mod"
fcm "$SCT" "feat: initial" wiregen/a.go chartdata/a.go root.go
git -C "$SCT" tag v1.0.0
git -C "$SCT" tag wiregen/v1.4.0
git -C "$SCT" tag chartdata/v1.1.0
git -C "$SCT" branch dev
git -C "$SCT" checkout -q dev
fcm "$SCT" "$SC_BREAK" chartdata/contract.go root.go
promote "$SCT" "$(git -C "$SCT" rev-parse dev)" >/dev/null
compute_tb "$SCT" stable "" true "" "" "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(grep -c 'break scoped to wiregen, whose own release counts no change from it' "$WORK/compute.log" || true)" \
  "major|v2.0.0|1" "S19q: a break scoped to a lane the commit leaves alone breaks the lanes it changed, under a notice naming that scope"

# The lane a scope names takes the break only where that lane's own release
# counts the commit, which is not the question of which files it owns: a commit
# changing wiregen/README.md and chartdata/contract.go ships nothing from
# wiregen, so a break withheld from chartdata there would reach no lane's
# arithmetic, and chartdata keeps it under the same notice.
SCS=$(mkfixture scope-doc-only)
mkdir -p "$SCS/wiregen" "$SCS/chartdata"
printf 'module example.com/scs/wiregen\n\ngo 1.26\n' >"$SCS/wiregen/go.mod"
printf 'module example.com/scs/chartdata\n\ngo 1.26\n' >"$SCS/chartdata/go.mod"
fcm "$SCS" "feat: initial" wiregen/a.go chartdata/a.go
git -C "$SCS" tag v1.0.0
git -C "$SCS" tag wiregen/v1.4.0
git -C "$SCS" tag chartdata/v1.1.0
git -C "$SCS" branch dev
git -C "$SCS" checkout -q dev
fcm "$SCS" "$SC_BREAK" wiregen/README.md chartdata/contract.go
promote "$SCS" "$(git -C "$SCS" rev-parse dev)" >/dev/null
compute_tb "$SCS" stable "" true "" wiregen "$SC_LANES"
assert_eq "$OUT_LEVEL" "none" "S19r precondition: the lane the scope names counts no change from that commit"
compute_tb "$SCS" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(grep -c 'break scoped to wiregen, whose own release counts no change from it' "$WORK/compute.log" || true)" \
  "major|chartdata/v2.0.0|1" "S19r: a break scoped to a lane that releases nothing from the commit stays with the lane that counts it"

# The named lane counts a commit whose only path it owns is a document it ships
# through a non-test //go:embed, which is the second half of its own release
# rule, so the break reaches that lane and is withheld from the other.
SCG=$(mkfixture scope-embedded-scope)
mkdir -p "$SCG/wiregen" "$SCG/chartdata"
printf 'module example.com/scg/wiregen\n\ngo 1.26\n' >"$SCG/wiregen/go.mod"
printf 'module example.com/scg/chartdata\n\ngo 1.26\n' >"$SCG/chartdata/go.mod"
printf 'package wiregen\n\nimport _ "embed"\n\n//go:embed manual.md\nvar M string\n' >"$SCG/wiregen/wiregen.go"
fcm "$SCG" "feat: initial" wiregen/manual.md chartdata/a.go
git -C "$SCG" tag v1.0.0
git -C "$SCG" tag wiregen/v1.4.0
git -C "$SCG" tag chartdata/v1.1.0
git -C "$SCG" branch dev
git -C "$SCG" checkout -q dev
fcm "$SCG" "$SC_BREAK" wiregen/manual.md chartdata/contract.go
promote "$SCG" "$(git -C "$SCG" rev-parse dev)" >/dev/null
compute_tb "$SCG" stable "" true "" wiregen "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE" "major|wiregen/v2.0.0" \
  "S19u precondition: the named lane counts that commit, through the document it embeds"
compute_tb "$SCG" stable "" true "" chartdata "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE" "minor|chartdata/v1.2.0" \
  "S19u: so the break is withheld from the lane the scope does not name"

# Two breaks in one range, scoped to two lanes whose answers differ, so the
# second answer cannot be the first's: wiregen releases b.go from the earlier
# commit, chartdata releases nothing from the later one, whose only chartdata
# path is a document, and wiregen releases that one's x.go.
SCK=$(mkfixture scope-two-lanes)
mkdir -p "$SCK/wiregen" "$SCK/chartdata"
printf 'module example.com/sck/wiregen\n\ngo 1.26\n' >"$SCK/wiregen/go.mod"
printf 'module example.com/sck/chartdata\n\ngo 1.26\n' >"$SCK/chartdata/go.mod"
fcm "$SCK" "feat: initial" wiregen/a.go chartdata/a.go root.go
git -C "$SCK" tag v1.0.0
git -C "$SCK" branch dev
git -C "$SCK" checkout -q dev
fcm "$SCK" "$SC_BREAK" wiregen/b.go root.go
fcm "$SCK" "feat(chartdata)!: settle the series shape" wiregen/x.go chartdata/README.md root.go
promote "$SCK" "$(git -C "$SCK" rev-parse dev)" >/dev/null
compute_tb "$SCK" stable "" true "" "" "$SC_LANES"
assert_eq "$OUT_LEVEL|$OUT_BASE|$(grep -c 'marks a break its scope gives wiregen' "$WORK/compute.log" || true)|$(grep -c 'break scoped to chartdata, whose own release counts no change from it' "$WORK/compute.log" || true)" \
  "major|v2.0.0|1|1" "S19v: each lane-scoped break in a range is answered by its own lane's walks"

# The scope's lane is asked by the walks its own run makes, so a run that
# cannot make them refuses rather than picking an arm. The unit's own walk is
# the first call matching the glob, the scope's lane the second.
git_refused "S19s: a run where git cannot walk the range for the scope's lane" \
  '*log --no-merges --root --no-renames *' 2 \
  "is a change wiregen counts" "$SCB" \
  CHANNEL=stable PENDING_IN_RANGE=true LANE=chartdata GO_LANES_JSON="$SC_LANES" bash "$ACTION"

# The lane scopes are read out of GO_LANES_JSON, so a value that is not a list
# of dirs is refused rather than read as naming no lane at all.
refused "S19j: a GO_LANES_JSON that is not an array of lane dirs" \
  "GO_LANES_JSON must be a JSON array of lane dirs" "$SCB" \
  CHANNEL=stable PENDING_IN_RANGE=true LANE=chartdata GO_LANES_JSON='{"wiregen":"1"}' bash "$ACTION"

echo "PASS: git-cliff $VERSION semantics match the release-gate contract"
