# shellcheck shell=bash
# The owner whose repositories this ci serves, the shell twin of scripts/owner.py,
# which owns the fact. Sourced after gha-log.sh, never run. Errors go to stderr as
# ::error:: lines, so a caller's $(...) captures only the answer.

# owner.py's KNOWN_OWNERS; test_owner.py keeps the two equal.
KNOWN_OWNERS=(cplieger escarcelle)

# owner_known OWNER SOURCE: 0 when OWNER is one of KNOWN_OWNERS, else an error
# naming SOURCE and 1.
owner_known() {
  local owner=$1 source=$2 k
  if [ -z "$owner" ]; then
    gha_annotate error '%s is empty, so the owner whose repositories this serves is unknown' "$source" >&2
    return 1
  fi
  for k in "${KNOWN_OWNERS[@]}"; do
    [ "$owner" = "$k" ] && return 0
  done
  local known
  known=$(printf '%s, ' "${KNOWN_OWNERS[@]}")
  gha_annotate error '%s names %s, which is not one of the known owners %s' \
    "$source" "$owner" "${known%, }" >&2
  return 1
}

# ci_owner: the running ci's owner, GITHUB_REPOSITORY_OWNER else the owner part of
# GITHUB_REPOSITORY; 1 when that is empty or not known.
ci_owner() {
  local repository=${GITHUB_REPOSITORY:-}
  local owner=${GITHUB_REPOSITORY_OWNER:-${repository%%/*}}
  owner_known "$owner" 'GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY)' || return 1
  printf '%s\n' "$owner"
}

# repo_name NAME SOURCE: 0 when NAME is one repository name under owner.py's
# REPOSITORY_NAME, never . or .., else an error naming SOURCE and 1.
repo_name() {
  if [[ $1 =~ ^[A-Za-z0-9._-]{1,100}$ ]] && [ "$1" != . ] && [ "$1" != .. ]; then
    return 0
  fi
  gha_annotate error '%s is %s, not one repository name (letters, digits, ".", "_" and "-", never "." or "..")' \
    "$2" "${1:-empty}" >&2
  return 1
}

# owner_repo OWNER FULL: 0 when FULL is OWNER/<name> with a repo_name name, else an
# error naming both and 1.
owner_repo() {
  owner_known "$1" owner || return 1
  if [ "${2%%/*}" = "$1" ] && [ "${2#*/}" != "$2" ] && repo_name "${2#*/}" "the name in $2" 2>/dev/null; then
    return 0
  fi
  gha_annotate error '%s is not <owner>/<name> under %s, the owner this ci serves' "${2:-empty}" "$1" >&2
  return 1
}
