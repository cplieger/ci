#!/usr/bin/env bash
# Clone FULL, <owner>/<name>, into ./source, which no container mounts, and write for the module
# at index SLOT of `modules` prep/images.tsv's `SLOT<TAB>go version` row,
# prep/config/SLOT/.gremlins.yaml and prep/blobs/SLOT.json, every module input read out of
# git at the pinned commit. A shard passes its run PLAN and SHARD, PLANNED_SHA pins a
# commit without one, GREMLINS_MODULE measures that one module, and sha, modules, untested,
# refused, tags and coverpkg go to GITHUB_OUTPUT. FULL must be a repository of the running
# ci's owner (owner.sh owner_repo). The clone is anonymous; SOURCE_READY takes the caller's
# checkout at ./source instead, and PREPARE_DEADLINE bounds each git call.
# Usage: gremlins-prepare.sh FULL [PLAN SHARD]
set -euo pipefail

full="${1:?full}"
plan="${2:-}"
shard="${3:-}"
if [ -n "${plan}" ] && [ -z "${shard}" ]; then
  echo "::error::gremlins-prepare.sh: a PLAN needs its SHARD" >&2
  exit 2
fi
: "${GITHUB_OUTPUT:?}"

# shellcheck source=scripts/gha-log.sh
. scripts/gha-log.sh
# shellcheck source=scripts/owner.sh
. scripts/owner.sh
owner=$(ci_owner) || exit 2
owner_repo "${owner}" "${full}" || exit 2
repo="${full#*/}"

# What one git call may take on its own, and what `timeout -k` gives it between
# its TERM and its KILL: the job's own cap would otherwise kill the step
# mid-clone, before any refusal was recorded.
GIT_TIMEOUT=600
GIT_KILL_GRACE=60

# The WHOLE preparation runs inside what is left of PREPARE_DEADLINE, not only its
# git calls: the tree reads, the blob maps and the scoping below all walk a measured
# repository's own tree. `timeout` gives the re-exec its own process group, so every
# child is inside the one bound; GREMLINS_PREPARE_BOUND marks the bounded run.
if [ -z "${GREMLINS_PREPARE_BOUND:-}" ] && [ -n "${PREPARE_DEADLINE:-}" ]; then
  left=$((PREPARE_DEADLINE - $(date +%s) - GIT_KILL_GRACE))
  if [ "${left}" -lt 3 ]; then
    gha_annotate error 'the deadline passed before the preparation of %s began, so no module was prepared' "${repo}"
    exit 124
  fi
  export GREMLINS_PREPARE_BOUND=1
  rc=0
  timeout -k "${GIT_KILL_GRACE}" "${left}" bash "${BASH_SOURCE[0]}" "$@" || rc=$?
  if [ "${rc}" -eq 124 ] || [ "${rc}" -eq 137 ]; then
    gha_annotate error 'the deadline passed preparing the modules of %s, so its preparation was cut short' "${repo}"
    exit 124
  fi
  exit "${rc}"
fi

# git_bound sets `bound` to the lesser of GIT_TIMEOUT and the seconds left before
# PREPARE_DEADLINE less the kill grace, and fails under 3 s left, where
# `timeout 0` would be no bound at all. BOUND_WAS names the bound applied, `cap`,
# `deadline` or `spent`, which git_refused reads.
git_bound() {
  local left
  bound="${GIT_TIMEOUT}"
  BOUND_WAS=cap
  [ -n "${PREPARE_DEADLINE:-}" ] || return 0
  left=$((PREPARE_DEADLINE - $(date +%s) - GIT_KILL_GRACE))
  if [ "${left}" -lt 3 ]; then
    BOUND_WAS=spent
    return 1
  fi
  if [ "${bound}" -gt "${left}" ]; then
    bound="${left}"
    BOUND_WAS=deadline
  fi
}

# git_said ARG...: git under git_bound's bound, both streams replayed through
# gha_say on stderr, returning git's own status and 124 when the deadline left
# nothing. Validating the sha constrains git's argument, not its text: git echoes
# the URL it was given, REPO inside it, in its own fatal line.
git_said() {
  git_bound || return 124
  timeout -k "${GIT_KILL_GRACE}" "${bound}" git "$@" 2>&1 | gha_say_lines >&2
  return "${PIPESTATUS[0]}"
}

# git_refused WHAT STATUS ends the preparation on a failed bounded git call: the
# deadline's own stop is 124, the status the calling job reads as its deadline,
# and any other failure is that call's own. The repository's name stays out of
# the annotation, which escapes %, CR and LF but not `##[`; it reaches the log
# inside git's own replayed lines, which gha_say does break `##[` in.
git_refused() {
  if [ "${BOUND_WAS}" != cap ] && [ "$2" -eq 124 ]; then
    gha_annotate error 'the deadline passed %s the measured repository, so no module was prepared' "$1"
    exit 124
  fi
  gha_annotate error '%s the measured repository failed (exit %s), so no module was prepared' "$1" "$2"
  exit "$2"
}

# git over HTTPS draws no API quota, so a rate-limited run still clones.
# --no-checkout leaves source/ without a working tree, so no attribute, smudge
# filter or LFS driver of the default branch converts a byte before the attributes
# below are in place: every read below is of the pinned commit's tree, which is
# also why a caller's own checkout can stand in for the clone.
if [ -z "${SOURCE_READY:-}" ]; then
  rc=0
  git_said clone --depth 1 --no-checkout "https://github.com/${full}.git" source || rc=$?
  [ "${rc}" -eq 0 ] || git_refused cloning "${rc}"
elif [ ! -e source/.git ]; then
  gha_annotate error 'SOURCE_READY is set and source/ holds no checkout, so no module was prepared'
  exit 2
fi

# `git archive` applies the archived commit's own .gitattributes, so a measured
# repository could drop a file (export-ignore), rewrite one (export-subst, ident),
# change its line endings (text, eol) or re-encode it whole
# (working-tree-encoding) while the blob map below prices the blob ls-tree named.
# $GIT_DIR/info/attributes wins over an in-tree one (gitattributes(5)
# precedence), so unsetting every attribute `git archive` applies keeps each
# archive the commit's own bytes. `filter` is unset too, though its driver would
# need host git config this job never writes.
mkdir -p source/.git/info
printf '%s\n' '* -export-ignore -export-subst -ident -text -eol -working-tree-encoding -filter' \
  >source/.git/info/attributes

# Every shard measures the commit its plan sized, so its files are the ones
# the plan assigned even if the repo moved since.
sha="${PLANNED_SHA:-}"
if [ -n "${plan}" ]; then
  sha=$(jq -er '.sha | select(test("^[0-9a-f]{40}$"))' "${plan}" 2>&1) || {
    rc=$?
    gha_say_lines <<<"${sha}" >&2
    exit "${rc}"
  }
fi
if [ -n "${sha}" ]; then
  if [[ ! ${sha} =~ ^[0-9a-f]{40}$ ]]; then
    gha_annotate error 'PLANNED_SHA %s is not a 40-hex commit' "${sha}"
    exit 2
  fi
  # A caller's own checkout is already at the pinned commit, and it kept no
  # credential to fetch its repository with.
  if [ -z "${SOURCE_READY:-}" ]; then
    rc=0
    git_said -C source fetch --quiet --depth 1 origin "${sha}" || rc=$?
    [ "${rc}" -eq 0 ] || git_refused 'fetching the pinned commit of' "${rc}"
  fi
fi
# No checkout of the pinned commit follows: it is resolved as an object and every
# read below names it, so nothing here reads a working tree or an index, which a
# caller's own checkout brings and the clone above leaves empty.
git_bound || {
  gha_annotate error 'the deadline passed before the pinned commit of %s was resolved' "${repo}"
  exit 124
}
err=$(mktemp)
rc=0
sha=$(timeout -k "${GIT_KILL_GRACE}" "${bound}" \
  git -C source rev-parse --verify "${sha:-HEAD}^{commit}" 2>"${err}") || rc=$?
gha_say_lines <"${err}" >&2
rm -f "${err}"
[ "${rc}" -eq 0 ] || git_refused 'resolving the pinned commit of' "${rc}"
echo "sha=${sha}" >>"${GITHUB_OUTPUT}"

# blob_mode PATH succeeds when PATH is a regular file of the pinned commit's tree
# reached through directories alone, which the one listing below already decides:
# git reaches an entry through trees alone, so the listing holding PATH proves no
# link sits on its prefix. A symlink, a gitlink and an absent path are each named.
blob_mode() {
  local mode="${tracked_mode["$1"]:-absent}"
  case "${mode}" in
    100644 | 100755) return 0 ;;
  esac
  gha_annotate error '%s is not read: it is mode %s at %s, not a regular file' "$1" "${mode}" "${sha}" >&2
  return 1
}

# read_gomod DIR records module DIR's go.mod blob at the pinned commit in
# gomod[DIR], once, leaving no entry when blob_mode refuses it.
declare -A gomod=() gomod_read=()
read_gomod() {
  local path=go.mod text
  [ -z "${gomod_read["$1"]:-}" ] || return 0
  gomod_read["$1"]=1
  [ "$1" = . ] || path="$1/go.mod"
  if blob_mode "${path}" && text=$(git -C source show "${sha}:${path}"); then
    gomod["$1"]="${text}"
  fi
}

# One gremlins run per module: its coverage pass cannot run a nested module's
# tests. Eligibility mirrors ci.yaml's detect step; keep the two in sync.
# A dir mutation_cost.py's entry_key refuses is not measured, is excluded from
# its outer module as a pruned one is, and is written to `refused`, which makes
# the call red without failing its other modules.
pruned_re='(^|/)(node_modules|vendor|testdata|static|dist)/'
# Every tracked path of the pinned commit, read once: this clone has no checkout,
# so its index is empty and the commit's own tree is the only listing of it. A
# listing git refused ends the preparation rather than reading as no modules.
git_bound || {
  gha_annotate error 'the deadline passed before the tree of %s was listed' "${repo}"
  exit 124
}
tracked=$(mktemp)
err=$(mktemp)
rc=0
timeout -k "${GIT_KILL_GRACE}" "${bound}" \
  git -C source ls-tree -r -z "${sha}" >"${tracked}" 2>"${err}" || rc=$?
gha_say_lines <"${err}" >&2
rm -f "${err}"
[ "${rc}" -eq 0 ] || git_refused 'listing the pinned tree of' "${rc}"
mapfile -d '' rows <"${tracked}"
rm -f "${tracked}"

# The listing indexed in ONE pass, because every question below is asked per module
# or per go.mod and each used to walk the whole listing again: each path's mode, every
# directory holding a .go file at any depth, and the go.mod paths in tree order.
index_tree() {
  local f d row
  declare -gA tracked_mode=() go_dir=()
  gomods=()
  for row in "${rows[@]}"; do
    f="${row#*$'\t'}"
    tracked_mode["${f}"]="${row%% *}"
    case "${f}" in
      */go.mod) gomods+=("${f}") ;;
    esac
    case "${f}" in
      *.go) ;;
      *) continue ;;
    esac
    d="${f}"
    while [ "${d}" != "${d%/*}" ]; do
      d="${d%/*}"
      go_dir["${d}"]=1
    done
  done
}
index_tree

# has_path PATH succeeds when PATH is one of the pinned commit's own paths, and
# has_go DIR when DIR holds one ending in .go, at any depth.
has_path() {
  [ -n "${tracked_mode["$1"]:-}" ]
}
has_go() {
  [ -n "${go_dir["$1"]:-}" ]
}
nested=()
unmeasured=()
for f in "${gomods[@]}"; do
  # Not $(dirname): command substitution strips a trailing newline, so the
  # refusal check would see another directory than the one git listed.
  d="${f%/go.mod}"
  if [[ ${f} =~ ${pruned_re} ]]; then
    unmeasured+=("${d}")
    gha_say 'exclude: %s (pruned tree, not measured)' "${d}"
  else
    nested+=("${d}")
  fi
done
# Looked up by index into nested, because a name that is not UTF-8 is not one JSON can carry.
refused='[]'
if [ "${#nested[@]}" -gt 0 ]; then
  refused=$(printf '%s\0' "${nested[@]}" | python3 scripts/mutation_cost.py refused --repo "${repo}")
fi

# jq_refused ARG...: sets `refused` to what `jq ARG...` makes of it, and fails
# when jq did not parse it or printed nothing. A `refused=` line written from an
# unparsed value drops the refusal, and the call then publishes a score for a
# repository whose modules were not all measured.
jq_refused() {
  local err out rc=0
  err=$(mktemp) || return 1
  out=$(jq -c "$@" <<<"${refused}" 2>"${err}") || rc=$?
  gha_say_lines <"${err}" >&2
  rm -f "${err}"
  [ "${rc}" -eq 0 ] && [ -n "${out}" ] || return 1
  refused="${out}"
}

# refusal_lost WHAT ends the preparation where the refusal record cannot be
# serialized: no modules=, untested= or refused= line is written from a value jq
# did not produce.
refusal_lost() {
  gha_annotate error 'the refusal record of %s did not serialize (%s), so no module list is written' \
    "${repo}" "$1"
  exit 1
}

declare -A is_refused=()
err=$(mktemp)
rc=0
indices=$(jq -r '.[].index' <<<"${refused}" 2>"${err}") || rc=$?
gha_say_lines <"${err}" >&2
rm -f "${err}"
[ "${rc}" -eq 0 ] || refusal_lost 'reading the refused indexes'
bad=()
[ -z "${indices}" ] || mapfile -t bad <<<"${indices}"
for i in "${bad[@]}"; do is_refused["${nested[i]}"]=1; done
jq_refused 'map(del(.index))' || refusal_lost 'dropping the refused indexes'
# The root is a module, and listed first, only when it has a go.mod: a repo of
# nested modules alone (cplieger/go) has none.
# A module whose go.mod blob_mode refuses takes no slot: refusing it here keeps
# the call red without the container's late refusal ending the workflow's run
# loop at it, which costs every module after it its measurement.
modules=()
gomod_refused=()
if has_path go.mod; then
  read_gomod .
  if [ -n "${gomod["."]+set}" ]; then
    modules=(.)
  else
    gomod_refused+=(.)
  fi
fi
for d in "${nested[@]}"; do
  if [ -n "${is_refused["${d}"]:-}" ]; then
    unmeasured+=("${d}")
    continue
  fi
  if ! has_go "${d}"; then
    gha_say 'skip: %s (no tracked .go files, nothing to mutate)' "${d}"
    continue
  fi
  read_gomod "${d}"
  if [ -z "${gomod["${d}"]+set}" ]; then
    gomod_refused+=("${d}")
    unmeasured+=("${d}")
    continue
  fi
  modules+=("${d}")
  gha_say 'measure: %s (%s)' "${d}" "$(awk '$1=="module"{print $2; exit}' <<<"${gomod["${d}"]}")"
done
# Every name here passed entry_key, which refuses one that is not UTF-8, so jq
# can carry it. `--` makes an option-shaped directory (-r, -x) a positional
# argument: jq's own parser would otherwise consume it as an option, dropping the
# refusal, or abort on an unknown one before any healthy module got its slot
# (https://github.com/jqlang/jq/blob/jq-1.8.1/src/main.c#L347-L365).
if [ "${#gomod_refused[@]}" -gt 0 ]; then
  # shellcheck disable=SC2016 # jq expands $ARGS.positional, not the shell
  jq_refused --args \
    '. + ($ARGS.positional | map({dir: ., reason: "its go.mod is no regular file at the pinned commit"}))' \
    -- "${gomod_refused[@]}" || refusal_lost 'adding the modules whose go.mod is no blob'
fi
if [ "${#modules[@]}" -eq 0 ]; then
  if [ "${refused}" = '[]' ]; then
    gha_annotate error '%s has no Go module to measure' "${repo}"
    exit 1
  fi
  # The runner keeps a failed step's outputs (actions/runner ActionRunner.cs
  # processes file commands in a finally), so the record names each refused dir.
  {
    echo "modules="
    echo "untested="
    echo "refused=${refused}"
  } >>"${GITHUB_OUTPUT}"
  gha_annotate error 'every Go module dir of %s was refused' "${repo}"
  exit 1
fi
untested=()
if [ -n "${GREMLINS_MODULE:-}" ]; then
  selected=()
  for d in "${modules[@]}"; do
    if [ "${d}" = "${GREMLINS_MODULE}" ]; then
      selected+=("${d}")
    else
      untested+=("${d}")
      # A deeper module left out is excluded from its outer one, as a pruned one is.
      [ "${d}" != . ] && unmeasured+=("${d}")
    fi
  done
  if [ "${#selected[@]}" -eq 0 ]; then
    # The record carries the selected dir's own refusal, so a call aimed at one
    # module says why that module was not measured instead of reading as a
    # repository with no measurable module at all.
    # shellcheck disable=SC2016 # jq expands $d, not the shell
    jq_refused --arg d "${GREMLINS_MODULE}" 'map(select(.dir == $d))' \
      || refusal_lost 'selecting the refused module'
    {
      echo "modules="
      echo "untested="
      echo "refused=${refused}"
    } >>"${GITHUB_OUTPUT}"
    if [ "${refused}" = '[]' ]; then
      gha_annotate error 'the module input names no measurable Go module of %s' "${repo}"
    else
      gha_annotate error 'the module input names %s of %s, which this call refused: %s' \
        "${GREMLINS_MODULE}" "${repo}" "$(jq -r '.[0].reason' <<<"${refused}")"
    fi
    exit 1
  fi
  modules=("${selected[@]}")
  # The other dirs are not this call's entries.
  refused='[]'
fi
# The modules the plan job's sizing found no mutant in: the run job leaves them out.
if [ -n "${LEAVE_OUT:-}" ] && [ -z "${GREMLINS_MODULE:-}" ]; then
  kept=()
  for d in "${modules[@]}"; do
    case " ${LEAVE_OUT} " in
      *" ${d} "*)
        untested+=("${d}")
        [ "${d}" = . ] || unmeasured+=("${d}")
        ;;
      *) kept+=("${d}") ;;
    esac
  done
  modules=("${kept[@]}")
fi
{
  echo "modules=${modules[*]}"
  echo "untested=${untested[*]}"
  echo "refused=${refused}"
} >>"${GITHUB_OUTPUT}"
gha_say 'modules to measure: %s' "${modules[*]}"

# Every file below is the host's own and keyed by the module's index in `modules`,
# the slot the workflow's loops hand gremlins-container.sh beside it. Every module
# left in `modules` has its go.mod blob, so each slot gets its image row.
# No slot is written once the deadline is spent: a step its job's cap kills here
# leaves a module an image row and no blob map of its own.
git_bound || {
  gha_annotate error 'the deadline passed before the modules of %s were prepared, so none was' "${repo}"
  exit 124
}
rm -rf prep && mkdir -p prep/config prep/blobs
: >prep/images.tsv
slot_args=()
for i in "${!modules[@]}"; do
  d="${modules[i]}"
  mkdir "prep/config/${i}"
  slot_args+=("--slot=${d}=${i}")
  gover=$(grep -oP '^(toolchain go|go )\K[0-9]+\.[0-9]+(\.[0-9]+)?' <<<"${gomod["${d}"]}" | tail -1) || gover=
  printf '%s\t%s\n' "${i}" "${gover:-1.26}" >>prep/images.tsv
  python3 scripts/gremlins-shard.py blobmap --source source --sha "${sha}" "--module=${d}" \
    --out "prep/blobs/${i}.json"
done

# One config per module, because gremlins reads .gremlins.yaml from the module
# root it runs in (findModuleRoot()); the central config beats a lagging copy.
excludes=()
for d in "${unmeasured[@]}"; do excludes+=("--exclude-dir=${d}"); done
shard_args=()
if [ -n "${plan}" ]; then
  shard_args=(--plan "${plan}" --shard "${shard}")
fi
# The build and coverage selection is resolved here, where the config is this
# checkout's own, and passed to each container as well as its read-only config.
python3 scripts/gremlins-scope.py --config configs/gremlins.yaml --out-dir prep/config \
  --resolved-output "${GITHUB_OUTPUT}" "${slot_args[@]}" \
  "${excludes[@]}" "${shard_args[@]}" -- "${modules[@]}"
