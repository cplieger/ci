# shellcheck shell=bash

# The one container handle and cleanup path of the gremlins lane: `docker run`
# without a terminal leaves its container to the daemon when its client is
# killed, so every launch owns a cidfile, reaps what the launch before it left
# behind, and hands back CID_UNREAPED when termination cannot be established.
# Sourced after gha-log.sh, never run. The sourcer sets CID_DIR (a host
# directory inside no mount a container receives), CID_UNREAPED, and CID_BOUND
# (the array that runs one bounded command) before each launch.

# One `docker kill` or `docker ps` of a container a launch here started.
CID_KILL_TIMEOUT=30

# cid_path NAME prints NAME's cidfile, which outlives the client that wrote it.
cid_path() {
  printf '%s/gremlins-%s.cid\n' "${CID_DIR}" "$1"
}

# reap CIDFILE kills the container CIDFILE names and succeeds once it is gone,
# deleting the file only then: the file is the one handle to it. A container
# already gone (--rm after its own exit) fails the kill and passes the check.
# Its own cap, not the sourcer's bound: it runs after a deadline stopped an
# operation, where that bound refuses, out of the job's reserve.
reap() {
  local id listed
  [ -s "$1" ] || {
    rm -f "$1"
    return 0
  }
  id=$(<"$1")
  if [[ ! ${id} =~ ^[0-9a-f]{12,64}$ ]]; then
    gha_annotate error '%s does not hold a container id, so the container it names is not reaped' "$1"
    return 1
  fi
  if timeout -k 5 "${CID_KILL_TIMEOUT}" docker kill "${id}" >/dev/null 2>&1; then
    rm -f "$1"
    return 0
  fi
  # The kill failing is not the end of it: a container that already exited under
  # --rm fails the kill too, and the listing is what tells the two apart. A
  # listing that cannot be read leaves termination unestablished as well, so the
  # host's record names which of the two it was.
  listed=$(timeout -k 5 "${CID_KILL_TIMEOUT}" docker ps -aq --no-trunc --filter "id=${id}" 2>/dev/null) \
    || listed=unreadable
  if [ -n "${listed}" ]; then
    gha_annotate error 'container %s did not stop on docker kill and its listing is %s, so %s is kept for it' \
      "${id}" "${listed}" "$1"
    return 1
  fi
  rm -f "$1"
}

# still_running CIDFILE succeeds while the id CIDFILE holds is a container the
# daemon still lists: `docker run` leaves its container to the daemon when its
# client dies, so a client that exited 0 can still have one running behind it.
still_running() {
  local id
  [ -s "$1" ] || return 1
  id=$(<"$1")
  [[ ${id} =~ ^[0-9a-f]{12,64}$ ]] || return 0
  [ -n "$(timeout -k 5 "${CID_KILL_TIMEOUT}" docker ps -q --no-trunc --filter "id=${id}" 2>/dev/null \
    || printf 'unreadable')" ]
}

# cid_launch NAME ARGS...: one `docker run --rm` of ARGS under CID_BOUND, owning
# NAME's cidfile, with whatever the launch before it left behind reaped first: an
# unreaped predecessor is CID_UNREAPED and no second container starts beside it.
cid_launch() {
  local name="$1" cid
  cid=$(cid_path "${name}")
  shift
  reap "${cid}" || return "${CID_UNREAPED}"
  "${CID_BOUND[@]}" docker run --rm --cidfile "${cid}" "$@"
}

# settle NAME STATUS sets SETTLE_RC to the status NAME's launch hands its caller.
# The container is established as stopped whatever its client did, a client that
# exited 0 included, and a termination that cannot be established is CID_UNREAPED
# ahead of every other reading - an ordinary failure, a retry's last attempt and
# the deadline's own 124 - because no later measurement may run beside it. The
# cidfile is kept for an unestablished one, which is the handle to it.
# shellcheck disable=SC2034 # SETTLE_RC is the sourcer's to read, not this file's
settle() {
  local cid
  cid=$(cid_path "$1")
  SETTLE_RC="$2"
  if [ "$2" -ne 0 ] || still_running "${cid}"; then
    reap "${cid}" || {
      SETTLE_RC="${CID_UNREAPED}"
      return 0
    }
  fi
  rm -f "${cid}"
}
