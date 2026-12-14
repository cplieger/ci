#!/usr/bin/env bash
# End-to-end probe of the two-branch release model: a throwaway Go repository
# with the nested lane yamlenv lives through dev builds, promotions and stable
# runs. Release runs replay release.yaml's detect and go-nested jobs, and
# promotions promote.yaml's jobs, through scripts/workflow_replay.py;
# promote.py writes to a fake GitHub backed by the fixture's bare repository.
# The harness stands in for the publishing jobs: it tags what a run selected,
# creates the Release and records the receipt. CLIFF_BIN skips the download.
# shellcheck disable=SC2016 # expected values quote markdown backticks
set -euo pipefail
export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_SYSTEM=/dev/null
export GIT_AUTHOR_NAME=probe GIT_AUTHOR_EMAIL=probe@example.invalid
export GIT_COMMITTER_NAME=probe GIT_COMMITTER_EMAIL=probe@example.invalid
export PYTHONDONTWRITEBYTECODE=1
unset GITHUB_TOKEN GH_TOKEN

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
RELEASE_YAML="$ROOT/.github/workflows/release.yaml"
PROMOTE_YAML="$ROOT/.github/workflows/promote.yaml"
REPLAY="$ROOT/scripts/workflow_replay.py"
RS="$ROOT/scripts/release-state.sh"
WORK="$(mktemp -d /tmp/release-model-probe.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT
export TMPDIR="$WORK/tmp"
mkdir -p "$TMPDIR"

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

if [ -n "${CLIFF_BIN:-}" ]; then
  CLIFF="$CLIFF_BIN"
else
  VERSION=$(grep -m1 -oE 'CLIFF_VERSION=v[0-9.]+' "$RELEASE_YAML" | cut -d= -f2)
  SHA256=$(grep -m1 -oE 'CLIFF_SHA256=[a-f0-9]{64}' "$RELEASE_YAML" | cut -d= -f2)
  [ -n "$VERSION" ] && [ -n "$SHA256" ] || fail "no git-cliff pin found in $RELEASE_YAML"
  curl -fsSL --connect-timeout 10 --max-time 120 --retry 7 --retry-max-time 150 --retry-all-errors -o "$WORK/git-cliff.tgz" \
    "https://github.com/orhun/git-cliff/releases/download/${VERSION}/git-cliff-${VERSION#v}-x86_64-unknown-linux-gnu.tar.gz"
  echo "${SHA256}  ${WORK}/git-cliff.tgz" | sha256sum -c -
  tar xzf "$WORK/git-cliff.tgz" -C "$WORK" --strip-components=1 "git-cliff-${VERSION#v}/git-cliff"
  CLIFF="$WORK/git-cliff"
fi
"$CLIFF" --version >/dev/null || fail "git-cliff binary unusable"

# ── Stubs: gh (statuses, Releases, pulls), git-cliff on PATH, python3 ────────
BIN="$WORK/bin"
export GH_DIR="$WORK/gh" O="$WORK/app.git" REAL_PY
REAL_PY=$(command -v python3)
mkdir -p "$BIN" "$GH_DIR"
ln -s "$CLIFF" "$BIN/git-cliff"
cat >"$BIN/gh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >>"$GH_DIR/log"
[ "${1:-}" = api ] || { echo "stub: unexpected gh $*" >&2; exit 22; }
shift
jqf="" ep="" method=GET ctx="" paginate=0 inc=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --jq) jqf=$2; shift 2 ;;
    -X) method=$2; shift 2 ;;
    -f) case "$2" in context=*) ctx=${2#context=} ;; esac; shift 2 ;;
    --paginate) paginate=1; shift ;;
    -i) inc=1; shift ;;
    -*) echo "stub: unexpected gh flag $1" >&2; exit 22 ;;
    *) ep=${1#https://api.github.com/}; shift ;;
  esac
done
R=repos/o/app
case "$method $ep" in
  # One page, read only through the walker: `-i` on page one of the absolute URL.
  "GET $R/commits/"*"/statuses?per_page=100&page=1")
    [ "$inc" = 1 ] && [ "$paginate" = 0 ] || { echo "stub: statuses read outside ghrest.py walk" >&2; exit 22; }
    sha=${ep#"$R"/commits/}
    f="$GH_DIR/statuses-${sha%%/*}.json"
    [ -f "$f" ] || echo '[]' >"$f"
    printf 'HTTP/2.0 200 OK\n\r\n'
    cat "$f" ;;
  "GET $R/pulls?state=closed&base="*"&sort=updated&direction=desc&per_page=100"*)
    [ "$inc" = 0 ] || printf 'HTTP/2.0 200 OK\n\r\n'
    echo '[]' ;;
  "GET $R/releases/tags/"*)
    tag=${ep#"$R"/releases/tags/}
    [ -f "$GH_DIR/release-${tag//\//%}" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; }
    echo '{}' ;;
  "POST $R/statuses/"*)
    sha=${ep#"$R"/statuses/}
    f="$GH_DIR/statuses-$sha.json"
    [ -f "$f" ] || echo '[]' >"$f"
    jq --arg c "$ctx" '. + [{context: $c, state: "success"}]' "$f" >"$f.new" && mv "$f.new" "$f" ;;
  *) echo "stub: unexpected gh $method $ep" >&2; exit 22 ;;
esac
SH
# promote.yaml's steps run `python3 scripts/promote.py`; that one call goes
# through promote-shim.py, everything else to the real interpreter.
cat >"$BIN/python3" <<'SH'
#!/usr/bin/env bash
if [ "${1:-}" = scripts/promote.py ]; then
  shift
  exec "$REAL_PY" "$GH_DIR/promote-shim.py" "$@"
fi
exec "$REAL_PY" "$@"
SH
chmod 755 "$BIN/gh" "$BIN/python3"
python3 "$ROOT/scripts/gh_stub.py" "$BIN" --walks
# promote.py with GitHub replaced by the bare repository: POST git/commits
# writes the commit as GitHub would (its own committer), PATCH refs/heads/main
# honours force=false as a fast-forward check.
cat >"$GH_DIR/promote-shim.py" <<'PY'
import json, os, subprocess, sys, types, urllib.parse
sys.path.insert(0, os.path.abspath('scripts'))
import promote

# A stalled wait fails the suite within two minutes rather than after promote.py's 45.
promote.MAIN_RUN_POLL_SECONDS = 0.1
promote.MAIN_RUN_WAIT_SECONDS = 120

ORIGIN = os.environ['O']
LOG = os.path.join(os.environ['GH_DIR'], 'github.log')
GITHUB = {'GIT_COMMITTER_NAME': 'GitHub', 'GIT_COMMITTER_EMAIL': 'noreply@github.com'}


def log(line):
    with open(LOG, 'a') as f:
        f.write(line + '\n')


def git(*args, stdin=None):
    return subprocess.run(['git', '-C', ORIGIN, *args], input=stdin, capture_output=True, text=True,
                          check=True, env={**os.environ, **GITHUB}).stdout.strip()


def gh_json(path):
    log(f'GET {path}')
    if path == 'repos/cplieger/app':
        return {'name': 'app', 'full_name': 'cplieger/app', 'default_branch': 'dev', 'visibility': 'public', 'archived': False, 'fork': False}
    if path.startswith('repos/cplieger/app/git/commits/'):
        sha = path.rsplit('/', 1)[1]
        return {'sha': sha, 'tree': {'sha': git('rev-parse', f'{sha}^{{tree}}')},
                'parents': [{'sha': p} for p in git('rev-list', '--parents', '-n1', sha).split()[1:]],
                'message': git('log', '-1', '--format=%B', sha)}
    base, _, query = path.partition('?')
    args = urllib.parse.parse_qs(query)
    if base == 'repos/cplieger/app/actions/workflows/release.yaml/runs' and \
            sorted(args) in (['branch', 'head_sha'], ['branch', 'head_sha', 'status']) and \
            args['branch'] == ['main']:
        # release-busy-<sha>: that commit's one release run is in progress; each such
        # answer leaves release-polled-<sha> behind. A status filter lists the run
        # only when its status matches.
        sha = args['head_sha'][0]
        busy = os.path.exists(os.path.join(os.environ['GH_DIR'], f'release-busy-{sha}'))
        if busy:
            open(os.path.join(os.environ['GH_DIR'], f'release-polled-{sha}'), 'w').close()
        run = {'id': 1, 'status': 'in_progress' if busy else 'completed'}
        listed = [run] if args.get('status', [run['status']]) == [run['status']] else []
        return {'total_count': len(listed), 'workflow_runs': listed}
    raise promote.GhError(f'fake GitHub: unexpected GET {path}')


def gh_send(method, path, body):
    log(f'{method} {path} {json.dumps(body, sort_keys=True)}')
    if (method, path) == ('POST', 'repos/cplieger/app/git/commits'):
        parents = [a for p in body['parents'] for a in ('-p', p)]
        sha = git('commit-tree', body['tree'], *parents, '-F', '-', stdin=body['message'])
        return {'sha': sha, 'tree': {'sha': git('rev-parse', f'{sha}^{{tree}}')},
                'parents': [{'sha': p} for p in git('rev-list', '--parents', '-n1', sha).split()[1:]],
                'message': git('log', '-1', '--format=%B', sha)}
    if (method, path) == ('PATCH', 'repos/cplieger/app/git/refs/heads/main'):
        current = git('rev-parse', 'refs/heads/main')
        ff = subprocess.run(['git', '-C', ORIGIN, 'merge-base', '--is-ancestor', current, body['sha']]).returncode == 0
        if not body.get('force') and not ff:
            raise promote.GhError('HTTP 422: Update is not a fast forward')
        git('update-ref', 'refs/heads/main', body['sha'], current)
        return {'object': {'sha': body['sha']}}
    raise promote.GhError(f'fake GitHub: unexpected {method} {path}')


promote.CLONE_URL = os.path.join(os.path.dirname(ORIGIN), '{repo}.git')
# promote reads main's release runs through gh_runs, which hands ghrest the path
# without pagination parameters; the stub answers one page, as the listing does.
def gh_runs(path, stop=None):
    out = []
    for run in gh_json(path)['workflow_runs']:
        out.append(run)
        if stop is not None and stop(run):
            break
    return out


promote.gh_json = gh_json
promote.gh_runs = gh_runs
promote.gh_send = gh_send
promote.load_classify = lambda: types.SimpleNamespace(
    sync_owned_patterns=lambda: ['.editorconfig'], canonical_sources=lambda repo: {},
    ClassifyError=type('ClassifyError', (Exception,), {}))
sys.exit(promote.main(sys.argv[1:]))
PY
export PATH="$BIN:$PATH" GITHUB_REPOSITORY=o/app GITHUB_SERVER_URL=https://gh GITHUB_RUN_ID=7

# ── The fixture: commits written with plumbing straight into the bare origin ─
git init -q --bare -b main "$O"
commit_on() { # <branch> <message> [path=content | path=@file]... -> the new commit, branch advanced
  local b=$1 msg=$2 idx parent tree c kv blob
  shift 2
  idx="$WORK/index.$$"
  rm -f "$idx"
  parent=$(git -C "$O" rev-parse --verify -q "refs/heads/$b" || true)
  if [ -n "$parent" ]; then GIT_INDEX_FILE=$idx git -C "$O" read-tree "$parent"; fi
  for kv in "$@"; do
    case "${kv#*=}" in
      @*) blob=$(git -C "$O" hash-object -w "${kv#*=@}") ;;
      *) blob=$(printf '%b\n' "${kv#*=}" | git -C "$O" hash-object -w --stdin) ;;
    esac
    GIT_INDEX_FILE=$idx git -C "$O" update-index --add --cacheinfo "100644,$blob,${kv%%=*}"
  done
  tree=$(GIT_INDEX_FILE=$idx git -C "$O" write-tree)
  rm -f "$idx"
  N=$(($(cat "$WORK/commits" 2>/dev/null || echo 0) + 1))
  echo "$N" >"$WORK/commits"
  c=$(GIT_AUTHOR_DATE="2026-10-01T00:00:00Z +${N}min" GIT_COMMITTER_DATE="@$((1790000000 + N * 60)) +0000" \
    git -C "$O" commit-tree "$tree" ${parent:+-p "$parent"} -m "$msg")
  git -C "$O" update-ref "refs/heads/$b" "$c" ${parent:+"$parent"}
  echo "$c"
}
gomod() { printf 'module github.com/o/app%s\\n\\ngo 1.27\\n\\nrequire example.org/dep %s' "${MAJOR_SUFFIX:-}" "$1"; }
head_of() { git -C "$O" rev-parse "refs/heads/$1"; }
tag_of() { git -C "$O" rev-list -n1 "$1" 2>/dev/null || true; }
published() { # <tag> <commit> <receipt yes|no>: what the publishing jobs leave behind
  git -C "$O" tag "$1" "$2"
  touch "$GH_DIR/release-${1//\//%}"
  if [ "$3" = yes ]; then
    (cd "$WORK" && bash "$RS" receipt "$1" "$2") >/dev/null || fail "release-state.sh receipt $1 failed"
  fi
}
has_word() {
  case " $1 " in *" $2 "*) return 0 ;; esac
  return 1
}

C0=$(commit_on main "feat: initial" cliff.toml=@"$ROOT/configs/cliff-stable.toml" \
  go.mod="$(gomod v1.2.0)" main.go='package main\n// v1' \
  yamlenv/go.mod='module github.com/o/app/yamlenv\n\ngo 1.27' yamlenv/y.go='package yamlenv\n// v1')
git -C "$O" update-ref refs/heads/dev "$C0"
published v1.0.0 "$C0" yes
published yamlenv/v1.0.0 "$C0" yes

# ── A release run: release.yaml's detect, then go-nested per lane ───────────
# env: AT (commit, default the branch head), NO_RECEIPT and FAIL_LANES (lane
# keys, '.' the root), NO_PUBLISH=1 (the run dies before its first tag),
# DEFAULT_BRANCH (default dev), REPO_NAME (the event's repository name,
# default app), TREE (the ci tree whose release.yaml and scripts run, default
# this one).
# Sets RUN (its clone); result() prints the tags it published, or "refused: <why>".
run_release() { # <branch> <label>
  local branch=$1 label=$2 sha before outs dir rel ver lane_ctx repairs tree=${TREE:-$ROOT}
  RUN="$WORK/run-$label"
  git clone -q "$O" "$RUN"
  sha=${AT:-$(git -C "$RUN" rev-parse "origin/$branch")}
  git -C "$RUN" checkout -q --detach "$sha"
  before=$(git -C "$RUN" rev-parse "$sha^1")
  jq -n --arg sha "$sha" --arg ref "refs/heads/$branch" --arg before "$before" --arg default "${DEFAULT_BRANCH:-dev}" \
    --arg name "${REPO_NAME:-app}" '{
    github: {sha: $sha, ref: $ref, repository: "o/app", token: "", server_url: "https://gh",
      event: {before: $before, inputs: {}, repository: {default_branch: $default, name: $name, license: {spdx_id: "Apache-2.0"}}}},
    inputs: {}, secrets: {}, needs: {}, matrix: {}}' >"$RUN.ctx"
  if ! GITHUB_SHA=$sha GITHUB_REF="refs/heads/$branch" "$REAL_PY" "$REPLAY" --workflow "$tree/.github/workflows/release.yaml" \
    --job detect --actions-root "$tree" --context "$RUN.ctx" --cwd "$RUN" --out "$RUN.detect.json" \
    --skip git-cliff-version/install 2>"$RUN.err"; then
    echo "refused: $(grep -m1 -oE '::error::.*' "$RUN.err" || tail -n3 "$RUN.err")" >"$RUN.result"
    return 0
  fi
  outs=$(jq -c .outputs "$RUN.detect.json")
  repairs=$(jq -r '.repairs // ""' <<<"$outs")
  local printed=""
  if [ -n "$repairs" ] && [ "$repairs" != '[]' ]; then
    while IFS=$'\t' read -r tag commit; do
      touch "$GH_DIR/release-${tag//\//%}"
      (cd "$WORK" && bash "$RS" receipt "$tag" "$commit") >/dev/null || fail "repair receipt of $tag failed"
      printed+="repaired:$tag@${commit:0:12} "
    done < <(jq -r '.[] | [.tag, .commit] | @tsv' <<<"$repairs")
  fi
  if [ "$(jq -r .release <<<"$outs")" = true ] && [ -z "${NO_PUBLISH:-}" ]; then
    ver=$(jq -r .version <<<"$outs")
    if has_word "${NO_RECEIPT:-}" .; then published "$ver" "$sha" no; else published "$ver" "$sha" yes; fi
    printed+="$ver "
  fi
  for dir in $(jq -r '.go_modules_to_release | if . == "" then [] else fromjson end | .[]' <<<"$outs"); do
    lane_ctx="$RUN.lane-${dir//\//_}"
    jq --argjson outs "$outs" --arg dir "$dir" --arg repair "$([ -n "$repairs" ] && [ "$repairs" != '[]' ] && echo success || echo skipped)" \
      '.needs = {detect: {result: "success", outputs: $outs}, repair: {result: $repair}, barrier: {result: "skipped", outputs: {}}, resolve: {result: "success"}}
       | .matrix = {dir: $dir}' "$RUN.ctx" >"$lane_ctx.ctx"
    # The lanes' go.mod files pin modules no fixture serves, so neither the
    # resolve job nor the API check, which test-release-detect.sh covers, is
    # replayed: the resolve verdict is written where the artifact would land.
    mkdir -p "$lane_ctx.tmp/verdict"
    jq -n --arg lane "$dir" --arg c "$sha" '{lane: $lane, commit: $c, held: false, code: ""}' >"$lane_ctx.tmp/verdict/held.json"
    GITHUB_SHA=$sha "$REAL_PY" "$REPLAY" --workflow "$tree/.github/workflows/release.yaml" --job go-nested \
      --actions-root "$tree" --context "$lane_ctx.ctx" --cwd "$RUN" --out "$lane_ctx.json" --skip git-cliff-version/install \
      --runner-temp "$lane_ctx.tmp" --skip "Fetch the lane's verdict" --skip "API compatibility (gorelease)" \
      --stop-before "Tag + GitHub Release (lane)" 2>"$lane_ctx.err" \
      || fail "$label: go-nested $dir failed: $(tail -n5 "$lane_ctx.err")"
    rel=$(jq -r '.steps.lane.outputs.release' "$lane_ctx.json")
    ver=$(jq -r '.steps.lane.outputs.version' "$lane_ctx.json")
    if [ "$rel" = true ] && [ -z "${NO_PUBLISH:-}" ] && ! has_word "${FAIL_LANES:-}" "$dir"; then
      if has_word "${NO_RECEIPT:-}" "$dir"; then published "$ver" "$sha" no; else published "$ver" "$sha" yes; fi
      printed+="$ver "
    fi
    [ ! -f "$RUN/NOTES.md" ] || mv "$RUN/NOTES.md" "$lane_ctx.notes"
  done
  echo "${printed% }" >"$RUN.result"
}
result() { cat "$RUN.result"; }
detect() { jq -r ".outputs.$1" "$RUN.detect.json"; }
lane_state() { detect lane_state | jq -r --arg k "$1" ".[\$k].$2"; }
step_out() { jq -r ".steps.$1.outputs.$2" "$RUN.detect.json"; }
step_log() { # <step name>: what the detect step printed, stdout then stderr
  local i
  i=$(jq -r --arg n "$1" '.ran | index($n) // empty' "$RUN.detect.json")
  [ -n "$i" ] || fail "detect ran no step named '$1'"
  cat "$(jq -r .runner_temp "$RUN.detect.json")/log-$i.txt"
}
lane_notes() { head -n1 "$RUN.lane-$1.notes"; }

# ── A promotion: promote.yaml's jobs ─────────────────────────────────────────
# env: TARGET, DRY_RUN=true, TAMPER=1 (apply sees forged preview outputs),
# PREVIEW_FAILS=1, BETWEEN (command run after preview, before apply),
# BEFORE_WRITE (command run before move's Promote step), IMAGE_DIGEST (create
# outputs it as an image lane would; tag's GHCR write is skipped and move stops
# before Promote). Prints "promoted <R>", "dry run", "move reached Promote",
# "not moved: move skipped" or "refused: <check output>".
# apply and create share one runner.temp, which is how the plan apply uploads
# reaches create: the artifact steps are skipped and the file stays put.
run_promote() { # <label>
  local P="$WORK/promote-$1" snap preview_res forged preview_hook=() create
  jq -n --arg target "${TARGET:-}" --argjson dry "${DRY_RUN:-false}" '{
    github: {token: "", workflow: "Promote", server_url: "https://gh", repository: "cplieger/ci", run_id: "7"},
    inputs: {repo: "app", target: $target, dry_run: $dry}, secrets: {PROMOTE_PAT: "pat", PACKAGES_PAT: "packages"}, needs: {}, matrix: {}}' >"$P.ctx"
  "$REAL_PY" "$REPLAY" --workflow "$PROMOTE_YAML" --job snapshot --context "$P.ctx" --cwd "$ROOT" --out "$P.snapshot.json" \
    2>"$P.err" || {
      echo "refused: $(grep -oE '::error::.*' "$P.err" | tr '\n' ' ')"
      return 0
    }
  snap=$(jq -c '{result: "success", outputs: .outputs}' "$P.snapshot.json")
  jq --argjson snap "$snap" '.needs = {snapshot: $snap}' "$P.ctx" >"$P.preview.ctx"
  preview_res=success
  if [ -n "${PREVIEW_FAILS:-}" ]; then preview_hook=(--hook "Preview=exit 1"); fi
  "$REAL_PY" "$REPLAY" --workflow "$PROMOTE_YAML" --job preview --context "$P.preview.ctx" --cwd "$ROOT" \
    --out "$P.preview.json" --skip "Install git-cliff" "${preview_hook[@]}" 2>"$P.preview.err" || preview_res=failure
  forged='{}'
  if [ -n "${TAMPER:-}" ]; then
    forged=$(jq -nc --arg x "$(head_of dev)" --arg m "$(head_of main)" '{repo: "evil", target: "0000000000000000000000000000000000000000", main: $m, dev: $x}')
  fi
  jq --argjson snap "$snap" --arg pr "$preview_res" --argjson forged "$forged" \
    '.needs = {snapshot: $snap, preview: {result: $pr, outputs: $forged}}' "$P.ctx" >"$P.apply.ctx"
  if [ -n "${BETWEEN:-}" ]; then eval "$BETWEEN" >/dev/null; fi
  mkdir -p "$P.runner-temp"
  if ! "$REAL_PY" "$REPLAY" --workflow "$PROMOTE_YAML" --job apply --context "$P.apply.ctx" --cwd "$ROOT" --out "$P.apply.json" \
    --runner-temp "$P.runner-temp" --skip "Install Cosign" --skip "Install Trivy and its database" \
    --skip "Upload the plan" 2>"$P.err"; then
    echo "refused: $(grep -oE '::error::.*' "$P.err" | tr '\n' ' ')"
    return 0
  fi
  jq --argjson snap "$snap" --arg pr "$preview_res" \
    '.needs = {snapshot: $snap, preview: {result: $pr, outputs: {}}, apply: {result: "success", outputs: {}}}' \
    "$P.ctx" >"$P.create.ctx"
  if ! "$REAL_PY" "$REPLAY" --workflow "$PROMOTE_YAML" --job create --context "$P.create.ctx" --cwd "$ROOT" \
    --out "$P.create.json" --runner-temp "$P.runner-temp" --skip "Install Cosign" \
    --skip "Download the plan" 2>"$P.err"; then
    echo "refused: $(grep -oE '::error::.*' "$P.err" | tr '\n' ' ')"
    return 0
  fi
  if jq -e '.skipped' "$P.create.json" >/dev/null; then
    echo "dry run"
    return 0
  fi
  local hook=() tag_res tag_args=() move_args=()
  create=$(jq -c --arg d "${IMAGE_DIGEST:-}" '{result: "success", outputs: (.outputs + (if $d == "" then {} else {digest: $d} end))}' "$P.create.json")
  jq --argjson snap "$snap" --arg pr "$preview_res" --argjson create "$create" \
    '.needs = {snapshot: $snap, preview: {result: $pr, outputs: {}}, apply: {result: "success", outputs: {}}, create: $create}' \
    "$P.ctx" >"$P.tag.ctx"
  if [ -n "${IMAGE_DIGEST:-}" ]; then
    tag_args=(--skip "Tag the promoted image")
    move_args=(--stop-before Promote)
  fi
  "$REAL_PY" "$REPLAY" --workflow "$PROMOTE_YAML" --job tag --context "$P.tag.ctx" --cwd "$ROOT" --out "$P.tag.json" \
    "${tag_args[@]}" 2>"$P.err" || {
      echo "refused: $(grep -oE '::error::.*' "$P.err" | tr '\n' ' ')"
      return 0
    }
  tag_res=$(jq -r 'if .skipped then "skipped" else "success" end' "$P.tag.json")
  jq --arg t "$tag_res" '.needs.tag = {result: $t, outputs: {}}' "$P.tag.ctx" >"$P.move.ctx"
  if [ -n "${BEFORE_WRITE:-}" ]; then hook=(--hook "Promote=$BEFORE_WRITE"); fi
  if ! "$REAL_PY" "$REPLAY" --workflow "$PROMOTE_YAML" --job move --context "$P.move.ctx" --cwd "$ROOT" --out "$P.move.json" \
    "${hook[@]}" "${move_args[@]}" 2>"$P.err"; then
    echo "refused: $(grep -oE '::error::.*' "$P.err" | tr '\n' ' ')"
    return 0
  fi
  if jq -e '.skipped' "$P.move.json" >/dev/null; then
    echo "not moved: move skipped"
    return 0
  fi
  if [ -n "${IMAGE_DIGEST:-}" ]; then
    echo "move reached Promote"
    return 0
  fi
  echo "promoted $(head_of main)"
}
apply_read_preview() { jq -r '[.expressions[] | select(test("needs\\.preview"))] | length' "$WORK/promote-$1.apply.json"; }
is_r() { (cd "$O" && . "$ROOT/scripts/reconciliation.sh" && is_reconciliation "$1" && echo yes) || echo no; }
parents_of() { git -C "$O" rev-list --parents -n1 "$1" | cut -d' ' -f2-; }
BUILT='Built from `main` between promotions'

# ── 1. A nested-only promotion ───────────────────────────────────────────────
Y1=$(commit_on dev "fix(yamlenv): parse anchors" yamlenv/y.go='package yamlenv\n// v2')
run_release dev y1
chk "M1 a lane's first dev build takes the lane's next minor" "$(result)" "yamlenv/v1.1.0-dev.1"
out=$(run_promote r0)
R0=$(head_of main)
chk "M2 the nested-only promotion moved main to a reconciliation of the dev head" "$out|$(is_r "$R0")|$(parents_of "$R0")" \
  "promoted $R0|yes|$C0 $Y1"
run_release main r0
chk "M3 at R0 the lane publishes the promotion's lane minor, the root nothing" "$(result)" "yamlenv/v1.1.0"
chk "M3 the root lane is not pending at a nested-only R" "$(lane_state . commit)|$(lane_state . in_range)|$(detect root_changed)" "|false|false"
chk "M3 the lane's notes open with its promotion" "$(lane_notes yamlenv)" 'Promoted from `yamlenv/v1.1.0-dev.1`'

# ── 2. main's own commits are patches, whatever their type ───────────────────
M1=$(commit_on main "feat(deps): update module example.org/dep to v1.3.0" go.mod="$(gomod v1.3.0)")
run_release main m1
chk "M4 a feat on main with nothing pending publishes a patch" "$(result)" "v1.0.1"
chk "M4 although git-cliff read a minor" "$(step_out cliff change_level)" "minor"
chk "M4 and the release says it was built from main" "$(detect release_kind_note)" "$BUILT"
chk "M4 the nested-only promotion is no longer pending for the lane" "$(lane_state yamlenv in_range)|$(detect go_modules_to_release)" 'false|[]'

# ── 3. dev floors over a stable tag it cannot reach ──────────────────────────
D1=$(commit_on dev "fix: trim the greeting" main.go='package main\n// v2')
chk "M5 v1.0.1 is on main only" "$(git -C "$O" merge-base --is-ancestor "$M1" "$D1" && echo reachable || echo unreachable)" "unreachable"
run_release dev d1
chk "M5 a fixes-only dev build takes the next minor above that tag" "$(result)" "v1.1.0-dev.1"
chk "M5 its range starts past everything main shipped" "$(step_out cliff range_from)|$(step_out cliff h_tag)" "$M1|v1.0.1"

# ── 4. dominance: dev must carry what main shipped ───────────────────────────
out=$(run_promote d1)
chk_has "M6 a dev lacking main's dependency bump is refused" "$out" "refused:"
chk_has "M6 naming the record" "$out" "example.org/dep"
chk "M6 and main is untouched" "$(head_of main)" "$M1"
D2=$(commit_on dev "fix(deps): update module example.org/dep to v1.3.0" go.mod="$(gomod v1.3.0)")
run_release dev d2
chk "M7 the dev twin of the bump builds" "$(result)" "v1.1.0-dev.2"

# ── 5. the promotion, with forged preview outputs ────────────────────────────
out=$(TAMPER=1 run_promote r1)
R1=$(head_of main)
chk "M8 apply promotes snapshot's T over snapshot's M, whatever preview output" "$out|$(parents_of "$R1")" "promoted $R1|$M1 $D2"
chk "M8 R1 has dev's tree and the reconciliation shape" \
  "$(git -C "$O" rev-parse "$R1^{tree}")|$(is_r "$R1")" "$(git -C "$O" rev-parse "$D2^{tree}")|yes"
chk "M8 apply never evaluated a preview output" "$(apply_read_preview r1)" "0"
chk_has "M8 the preview rendered the version the stable run will publish" \
  "$(cat "$(jq -r .runner_temp "$WORK/promote-r1.preview.json")/summary.md")" "### root v1.1.0"

# ── 6. dev numbers above an untagged promotion ───────────────────────────────
commit_on dev "feat: add a farewell" main.go='package main\n// v3' >/dev/null
run_release dev d3
chk "M9 with R1 untagged, the next dev build ranks above the promotion" "$(result)" "v1.2.0-dev.1"
chk "M9 it numbered R1 itself" "$(lane_state . commit)|$(lane_state . version)" "$R1|v1.1.0"

# ── 7. the stable run at R1, whose receipt never lands ───────────────────────
NO_RECEIPT=. run_release main r1
chk "M10 the root-only promotion publishes its minor at R1" "$(result)" "v1.1.0"
chk "M10 with the promoted build in its kind line" "$(detect release_kind_note)" 'Promoted from `v1.1.0-dev.2`'
chk "M10 and leaves the lane alone" "$(lane_state yamlenv commit)|$(detect go_modules_to_release)" '|[]'
commit_on dev "fix: say goodbye politely" main.go='package main\n// v4' >/dev/null
run_release dev d4
chk "M11 tagged before its receipt, the promotion's tag is dev's floor" "$(result)" "v1.2.0-dev.2"
chk "M11 H is that tag, with nothing left pending" "$(lane_state . h_tag)|$(lane_state . commit)" "v1.1.0|"

# ── 8. the next main commit repairs it first ─────────────────────────────────
S1=$(commit_on main "fix(deps): update module example.org/dep to v1.3.1" go.mod="$(gomod v1.3.1)")
run_release main s1
chk "M12 the unreceipted version is completed at its own commit before S1 publishes a patch" \
  "$(result)" "repaired:v1.1.0@${R1:0:12} v1.1.1"
chk "M12 S1 is built from main" "$(detect release_kind_note)" "$BUILT"

# ── 9. a multi-lane promotion whose lane fails, then S ───────────────────────
commit_on dev "fix(deps): update module example.org/dep to v1.3.1" go.mod="$(gomod v1.3.1)" >/dev/null
run_release dev d5
chk "M13 dev builds the bump" "$(result)" "v1.2.0-dev.3"
Y2=$(commit_on dev "fix(yamlenv): handle aliases" yamlenv/y.go='package yamlenv\n// v3')
run_release dev y2
chk "M13 and the lane fix" "$(result)" "yamlenv/v1.2.0-dev.1"
out=$(run_promote r2)
R2=$(head_of main)
chk "M14 the root-and-lane promotion" "$out|$(parents_of "$R2")" "promoted $R2|$S1 $Y2"
FAIL_LANES=yamlenv run_release main r2
chk "M14 at R2 the root publishes and the lane's publish fails" "$(result)" "v1.2.0"
chk "M14 both lanes were pending" "$(lane_state . commit)|$(lane_state yamlenv commit)|$(lane_state yamlenv version)" \
  "$R2|$R2|yamlenv/v1.2.0"
commit_on main "fix(deps): update module example.org/dep to v1.3.2" go.mod="$(gomod v1.3.2)" >/dev/null
run_release main s2
chk "M15 at S the root is a patch and the failed lane publishes the promotion" "$(result)" "v1.2.1 yamlenv/v1.2.0"
chk "M15 the lane's notes say S carried the promotion" "$(lane_notes yamlenv)" \
  'Built from `main`, including the promotion of `yamlenv/v1.2.0-dev.1`'

# ── 10. a promoted breaking change, published by a later S ───────────────────
commit_on dev "fix(deps): update module example.org/dep to v1.3.2" go.mod="$(gomod v1.3.2)" >/dev/null
run_release dev d6
chk "M16 dev cuts no build of the bump main published as v1.2.1" "$(result)" ""
chk "M16 since its code is v1.2.1's" "$(git -C "$O" diff --name-only v1.2.1 dev)" ""
# A v2 release needs the module path to say v2, so the breaking commit moves it and every later
# commit of this sequence keeps it: compute.sh refuses a major the declared path cannot carry.
MAJOR_SUFFIX=/v2
commit_on dev "feat!: rename the greeting flag" main.go='package main\n// v5' go.mod="$(gomod v1.3.2)" >/dev/null
run_release dev d7
chk "M16 a breaking dev build reserves the next major" "$(result)" "v2.0.0-dev.1"
out=$(run_promote r3)
R3=$(head_of main)
chk "M17 the breaking promotion" "$out" "promoted $R3"
commit_on dev "fix: polish" main.go='package main\n// v6' >/dev/null
run_release dev d8
chk "M18 dev ranks above the untagged major" "$(result)" "v2.1.0-dev.1"
chk "M18 the promotion is numbered the major" "$(lane_state . version)" "v2.0.0"
NO_PUBLISH=1 run_release main r3-failed
chk "M19 R3's own run selects the major and dies before tagging" "$(result)" ""
chk "M19 its version" "$(detect version)|$(detect release)" "v2.0.0|true"
S3=$(commit_on main "fix(deps): update module example.org/dep to v1.3.3" go.mod="$(gomod v1.3.3)")
run_release main s3
chk "M20 S, merged before R3 was tagged, publishes the major" "$(result)" "v2.0.0"
chk "M20 and says it carried the promotion" "$(detect release_kind_note)" 'Built from `main`, including the promotion of `v2.0.0-dev.1`'
AT=$R3 run_release main r3-rerun
out=$(result)
chk_has "M21 a re-run at R3 is refused" "$out" "refused:"
chk_has "M21 naming the tag it is behind" "$out" "the highest stable tag v2.0.0 is on $S3"
commit_on dev "fix: tidy" main.go='package main\n// v7' >/dev/null
run_release dev d9
chk "M22 the next dev build ranks above the published major" "$(result)" "v2.1.0-dev.2"

# ── 11. main moving under a promotion ────────────────────────────────────────
commit_on dev "fix(deps): update module example.org/dep to v1.3.3" go.mod="$(gomod v1.3.3)" >/dev/null
out=$(BETWEEN='S4=$(commit_on main "fix(deps): update module example.org/dep to v1.3.4" go.mod="$(gomod v1.3.4)")' run_promote moved)
S4=$(head_of main)
chk_has "M23 main moved between snapshot and apply: refused" "$out" "main moved since the snapshot"
chk "M23 main keeps the commit that moved it" "$(git -C "$O" log -1 --format=%s "$S4")" \
  "fix(deps): update module example.org/dep to v1.3.4"
commit_on dev "fix(deps): update module example.org/dep to v1.3.4" go.mod="$(gomod v1.3.4)" >/dev/null
git -C "$O" update-ref refs/heads/race "$S4"
RACE=$(commit_on race "fix(deps): update module example.org/dep to v1.3.5" go.mod="$(gomod v1.3.5)")
out=$(BEFORE_WRITE="git -C '$O' update-ref refs/heads/main $RACE $S4" run_promote race)
chk_has "M24 main moved between the checks and the write: the update is refused" "$out" "not a fast forward"
chk "M24 main is the commit that moved it" "$(head_of main)" "$RACE"
chk_has "M24 the write asked for force=false" "$(grep PATCH "$GH_DIR/github.log" | tail -n1)" '"force": false'
commit_on dev "fix(deps): update module example.org/dep to v1.3.5" go.mod="$(gomod v1.3.5)" >/dev/null
M=$(head_of main)
chk "M25 a dry run passes every check and moves nothing" "$(DRY_RUN=true run_promote dry)|$(head_of main)" "dry run|$M"
out=$(PREVIEW_FAILS=1 IMAGE_DIGEST="sha256:$(printf '%064d' 0 | tr 0 d)" run_promote image-preview-failed)
chk "M25 a failed preview still tags an image lane and reaches move" \
  "$out|$(jq -r .failed "$WORK/promote-image-preview-failed.preview.json")|$(jq -r '.ran | join(",")' "$WORK/promote-image-preview-failed.tag.json")|$(head_of main)" \
  "move reached Promote|the hook before 'Preview' exited 1|Checkout (checkout: --cwd),Setup Python,Tag the promoted image (skipped)|$M"
out=$(PREVIEW_FAILS=1 run_promote r4)
R4=$(head_of main)
chk "M25 then the promotion, its preview failed too" "$out|$(is_r "$R4")" "promoted $R4|yes"

# ── 12. nothing to move ──────────────────────────────────────────────────────
commit_on dev "fix(deps): rebuild the image" >/dev/null
out=$(run_promote empty)
chk_has "M26 a dev holding only an empty rebuild beyond main is refused" "$out" "nothing to move"
chk "M26 main is untouched" "$(head_of main)" "$R4"
run_release main r4
chk "M27 R4 publishes its minor" "$(result)" "v2.1.0"

# ── 13. a promotion that ships nothing ───────────────────────────────────────
NB=$(commit_on dev "feat!: require the strict lint set" .golangci.yaml='linters: {}')
run_release dev nb
chk "M28 a breaking commit to a path no lane ships cuts no dev build" "$(result)" ""
# The lane is going to v3, so the commit that releases it raises the module path: the dep pin is
# unchanged at v1.3.5, so the path move is all this adds.
MAJOR_SUFFIX=/v3
commit_on dev "fix: shorten the farewell" main.go='package main\n// v8' go.mod="$(gomod v1.3.5)" >/dev/null
run_release dev nf
chk "M28 the next dev fix counts it and takes the next major" "$(result)" "v3.0.0-dev.1"
out=$(TARGET=$NB run_promote r5)
R5=$(head_of main)
chk "M29 a target changing only paths no lane ships promotes" "$out|$(is_r "$R5")|$(parents_of "$R5")" \
  "promoted $R5|yes|$R4 $NB"
chk_has "M29 and its preview says the root cuts no version" \
  "$(cat "$(jq -r .runner_temp "$WORK/promote-r5.preview.json")/summary.md")" "### root: no release"
run_release main r5
chk "M30 the stable run at the promotion publishes nothing" "$(result)" ""
chk "M30 with nothing pending, in range or owed" \
  "$(detect release)|$(lane_state . commit)|$(detect in_range_any)|$(detect repairs)" 'false||false|[]'
commit_on dev "fix: polish the farewell" main.go='package main\n// v9' >/dev/null
run_release dev ng
chk "M31 the next dev build still ranks above the first, its range from the highest stable tag" \
  "$(result)|$(step_out cliff range_from)" "v3.0.0-dev.2|$(tag_of v2.1.0)"
out=$(run_promote r6)
R6=$(head_of main)
chk "M32 promoting dev's head" "$out" "promoted $R6"
run_release main r6
chk "M32 publishes the major the earlier promotion's breaking commit owed" "$(result)" "v3.0.0"
chk "M32 naming the newest dev build" "$(detect release_kind_note)" 'Promoted from `v3.0.0-dev.2`'

# ── 14. main's release still running when a promotion starts ─────────────────
commit_on dev "fix(deps): update module example.org/dep to v1.3.6" go.mod="$(gomod v1.3.6)" >/dev/null
TF=$(commit_on dev "test: cover the farewell" main_test.go='package main')
MF=$(commit_on main "fix(deps): update module example.org/dep to v1.3.6" go.mod="$(gomod v1.3.6)")
touch "$GH_DIR/release-busy-$MF"
run_promote inflight >"$WORK/inflight.out" &
promoting=$!
for _ in $(seq 600); do
  { [ -f "$GH_DIR/release-polled-$MF" ] || ! kill -0 "$promoting" 2>/dev/null; } && break
  sleep 0.1
done
chk "M35 the snapshot waits while main's release run is in progress" \
  "$([ -f "$GH_DIR/release-polled-$MF" ] && echo waiting || echo 'did not wait')" "waiting"
AT=$MF run_release main inflight-m
chk "M35 meanwhile main's run publishes its patch" "$(result)" "v3.0.1"
rm -f "$GH_DIR/release-busy-$MF"
wait "$promoting"
RF=$(head_of main)
chk "M36 the promotion moves main once that run finished" "$(cat "$WORK/inflight.out")|$(parents_of "$RF")" \
  "promoted $RF|$MF $TF"
chk_has "M36 its preview counts the patch main's run published" \
  "$(cat "$(jq -r .runner_temp "$WORK/promote-inflight.preview.json")/summary.md")" \
  'No path root ships changed since `v3.0.1`, so it cuts no version.'
run_release main inflight-r
chk "M37 the stable run at the promotion publishes nothing, as its preview planned" "$(result)" ""

# ── 14b. a lane pinning a first-party dev version is held, then published ────
# promote.py holds back a nested lane whose own manifests pin a first-party
# dependency at a dev version; the stable run publishes the rest (purity.py).
# The held promotion is not the lane's pending promotion, so dev keeps numbering
# the lane on its own line and a later main commit does not publish it.
wiremod() { printf 'module github.com/o/app/wire\\n\\ngo 1.27\\n\\nrequire github.com/cplieger/go/filesafe %s' "$1"; }
commit_on dev "feat(wire): add the wire lane" wire/go.mod="$(wiremod v1.0.0-dev.6)" wire/w.go='package wire\n// v1' \
  yamlenv/y.go='package yamlenv\n// held pass 1' >/dev/null
run_release dev w1
chk "M38 dev builds the new lane and the lane it changed" "$(result)" "wire/v1.0.0-dev.1 yamlenv/v1.3.0-dev.1"
out=$(run_promote held1)
RH1=$(head_of main)
chk "M38 a promotion with a dev-pinned lane is not refused" "$out" "promoted $RH1"
chk_has "M38 its preview names the held lane and why" \
  "$(cat "$(jq -r .runner_temp "$WORK/promote-held1.preview.json")/summary.md")" \
  "### wire: held back"
chk_has "M38 its checks say the rest publishes" \
  "$(cat "$(jq -r .runner_temp "$WORK/promote-held1.apply.json")/summary.md")" \
  'Held back: lane `wire` pins a first-party dependency at a dev version (wire/go.mod: github.com/cplieger/go/filesafe v1.0.0-dev.6)'
run_release main held1
chk "M39 the stable run publishes the other lane only" "$(result)" "yamlenv/v1.3.0"
chk "M39 and drops the held lane from the lanes it releases" "$(detect go_modules_to_release)" '["yamlenv"]'
chk_has "M39 and says in its log which lane it held and why" "$(step_log 'Hold back lanes that pin a dev version')" \
  '::notice::lane wire: held back, because it pins a first-party dependency at a dev version (wire/go.mod: github.com/cplieger/go/filesafe v1.0.0-dev.6).'
commit_on main "fix(deps): update module example.org/dep to v1.3.7" go.mod="$(gomod v1.3.7)" >/dev/null
run_release main held-s
chk "M40 a later main commit does not publish the held lane on that promotion's account" \
  "$(result)|$(lane_state wire commit)|$(lane_state wire in_range)" "v3.0.2||false"
commit_on dev "fix(deps): update module github.com/cplieger/go/filesafe to v1.0.0" wire/go.mod="$(wiremod v1.0.0)" \
  go.mod="$(gomod v1.3.7)" >/dev/null # main's bump too, so dominance passes and the root ships nothing new
run_release dev w2
chk "M41 dev keeps numbering the held lane on its own line" "$(result)|$(lane_state wire commit)" "wire/v1.0.0-dev.2|"
out=$(run_promote held2)
chk "M42 once its pin is stable, the next promotion publishes the lane" "$out" "promoted $(head_of main)"
run_release main held2
chk "M42 at its seed version, promoted from its newest dev build" "$(result)|$(lane_notes wire)" \
  'wire/v1.0.0|Promoted from `wire/v1.0.0-dev.2`'

# ── 14c. a promotion followed at once by an unrelated main merge ────────────
# knell's v4.0.0: a sync of shared files lands on main right after the promotion. The
# promotion's run holds the queue first; when its claim lands, the sync's run
# finds the version tagged and ships nothing new.
commit_on dev "fix: a fix promoted before a sync" main.go='package main\n// promoted before a sync' >/dev/null
out=$(run_promote quick)
RQ=$(head_of main)
chk "M45 the promotion lands on main" "$out|$(is_r "$RQ")" "promoted $RQ|yes"
SQ=$(commit_on main "chore: sync the shared files" .editorconfig='root = true')
AT=$RQ run_release main quick-r
rq_ver=$(result)
chk "M45 the promotion's own run publishes its stable version at the promotion" \
  "$(grep -cE '^v[0-9]+\.[0-9]+\.[0-9]+$' <<<"$rq_ver")|$(tag_of "$rq_ver")" "1|$RQ"
AT=$SQ run_release main quick-s
chk "M45 and the sync's run after it publishes nothing new" "$(result)|$(tag_of "$rq_ver")" "|$RQ"
# When GitHub refuses the promotion run's claim (a sync editing workflow files),
# that run publishes nothing, and the sync's run releases the version over a
# tree holding the promotion, its notes naming the promotion.
commit_on dev "chore: sync the shared files" .editorconfig='root = true' >/dev/null
commit_on dev "fix: a fix promoted under a sync" main.go='package main\n// promoted under a sync' >/dev/null
out=$(run_promote handed)
RH=$(head_of main)
SH=$(commit_on main "chore: sync the shared files again" .editorconfig='root = true\n# again')
NO_PUBLISH=1 AT=$RH run_release main handed-r
rh_ver=$(jq -r .outputs.version "$RUN.detect.json")
chk "M46 a promotion whose claim is handed off tags nothing" "$out|$(tag_of "$rh_ver")" "promoted $RH|"
AT=$SH run_release main handed-s
chk "M46 the sync's run releases that version at the sync, whose tree holds the promotion" \
  "$(result)|$(tag_of "$rh_ver")|$(git -C "$O" merge-base --is-ancestor "$RH" "$SH" && echo held)" "$rh_ver|$SH|held"
chk_has "M46 its notes name the promotion" "$(detect release_kind_note)" "including the promotion of"

# ── 15. a lockfile-only commit on main ───────────────────────────────────────
commit_on main "chore(deps): lock file maintenance" package-lock.json='{"lockfileVersion": 3}' >/dev/null
run_release main lock
chk "M33 a lockfile-only commit on main publishes nothing" "$(result)" ""
chk "M33 no lane ships it" "$(detect root_changed)|$(detect go_modules_to_release)|$(detect release)" 'false|[]|false'

chk "M33 the run checked out the ci source and ran compute from it" \
  "$(jq -r '[.ran[] | select(test("ci source|Compute version"))] | join(",")' "$RUN.detect.json")" \
  "Check out the ci source (checkout: --actions-root),Compute version (cliff)"

# ── 16. a main-default repository is refused ─────────────────────────────────
commit_on main "fix: a main-only fix" main.go='package main\n// main-only' >/dev/null
DEFAULT_BRANCH=main run_release main maindefault
chk "M34 a main-default repository's release run is refused at detect" "$(result)" \
  "refused: ::error::release.yaml publishes only from a public, non-fork repository whose default branch is dev (this one: default branch main, private <unknown>, fork <unknown>). Make dev the default branch, or remove the release.yaml caller and publish from the repository's own workflow."
chk "M34 running no step after Select channel" "$(jq -r '[.ran[] | select(endswith(" (if false)") | not)] | join(",")' "$RUN.detect.json")" "Checkout (checkout: --cwd),Check out the ci source (checkout: --actions-root),Setup Python,Select channel"

# ── 17. queued dev merges: one version each, and a handoff ships in the next ─
# Runs on one ref queue, so the second merge's detect reads the tags the
# first run claimed (docker-release.yaml's and the ts job's claim steps).
Q1=$(commit_on dev "fix: queued merge one" main.go='package main\n// queued 1')
Q2=$(commit_on dev "fix: queued merge two" main.go='package main\n// queued 2')
AT=$Q1 run_release dev q1
q1_ver=$(result)
AT=$Q2 run_release dev q2
q2_ver=$(result)
chk "M43 the first of two queued dev merges takes a dev version" "$(grep -cE '^v[0-9]+\.[0-9]+\.[0-9]+-dev\.[0-9]+$' <<<"$q1_ver")" "1"
chk "M43 and the second takes the next counter on the same base" "$q2_ver" "${q1_ver%.*}.$((${q1_ver##*.} + 1))"
chk "M43 each version names its own merge" "$(tag_of "$q1_ver")|$(tag_of "$q2_ver")" "$Q1|$Q2"
# A merge whose run handed its version off leaves no tag, and the sync-only
# commit after it releases the range from the last tag, which holds the merge.
H1=$(commit_on dev "fix: a merge whose run hands off" main.go='package main\n// handed off')
NO_PUBLISH=1 AT=$H1 run_release dev h1
h1_ver=$(jq -r .outputs.version "$RUN.detect.json")
chk "M44 a handed-off merge's run numbers the next version and tags nothing" "$h1_ver|$(tag_of "$h1_ver")" "${q2_ver%.*}.$((${q2_ver##*.} + 1))|"
H2=$(commit_on dev "chore: sync the shared workflows" .github/workflows/ci.yaml='name: ci')
AT=$H2 run_release dev h2
chk "M44 the sync commit after it releases that version" "$(result)|$(tag_of "$h1_ver")" "$h1_ver|$H2"
chk "M44 over a changed-path range from the last dev tag, which holds the handed-off merge" \
  "$(step_out cliff anchor_sha)|$(detect root_changed)|$(git -C "$O" merge-base --is-ancestor "$H1" "$H2" && echo held)" "$Q2|true|held"

# ── 18. a dev-only image repository with no main ─────────────────────────────
# A ci tree whose DEV_ONLY_REPOS is {'devonly-app'}, so no check depends on
# which real repositories are dev-only, and an origin that never has a main.
DTREE="$WORK/ci-devonly"
mkdir -p "$DTREE"
cp -a "$ROOT/.github" "$ROOT/actions" "$ROOT/scripts" "$ROOT/configs" "$DTREE/"
"$REAL_PY" - "$DTREE/scripts/release_channels.py" <<'PY'
import re, sys
p = sys.argv[1]
text, n = re.subn(r"^DEV_ONLY_REPOS = frozenset\(\{[^}]*\}\)$", "DEV_ONLY_REPOS = frozenset({'devonly-app'})",
                  open(p).read(), flags=re.M)
assert n == 1, f"{p}: {n} DEV_ONLY_REPOS lines rewritten"
open(p, "w").write(text)
PY
SAVED_O=$O SAVED_GH_DIR=$GH_DIR
O="$WORK/devonly-origin" GH_DIR="$WORK/gh-devonly"
mkdir -p "$GH_DIR"
git init -q --bare -b dev "$O"
commit_on dev "chore: scaffold" cliff.toml=@"$ROOT/configs/cliff-stable.toml" \
  Dockerfile='FROM scratch\nCOPY app /app' main.go='package main\n// v1' >/dev/null
E1=$(commit_on dev "feat: first image" main.go='package main\n// v2')
E2=$(commit_on dev "fix: second image" main.go='package main\n// v3')
TREE=$DTREE REPO_NAME=devonly-app AT=$E1 run_release dev devonly-1
chk "M50 a dev-only repository's first dev build" "$(result)|$(tag_of v1.0.0-dev.1)" "v1.0.0-dev.1|$E1"
chk "M50 on the dev channel, as an image, marked dev-only" \
  "$(detect channel)|$(detect type)|$(step_out channel dev_only)" "dev|docker|true"
chk "M50 from a clone with no main" "$(git -C "$RUN" for-each-ref refs/remotes/origin/main)" ""
TREE=$DTREE REPO_NAME=devonly-app AT=$E2 run_release dev devonly-2
chk "M51 the next dev build takes the next counter" "$(result)|$(tag_of v1.0.0-dev.2)" "v1.0.0-dev.2|$E2"
chk "M51 releasing the root" "$(detect release)|$(detect root_changed)" "true|true"
chk_has "M51 with no promotion to look for" "$(step_log 'Find pending promotions')" "pending promotion <none>"
# docker-release.yaml with the inputs release.yaml's docker job maps from that detect.
jq -n --slurpfile d "$RUN.detect.json" '{
  github: {ref: "refs/heads/dev", repository: "o/app", token: "", server_url: "https://gh",
    event: {repository: {default_branch: "dev", private: false, fork: false, name: "devonly-app"}}},
  inputs: {channel: $d[0].outputs.channel, version: $d[0].outputs.base, "dev-version": $d[0].outputs.dev_version,
    "release-needed": "true", "repair-tag": ""},
  secrets: {}, needs: {caller: {result: "success"}}, matrix: {}}' >"$WORK/devonly-docker.ctx"
"$REAL_PY" "$REPLAY" --workflow "$DTREE/.github/workflows/docker-release.yaml" --job prepare --actions-root "$DTREE" \
  --context "$WORK/devonly-docker.ctx" --cwd "$RUN" --out "$WORK/devonly-prepare.json" \
  --stop-before "Verify root module path" 2>"$WORK/devonly-prepare.err" \
  || fail "M52 prepare failed: $(tail -n5 "$WORK/devonly-prepare.err")"
chk "M52 docker-release.yaml tags the image with the dev version" \
  "$(jq -r '.steps.tags.outputs | "\(.tag)|\(.publish)"' "$WORK/devonly-prepare.json")" "v1.0.0-dev.2|true"
chk "M52 its tag rules are the dev version, dev and sha: no latest, v1 or v1.0" \
  "$(jq -r .steps.tags.outputs.meta_tags "$WORK/devonly-prepare.json" | tr '\n' ' ')" \
  "type=raw,value=v1.0.0-dev.2,priority=500 type=raw,value=dev,priority=400 type=sha,format=long,priority=100 "
devonly_caller() { # <ref> -> ok, or refused: <error>
  jq --arg ref "$1" '.github.ref = $ref' "$WORK/devonly-docker.ctx" >"$WORK/devonly-caller.ctx"
  if GITHUB_REF=$1 "$REAL_PY" "$REPLAY" --workflow "$DTREE/.github/workflows/docker-release.yaml" --job caller \
    --actions-root "$DTREE" --context "$WORK/devonly-caller.ctx" --cwd "$RUN" --out "$WORK/devonly-caller.json" \
    2>"$WORK/devonly-caller.err"; then
    echo ok
  else
    echo "refused: $(grep -m1 -oE '::error::.*' "$WORK/devonly-caller.err" || tail -n3 "$WORK/devonly-caller.err")"
  fi
}
chk "M53 docker-release.yaml's caller check passes the dev-only repository's dev" "$(devonly_caller refs/heads/dev)" "ok"
chk "M53 and refuses its main" "$(devonly_caller refs/heads/main)" \
  "refused: ::error::docker-release.yaml publishes nothing from refs/heads/main of devonly-app, a dev-only repository (DEV_ONLY_REPOS in scripts/release_channels.py of the ci repository)."
TREE=$DTREE REPO_NAME=devonly-app AT=$E2 run_release main devonly-main
chk "M54 a release run on a dev-only repository's main is refused at detect" "$(result)" \
  "refused: ::error::release.yaml publishes nothing from refs/heads/main of devonly-app, a dev-only repository (DEV_ONLY_REPOS in scripts/release_channels.py of the ci repository), which publishes dev pre-releases only. Push or dispatch on dev."
chk "M54 running no step after Select channel" "$(jq -r '[.ran[] | select(endswith(" (if false)") | not)] | join(",")' "$RUN.detect.json")" \
  "Checkout (checkout: --cwd),Check out the ci source (checkout: --actions-root),Setup Python,Select channel"
chk "M54 leaving no stable tag and no branch but dev" \
  "$(git -C "$O" tag -l 'v*' | grep -v -- '-dev\.' | tr '\n' ' ')|$(git -C "$O" for-each-ref --format='%(refname)' refs/heads)" "|refs/heads/dev"
O=$SAVED_O GH_DIR=$SAVED_GH_DIR

echo "PASS: two-branch release model end to end ($PASS checks)"
