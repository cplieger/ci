#!/usr/bin/env bash
# Install pinned release binaries into <dest-dir> and print each one's path:
#   install-tool.sh <dest-dir> <tool>...
# Every download is checked against its pinned sha256 before it is extracted or
# run. A binary already installed from the pinned digest is kept, so a rerun
# downloads nothing. Exits 1 when it refuses a tool (no build pinned for this
# host, a digest mismatch) or cannot write its files, and 2 on a usage error; a
# failed download or extraction exits with curl's, tar's or unzip's own status.
# shellcheck disable=SC2034 # the pins are read by name, through sha_var
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

# Each <TOOL>_SHA256_<OS>_<ARCH> line's trailer is the release tag it digests,
# and equals <TOOL>_VERSION (scripts/test_install_tool.py): Renovate moves the
# version and every digest of one depName in the same pull request.

# renovate: datasource=github-releases depName=rhysd/actionlint
ACTIONLINT_VERSION=v1.7.12
# renovate: datasource=github-release-attachments depName=rhysd/actionlint
ACTIONLINT_SHA256_LINUX_AMD64=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8 # v1.7.12
# renovate: datasource=github-release-attachments depName=rhysd/actionlint
ACTIONLINT_SHA256_LINUX_ARM64=325e971b6ba9bfa504672e29be93c24981eeb1c07576d730e9f7c8805afff0c6 # v1.7.12

# renovate: datasource=github-releases depName=koalaman/shellcheck
SHELLCHECK_VERSION=v0.12.0
# renovate: datasource=github-release-attachments depName=koalaman/shellcheck
SHELLCHECK_SHA256_LINUX_AMD64=11b3672390576d2dc9d7172d52d51a90f917100b07e0f840a1a96bcc6bc9294e # v0.12.0
# renovate: datasource=github-release-attachments depName=koalaman/shellcheck
SHELLCHECK_SHA256_LINUX_ARM64=67c620344c90f87fe229844d537bc45499c9e6bb93efeb136d0ccf05b6f51aed # v0.12.0

# renovate: datasource=github-releases depName=mvdan/sh
SHFMT_VERSION=v3.15.0
# renovate: datasource=github-release-attachments depName=mvdan/sh
SHFMT_SHA256_LINUX_AMD64=f2492d84c0608cccadabf7b1f94f0b669352f17c5d19ecac5f1418b6835f5e41 # v3.15.0
# renovate: datasource=github-release-attachments depName=mvdan/sh
SHFMT_SHA256_LINUX_ARM64=80d76b688845a088c186a33842ab92678de473535e8c4a52a8777d0c69bd435a # v3.15.0

# The repository also tags lychee-lib-*, so the pin is the whole binary tag.
# renovate: datasource=github-releases depName=lycheeverse/lychee
LYCHEE_VERSION=lychee-v0.24.2
# renovate: datasource=github-release-attachments depName=lycheeverse/lychee
LYCHEE_SHA256_LINUX_AMD64=1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a # lychee-v0.24.2
# renovate: datasource=github-release-attachments depName=lycheeverse/lychee
LYCHEE_SHA256_LINUX_ARM64=91a7bd65685da41b90ccb9bc867a3d649a7818042dae04ff405e55a25bddee4c # lychee-v0.24.2

# renovate: datasource=github-releases depName=golangci/golangci-lint
GOLANGCI_LINT_VERSION=v2.16.0
# renovate: datasource=github-release-attachments depName=golangci/golangci-lint
GOLANGCI_LINT_SHA256_LINUX_AMD64=9bb2f6f4a1d527a30f4dbf185efcb6435e86578f3bef62eb0a476467ca15e758 # v2.16.0
# renovate: datasource=github-release-attachments depName=golangci/golangci-lint
GOLANGCI_LINT_SHA256_LINUX_ARM64=528fd13315d32c624407cbd1f8e0193cbb469c3911ff5c998fbc5a40091e1066 # v2.16.0
# renovate: datasource=github-release-attachments depName=golangci/golangci-lint
GOLANGCI_LINT_SHA256_DARWIN_AMD64=7710ab59de86192b35ec8426689c2f872a76ee4bd9bb32d1b5250a46bcdbe073 # v2.16.0
# renovate: datasource=github-release-attachments depName=golangci/golangci-lint
GOLANGCI_LINT_SHA256_DARWIN_ARM64=8f3104e0d219eab74e020263cc3b7a19f5b8868bbf4778ccce2eaaa86bfe5bcf # v2.16.0
# renovate: datasource=github-release-attachments depName=golangci/golangci-lint
GOLANGCI_LINT_SHA256_WINDOWS_AMD64=56481aba18cd0c47d93598c85e369090375e83c0ee1da0b4e08f381d6cec8219 # v2.16.0
# renovate: datasource=github-release-attachments depName=golangci/golangci-lint
GOLANGCI_LINT_SHA256_WINDOWS_ARM64=f0441ab6d2510278e337ef9e5d62ad4e5bcc3ffc52828016054a19750448e420 # v2.16.0

# renovate: datasource=github-releases depName=prometheus/prometheus
PROMTOOL_VERSION=v3.17.0
# renovate: datasource=github-release-attachments depName=prometheus/prometheus
PROMTOOL_SHA256_LINUX_AMD64=9a73a05033c76ccec9dba2285eabdd897d347186908fa79417356f915fdb9427 # v3.17.0
# renovate: datasource=github-release-attachments depName=prometheus/prometheus
PROMTOOL_SHA256_LINUX_ARM64=149efa3659ecb9b656f49ed1c3f6527e5d069730a0f7f54e072afa8f2377ae04 # v3.17.0

# renovate: datasource=github-releases depName=grafana/loki
LOKITOOL_VERSION=v3.7.11
# renovate: datasource=github-release-attachments depName=grafana/loki
LOKITOOL_SHA256_LINUX_AMD64=7d16c5dc159b412ea5d460cba5623e50f2120152cc508e3e02a724fa057cc079 # v3.7.11
# renovate: datasource=github-release-attachments depName=grafana/loki
LOKITOOL_SHA256_LINUX_ARM64=050e3da584063eb6f61cbfb2bd75b204e0180761df3f6e2d9707cd314da51ccd # v3.7.11

# renovate: datasource=github-releases depName=orhun/git-cliff
GIT_CLIFF_VERSION=v2.14.2
# renovate: datasource=github-release-attachments depName=orhun/git-cliff
GIT_CLIFF_SHA256_LINUX_AMD64=24f397c733add5390fdceee3a2088588ab0d5f944ce00d34cb7029b888cf2db4 # v2.14.2
# renovate: datasource=github-release-attachments depName=orhun/git-cliff
GIT_CLIFF_SHA256_LINUX_ARM64=69e208f6e4baef3a0f9b759d5f44223aa9336b86c691072a3d0c98d35a816e69 # v2.14.2

# renovate: datasource=github-releases depName=gitleaks/gitleaks
GITLEAKS_VERSION=v8.30.1
# renovate: datasource=github-release-attachments depName=gitleaks/gitleaks
GITLEAKS_SHA256_LINUX_AMD64=551f6fc83ea457d62a0d98237cbad105af8d557003051f41f3e7ca7b3f2470eb # v8.30.1
# renovate: datasource=github-release-attachments depName=gitleaks/gitleaks
GITLEAKS_SHA256_LINUX_ARM64=e4a487ee7ccd7d3a7f7ec08657610aa3606637dab924210b3aee62570fb4b080 # v8.30.1

# renovate: datasource=github-releases depName=oras-project/oras
ORAS_VERSION=v1.5.0
# renovate: datasource=github-release-attachments depName=oras-project/oras
ORAS_SHA256_LINUX_AMD64=a3f9600ede822fa0eacc1160cb27243c1253f62cf2ddada7bebe203c551e6bb6 # v1.5.0
# renovate: datasource=github-release-attachments depName=oras-project/oras
ORAS_SHA256_LINUX_ARM64=26a0cc897d9237b828c997b767d096798cdb46184183e20765d623edaf3eba95 # v1.5.0

# cosign majors change sign-blob defaults (v2 to v3 broke release SBOM
# signing), so read the changelog before a major lands.
# renovate: datasource=github-releases depName=sigstore/cosign
COSIGN_VERSION=v3.1.7
# renovate: datasource=github-release-attachments depName=sigstore/cosign
COSIGN_SHA256_LINUX_AMD64=51c91de4d1a42872db0067b48518175e8cb08f6c1d53c21bdc8cb1c552f53afe # v3.1.7
# renovate: datasource=github-release-attachments depName=sigstore/cosign
COSIGN_SHA256_LINUX_ARM64=c84ae4e7cf6e53144927a255cc74f160d737d916332d2e78eec681ec33b90977 # v3.1.7

# renovate: datasource=github-releases depName=cue-lang/cue
CUE_VERSION=v0.18.1
# renovate: datasource=github-release-attachments depName=cue-lang/cue
CUE_SHA256_LINUX_AMD64=94ea726212617b7bcfaca76d93f4750828c5f4998e52f787d04f14ac159dde39 # v0.18.1
# renovate: datasource=github-release-attachments depName=cue-lang/cue
CUE_SHA256_LINUX_ARM64=a1bf67ed18efb1d8ba1d76c15246bd8e948765860add6067b0bab383b1380be1 # v0.18.1

# renovate: datasource=github-releases depName=go-gremlins/gremlins
GREMLINS_VERSION=v0.10.0
# renovate: datasource=github-release-attachments depName=go-gremlins/gremlins
GREMLINS_SHA256_LINUX_AMD64=9bdf6dc19f5686499ff3a7345f0e06694674bd9ac7c892ddfecc9209cb465f33 # v0.10.0
# renovate: datasource=github-release-attachments depName=go-gremlins/gremlins
GREMLINS_SHA256_LINUX_ARM64=ae38f4a744b60602f19bf6ad2ec812c405ec8133b1e10cd24f05022b6f28fcc8 # v0.10.0

usage() {
  echo "usage: install-tool.sh <dest-dir> actionlint|shellcheck|shfmt|lychee|golangci-lint|promtool|lokitool|git-cliff|gitleaks|oras|cosign|cue|gremlins..." >&2
  exit 2
}
[ "$#" -ge 2 ] || usage
dest=$1
shift

case "$(uname -s)" in
  Linux) os=linux ;;
  Darwin) os=darwin ;;
  MINGW* | MSYS* | CYGWIN*) os=windows ;;
  *) os= ;;
esac
# RUNNER_ARCH first: Git Bash on a Windows ARM64 runner is an emulated x86_64
# build, so uname -m misreports there.
case "${RUNNER_ARCH:-$(uname -m)}" in
  X64 | x86_64 | amd64) arch=amd64 march=x86_64 ;;
  ARM64 | aarch64 | arm64) arch=arm64 march=aarch64 ;;
  *) arch= ;;
esac
if [ -z "$os" ] || [ -z "$arch" ]; then
  gha_annotate error 'install-tool: no build for %s %s' "$(uname -s)" "${RUNNER_ARCH:-$(uname -m)}" >&2
  exit 1
fi

# 7 retries on curl's exponential backoff span about two minutes, enough to
# outlast a release-asset brownout. A wrong version takes that long to fail,
# since its 404 is retried; a wrong digest fails right after the download,
# before anything is extracted. -o, never a pipe: curl resets partial output on
# a retried mid-transfer failure (exit 56) only when it writes a file.
fetch() {
  curl -fsSL --connect-timeout 10 --max-time 300 \
    --retry 7 --retry-max-time 150 --retry-all-errors \
    -o "$2" "$1"
}

# macOS ships shasum; sha256sum comes only with GNU coreutils.
sha256() {
  local sum
  if command -v sha256sum >/dev/null; then
    sum=$(sha256sum "$1")
  else
    sum=$(shasum -a 256 "$1")
  fi
  echo "${sum%% *}"
}

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$dest"

for tool in "$@"; do
  exe=$tool
  [ "$os" = windows ] && exe=$tool.exe
  case "$tool" in
    actionlint)
      pin=ACTIONLINT version=$ACTIONLINT_VERSION
      url="https://github.com/rhysd/actionlint/releases/download/${version}/actionlint_${version#v}_${os}_${arch}.tar.gz"
      member=actionlint
      ;;
    shellcheck)
      pin=SHELLCHECK version=$SHELLCHECK_VERSION
      url="https://github.com/koalaman/shellcheck/releases/download/${version}/shellcheck-${version}.${os}.${march}.tar.gz"
      member="shellcheck-${version}/shellcheck"
      ;;
    shfmt)
      pin=SHFMT version=$SHFMT_VERSION
      url="https://github.com/mvdan/sh/releases/download/${version}/shfmt_${version}_${os}_${arch}"
      member=
      ;;
    lychee)
      pin=LYCHEE version=$LYCHEE_VERSION
      url="https://github.com/lycheeverse/lychee/releases/download/${version}/lychee-${march}-unknown-${os}-gnu.tar.gz"
      member="lychee-${march}-unknown-${os}-gnu/lychee"
      ;;
    golangci-lint)
      pin=GOLANGCI_LINT version=$GOLANGCI_LINT_VERSION
      name="golangci-lint-${version#v}-${os}-${arch}"
      ext=tar.gz
      [ "$os" = windows ] && ext=zip
      url="https://github.com/golangci/golangci-lint/releases/download/${version}/${name}.${ext}"
      member="$name/$exe"
      ;;
    promtool)
      pin=PROMTOOL version=$PROMTOOL_VERSION
      name="prometheus-${version#v}.${os}-${arch}"
      url="https://github.com/prometheus/prometheus/releases/download/${version}/${name}.tar.gz"
      member="$name/promtool"
      ;;
    lokitool)
      pin=LOKITOOL version=$LOKITOOL_VERSION
      url="https://github.com/grafana/loki/releases/download/${version}/lokitool-${os}-${arch}.zip"
      member="lokitool-${os}-${arch}"
      ;;
    git-cliff)
      pin=GIT_CLIFF version=$GIT_CLIFF_VERSION
      url="https://github.com/orhun/git-cliff/releases/download/${version}/git-cliff-${version#v}-${march}-unknown-${os}-gnu.tar.gz"
      member="git-cliff-${version#v}/git-cliff"
      ;;
    gitleaks)
      pin=GITLEAKS version=$GITLEAKS_VERSION
      garch=$arch
      [ "$arch" = amd64 ] && garch=x64
      url="https://github.com/gitleaks/gitleaks/releases/download/${version}/gitleaks_${version#v}_${os}_${garch}.tar.gz"
      member=gitleaks
      ;;
    oras)
      pin=ORAS version=$ORAS_VERSION
      url="https://github.com/oras-project/oras/releases/download/${version}/oras_${version#v}_${os}_${arch}.tar.gz"
      member=oras
      ;;
    cosign)
      pin=COSIGN version=$COSIGN_VERSION
      url="https://github.com/sigstore/cosign/releases/download/${version}/cosign-${os}-${arch}"
      member=
      ;;
    cue)
      pin=CUE version=$CUE_VERSION
      url="https://github.com/cue-lang/cue/releases/download/${version}/cue_${version}_${os}_${arch}.tar.gz"
      member=cue
      ;;
    gremlins)
      pin=GREMLINS version=$GREMLINS_VERSION
      url="https://github.com/go-gremlins/gremlins/releases/download/${version}/gremlins_${version#v}_${os}_${arch}.tar.gz"
      member=gremlins
      ;;
    *) usage ;;
  esac
  sha_var=$(printf '%s_SHA256_%s_%s' "$pin" "$os" "$arch" | tr '[:lower:]' '[:upper:]')
  want=${!sha_var:-}
  if [ -z "$want" ]; then
    gha_annotate error 'install-tool: no %s build pinned for %s/%s' "$tool" "$os" "$arch" >&2
    exit 1
  fi

  bin="$dest/$exe"
  if [ -x "$bin" ] && [ "$(cat "$dest/.$tool.sha256" 2>/dev/null)" = "$want" ]; then
    echo "$bin"
    continue
  fi
  file="$work/${url##*/}"
  fetch "$url" "$file"
  got=$(sha256 "$file")
  if [ "$got" != "$want" ]; then
    gha_annotate error 'install-tool: %s %s has sha256 %s, not the pinned %s' "$tool" "${url##*/}" "$got" "$want" >&2
    exit 1
  fi
  case "$file" in
    *.tar.gz) tar -xzf "$file" -C "$work" "$member" ;;
    # Windows' own bsdtar reads zip; Git Bash's tar is GNU tar, which cannot,
    # and its images ship no unzip.
    *.zip)
      if [ "$os" = windows ]; then
        "$SYSTEMROOT/System32/tar.exe" -xf "$(cygpath -w "$file")" -C "$(cygpath -w "$work")" "$member"
      else
        unzip -q "$file" "$member" -d "$work"
      fi
      ;;
    *) member=${file##*/} ;;
  esac
  cp "$work/$member" "$bin"
  chmod 0755 "$bin"
  echo "$want" >"$dest/.$tool.sha256"
  echo "$bin"
done
