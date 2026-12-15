#!/usr/bin/env bash
# gorelease-check.sh [LANE]: release.yaml's API compatibility check, run in the module's directory
# before its tag, since the proxy serves a tag at once. VERSION is the next stable version on both
# channels, vX.Y.Z or LANE/vX.Y.Z for a nested lane (a dev tag adds -dev.N to it and is never passed
# here), compared with the module's newest stable tag. Exits 1 to refuse the release; a skip, a pass
# and a check that could not run exit 0. The caller owns a clean tree: gorelease refuses one that
# `git status --porcelain` calls dirty, which reads as operational and lets the release through.
# RUNNER_TEMP and GITHUB_STEP_SUMMARY are the step's. A decided break ships under a minor through
# the module's api-accept.txt (gorelease-accept.py).
set -euo pipefail

TOOLS="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=SCRIPTDIR/gha-log.sh
. "$TOOLS/gha-log.sh"
# shellcheck source=SCRIPTDIR/release-tag.sh
. "$TOOLS/release-tag.sh"

lane=${1-}
prefix=${lane:+$lane/}
who=${lane:+lane $lane: }
# gorelease and gorelease-accept.py take the bare version; every message names the tag.
rel=${VERSION#"$prefix"}
if [ -n "$lane" ] && [ "$rel" = "$VERSION" ]; then
  gha_annotate error '%sVERSION %s is not a tag of this lane' "$who" "$VERSION"
  exit 1
fi

if ls ./*.go >/dev/null 2>&1 && grep -qE '^package main$' ./*.go 2>/dev/null; then
  gha_annotate notice '%spackage is main (application, not a consumed module) - skipping API check' "${who:-root }"
  exit 0
fi

ver="${rel#v}"
major="${ver%%.*}"
if ! tags=$(git tag --list --sort=-v:refname); then
  gha_annotate warning '%sgit cannot list the tags, so the previous stable tag is unknown - skipping API check' "$who"
  exit 0
fi
prev=$(grep -m1 -E -- "$(release_tag_re stable "$lane")" <<<"$tags" || true)
if [ -z "$prev" ]; then
  gha_annotate notice '%sno previous stable tag - nothing to compare, skipping API check' "$who"
  exit 0
fi
base=${prev#"$prefix"}
prev_major="${base#v}"
prev_major="${prev_major%%.*}"
if [ "$major" != "$prev_major" ]; then
  gha_annotate notice 'major bump %s -> %s: a break is deliberate here, so a report carries no information and gorelease is skipped' "${prev}" "${VERSION}"
  exit 0
fi

# renovate: datasource=go depName=golang.org/x/exp
XEXP_VERSION=v0.0.0-20261214193729-c46b427933ef
# gorelease type-checks the module, so its binary needs a toolchain at least as new as the
# module's go directive. A bare GOTOOLCHAIN=auto resolves only x/exp's own minimum, and a module
# on a newer Go then fails to load at both versions (`package requires newer Go version`, seen on
# cplieger/scheduler v4.0.1). `go<ver>+auto` sets that floor and still upgrades for x/exp.
mod_go=$(go mod edit -json 2>/dev/null | sed -n 's/^[[:space:]]*"Go": "\([^"]*\)".*/\1/p' | head -1)
if [ -n "$mod_go" ]; then
  TOOLCHAIN="go${mod_go}+auto"
else
  TOOLCHAIN=auto
fi
GOTOOLCHAIN="$TOOLCHAIN" go install "golang.org/x/exp/cmd/gorelease@${XEXP_VERSION}" || {
  gha_annotate warning '%sgorelease install failed - skipping API check (infrastructure fault, not an API verdict)' "$who"
  exit 0
}

out="$RUNNER_TEMP/gorelease.txt"
# Guarded: under -e a bare non-zero exit would end the script before it reports the verdict.
rc=0
"$(go env GOPATH)/bin/gorelease" -base="$base" -version="$rel" >"$out" 2>&1 || rc=$?

# gorelease's exit code does not separate its outcomes (cmd/gorelease/gorelease.go at the pin):
# 0 accepts, 2 is a usage error (this script's defect), and 1 is either a verdict, its report on
# stdout with no log line, or an operational failure that log.Fatal prints behind the
# `gorelease: ` prefix. A package load error writes its errors into the report and exits 1 with no
# prefix; gorelease's exact summary sentence tells it apart, since `errors in base version` also
# appears in a report that did compare. Neither compared the surface, so both fail open.
verdict=api
if [ "$rc" -eq 0 ]; then
  verdict=ok
elif [ "$rc" -eq 2 ]; then
  verdict=usage
elif grep -q '^gorelease: ' "$out"; then
  verdict=operational
elif grep -qx 'Errors were found in one or more packages\.' "$out"; then
  verdict=operational
fi

# api-accept.txt is the module's own, in the working directory; gorelease-accept.py owns its
# format and the recomputed verdict.
accept_md="$RUNNER_TEMP/api-accept.md"
if [ -f api-accept.txt ] && { [ "$verdict" = ok ] || [ "$verdict" = api ]; }; then
  # The checks gorelease's incompatible-changes verdict hides need these two lookups; a failed
  # one is omitted, which gorelease-accept.py treats as blocking.
  lookups=()
  if [ "$verdict" = api ]; then
    modpath=$(awk '$1=="module"{print $2; exit}' go.mod)
    if existing=$(cd "$RUNNER_TEMP" && GOFLAGS='' go list -m -versions -f '{{join .Versions " "}}' "$modpath"); then
      lookups+=(--existing "$existing")
    fi
    # gorelease's own lookup (findSelectedVersion after prepareLoadDir in
    # cmd/gorelease/gorelease.go) runs in a module that requires this one and copies only go.mod's
    # go and require lines, so the module's replace and exclude do not apply. `go list -mod=mod -m
    # all` stands in for the `go get` gorelease runs there first: it raises each root to its
    # selected version, which a lazy `go list -m` reads.
    self_version() {
      local dir args
      args=$(go mod edit -json | jq -r '(.Go // empty | "-go=" + .), (.Require[]? | "-require=\(.Path)@\(.Version)")') || return 1
      dir=$(mktemp -d "$RUNNER_TEMP/gorelease-self.XXXXXX") || return 1
      printf 'module gorelease-self\n' >"$dir/go.mod" || return 1
      if [ -f go.sum ]; then
        cp go.sum "$dir/go.sum" || return 1
      fi
      local -a edit=("-require=$modpath@$rel" "-replace=$modpath=$PWD")
      if [ -n "$args" ]; then
        mapfile -t -O "${#edit[@]}" edit <<<"$args"
      fi
      (cd "$dir" && go mod edit "${edit[@]}" && go list -mod=mod -m all >/dev/null \
        && go list -m -f '{{.Version}}' -- "$modpath")
    }
    if self=$(self_version); then
      lookups+=(--self "$self")
    fi
  fi
  arc=0
  python3 "$TOOLS/gorelease-accept.py" --verdict "$verdict" --report "$out" \
    --accept api-accept.txt --base "$base" --version "$rel" \
    "${lookups[@]}" --summary "$accept_md" || arc=$?
  case "$verdict:$arc" in
    ok:0 | api:1) ;;
    api:0) verdict=accepted ;;
    *) verdict=accept-error ;;
  esac
fi

{
  echo "### API compatibility: ${prev} -> ${VERSION}"
  echo ""
  case "$verdict" in
    ok)
      echo "gorelease accepts ${VERSION} as consistent with the exported-surface changes."
      ;;
    api)
      echo "gorelease REJECTED ${VERSION} for these changes, and this FAILS the release."
      echo "It reports either an incompatible exported-surface change under a"
      echo "non-major bump or a release diagnostic (\`isSuccessful\` covers both)."
      echo "So read the report below before assuming which: if the version is"
      echo "wrong, the commit that mints it needs a \`!\` to cut a major; if the"
      echo "change is compatible and the report is wrong, investigate with apidiff;"
      echo "if the break is decided for a minor, list each line in \`api-accept.txt\`."
      ;;
    accepted)
      echo "gorelease rejected ${VERSION} only for incompatible changes this"
      echo "repository's \`api-accept.txt\` accepts, so the release proceeds."
      ;;
    accept-error)
      echo "**\`api-accept.txt\` could not be applied, and this FAILS the release.**"
      echo "The log names the line or argument it could not use."
      ;;
    operational)
      echo "**gorelease could not run, so the API surface was NOT checked.**"
      echo "This is an operational fault, not a verdict on ${VERSION} — a proxy"
      echo "or module-download failure, an unavailable base, or a load error."
      echo "The release proceeds UNVERIFIED. A repo that reports this on every"
      echo "release has a permanently disabled gate; treat a repeat as a defect."
      ;;
    usage)
      echo "**gorelease rejected this step's own arguments (exit 2).**"
      echo "That is a defect in this workflow, not a verdict on ${VERSION}."
      ;;
  esac
  echo ""
  if [ -f "$accept_md" ]; then
    cat "$accept_md"
  fi
  echo '```'
  head -c 8000 "$out"
  echo '```'
} >>"$GITHUB_STEP_SUMMARY"

# The log gets the report too, since a step summary is absent from `gh run view --log` and the
# check-run API; only for a non-ok verdict, as this runs on every library release.
if [ "$verdict" != ok ]; then
  gha_annotate group 'gorelease report (%s -> %s, verdict: %s)' "${prev}" "${VERSION}" "${verdict}"
  head -c 8000 "$out"
  echo "::endgroup::"
fi

case "$verdict" in
  api)
    gha_annotate error 'gorelease rejected %s for these exported-surface changes (report above, and in the run summary)' "${VERSION}"
    exit 1
    ;;
  usage)
    gha_annotate error '%sgorelease usage error - this step invoked it wrongly (report above, and in the run summary)' "$who"
    exit 1
    ;;
  accepted)
    gha_annotate notice 'every incompatible change gorelease reported for %s is in api-accept.txt (report above, and in the run summary)' "${VERSION}"
    exit 0
    ;;
  accept-error)
    gha_annotate error '%sapi-accept.txt could not be applied to the gorelease report (see above)' "$who"
    exit 1
    ;;
  operational)
    # Failing every release on an unreachable checker would teach every consumer to ignore it.
    gha_annotate warning 'gorelease could not run, so %s published WITHOUT an API check (report above, and in the run summary)' "${VERSION}"
    exit 0
    ;;
esac
exit 0
