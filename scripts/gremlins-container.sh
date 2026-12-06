#!/usr/bin/env bash
# Run scripts/gremlins-run.sh for one Go module, in a memory-capped golang container
# given work/SLOT (the PLANNED_SHA commit of ./source, no .git) and prep/config/SLOT read-only.
# Usage (from the ci checkout root): gremlins-container.sh MODULE_DIR SLOT ROLE, ROLE
# being `plan` (plan files in plan/modules/SLOT) or `run` (results in results/SLOT).
# Env: PLANNED_SHA, GREMLINS_VERSION, GREMLINS_BUILD_GO_VERSION, PROBE_TIMEOUT, JOB_TIMEOUT_MINUTES,
# PLAN_DEADLINE for the plan role and an optional RUN_DEADLINE for the run role, both epoch
# seconds; a shard's GREMLINS_MODE and GREMLINS_WORKERS, and GREMLINS_TAGS with
# GREMLINS_COVERPKG, the selection gremlins-scope.py resolved on the host.
set -uo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"
# shellcheck source=SCRIPTDIR/retry.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/retry.sh"
# shellcheck source=SCRIPTDIR/gremlins-cid.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gremlins-cid.sh"

m="${1:?module dir}"
slot="${2:?result slot}"
case "${slot}" in
  '' | *[!0-9]*)
    gha_annotate error 'result slot %s is not a run index, so no host directory is named for it' "${slot}"
    exit 1
    ;;
esac
role="${3-}"
case "${role}" in
  plan | run) ;;
  *)
    gha_annotate error 'role %s is neither plan nor run, so no container role is named for it' "${role}"
    exit 1
    ;;
esac
: "${GREMLINS_VERSION:?}" "${GREMLINS_BUILD_GO_VERSION:?}" "${PROBE_TIMEOUT:?}" "${JOB_TIMEOUT_MINUTES:?}"
if [[ ! ${PLANNED_SHA:-} =~ ^[0-9a-f]{40}$ ]]; then
  gha_annotate error 'PLANNED_SHA %s is not a 40-hex commit, so module %s ran no mutant' "${PLANNED_SHA:-}" "${m}"
  exit 1
fi

# What `timeout -k` gives one of this script's docker operations between its TERM
# and its KILL, and the longest an image pull may take on its own. Every operation
# here is bounded by the lesser of its own cap and what is left of the deadline:
# the job's cap would otherwise kill the host mid-pull, before the run step
# records this module's stop and the costs of the modules before it.
HOST_KILL_GRACE=60
PULL_TIMEOUT=600
INSTALL_TIMEOUT=900 # the tool's own dependency download (300 s) and compile (600 s)
TREE_TIMEOUT=600    # emptying a host directory, or extracting the commit into one
# The status the run loop reads as "stop dispatching": a module whose container
# cannot be shown to have ended leaves the next module sharing the host with a
# measurement that may still be running. 123 is outside timeout's own 124-127
# and the docker client's 125-127.
UNREAPED_RC=123
# The status of a bounded operation neither record below accounts for: the run
# loop records the module's host-observed status as `infrastructure`, which the
# measurement record refuses.
INFRA_RC=122
# Every launch owns a cidfile under the ci checkout root, which no container mounts.
CID_DIR="${PWD}"
CID_UNREAPED="${UNREAPED_RC}"
BUILD_HANDLE="build-${role}-${slot}"
RUN_HANDLE="${role}-${slot}"
RECLAIM_HANDLE="reclaim-${role}-${slot}"
# What the host keeps for itself once the last module stops: the state and cost
# records, the merged result and the artifact copy. A module admitted under this
# fails the upload, which loses every finished module's result too.
RESERVE_MB=512
RESERVE_INODES=2048

# The bound's two records and the recorder that writes them: it writes the status
# the operation chose, and its TERM handler the timer's own account of the kill it
# sent. Both are named by the checked slot and the role, outside every mount a
# container gets.
BOUND_REC="${PWD}/gremlins-bound-${role}-${slot}.rec"
BOUND_EXP="${BOUND_REC}.expired"
BOUND_RECORDER="${PWD}/gremlins-bound-record-${role}-${slot}"
emit_bound_recorder() {
  cat <<'RECORDER'
#!/bin/sh
rec="$1"
shift
trap 'printf "expired\n" >"${rec}.expired"; exit 143' TERM
rc=0
"$@" || rc=$?
printf '%s\n' "${rc}" >"${rec}"
exit "${rc}"
RECORDER
}
emit_bound_recorder >"${BOUND_RECORDER}"
chmod 0755 "${BOUND_RECORDER}"

# host_left prints the whole seconds left before this role's deadline, and nothing
# at all when the caller gave none.
host_left() {
  local deadline
  if [ "${role}" = plan ]; then
    deadline="${PLAN_DEADLINE:-}"
  else
    deadline="${RUN_DEADLINE:-}"
  fi
  [ -n "${deadline}" ] || return 0
  printf '%s\n' "$((deadline - $(date +%s)))"
}

# bound_cap CAP sets BOUND_CAP to the lesser of CAP seconds and what is left of the
# deadline less the kill grace, and fails when nothing is left, where `timeout 0`
# would be no bound at all. BOUND_REASON names the bound applied, `cap`, `deadline`
# or `spent`, and bound_expired reads it. Run it in this shell, never a
# substitution or a pipeline's member.
bound_cap() {
  local left
  BOUND_CAP="$1"
  BOUND_REASON=cap
  left=$(host_left)
  [ -n "${left}" ] || return 0
  left=$((left - HOST_KILL_GRACE))
  if [ "${left}" -lt 3 ]; then
    BOUND_REASON=spent
    # The deadline's own record of an operation it never let start, written
    # here because no recorder runs for one.
    printf 'spent\n' >"${BOUND_EXP}"
    return 1
  fi
  if [ "${BOUND_CAP}" -gt "${left}" ]; then
    BOUND_CAP="${left}"
    BOUND_REASON=deadline
  fi
}

# bounded CAP COMMAND...: COMMAND under bound_cap's bound, its own exit status
# recorded in BOUND_REC; 124 when nothing is left, which leaves no record either.
bounded() {
  rm -f "${BOUND_REC}" "${BOUND_EXP}"
  bound_cap "$1" || return 124
  shift
  timeout -k "${HOST_KILL_GRACE}" "${BOUND_CAP}" "${BOUND_RECORDER}" "${BOUND_REC}" "$@"
}

# bounded_said [-q|-l FILE] CAP COMMAND...: bounded, with COMMAND's stdout replayed
# through gha_say_lines and its stderr merged into it, discarded under -q or kept in
# FILE under -l, returning COMMAND's own status. Registry errors, compiler output
# and a measured suite's log are all text no character rule constrains, so none
# reaches the log raw.
bounded_said() {
  local rc ledger='' quiet=''
  rm -f "${BOUND_REC}" "${BOUND_EXP}"
  case "${1-}" in
    -q)
      quiet=1
      shift
      ;;
    -l)
      ledger="${2-}"
      shift 2
      ;;
  esac
  bound_cap "$1" || return 124
  shift
  local -a bound=(timeout -k "${HOST_KILL_GRACE}" "${BOUND_CAP}" "${BOUND_RECORDER}" "${BOUND_REC}")
  if [ -n "${quiet}" ]; then
    "${bound[@]}" "$@" 2>/dev/null | gha_say_lines
  elif [ -n "${ledger}" ]; then
    "${bound[@]}" "$@" 2>>"${ledger}" | gha_say_lines
  else
    "${bound[@]}" "$@" 2>&1 | gha_say_lines
  fi
  rc=${PIPESTATUS[0]}
  return "${rc}"
}

# host_can_retry succeeds while a bounded attempt could still run: retry (RETRY_WHILE)
# stops there rather than spending its remaining attempts and waits past the deadline.
# shellcheck disable=SC2329 # retry calls it through RETRY_WHILE, not by name
host_can_retry() {
  local left
  left=$(host_left)
  [ -n "${left}" ] || return 0
  [ "$((left - HOST_KILL_GRACE))" -ge 3 ]
}

# bound_fired STATUS succeeds when the last bounded call's timer killed it rather
# than the operation returning: the expiry record is the firing, and so is a kill
# escalation's 137, which no handler survives (GNU coreutils timeout(1) exits 124
# on expiry and 128+9 after -k).
bound_fired() {
  [ -s "${BOUND_REC}" ] && return 1
  [ -s "${BOUND_EXP}" ] && return 0
  [ "$1" -eq 137 ]
}

# bound_lost STATUS succeeds when neither record of the last bounded call is
# there and no kill escalation accounts for it: the operation ran and nothing
# recorded how it ended, which is the host failing and never the deadline.
bound_lost() {
  [ -s "${BOUND_REC}" ] && return 1
  [ -s "${BOUND_EXP}" ] && return 1
  [ "$1" -ne 137 ]
}

# bound_expired STATUS succeeds when the deadline, not the operation, ended the
# last bounded call: its timer fired and the bound came from the deadline. An OOM
# kill (137) or an operation that exits 124 itself keeps its own meaning, whatever
# the clock says.
bound_expired() {
  bound_fired "$1" || return 1
  case "${BOUND_REASON:-}" in
    spent | deadline) return 0 ;;
    *) return 1 ;;
  esac
}

# host_fatal STATUS succeeds when a failed bounded operation leaves nothing to
# attempt again: the deadline stopped it, or nothing recorded how it ended.
host_fatal() {
  bound_expired "$1" || bound_lost "$1"
}

# host_rc STATUS prints the exit a failed bounded operation hands the run loop,
# which reads 124 as the job deadline and nothing else: an unconfirmed container
# termination outranks every other reading, an unrecorded end is INFRA_RC, and an
# operation's own cap expiring or its own 124 is a failure (1), no operation's
# status being the deadline's to claim.
host_rc() {
  if [ "$1" -eq "${UNREAPED_RC}" ]; then
    printf '%s\n' "${UNREAPED_RC}"
  elif bound_expired "$1"; then
    printf '124\n'
  elif bound_lost "$1"; then
    printf '%s\n' "${INFRA_RC}"
  elif [ "$1" -eq 124 ]; then
    printf '1\n'
  else
    printf '%s\n' "$1"
  fi
}

# reclaim DIR removes DIR through a short run of the module's own image as root,
# and succeeds only once DIR is gone: the measured container runs as root and can
# leave a mode-0700 directory the runner uid cannot traverse. It returns its
# client's own status for a directory still there, and UNREAPED_RC when its own
# container is not established as stopped.
reclaim() {
  local parent leaf rc=0
  parent=$(dirname -- "$1")
  leaf=$(basename -- "$1")
  [ -d "${parent}" ] || return 1
  CID_BOUND=(bounded_said "${TREE_TIMEOUT}")
  cid_launch "${RECLAIM_HANDLE}" --user 0:0 -v "${parent}":/reclaim \
    "${image}" rm -rf -- "/reclaim/${leaf}" || rc=$?
  settle "${RECLAIM_HANDLE}" "${rc}"
  [ "${SETTLE_RC}" -ne "${UNREAPED_RC}" ] || return "${UNREAPED_RC}"
  [ ! -e "$1" ] || return "$((rc == 0 ? 1 : rc))"
}

# empty_dir DIR empties DIR and recreates it, inside the bound, with the child's
# own diagnostics replayed: they name paths a container may have written.
empty_dir() {
  # shellcheck disable=SC2016 # the child shell expands its own positional parameter
  bounded_said "${TREE_TIMEOUT}" sh -c 'rm -rf "$1" && mkdir -p "$1"' empty_dir "$1"
}

# host_dir DIR makes DIR this run's own empty directory or ends the run: a
# directory that is not there leaves the module's reports inside the container,
# where nothing merges them, and the run would publish a score for work it never
# read. A slot left root-owned and unsearchable is reclaimed through the image
# once, and a slot still there after that is this module's refusal.
host_dir() {
  local rc=0 rrc=0
  empty_dir "$1" || rc=$?
  if [ "${rc}" -ne 0 ] && ! host_fatal "${rc}"; then
    reclaim "$1" || rrc=$?
    if [ "${rrc}" -eq "${UNREAPED_RC}" ]; then
      gha_annotate error 'the container reclaiming the host directory for module %s is not established as stopped, so no later module is dispatched' \
        "${m}"
      exit "${UNREAPED_RC}"
    fi
    if [ "${rrc}" -eq 0 ]; then
      rc=0
      empty_dir "$1" || rc=$?
    fi
  fi
  if [ "${rc}" -ne 0 ]; then
    if bound_expired "${rc}"; then
      gha_annotate error 'the deadline passed emptying the host directory for module %s, so it ran no mutant' "${m}"
      exit 124
    fi
    gha_annotate error 'the host directory for module %s is not usable (exit %s), so it ran no mutant' \
      "${m}" "${rc}"
    exit "$(host_rc "${rc}")"
  fi
}

# host_reserve DIR WHAT refuses the module when the filesystem holding DIR has
# less than the host's reserve of bytes or inodes free after WHAT: work/, seed/,
# scratch/, results/ and the capture share one with the runner's workspace, so the
# module that fills it is refused rather than the upload that would lose every
# finished module's result. A filesystem with no inode accounting (btrfs and
# overlayfs report a zero total) is measured on bytes.
host_reserve() {
  local free_mb total_inodes free_inodes
  free_mb=$(df -Pm -- "$1" | awk 'NR == 2 { print $4 }')
  read -r total_inodes free_inodes < <(df -Pi -- "$1" | awk 'NR == 2 { print $2, $4 }')
  case "${free_mb}" in
    '' | *[!0-9]*)
      gha_annotate error 'the free space of the host directory for module %s is not readable, so it ran no mutant' "${m}"
      return 1
      ;;
  esac
  if [ "${free_mb}" -lt "${RESERVE_MB}" ]; then
    gha_annotate error 'module %s is refused after %s: %s MiB free where the host reserves %s MiB for its record and upload' \
      "${m}" "$2" "${free_mb}" "${RESERVE_MB}"
    return 1
  fi
  case "${total_inodes}" in
    '' | *[!0-9]* | 0) return 0 ;;
  esac
  case "${free_inodes}" in
    '' | *[!0-9]*)
      gha_annotate error 'the free inodes of the host directory for module %s are not readable, so it ran no mutant' "${m}"
      return 1
      ;;
  esac
  if [ "${free_inodes}" -lt "${RESERVE_INODES}" ]; then
    gha_annotate error 'module %s is refused after %s: %s inodes free where the host reserves %s for its record and upload' \
      "${m}" "$2" "${free_inodes}" "${RESERVE_INODES}"
    return 1
  fi
}

# Some mutant will allocate without bound (one subflux mutant reached ~14 GiB),
# and GOMEMLIMIT is only a soft heap target. On the bare runner the VM's
# OOM-killer may reap the runner agent and kill the job; inside a container
# capped at 80% of MemAvailable the cgroup's OOM-killer reaps the runaway test
# and gremlins records it. cap_mb is both that ceiling and the budget the
# worker count derives from, reserving heap + toolchain per worker.
avail_kb=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)
cap_mb=$((avail_kb * 80 / 100 / 1024))
nproc_n=$(nproc)
toolchain_mb=1024 # go compile+link RSS per worker (not bounded by GOMEMLIMIT); measured peak 0.98 GiB at GOGC=400
heap_min_mb=1024  # GOMEMLIMIT floor over the 0.61 GB measured test peak; lower GC-thrashes into false timeouts
per_worker_mb=$((toolchain_mb + heap_min_mb))
max_by_mem=$((cap_mb / per_worker_mb))
[ "$max_by_mem" -lt 1 ] && max_by_mem=1
workers=$((nproc_n < max_by_mem ? nproc_n : max_by_mem))
if [ -n "${GREMLINS_WORKERS:-}" ]; then
  case "${GREMLINS_WORKERS}" in
    0* | *[!0-9]*)
      gha_annotate error 'GREMLINS_WORKERS=%s is not a positive integer' "${GREMLINS_WORKERS}"
      exit 1
      ;;
  esac
  if [ "${GREMLINS_WORKERS}" -gt "${workers}" ]; then
    gha_annotate warning "the shard plan's %s workers exceed the %s this runner sizes" "${GREMLINS_WORKERS}" "${workers}"
  fi
  workers="${GREMLINS_WORKERS}"
fi
gomem_mb=$(((cap_mb - workers * toolchain_mb) / workers))
[ "$gomem_mb" -lt "$heap_min_mb" ] && gomem_mb=$heap_min_mb
# Second candidate: the heap budget if the probe drops the run to one
# worker. Same formula, same cap — both computed here so ALL of the
# memory arithmetic stays in one place and the container only picks.
gomem_solo_mb=$((cap_mb - toolchain_mb))
[ "$gomem_solo_mb" -lt "$heap_min_mb" ] && gomem_solo_mb=$heap_min_mb
echo "workers<=${workers} (nproc=${nproc_n}, mem-cap=${max_by_mem})"
echo "GOMEMLIMIT=${gomem_mb}MiB (${gomem_solo_mb}MiB solo) container=${cap_mb}MiB (MemAvailable=${avail_kb}KiB)"

# A Go suite may shell out to node (wiregen runs its generated decoders),
# and go-ci.yaml gets it from the runner image; the golang image has none.
node_mount=()
if node_bin=$(command -v node); then
  node_mount=(-v "$(readlink -f "$node_bin")":/usr/local/bin/node:ro)
fi

# Go toolchain image from THAT module's go.mod, which gremlins-prepare.sh read out
# of git at the pinned commit into prep/images.tsv; fall back to the minor tag if
# the patch tag is missing. Per module, because a nested module may require a
# newer Go than the root — ci.yaml pins each nested module to its own go.mod.
gover=$(awk -F '\t' -v slot="${slot}" '$1 == slot { print $2; exit }' prep/images.tsv 2>/dev/null)
if [[ ! ${gover} =~ ^[0-9]+\.[0-9]+(\.[0-9]+)?$ ]]; then
  gha_annotate error 'prep/images.tsv has no Go version for slot %s, so module %s ran no mutant' "${slot}" "${m}"
  exit 1
fi
image="golang:${gover}"
pull_rc=0
bounded_said -q "${PULL_TIMEOUT}" docker pull "$image" || pull_rc=$?
if [ "${pull_rc}" -ne 0 ]; then
  # Any other failure, an outside kill included, leaves the minor tag to try.
  if host_fatal "${pull_rc}"; then
    gha_annotate error 'the bound on pulling %s for module %s expired, so it ran no mutant' "${image}" "${m}"
    exit "$(host_rc "${pull_rc}")"
  fi
  image="golang:${gover%.*}"
  pull_rc=0
  bounded_said "${PULL_TIMEOUT}" docker pull "$image" || pull_rc=$?
  if [ "${pull_rc}" -ne 0 ]; then
    if host_fatal "${pull_rc}"; then
      gha_annotate error 'the bound on pulling %s for module %s expired, so it ran no mutant' "${image}" "${m}"
      exit "$(host_rc "${pull_rc}")"
    fi
    gha_annotate error 'pulling %s for module %s failed (exit %s), so it ran no mutant' "${image}" "${m}" "${pull_rc}"
    exit "$(host_rc "${pull_rc}")"
  fi
fi
echo "image=${image}"

role_env=()
if [ "${role}" = plan ]; then
  if [ -z "${PLAN_DEADLINE:-}" ]; then
    gha_annotate error 'the plan role has no PLAN_DEADLINE, so module %s sized nothing' "${m}"
    exit 1
  fi
  # Both roles derive their host directory from the slot alone, the one argument
  # the digit check above covers: host_dir empties what it is given, so a path
  # taken from anywhere else is a destructive name nothing validated.
  plan="${PWD}/plan/modules/${slot}"
  host_dir "${plan}"
  role_env=(-v "${plan}":/plan -e PLAN_DIR=/plan -e PLAN_DEADLINE="${PLAN_DEADLINE}")
else
  # One directory per run of one module, holding every report, .times, .phase and
  # manifest.json this run writes and nothing else, outside the checkout it
  # measures: a report another attempt left behind is then merged by nothing
  # (gremlins-merge.py merges exactly the manifest). The caller's slot names it,
  # so a nested module whose path is another module's results leaf cannot be
  # handed a directory inside it, nor one it emptied.
  results="${PWD}/results/${slot}"
  host_dir "${results}"
  role_env=(-v "${results}":/out -e OUT=/out/gremlins-out.json)
  [ -z "${RUN_DEADLINE:-}" ] || role_env+=(-e RUN_DEADLINE="${RUN_DEADLINE}")
fi
if [ -n "${GREMLINS_MODE:-}" ]; then
  role_env+=(-e GREMLINS_MODE="${GREMLINS_MODE}")
fi
if [ -n "${GREMLINS_WORKERS:-}" ]; then
  role_env+=(-e GREMLINS_WORKERS="${GREMLINS_WORKERS}")
fi

# The gremlins binary, built once per job and mounted into every module's
# container: the release declares a newer Go (`go 1.27.0`) than a module under
# measurement may, and the image above is that module's. `go install <pkg>@<v>`
# makes the version the whole pin, since the checksum database verifies its
# content, which is how a moved tag was caught
# (https://github.com/go-gremlins/gremlins/issues/326); a release asset would
# need a digest beside it. GOTOOLCHAIN=auto leaves the compiler to gremlins'
# own go.mod, so a release that raises its Go floor needs no second pin.
gremlins_bin="${PWD}/gremlins-bin"
# The seconds the build took are host data the workflow hands to the cost
# record, so they are written beside that mount and never inside it:
# ${gremlins_bin} is the build container's own read-write /out, and a name
# planted there would be the path the workflow's unbounded read follows.
build_secs="${PWD}/gremlins-build-secs"
# Each attempt builds into a directory of this process's own and is published by
# one rename once it completed, so a killed attempt leaves nothing at the path the
# measured container mounts. An attempt first reaps the build container the one
# before it left behind, which would otherwise go on writing into that directory.
build_tmp="${PWD}/gremlins-bin.tmp-$$"
# shellcheck disable=SC2329 # retry runs it through its own "$@", not by name
install_gremlins() {
  rm -rf "${build_tmp}" && mkdir -p "${build_tmp}" || return 1
  CID_BOUND=(bounded_said "${INSTALL_TIMEOUT}")
  cid_launch "${BUILD_HANDLE}" \
    -v "${build_tmp}":/out \
    -e GOBIN=/out \
    -e GOTOOLCHAIN=auto \
    -e CGO_ENABLED=0 \
    -e GOFLAGS="-trimpath -ldflags=-X=main.version=${GREMLINS_VERSION#v}" \
    "golang:${GREMLINS_BUILD_GO_VERSION}" \
    go install "github.com/go-gremlins/gremlins/cmd/gremlins@${GREMLINS_VERSION}"
}
if [ ! -x "${gremlins_bin}/gremlins" ]; then
  build_start="${EPOCHSECONDS}"
  build_rc=0
  RETRY_WHILE=host_can_retry
  retry install_gremlins || build_rc=$?
  # The LAST attempt's container is reaped here, retry exhausted or not: a builder
  # the host could not stop writes on into the directory this publishes from.
  settle "${BUILD_HANDLE}" "${RETRY_RC}"
  if [ "${SETTLE_RC}" -eq "${UNREAPED_RC}" ]; then
    gha_annotate error 'the gremlins build container of slot %s is not established as stopped (last exit %s), so no module is dispatched' \
      "${slot}" "${RETRY_RC}"
    rm -rf "${build_tmp}"
    exit "${UNREAPED_RC}"
  fi
  if [ "${build_rc}" -ne 0 ]; then
    gha_annotate error 'gremlins %s did not install in golang:%s (%s, last exit %s), so no mutant of this module ran' \
      "${GREMLINS_VERSION}" "${GREMLINS_BUILD_GO_VERSION}" "${RETRY_STOP}" "${RETRY_RC}"
    rm -rf "${build_tmp}"
    exit "$(host_rc "${RETRY_RC}")"
  fi
  if [ ! -x "${build_tmp}/gremlins" ] || ! rm -rf "${gremlins_bin}" || ! mv -T "${build_tmp}" "${gremlins_bin}"; then
    gha_annotate error 'the gremlins build left no binary to publish, so no mutant of this module ran'
    exit 1
  fi
  # One build serves every module of the job, retries included, so costs charges
  # it once per shard (gremlins-shard.py assign) instead of once per module.
  printf '%s\n' "$((EPOCHSECONDS - build_start))" >"${build_secs}"
fi

# module_tree DEST builds DEST from the pinned commit: the whole commit, so
# in-tree `replace` targets build, from the host's own clone. The archive's own
# .gremlins.yaml is unlinked (rm does not follow a final link) so the read-only
# mount of the host's config lands on a path Docker creates.
# work/SLOT is the one tree this module's container may write.
tree="${PWD}/work/${slot}"
# The pinned seed every phase inside the container copies from, mounted read-only
# below: a coverage test that regenerates tracked source changes /work, and a phase
# copying the live tree would then baseline, probe and price bytes the pinned commit
# never carried. It is given the host's config at the path the mount gives /work, or
# a dry run in a copy of it would count a different mutant set.
seed="${PWD}/seed/${slot}"
# The run's own scratch: the coverage profiles and the pass inventory live here
# instead of under the /tmp every worker copy and measured test shares.
scratch="${PWD}/scratch/${slot}"
module_tree() {
  # shellcheck disable=SC2016 # the child shell expands its own positional parameters
  bounded_said "${TREE_TIMEOUT}" bash -c 'set -o pipefail
    rm -rf "$1" && mkdir -p "$1" && git -C source archive "$2" | tar -x -C "$1" && rm -f "$1/$3/.gremlins.yaml"' \
    module_tree "$1" "${PLANNED_SHA}" "${m}"
}
# drop_tree removes every directory this module's container received, inside the
# deadline, through the image when the runner uid cannot. DROP_RC is 0 once they
# are gone, UNREAPED_RC for a reclaiming container not established as stopped and
# 1 for a tree still on the host, and the dispatch stops for either.
drop_tree() {
  local dir rc rrc
  DROP_RC=0
  for dir in "${tree}" "${seed}" "${scratch}"; do
    rc=0
    bounded "${TREE_TIMEOUT}" rm -rf "${dir}" 2>/dev/null || rc=$?
    [ "${rc}" -ne 0 ] || continue
    rrc=0
    reclaim "${dir}" || rrc=$?
    [ "${rrc}" -ne 0 ] || continue
    gha_annotate error 'the tree of module %s is still on the host at %s (exit %s, reclaim %s), so no later module is dispatched' \
      "${m}" "${dir}" "${rc}" "${rrc}"
    if [ "${rrc}" -eq "${UNREAPED_RC}" ]; then
      DROP_RC="${UNREAPED_RC}"
    elif [ "${DROP_RC}" -eq 0 ]; then
      DROP_RC=1
    fi
  done
}

# config_dest_usable refuses the module when its own .gremlins.yaml path at the
# pinned commit is not one `rm -f` can unlink: a tracked DIRECTORY of that name
# (or a gitlink) defeats the removal, and the read-only mount of the host's
# config would land on it. The module carries the refusal, so its siblings run.
config_dest_usable() {
  local path=.gremlins.yaml row mode
  [ "${m}" = . ] || path="${m}/.gremlins.yaml"
  row=$(git -C source ls-tree -z "${PLANNED_SHA}" -- "${path}" 2>/dev/null | tr -d '\0') || row=''
  mode="${row%% *}"
  case "${mode}" in
    '' | 100644 | 100755 | 120000) return 0 ;;
  esac
  gha_annotate error 'module %s is refused: its .gremlins.yaml is mode %s at %s, so the host config cannot replace it' \
    "${m}" "${mode}" "${PLANNED_SHA}"
  return 1
}
config="${PWD}/prep/config/${slot}/.gremlins.yaml"
if [ ! -f "${config}" ]; then
  gha_annotate error 'prep/config/%s holds no .gremlins.yaml, so module %s ran no mutant' "${slot}" "${m}"
  exit 1
fi
config_dest_usable || exit 1
host_reserve "${PWD}" admission || exit 1
# build_tree DEST materialises DEST from the pinned commit or ends this module:
# the mutated tree and the read-only seed carry the same bytes, so a failure of
# either leaves this module nothing to measure.
build_tree() {
  local rc=0
  module_tree "$1" || rc=$?
  if [ "${rc}" -eq 0 ]; then
    return 0
  fi
  if bound_expired "${rc}"; then
    gha_annotate error 'the deadline passed building the tree for module %s, so it ran no mutant' "${m}"
    exit 124
  fi
  gha_annotate error 'the tree for module %s did not build from %s, so it ran no mutant' "${m}" "${PLANNED_SHA}"
  exit "$(host_rc "${rc}")"
}
build_tree "${tree}"
host_reserve "${PWD}" 'the work tree' || exit 1
build_tree "${seed}"
if ! cp -- "${config}" "${seed}/${m}/.gremlins.yaml"; then
  gha_annotate error 'the pinned seed of module %s cannot carry the host config, so a phase copying it would count another mutant set' \
    "${m}"
  exit 1
fi
host_reserve "${PWD}" 'the pinned seed' || exit 1
host_dir "${scratch}"
host_reserve "${PWD}" 'the run scratch' || exit 1

rm -f "$(cid_path "${RUN_HANDLE}")"
# The measured container's STDERR, kept on the host: gremlins-run.sh writes its
# pass ledger there and the measured phases' streams are redirected away from it,
# so the merge reads what the run undertook from outside every mount. Replayed below.
ledger="${PWD}/supervisor/${slot}.ledger"
mkdir -p "${PWD}/supervisor" 2>/dev/null
if ! { : >"${ledger}"; } 2>/dev/null; then
  gha_annotate error 'the supervisor ledger of slot %s cannot be written, so module %s is not dispatched' \
    "${slot}" "${m}"
  exit 1
fi
run_rc=0
CID_BOUND=(bounded_said -l "${ledger}" "$((JOB_TIMEOUT_MINUTES * 60))")
cid_launch "${RUN_HANDLE}" \
  --memory="${cap_mb}m" --memory-swap="${cap_mb}m" \
  -v "${tree}":/work \
  -v "${seed}":/seed:ro \
  -v "${scratch}":/scratch \
  -v "${config}":"/work/${m}/.gremlins.yaml":ro \
  -v "${PWD}/scripts/gremlins-run.sh":/gremlins-run.sh:ro \
  -v "${PWD}/scripts/gha-log.sh":/gha-log.sh:ro \
  -v "${gremlins_bin}/gremlins":/usr/local/bin/gremlins:ro \
  "${node_mount[@]}" \
  -w "/work/${m}" \
  -e SEED_ROOT=/seed \
  -e SCRATCH=/scratch \
  -e MODULE_REL="${m}" \
  -e WORKERS_MAX="${workers}" \
  -e GOMEM_MAX_MB="${gomem_mb}" \
  -e GOMEM_SOLO_MB="${gomem_solo_mb}" \
  -e PROBE_TIMEOUT="${PROBE_TIMEOUT}" \
  -e JOB_TIMEOUT_MINUTES="${JOB_TIMEOUT_MINUTES}" \
  -e GREMLINS_TAGS="${GREMLINS_TAGS:-}" \
  -e GREMLINS_COVERPKG="${GREMLINS_COVERPKG:-}" \
  "${role_env[@]}" \
  "${image}" bash /gremlins-run.sh || run_rc=$?
gha_say_lines <"${ledger}"
# How the client ended is read before any cleanup, whose own bounded calls would
# replace the records host_rc reads; 124 is also the runner's report from inside.
module_rc=$(host_rc "${run_rc}")
[ "${run_rc}" -ne 124 ] || module_rc=124
# Every end of the client is reaped, one that exited 0 included: `docker run`
# leaves its container to the daemon when the client dies. Termination that cannot
# be established stops the dispatch ahead of the deadline and of the module's own
# status, because no later module can be measured beside it.
settle "${RUN_HANDLE}" "${run_rc}"
if [ "${SETTLE_RC}" -eq "${UNREAPED_RC}" ]; then
  gha_annotate error 'module %s (slot %s) exited %s and its container is not established as stopped, so no later module is dispatched' \
    "${m}" "${slot}" "${run_rc}"
  exit "${UNREAPED_RC}"
fi
# The tree is dropped only once termination is established: a container still
# running would go on writing into it.
drop_tree
if [ "${DROP_RC}" -eq "${UNREAPED_RC}" ]; then
  gha_annotate error 'a container reclaiming the trees of module %s (slot %s) is not established as stopped, so no later module is dispatched' \
    "${m}" "${slot}"
  exit "${UNREAPED_RC}"
fi
# The deadline outranks a tree left behind, which it is the reason for: nothing
# is left to empty one with, and the job stops at it either way.
if [ "${module_rc}" -eq 124 ]; then
  gha_annotate error 'the deadline stopped module %s inside its container, so its run was cut short' "${m}"
  exit 124
fi
[ "${DROP_RC}" -eq 0 ] || exit "${UNREAPED_RC}"
host_reserve "${PWD}" 'the measured run' || exit 1
if [ "${module_rc}" -eq "${INFRA_RC}" ]; then
  gha_annotate error 'nothing recorded how module %s (slot %s) ended, so it is unmeasured rather than stopped at the deadline' \
    "${m}" "${slot}"
  exit "${INFRA_RC}"
fi
# The container's own annotations reach the log as escaped plain lines, so the
# one a failed module gets is written here from the checked slot and status.
if [ "${module_rc}" -ne 0 ]; then
  gha_annotate error 'module %s (slot %s) exited %s in its container' "${m}" "${slot}" "${run_rc}"
fi
exit "${module_rc}"
