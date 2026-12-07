#!/usr/bin/env bash
# One module's gremlins run, from the module root, inside the memory-capped container
# scripts/gremlins-container.sh starts, which owns every variable read below. The
# required pair picks the role: PLAN_DIR with PLAN_DEADLINE sizes the module for the
# shard plan, OUT with an optional RUN_DEADLINE mutates it (unleash_mutants, the
# phase marker and write_manifest own what lands in OUT's directory, which the
# container gives this run alone). A shard's GREMLINS_MODE and
# GREMLINS_WORKERS, set together, replace the probe and the mode choice.
set -euo pipefail

# shellcheck source=SCRIPTDIR/gha-log.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gha-log.sh"

# /work carries no .git, so the only repository git meets here is one a measured
# suite creates itself under the runner-uid tree while this container runs as
# root, which git refuses as "dubious ownership" (exit 128). Trust every path:
# the config is the container's /root/.gitconfig, which dies with --rm.
git config --global --add safe.directory '*'

# say_stderr TEXT replays a command's captured diagnostics to stderr through
# gha_say, one line each: stdout carries machine output in every caller.
say_stderr() {
  [ -z "$1" ] || gha_say_lines <<<"$1" >&2
}

: "${WORKERS_MAX:?}"
MODULE_REL="${MODULE_REL:-.}"
# The pinned seed every copy below is taken from: scripts/gremlins-container.sh
# mounts it read-only, so no measured phase can change the bytes a later phase
# baselines, mutates or prices. A run with no seed of its own measures nothing.
: "${SEED_ROOT:?}"
# This run's own scratch, outside the /tmp every worker copy and measured test
# shares: the coverage profiles and the pass inventory are written here.
: "${SCRATCH:?}"

# copy_tree DEST copies SEED_ROOT into DEST, which must exist, leaving out a .git a
# suite may have created: no probe or sizing run reads history. Run as root, tar
# restores each file's runner uid. tar names the measured tree's own paths in its
# diagnostics, so they replay through gha_say.
copy_tree() {
  local rc=0 log=/tmp/copy-tree.log
  : >"${log}"
  tar -cf - --exclude=./.git -C "${SEED_ROOT}" . 2>>"${log}" | tar -xf - -C "$1" 2>>"${log}" || rc=$?
  gha_say_lines <"${log}"
  return "${rc}"
}

: "${GOMEM_MAX_MB:?}" "${GOMEM_SOLO_MB:?}" "${PROBE_TIMEOUT:?}" "${PLAN_DIR:-${OUT:?}}"
: "${PLAN_DIR:+${PLAN_DEADLINE:?}}" "${GREMLINS_WORKERS:+${GREMLINS_MODE:?}}" "${GREMLINS_MODE:+${GREMLINS_WORKERS:?}}"

# What `timeout -k` gives a phase between its TERM and its KILL. A bound derived
# from the deadline leaves this much of it unused, so a phase that ignores the
# TERM is still dead before the deadline, which is what the host reserves its
# upload and cost-record time behind.
KILL_GRACE=60
# The status of a bounded phase neither record below accounts for: how it ended is
# unknown rather than the deadline's doing, and the run loop records the module's
# host-observed status as `infrastructure`, which the measurement record refuses.
INFRA_RC=122
# The one deadline every phase of this run ends by, epoch seconds, empty for an
# unbounded run: the sizing role's phases are bounded by PLAN_DEADLINE exactly as
# the mutation role's are by RUN_DEADLINE, the probe download included. The role
# chooses it, never the presence of a value some later branch asserts.
if [ -n "${PLAN_DIR:-}" ]; then
  DEADLINE="${PLAN_DEADLINE}"
else
  DEADLINE="${RUN_DEADLINE:-}"
fi

# seconds_left prints the whole seconds before DEADLINE, and nothing at all when
# no deadline bounds this run.
seconds_left() {
  [ -n "${DEADLINE}" ] || return 0
  printf '%s
' "$((DEADLINE - $(date +%s)))"
}

# A bounded phase's two records and the recorder that writes them: it writes the
# status the phase chose, and its TERM handler the timer's own account of the kill
# it sent. A phase the cgroup OOM-killer reaps keeps its own 137, the recorder
# being still there to write it.
PHASE_REC=/tmp/gremlins-phase.rec
PHASE_RECORDER=/tmp/gremlins-phase-record
emit_phase_recorder() {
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
emit_phase_recorder >"${PHASE_RECORDER}"
chmod 0755 "${PHASE_RECORDER}"

# phase_fired REC STATUS succeeds when the bound's timer killed REC's phase: the
# recorder records every exit the phase chose, so REC.expired is the firing, and
# so is a 137 with no record, the `timeout -k` KILL a handler the phase never
# returned from cannot write (GNU coreutils timeout(1) exits 128+9 after -k).
# phase_lost REC STATUS succeeds when neither record covers it.
phase_fired() {
  [ ! -s "$1" ] || return 1
  [ -s "$1.expired" ] || [ "$2" -eq 137 ]
}
phase_lost() {
  [ ! -s "$1" ] && [ ! -s "$1.expired" ] && [ "$2" -ne 137 ]
}

# deadline_rc STATUS [REC] classifies a bounded phase's exit by the record that
# accounts for it: the phase's own status, 124 where the timer fired, and
# INFRA_RC where neither record covers it, which is no deadline whatever the
# clock says. A phase that exited 124 itself becomes 1, the status the host reads
# as the job deadline being no measured child's to claim.
deadline_rc() {
  local rec="${2:-${PHASE_REC}}"
  if [ -s "${rec}" ]; then
    [ "$1" -ne 124 ] || return 1
    return "$1"
  fi
  if phase_fired "${rec}" "$1"; then
    return 124
  fi
  return "${INFRA_RC}"
}

# gremlins budgets each mutant at the test time of the coverage pass it belongs
# to, times this coefficient (default 5:
# https://github.com/go-gremlins/gremlins/blob/v0.8.0/internal/engine/executor.go#L42-L44).
# A mutant gets about 1/workers of the CPUs those tests had, so a CPU-bound
# survivor would time out at the stock default and drop out of efficacy; 3 x
# workers is our own policy, passed with --timeout-coefficient.
timeout_coefficient() {
  printf '%s\n' "$((3 * $1))"
}

# Floor under a mutant's timeout (gremlins --timeout-min), per-package mode only:
# a pass's measured test time is one package's test run, while a mutant also
# compiles and links before it runs. An integration mutant is bounded by the
# whole suite's own product instead, so that mode passes no floor and keeps
# gremlins' default of none (unleash.timeout-min defaults to 0 and
# https://github.com/go-gremlins/gremlins/blob/v0.8.0/internal/engine/executor.go#L155-L161
# raises a timeout only when it is under the floor; the --timeout-max ceiling
# v0.8.0 adds stays unset, so nothing caps our budget).
MUTANT_TIMEOUT_MIN=60s

# gremlins builds what unleash.tags and unleash.coverpkg select, so discovery,
# timing, the coverage pass and the tool itself must build the same files or they
# measure another build. scripts/gremlins-scope.py resolves both scalars from the
# central config with a YAML parser on the host and gremlins-container.sh passes
# them in: the module's own .gremlins.yaml lives in /work, which a measured suite
# can rewrite, and a parse of it cannot be the authority on what gremlins builds.
BUILD_TAGS="${GREMLINS_TAGS:-}"
COVER_PKG="${GREMLINS_COVERPKG:-}"
# ./... credits a block only another package's tests reach, which would otherwise
# stay NOT COVERED and never run
# (https://github.com/go-gremlins/gremlins/blob/v0.8.0/internal/coverage/coverage.go#L330-L355).
: "${COVER_PKG:=./...}"
tag_flags=()
[ -z "${BUILD_TAGS}" ] || tag_flags=(-tags "${BUILD_TAGS}")
# The same selection as gremlins' own flags (cmd/unleash.go paramBuildTags,
# paramCoverPackages), passed to every unleash call, the empty tag list included:
# a flag the caller set wins over the config file, so the tool reads the resolved
# values rather than whatever .gremlins.yaml selects.
unleash_flags=(--coverpkg "${COVER_PKG}" --tags "${BUILD_TAGS}")

# integration_wanted SUITE_SECS MUTANTS WORKERS CAP_MINUTES prints the estimate
# (suite x mutants / workers) against a quarter of the cap and succeeds when it
# fits. Any missing or non-numeric input fails, keeping per-package mode, and so
# does a suite of 0 s: under the one-second tick of `date +%s`, it is unmeasured.
integration_wanted() {
  [ "$#" -eq 4 ] || return 1
  local n
  for n in "$@"; do
    case "${n}" in '' | 0?* | *[!0-9]*) return 1 ;; esac
  done
  [ "$1" -gt 0 ] && [ "$3" -gt 0 ] || return 1
  local estimate=$(($1 * $2 / $3)) budget=$(($4 * 60 / 4))
  printf 'estimate=%ss budget=%ss\n' "${estimate}" "${budget}"
  [ "${estimate}" -lt "${budget}" ]
}

# select_mode SUITE_SECS MUTANTS WORKERS prints the mode and logs it with its
# inputs to stderr; an unset or empty JOB_TIMEOUT_MINUTES is an unmeasured cap.
# A GREMLINS_MODE from the shard plan wins: every shard of a module must run
# the mode its whole-module plan chose, or the merged attempt mixes two.
select_mode() {
  case "${GREMLINS_MODE:-}" in
    '') ;;
    integration | per-package)
      printf 'mode=%s (set by the shard plan)\n' "${GREMLINS_MODE}" >&2
      printf '%s\n' "${GREMLINS_MODE}"
      return 0
      ;;
    *)
      gha_annotate error 'GREMLINS_MODE=%s is neither integration nor per-package' "${GREMLINS_MODE}" >&2
      return 1
      ;;
  esac
  local cap="${JOB_TIMEOUT_MINUTES:-}" mode=per-package sizing=
  if sizing=$(integration_wanted "$1" "$2" "$3" "${cap}"); then
    mode=integration
  fi
  local suite="${1:+$1s}" cap_text="${cap:+${cap}min}"
  printf 'mode=%s (suite=%s mutants=%s workers=%s cap=%s%s)\n' "${mode}" \
    "${suite:-unmeasured}" "${2:-unmeasured}" "$3" "${cap_text:-unmeasured}" "${sizing:+ ${sizing}}" >&2
  printf '%s\n' "${mode}"
}

# time_package_mutants DEADLINE prints "<import path><TAB><ms>" for each
# package with non-test Go files under the current directory: the larger of the
# wall and CPU time `go test` takes to rebuild and test it after a code change.
# A surviving mutant holds its worker for the wall time, and for at least the
# CPU time when the workers share the cores its tests use. A failing package,
# and every package left at DEADLINE (epoch seconds), gets no row. It edits each
# package in place and restores it, so run it in a copy of the tree.
time_package_mutants() {
  local dir path file rc out real user sys ms err late='' list_log=/tmp/plan-list.log list_rc=0 TIMEFORMAT='%3R %3U %3S'
  go list "${tag_flags[@]}" -f '{{.Dir}}{{"\t"}}{{.ImportPath}}{{"\t"}}{{if .GoFiles}}{{index .GoFiles 0}}{{end}}' ./... 2>"${list_log}" \
    | while IFS=$'\t' read -r dir path file; do
      [ -n "${file}" ] || continue
      if [ "$(date +%s)" -ge "$1" ]; then
        [ -n "${late}" ] || gha_annotate warning "the plan deadline passed before %s, so it and every later package take the dearest package's time" "${path}" >&2
        late=1
        continue
      fi
      # Each of these four operations names a file of the measured tree in its
      # own diagnostics, so they are captured and replayed through gha_say; and a
      # backup or restore that failed leaves the tree edited, which is the one
      # thing this loop may not hand to the mutation run, so it stops the sizing
      # instead of taking the next package.
      if ! err=$(cp -p "${dir}/${file}" "${dir}/${file}.orig" 2>&1); then
        say_stderr "${err}"
        gha_annotate error 'the sizing run could not back up %s, so it stops before editing it' "${path}" >&2
        exit 1
      fi
      if ! err=$(printf '\nfunc gremlinsPlan%s%s() int { return %s }\n' "${RANDOM}" "${RANDOM}" "${RANDOM}" 2>&1 >>"${dir}/${file}"); then
        say_stderr "${err}"
        # Best-effort: the arm stops the sizing either way, and mv names the
        # file in its own diagnostic, so that one is replayed too.
        err=$(mv "${dir}/${file}.orig" "${dir}/${file}" 2>&1) || say_stderr "${err}"
        gha_annotate error 'the sizing run could not edit %s, so it stops with the file as it was' "${path}" >&2
        exit 1
      fi
      rc=0
      out=$({ time go test "${tag_flags[@]}" -count=1 -failfast "${path}" >/dev/null 2>&1; } 2>&1) || rc=$?
      if ! err=$(mv "${dir}/${file}.orig" "${dir}/${file}" 2>&1); then
        say_stderr "${err}"
        gha_annotate error 'the sizing run could not restore %s, so it stops rather than mutate an edited tree' "${path}" >&2
        exit 1
      fi
      [ "${rc}" -eq 0 ] || continue
      read -r real user sys <<<"${out}" || continue
      ms=$((10#${user/[.,]/} + 10#${sys/[.,]/}))
      real=$((10#${real/[.,]/}))
      [ "${real}" -le "${ms}" ] || ms="${real}"
      printf '%s\t%s\n' "${path}" "${ms}"
    done || list_rc=$?
  # A package go list refuses is named by its own path, and stdout here is the plan's TSV.
  gha_say_lines >&2 <"${list_log}"
  return "${list_rc}"
}

# Compiler output does not depend on GOGC and -toolexec never wraps the test
# binary, so no test sees a difference. It shortens every compile and link
# gremlins runs, which was about 15% of a large module's coverage pass.
emit_gogc_toolexec() {
  cat <<'EOF'
#!/bin/sh
case "${1##*/}" in compile | link | vet) GOGC=400 && export GOGC ;; esac
exec "$@"
EOF
}
emit_gogc_toolexec >/usr/local/bin/gogc-toolexec
chmod 0755 /usr/local/bin/gogc-toolexec
export GOFLAGS="${GOFLAGS:+${GOFLAGS} }-toolexec=/usr/local/bin/gogc-toolexec"

# limit_to_deadline sets `limit` to the `timeout -k 60 <seconds left>` prefix that
# bounds one phase by RUN_DEADLINE (epoch seconds; unset is no bound), and fails
# under 3 s left, where `timeout 0` would be no bound at all. The bound keeps the
# kill grace inside the deadline. No phase of a run is left unbounded, the probe's
# through probe_bound: one the job's own cap kills takes the step down before the
# error marker, the annotation and the cost record are written
# (.github/workflows/mutation-gremlins-repo.yaml, the run step's fail()).
limit_to_deadline() {
  limit=()
  local left
  rm -f "${PHASE_REC}" "${PHASE_REC}.expired"
  left=$(seconds_left)
  if [ -z "${left}" ]; then
    # Unbounded, and still recorded: deadline_rc reads the record, so a phase
    # that ran under no timer at all must leave one.
    limit=("${PHASE_RECORDER}" "${PHASE_REC}")
    return 0
  fi
  left=$((left - KILL_GRACE))
  [ "${left}" -ge 3 ] || return 1
  limit=(timeout -k "${KILL_GRACE}" "${left}" "${PHASE_RECORDER}" "${PHASE_REC}")
}

# deadline_go runs `go` with its arguments inside what is left of the deadline,
# passing its output through. 124 means the deadline stopped it (or that it was
# already past); deadline_rc owns which statuses that covers. The probe bounds its
# own `go test` phases through probe_bound, so no phase of a module outlives the
# deadline unclassified.
deadline_go() {
  local rc=0
  limit_to_deadline || return 124
  "${limit[@]}" go "$@" || rc=$?
  deadline_rc "${rc}"
}

# --- Concurrency probe -------------------------------------------------------
# probe_bound NAME sets `bound` to the lesser of PROBE_TIMEOUT and the seconds left
# before the deadline less the kill grace, and fails under 3 s left, where
# `timeout 0` is no bound at all. Every phase reads the clock again: plan_time_left
# sizes PROBE_TIMEOUT once, before the download, and a phase that waited for a
# sibling has less left than the one that computed it. BOUND_WAS names which of
# the two bounds this one is, and each phase keeps its own copy.
probe_bound() {
  local left
  bound="${PROBE_TIMEOUT}"
  BOUND_WAS=cap
  left=$(seconds_left)
  [ -n "${left}" ] || return 0
  left=$((left - KILL_GRACE))
  if [ "${left}" -lt 3 ]; then
    gha_annotate error 'the run deadline passed at the concurrency probe, phase %s' "$1"
    return 1
  fi
  if [ "${bound}" -gt "${left}" ]; then
    bound="${left}"
    BOUND_WAS=deadline
  fi
}

# mark_phase NAME records NAME as the module's phase for the run step's record of
# the shard. Called once a bound succeeded and immediately before the phase
# launches: a phase that never started is not the phase a module stopped in, and
# scripts/gremlins-shard.py PHASES is the set of names this writes.
mark_phase() {
  [ -z "${OUT:-}" ] || printf '%s\n' "$1" >"${OUT%.json}.phase"
}

# probe_phase REC DIR LOG CMD...: one probe phase, run in DIR with both its
# streams in LOG, bounded by the `bound` probe_bound chose and recording its own
# exit status in REC. The pair runs two at once, so every file a phase touches
# is named by its caller.
probe_phase() {
  local rec="$1" dir="$2" log="$3"
  shift 3
  rm -f "${rec}" "${rec}.expired"
  (cd "${dir}" && timeout -k "${KILL_GRACE}" "${bound}" "${PHASE_RECORDER}" "${rec}" "$@") \
    >"${log}" 2>&1
}

# probe_expired REC WAS STATUS succeeds when the phase REC belongs to was killed
# by a bound WAS says the deadline set, which ends the module: a timer that fired
# under the phase's own PROBE_TIMEOUT leaves it running on a warning instead.
probe_expired() {
  phase_fired "$1" "$3" && [ "$2" = deadline ]
}

# probe_soft_capped REC WAS STATUS succeeds when the phase was killed by its own
# PROBE_TIMEOUT, so the probe is unverified: a suite too slow to probe is also one
# whose mutation run needs every worker it can get.
probe_soft_capped() {
  phase_fired "$1" "$3" && [ "$2" = cap ]
}

# probe_recorded REC STATUS ends the module when neither of REC's records covers
# it: the phase's absent status then looks exactly like the success the remaining
# arms read it as.
probe_recorded() {
  phase_lost "$1" "$2" || return 0
  gha_annotate error 'nothing recorded how the probe phase of %s ended, so this module is unmeasured' "${MODULE_REL}"
  return "${INFRA_RC}"
}

# probe_failed REC STATUS succeeds when the phase failed on its own: it recorded
# a status of its own choosing and that status is not success.
probe_failed() {
  [ -s "$1" ] && [ "$2" -ne 0 ]
}

# fresh_tree DEST empties DEST and copies the pinned seed into it, so the phase
# that runs there starts from the commit's own state and not a sibling's leftovers.
fresh_tree() {
  rm -rf "$1" && mkdir -p "$1" && copy_tree "$1"
}

# Each gremlins worker gets its own COPY of the module tree, but an absolute
# path does not move with the copy and every worker shares this container's
# /tmp. A test bound to a fixed global path therefore collides with a sibling
# worker running a copy of that same test, and the damage is not a lost mutant
# but a FALSE one: measured on docker-rsync-scheduler, whose three tests create
# health.DefaultPath = /tmp/.healthy, one worker's cleanup deleted the marker
# another was polling for. All three of its live mutants are provably
# equivalent, yet each of three attempts named a DIFFERENT single survivor and
# called the other two KILLED — six of nine verdicts false, and its 100.0%
# weeks (2026-07-20, 07-27, 08-10) were measurement failures, because
# equivalent mutants cannot all be killed.
#
# The condition is DETECTABLE, so it is detected instead of listed: run the
# suite alone, then run two copies at once, and if it only fails the second way
# this suite cannot share a filesystem with itself and gets --workers 1. Why not
# a per-repo opt-out list — the obvious shape: a list keyed on "this repo's
# tests currently bind /tmp/.healthy" keeps halving throughput long after the
# test is fixed and silently misses the next repo that grows the same habit
# (this repo has been bitten by exactly that kind of carve-out before). The
# probe graduates itself: fix the test, and the next run goes back to full
# workers with no edit here. It also catches what grepping the repo cannot —
# the offending path is a const in a DEPENDENCY (cplieger/health), not a
# literal in the repo under test.
#
# Detection is one-sided. A narrow race can pass the probe and still fake a
# verdict, which is why gremlins-aggregate.py separately flags attempts that
# disagree about which mutants survived. Cost is one extra suite run against a
# mutation run that executes the suite once per mutant.
choose_workers() {
  workers="${WORKERS_MAX}"
  export GOMEMLIMIT="${GOMEM_MAX_MB}MiB"
  suite_secs=
  mutants=
  if [ -n "${GREMLINS_WORKERS:-}" ]; then
    # The plan sized this shard at the count its own probe left; a probe
    # here that failed would run the shard at 1 worker, ~4x its projection.
    workers="${GREMLINS_WORKERS}"
    gha_say 'workers=%s (set by the shard plan, so no concurrency probe)' "${workers}"
    return 0
  fi
  [ "${WORKERS_MAX}" -gt 1 ] || return 0

  # gremlins downloads modules itself; doing it here first keeps the probe from
  # timing out on a cold module cache. Its lines are the measured repository's,
  # so they replay through gha_say rather than reaching the step log raw.
  probe_bound download || return 124
  mark_phase 'probe download'
  dl_rc=0
  probe_phase /tmp/probe-download.rec . /tmp/probe-download.log go mod download || dl_rc=$?
  was_dl="${BOUND_WAS}"
  gha_say_lines </tmp/probe-download.log
  probe_recorded /tmp/probe-download.rec "${dl_rc}" || return $?
  if probe_expired /tmp/probe-download.rec "${was_dl}" "${dl_rc}"; then
    gha_annotate error 'the run deadline passed during the probe download, so no mutant ran'
    return 124
  fi
  if probe_soft_capped /tmp/probe-download.rec "${was_dl}" "${dl_rc}"; then
    gha_annotate warning 'the probe download did not finish in %ss, so gremlins downloads what is left of it' "${bound}"
  elif [ "${dl_rc}" -ne 0 ]; then
    gha_annotate warning 'go mod download failed before the concurrency probe; letting gremlins report it'
  fi

  # Probe in COPIES of the module tree, the way gremlins runs workers, for three
  # reasons. First, the probe must not leave debris in the tree gremlins is
  # about to mutate: a test that writes inside its own package directory would
  # otherwise dirty /work/<module> before the run, and gremlins copies that tree
  # to every worker. Second, two runs in ONE tree can collide over an in-tree
  # path that would never collide under gremlins, where each worker has its own
  # copy. Third, a phase that finds a sibling phase's leftovers in its copy fails
  # on them and the probe reads that as interference, so every phase gets a
  # PRISTINE copy and gives it up afterwards. What the copies deliberately keep
  # sharing is /tmp, because that is the actual hazard.
  #
  # Each copy takes the whole seed, not the module directory, and the run is at
  # MODULE_REL inside it: a `replace` leaving the module's own directory (a
  # generator built against its live parent) resolves in the copy exactly as it
  # does in place.
  tree_solo=/tmp/probe-tree-solo
  tree_a=/tmp/probe-tree-a
  tree_b=/tmp/probe-tree-b
  tree_dry=/tmp/probe-tree-dry

  probe_bound suite || return 124
  mark_phase 'probe suite'
  fresh_tree "${tree_solo}"
  suite_start=$(date +%s)
  solo_rc=0
  probe_phase /tmp/probe-solo.rec "${tree_solo}/${MODULE_REL}" /tmp/probe-solo.log \
    go test "${tag_flags[@]}" -count=1 ./... || solo_rc=$?
  was_solo="${BOUND_WAS}"
  rm -rf "${tree_solo}"
  probe_recorded /tmp/probe-solo.rec "${solo_rc}" || return $?
  if probe_expired /tmp/probe-solo.rec "${was_solo}" "${solo_rc}"; then
    gha_annotate error 'the run deadline passed during the probe suite, so no mutant ran'
    return 124
  fi
  if [ "${solo_rc}" -eq 0 ]; then
    suite_secs=$(($(date +%s) - suite_start))
    # Stagger the second run by a second. This is what makes the probe work:
    # the failure mode is one process's CLEANUP landing inside another's poll or
    # read, and two suites started together stay in near-lockstep, so their
    # write/read/cleanup phases align instead of interleaving. Measured on two
    # fixtures modelled on docker-rsync-scheduler (three tests creating,
    # polling and removing a fixed /tmp marker): simultaneous starts detected
    # the collision in 1 and 2 of 5 runs, a 1-second offset in 5 of 5 for both.
    # Under gremlins the same rare window gets hit anyway, because it runs the
    # suite once per mutant — hundreds of times, from workers that are never in
    # step. The probe only gets one shot, so it has to buy its sensitivity.
    probe_bound pair || return 124
    mark_phase 'probe pair'
    fresh_tree "${tree_a}"
    fresh_tree "${tree_b}"
    was_a="${BOUND_WAS}"
    probe_phase /tmp/probe-a.rec "${tree_a}/${MODULE_REL}" /tmp/probe-a.log \
      go test "${tag_flags[@]}" -count=1 ./... &
    pa=$!
    sleep 1
    # The second half starts a second later, so it takes its own bound: the one
    # computed before the stagger would outlive the deadline by that second.
    probe_bound pair || return 124
    was_b="${BOUND_WAS}"
    probe_phase /tmp/probe-b.rec "${tree_b}/${MODULE_REL}" /tmp/probe-b.log \
      go test "${tag_flags[@]}" -count=1 ./... &
    pb=$!
    ra=0
    wait "${pa}" || ra=$?
    rb=0
    wait "${pb}" || rb=$?
    rm -rf "${tree_a}" "${tree_b}"
    probe_recorded /tmp/probe-a.rec "${ra}" || return $?
    probe_recorded /tmp/probe-b.rec "${rb}" || return $?

    if probe_expired /tmp/probe-a.rec "${was_a}" "${ra}" || probe_expired /tmp/probe-b.rec "${was_b}" "${rb}"; then
      gha_annotate error 'the run deadline passed during the concurrency probe, so no mutant ran'
      return 124
    elif probe_failed /tmp/probe-a.rec "${ra}" || probe_failed /tmp/probe-b.rec "${rb}"; then
      # A half that failed on its own measured the pair failing, and a sibling
      # the bound killed measured nothing: the demonstrated failure is what the
      # probe has, so an inconclusive half no longer buries it under a timeout.
      workers=1
      export GOMEMLIMIT="${GOMEM_SOLO_MB}MiB"
      gha_annotate warning 'suite passes in one tree copy but fails when two copies run at once (exit %s/%s)' "${ra}" "${rb}"
      echo "::warning::forcing --workers 1: two copies of this suite interfere, so a mutant's verdict here would be its neighbour's doing"
      grep -hE "FAIL|panic:" /tmp/probe-a.log /tmp/probe-b.log | head -20 | gha_say_lines || true
    elif probe_soft_capped /tmp/probe-a.rec "${was_a}" "${ra}" || probe_soft_capped /tmp/probe-b.rec "${was_b}" "${rb}"; then
      # Unverified beats throttled: a suite too slow to probe is also a suite
      # whose mutation run needs every worker it can get.
      gha_annotate warning 'concurrency probe timed out (>%ss), so %s workers are kept unverified' "${bound}" "${WORKERS_MAX}"
    else
      echo "concurrency probe passed; keeping ${WORKERS_MAX} workers"
    fi
  else
    # Not the probe's business to diagnose a red suite — gremlins fails its own
    # coverage pass next and reports it as the error it is.
    gha_annotate warning 'suite does not pass on its own; skipping the concurrency probe, keeping %s workers' "${WORKERS_MAX}"
  fi

  # --integration alone changes only which tests a mutant runs, and the coverage
  # selection resolved at COVER_PKG is what credits the rest. The dry run counts
  # the mutants that pair would execute.
  if [ -n "${suite_secs}" ]; then
    probe_bound dry-run || return 124
    mark_phase 'probe dry-run'
    fresh_tree "${tree_dry}"
    dry_rc=0
    probe_phase /tmp/probe-dry.rec "${tree_dry}/${MODULE_REL}" /tmp/gremlins-dry.log \
      gremlins unleash --dry-run "${unleash_flags[@]}" --output /tmp/gremlins-dry.json . || dry_rc=$?
    was_dry="${BOUND_WAS}"
    rm -rf "${tree_dry}"
    probe_recorded /tmp/probe-dry.rec "${dry_rc}" || return $?
    if probe_expired /tmp/probe-dry.rec "${was_dry}" "${dry_rc}"; then
      gha_annotate error 'the run deadline passed during the probe dry run, so no mutant ran'
      return 124
    fi
    if [ "${dry_rc}" -eq 0 ]; then
      mutants=$(grep --only-matching '"status":"RUNNABLE"' /tmp/gremlins-dry.json | wc --lines) || mutants=
    else
      gha_annotate warning 'gremlins --dry-run failed (exit %s), so the run keeps per-package mode' \
        "${dry_rc}"
      tail --lines=5 /tmp/gremlins-dry.log | gha_say_lines
    fi
  fi
  # Each phase above classified its own expiry from the timer that fired
  # (probe_expired); this reads the clock once more, for a probe whose phases all
  # fitted but which spent the deadline between them, on its copies among others.
  limit_to_deadline || {
    gha_annotate error 'the run deadline passed inside the concurrency probe'
    return 124
  }
}

# In plan mode the three probe phases share the time left before PLAN_DEADLINE.
# Under 3 s left would give each `timeout 0`, which is no limit at all.
plan_time_left() {
  [ -n "${PLAN_DIR:-}" ] || return 0
  local left=$((PLAN_DEADLINE - $(date +%s)))
  if [ "${left}" -lt 3 ]; then
    gha_annotate error 'the plan deadline passed before the concurrency probe, so this module sized nothing'
    exit 124
  fi
  [ "${PROBE_TIMEOUT}" -le $((left / 3)) ] || PROBE_TIMEOUT=$((left / 3))
}
plan_time_left
choose_workers

mode=$(select_mode "${suite_secs}" "${mutants}" "${workers}")

if [ -n "${PLAN_DIR:-}" ]; then
  printf 'workers=%s\nmode=%s\nsuite_secs=%s\nmutants=%s\nsetup_secs=%s\n' \
    "${workers}" "${mode}" "${suite_secs}" "${mutants}" "${SECONDS}" >"${PLAN_DIR}/plan.env"
  if [ "${mode}" = per-package ]; then
    if ! limit_to_deadline; then
      gha_annotate error 'the plan deadline passed before the per-package gremlins dry run'
      exit 124
    fi
    # The same coverage selection as the mutation run's, or this dry run prices a
    # different mutant set: a library only an importing package exercises is
    # RUNNABLE under the run's selection and NOT COVERED without it.
    dry_rc=0
    "${limit[@]}" gremlins unleash --dry-run "${unleash_flags[@]}" \
      --output "${PLAN_DIR}/dry-run.json" . >/tmp/gremlins-plan-dry.log 2>&1 || dry_rc=$?
    if [ "${dry_rc}" -ne 0 ]; then
      tail --lines=20 /tmp/gremlins-plan-dry.log | gha_say_lines
      plan_rc=0
      deadline_rc "${dry_rc}" || plan_rc=$?
      if [ "${plan_rc}" -eq 124 ]; then
        gha_annotate error 'the plan deadline stopped the per-package gremlins dry run'
        exit 124
      fi
      if [ "${plan_rc}" -eq "${INFRA_RC}" ]; then
        gha_annotate error 'nothing recorded how the per-package gremlins dry run ended, so this module sized nothing'
        exit "${INFRA_RC}"
      fi
      gha_annotate error 'the per-package gremlins dry run failed (exit %s)' "${dry_rc}"
      exit "${plan_rc}"
    fi
    plan_tree=/tmp/plan-tree
    fresh_tree "${plan_tree}"
    (cd "${plan_tree}/${MODULE_REL}" && time_package_mutants "${DEADLINE}") >"${PLAN_DIR}/mutant-ms.tsv"
  elif [ -s /tmp/gremlins-dry.json ]; then
    # The --coverpkg dry run lists the mutants an integration run executes, which its cost history is keyed by.
    cp /tmp/gremlins-dry.json "${PLAN_DIR}/dry-run.json"
  fi
  # gremlins-shard.py size_module trusts the files above only after this line.
  printf 'sized=1\n' >>"${PLAN_DIR}/plan.env"
  exit 0
fi

mode_flags=()
# Per-package only: MUTANT_TIMEOUT_MIN owns why integration passes no floor.
timeout_flags=(--timeout-min "${MUTANT_TIMEOUT_MIN}")
timeout_min="${MUTANT_TIMEOUT_MIN}"
# The floor half of the word write_manifest publishes: the same suite scores
# differently once a mutant's budget moves, so the tracker rebases on it.
timeout_policy_base="min${MUTANT_TIMEOUT_MIN%s}"
if [ "${mode}" = integration ]; then
  mode_flags=(--integration)
  timeout_flags=()
  timeout_min=none
  timeout_policy_base=suite
fi

# stamp_lines FILE copies stdin to FILE behind each line's arrival time, which
# scripts/gremlins-shard.py costs prices each file from, and replays it through
# gha_say: a mutant's position carries the measured repository's own file path.
# FILE keeps the raw line the parser reads.
stamp_lines() {
  local line
  {
    while IFS= read -r line || [ -n "${line}" ]; do
      gha_say '%s' "${line}"
      printf '%s\t%s\n' "${EPOCHREALTIME/,/.}" "${line}" >&3
    done
  } 3>>"$1"
}

COVER_DIR="${SCRATCH}/cover"
# The mutants a run undertakes to judge, beside the reports: this directory is
# the measured phases' to write, so the ledger seals the document's digest.
INVENTORY="${OUT:+${OUT%/*}/gremlins-inventory.json}"

# elapsed_since START prints the Go duration since START (an EPOCHREALTIME
# reading), never zero: gremlins refuses a --coverage-elapsed that is not
# positive.
elapsed_since() {
  awk -v start="$1" -v now="${EPOCHREALTIME/,/.}" \
    'BEGIN { d = now - start; if (d < 0.001) { d = 0.001 }; printf "%.3fs\n", d }'
}

# partition_passes BLOCKS LOG FALLBACK prints "<profile>\t<test time>" per package
# owning a covered block of BLOCKS, cover_state's parsed output, so no row the
# state check rejected reaches a per-package profile; each package's own profile
# is written beside it in BLOCKS' own mode. A pass's time is the seconds `go test`
# reported for that package in LOG, else FALLBACK, never under the millisecond
# gremlins refuses. An uncovered package owns no pass, and gremlins-merge.py folds
# the NOT COVERED it then carries. A Go filename may hold spaces, so the last two
# fields are the counts and the rest one block id, whose last /-segment is the file.
partition_passes() {
  awk -v dir="${COVER_DIR}" -v fallback="$3" '
    FNR == NR {
      if ($1 == "ok" && NF >= 3) { s = $3; sub(/s$/, "", s); secs[$2] = s }
      next
    }
    FNR == 1 {
      mode = $0
      next
    }
    $NF + 0 > 0 {
      id = $0
      sub(/[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+[[:space:]]*$/, "", id)
      pkg = id
      sub(/\/[^/]*$/, "", pkg)
      if (!(pkg in seen)) { seen[pkg] = ++n; order[n] = pkg }
      lines[pkg] = lines[pkg] $0 "\n"
    }
    END {
      for (i = 1; i <= n; i++) {
        pkg = order[i]
        out = dir "/" i ".profile"
        printf "%s\n%s", mode, lines[pkg] >out
        close(out)
        s = (pkg in secs) ? secs[pkg] : fallback
        if (s + 0 < 0.001) { s = "0.001" }
        printf "%s\t%ss\n", out, s
      }
    }
  ' "$2" "$1"
}

# cover_state PROFILE BLOCKS prints `missing`, `unparsable`, `uncovered` (every
# count 0, which a module with no test at all gets) or `covered`, writing
# PROFILE's merged blocks to BLOCKS for the last two. The grammar and the
# whole-profile failure are golang.org/x/tools/cover's parseLine and
# ParseProfiles: one bad row, a negative value or a NumStmt that changed over a
# repeated block fails the profile, so a score follows only from bytes gremlins
# itself reads. Calling that reader here would add a network-fetched dependency
# to the measured module's graph and a new write target for the measured code.
cover_state() {
  [ -s "$1" ] || {
    printf 'missing\n'
    return 0
  }
  awk -v blocks="$2" '
    NR == 1 {
      if ($0 !~ /^mode: [^[:space:]]+$/) { bad = 1; exit }
      mode = $0
      next
    }
    {
      if ($0 !~ /^.+:[0-9]+\.[0-9]+,[0-9]+\.[0-9]+ [0-9]+ [0-9]+$/) { bad = 1; exit }
      id = $0
      sub(/[[:space:]]+[^[:space:]]+[[:space:]]+[^[:space:]]+$/, "", id)
      if (id in stmt) {
        if (stmt[id] != $(NF - 1)) { bad = 1; exit }
        if (mode == "mode: set") {
          if (count[id] + $NF > 0) { count[id] = 1 }
        } else {
          count[id] += $NF
        }
        next
      }
      stmt[id] = $(NF - 1)
      count[id] = $NF
      order[++n] = id
    }
    END {
      if (bad || mode == "") {
        print "unparsable"
        exit
      }
      printf "%s\n", mode >blocks
      for (i = 1; i <= n; i++) {
        printf "%s %s %s\n", order[i], stmt[order[i]], count[order[i]] >blocks
        if (count[order[i]] + 0 > 0) { covered++ }
      }
      close(blocks)
      if (covered > 0) { print "covered" } else { print "uncovered" }
    }
  ' "$1"
}

# worker_layout SRC DEST reproduces the tree the PINNED worker is given, not only
# the entries it keeps: v0.7.0 copies each directory and regular file of SRC on
# its own (internal/engine/workdir/workdir.go:130-173), so --hard-dereference and
# -m are what those separate copies do to hard links and modification times, and
# `find` chooses the entries because tar handed a directory walks back into the
# links it must drop.
worker_layout() {
  local rc=0 log=/tmp/worker-layout.log
  : >"${log}"
  (cd "$1" && find . -mindepth 1 \( -type d -o -type f \) -print0 2>>"${log}" \
    | tar --no-recursion --null -T - --hard-dereference -cf - 2>>"${log}") \
    | tar -xf - -m -C "$2" 2>>"${log}" || rc=$?
  gha_say_lines <"${log}"
  return "${rc}"
}

# worker_baseline refuses this module when its unmutated suite fails the way the
# pinned worker runs it: a worker's exit 1 maps to KILLED
# (internal/engine/executor.go:300-308 at v0.7.0), so every verdict would be its
# own copy failing. The control runs on the frozen seed's module root, from the
# worker's own parent with the executor's GOTMPDIR, twice in the ONE directory
# the dealer caches. Detected, never enumerated: a repository that drops the
# layout graduates itself at its next run, which no opt-out list does.
worker_baseline() {
  local root="${SCRATCH}/worker" dir log=/tmp/worker-baseline.log rc=0 n=1
  mark_phase 'worker baseline'
  rm -rf "${root}"
  mkdir -p "${root}"
  if ! dir=$(mktemp -d "${root}/wd-XXXXXX"); then
    gha_annotate error 'the worker-layout baseline of module %s has no directory of its own, so it is unmeasured' \
      "${MODULE_REL}"
    return "${INFRA_RC}"
  fi
  for n in 1 2; do
    if ! worker_layout "${SEED_ROOT}/${MODULE_REL}" "${dir}"; then
      gha_annotate error 'the pinned seed of module %s cannot be copied into the layout a gremlins worker gets, so it is unmeasured' \
        "${MODULE_REL}"
      rm -rf "${root}"
      return 1
    fi
    rc=0
    (cd "${dir}" && export GOTMPDIR="${root}" \
      && deadline_go test "${tag_flags[@]}" -count=1 -failfast ./...) >"${log}" 2>&1 || rc=$?
    [ "${rc}" -eq 0 ] || break
  done
  rm -rf "${root}"
  if [ "${rc}" -eq 124 ]; then
    gha_annotate error 'the run deadline passed during the worker-layout baseline, so no mutant ran'
    return 124
  fi
  if [ "${rc}" -eq "${INFRA_RC}" ]; then
    gha_annotate error 'nothing recorded how the worker-layout baseline of module %s ended, so it is unmeasured' \
      "${MODULE_REL}"
    return "${INFRA_RC}"
  fi
  if [ "${rc}" -ne 0 ]; then
    tail --lines=20 "${log}" | gha_say_lines
    gha_annotate error 'the unmutated suite of module %s passes in place and fails in verdict %s of the layout a gremlins worker gets (exit %s), so its mutants would be reported killed by that copy: refused' \
      "${MODULE_REL}" "${n}" "${rc}"
    return 1
  fi
}

# cover_passes FILE writes "<profile>\t<test time>" per mutation pass to FILE, and
# returns 124 at RUN_DEADLINE like unleash_mutants. gremlins bounds every mutant of
# a pass at that pass's time x the coefficient, so a pass per package times a mutant
# by its own package (https://github.com/go-gremlins/gremlins/issues/261, open at
# v0.8.0); --integration makes that one pass over the module. Either way ONE
# `go test ./...` collects it, which is what credits a package whose tests live
# elsewhere, and `-p 1` keeps it sequential: two packages tested at once each
# measure the other's load.
cover_passes() {
  local start secs rc profile log state blocks
  local serial=(-p 1)
  rm -rf "${COVER_DIR}"
  mkdir -p "${COVER_DIR}"
  : >"$1"
  # Which phase a module was in when it stopped, for the run step's record of
  # the shard: a module killed at the deadline says nothing itself.
  mark_phase coverage
  # gremlins downloaded the modules before timing its own coverage pass, for the
  # reason every mutant inherits: a download inside a timed run bounds them all.
  rc=0
  deadline_go mod download >"${COVER_DIR}/download.log" 2>&1 || rc=$?
  gha_say_lines <"${COVER_DIR}/download.log"
  if [ "${rc}" -eq 124 ]; then
    gha_annotate error 'the run deadline passed during go mod download, so no mutant ran'
    return 124
  fi
  if [ "${rc}" -ne 0 ]; then
    gha_annotate warning 'go mod download failed before the coverage pass, so go test is left to report it'
  fi
  profile="${COVER_DIR}/all.profile"
  log="${COVER_DIR}/all.log"
  # An integration pass is timed as one whole-suite run, the way its mutants run
  # it, so it keeps go test's own parallelism.
  [ "${mode}" != integration ] || serial=()
  start="${EPOCHREALTIME/,/.}"
  rc=0
  deadline_go test "${tag_flags[@]}" "${serial[@]}" -count=1 -cover -coverpkg "${COVER_PKG}" \
    -coverprofile="${profile}" ./... >"${log}" 2>&1 || rc=$?
  if [ "${rc}" -eq 124 ]; then
    gha_annotate error 'the run deadline passed during the coverage run, so no mutant ran'
    return 124
  fi
  if [ "${rc}" -ne 0 ]; then
    gha_annotate error 'the test suite does not pass, so its mutants cannot be measured'
    tail --lines=20 "${log}" | gha_say_lines
    return 1
  fi
  secs=$(elapsed_since "${start}")
  blocks="${COVER_DIR}/parsed.profile"
  state=$(cover_state "${profile}" "${blocks}")
  case "${state}" in
    missing)
      gha_annotate error 'the coverage run exited 0 and wrote no profile, so this module is unmeasured rather than uncovered'
      return 1
      ;;
    unparsable)
      gha_annotate error 'the coverage profile cannot be read as one, so this module is unmeasured rather than uncovered'
      return 1
      ;;
    uncovered)
      # A measured zero: each mutant comes back NOT COVERED against the profile
      # go wrote, in one pass, no covered package owning one of its own.
      gha_annotate notice 'the coverage profile counts no covered block, so every mutant of this module is NOT COVERED'
      ;;
  esac
  # Which bytes the score came from is the host's to know (invariant R8).
  ledger cover "${state}" "$(head -n 1 "${blocks}" | sed 's/^mode: //')"
  if [ "${mode}" = integration ] || [ "${state}" = uncovered ]; then
    printf '%s\t%s\n' "${profile}" "${secs}" >>"$1"
    return 0
  fi
  partition_passes "${blocks}" "${log}" "${secs%s}" >>"$1"
  if [ ! -s "$1" ]; then
    # The profile counts a covered block and the partition found no pass in it:
    # the two readings of the same bytes disagree, so neither is a measurement.
    gha_annotate error 'the coverage profile counts a covered block no mutation pass could be partitioned from, so this module is unmeasured'
    return 1
  fi
}

# pass_report N prints the name of pass N's result document, the only name
# gremlins-merge.py accepts in a manifest (its REPORT_NAME).
pass_report() {
  local doc="${OUT%.json}-pass-$1.json"
  printf '%s\n' "${doc##*/}"
}

# write_manifest records every pass of this module and what became of each, as the
# document gremlins-merge.py merges it by. The ids are the whole pass list and are
# written before the first pass runs, so the merge compares what ran against what
# this run undertook to run: `pending` is a pass that has not run, `report` one
# whose document is on disk and `unknown` one that exited 0 without a document.
# A lost report therefore cannot read as a pass that found nothing.
write_manifest() {
  local n entries='' sep=''
  for ((n = 1; n <= ${#passes[@]}; n++)); do
    entries+="${sep}{\"id\":\"pass ${n}\",\"report\":\"$(pass_report "${n}")\",\"outcome\":\"${outcomes[n]}\"}"
    sep=,
  done
  printf '{"module":"%s","mode":"%s","timeout_policy":"%s","passes":[%s]}\n' \
    "${MODULE_REL}" "${mode}" "${POLICY}" \
    "${entries}" >"${OUT%/*}/manifest.json"
}

# pass_outcome DOC prints `report` when DOC is a non-empty regular file and
# `unknown` otherwise. gremlins v0.8.0 writes no document for a pass with no
# mutant, and its only other sign of one is a log line on the stream the measured
# suite shares, so a pass without a document is unmeasured, never zero.
pass_outcome() {
  if [ -f "$1" ] && [ ! -L "$1" ] && [ -s "$1" ]; then
    printf 'report\n'
  else
    printf 'unknown\n'
  fi
}

# ledger KEY VALUE...: one tab-separated supervisor row on fd 2, which
# gremlins-container.sh captures into a host file outside every mount. A row is
# written once per pass ordinal, which is what gremlins-merge.py reads as that
# pass's one terminal outcome. The measured phases' streams are redirected away
# from fd 2, so none reaches these rows through an inherited descriptor; the
# manifest and the times file live in the results directory the container can
# write, so merge holds both to them.
ledger() {
  local id="$1" IFS=$'\t'
  [ "$1" != pass ] || id="pass $2"
  if [[ "|${LEDGER_ROWS-}|" == *"|${id}|"* ]]; then
    gha_annotate error 'the supervisor ledger already records %s, so this run writes it no second time' "${id}"
    return 1
  fi
  LEDGER_ROWS="${LEDGER_ROWS-}|${id}"
  printf '#%s\n' "$*" >&2
}

# sha256_of FILE prints the digest a ledger row seals FILE's bytes with.
sha256_of() {
  local out
  out=$(sha256sum -- "$1") || return 1
  printf '%s\n' "${out%% *}"
}

# register_inventory seals the mutants this run undertakes to judge on the
# supervisor channel, analysed once over the first pass's profile: every pass
# reports every mutant of the module, and v0.7.0 drops one whose Apply failed
# without reporting it (internal/engine/executor.go:193-196), which is then a
# lost verdict rather than a module with less work. A dry run runs no test.
register_inventory() {
  local rc=0 profile secs
  mark_phase inventory
  if ! limit_to_deadline; then
    gha_annotate error 'the run deadline passed before the mutant inventory, so no mutant ran'
    return 124
  fi
  IFS=$'\t' read -r profile secs <<<"${passes[0]}"
  "${limit[@]}" gremlins unleash --dry-run "${unleash_flags[@]}" \
    --coverage-profile "${profile}" --coverage-elapsed "${secs}" \
    "${mode_flags[@]}" --output "${INVENTORY}" . >"${SCRATCH}/inventory.log" 2>&1 || rc=$?
  gha_say_lines <"${SCRATCH}/inventory.log"
  if [ "${rc}" -ne 0 ] || [ ! -s "${INVENTORY}" ]; then
    gha_annotate error 'the mutant inventory of module %s was not analysed (exit %s), so its passes answer to nothing' \
      "${MODULE_REL}" "${rc}"
    return 1
  fi
  ledger inventory "$(sha256_of "${INVENTORY}")"
}

# witness_shim GO prints the `go` test_witness installs ahead of GO.
witness_shim() {
  cat <<'EOF'
#!/bin/sh
[ "$1" != test ] || printf '#test\t%s\n' "$*" >&9 2>/dev/null || :
EOF
  printf 'exec %s "$@"\n' "$1"
}

# test_witness records every `go test` the mutation phases launch on the
# supervisor channel: v0.7.0 reports a mutant whose test process never started as
# LIVED (internal/engine/executor.go:263-266,300-308), which its own document
# cannot distinguish from a survivor. fd 9 survives their redirections of 1 and 2.
test_witness() {
  local real
  real=$(command -v go) || return 1
  mkdir -p "${SCRATCH}/witness"
  witness_shim "${real}" >"${SCRATCH}/witness/go"
  chmod +x "${SCRATCH}/witness/go"
  PATH="${SCRATCH}/witness:${PATH}"
  exec 9>&2
}

# unleash_mutants runs each pass of `passes` in turn, writing one result document
# per pass beside OUT and recording them all in OUT.times, whose #start and #end
# rows bound each pass: scripts/gremlins-shard.py costs charges a pass from its
# first mutant line, so the analysis it opens with is setup. By RUN_DEADLINE it
# stops before or inside a pass and returns 124, the mutants finished so far
# still on record.
unleash_mutants() {
  local n profile secs doc rc prc outcome
  # Every pass is on record as `pending` before the first one runs.
  outcomes=()
  for ((n = 1; n <= ${#passes[@]}; n++)); do outcomes[n]=pending; done
  write_manifest
  ledger passes "${#passes[@]}"
  # The pool, the launch and the budget a measure is priced under: the times
  # file lives where a measured phase can write.
  ledger workers "${workers}"
  ledger launch "$((EPOCHSECONDS - SECONDS))"
  ledger policy "${POLICY}"
  for n in "${!passes[@]}"; do
    if ! limit_to_deadline; then
      gha_annotate error 'the run deadline passed before the mutation pass, so the passes left are on record as pending'
      return 124
    fi
    if [ "${n}" -eq 0 ]; then
      mark_phase mutating
      # The count the manifest's pass list and the ledger are both held to.
      printf '#passes\t%s\n' "${#passes[@]}" >"${OUT}.times"
    fi
    # Each pass re-analyses the whole module and reports every mutant outside its
    # profile: a start row per pass is where gremlins-shard.py costs restarts
    # charging, so the gap between two passes is charged to neither
    # (mutation_cost.attribute). The end row gives a pass that reported no mutant
    # at all a duration, which is analysis like any other setup.
    printf '#start\t%s\n' "${EPOCHREALTIME/,/.}" >>"${OUT}.times"
    IFS=$'\t' read -r profile secs <<<"${passes[n]}"
    doc="${OUT%.json}-pass-$((n + 1)).json"
    rc=0
    "${limit[@]}" gremlins unleash --workers "${workers}" --timeout-coefficient "${coefficient}" \
      "${timeout_flags[@]}" "${unleash_flags[@]}" \
      --coverage-profile "${profile}" --coverage-elapsed "${secs}" \
      "${mode_flags[@]}" --output "${doc}" . 2>&1 | stamp_lines "${OUT}.times" || rc=$?
    printf '#end\t%s\n' "${EPOCHREALTIME/,/.}" >>"${OUT}.times"
    if [ "${rc}" -ne 0 ]; then
      # A pass gremlins did not finish leaves its own id pending, and a kill at
      # the deadline is the deadline's, while any other kill is the process's.
      prc=0
      deadline_rc "${rc}" || prc=$?
      if [ "${prc}" -eq 124 ]; then
        gha_annotate error 'the run deadline stopped mutation pass %s, with the mutants it finished on record' "$((n + 1))"
      elif [ "${prc}" -eq "${INFRA_RC}" ]; then
        gha_annotate error 'nothing recorded how mutation pass %s ended, so this module is unmeasured rather than stopped' "$((n + 1))"
      fi
      return "${prc}"
    fi
    outcome=$(pass_outcome "${doc}")
    outcomes[n + 1]="${outcome}"
    write_manifest
    if [ "${outcome}" = report ]; then
      ledger pass "$((n + 1))" "${outcome}" "$(sha256_of "${doc}")"
    else
      ledger pass "$((n + 1))" "${outcome}"
    fi
    if [ "${outcome}" = unknown ]; then
      gha_annotate error 'mutation pass %s of module %s exited 0 with no report, so it is unmeasured rather than empty' \
        "$((n + 1))" "${MODULE_REL}"
      return 1
    fi
  done
}

coefficient=$(timeout_coefficient "${workers}")
# What a mutant's timeout was: the floor it could not go under and the coefficient
# over its pass's measured time. The manifest and the cost record both publish it,
# and gremlins-aggregate.py rebases the tracker's trend when it changes.
POLICY="${timeout_policy_base}-coef${coefficient}"
# The module's own path and its resolved selection are data (the clone is the
# measured repository's), so the run's own summary goes through gha_say.
gha_say 'workers=%s timeout-coefficient=%s timeout-min=%s policy=%s tags=%s coverpkg=%s GOMEMLIMIT=%s GOFLAGS=%s module=%s' \
  "${workers}" "${coefficient}" "${timeout_min}" "${POLICY}" "${BUILD_TAGS:-none}" "${COVER_PKG}" \
  "${GOMEMLIMIT}" "${GOFLAGS}" "$(pwd)"
cover_passes "${COVER_DIR}/passes.tsv"
# The inventory the run executes is read before any later phase runs: the baseline
# below runs the suite, and a helper it leaves behind must not be able to change
# which passes, profiles and times the mutation run then takes.
mapfile -t passes <"${COVER_DIR}/passes.tsv"
# After cover_passes: the suite passing in place is half of what worker_baseline
# refuses on, and cover_passes is where that half is measured.
worker_baseline
printf 'mode=%s passes=%s\n' "${mode}" "${#passes[@]}"
# After worker_baseline, whose own `go test` is no mutant's: the inventory every
# pass answers to, and the witness counting the processes its verdicts rest on.
register_inventory
test_witness
unleash_mutants
