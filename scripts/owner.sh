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
# REPOSITORY_NAME, never . or .., else an error naming SOURCE and 1. Every name a
# URL or API path is built from passes here first.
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

# owner_read ARGS: the `gh api` read every function here makes. A script whose
# reads retry redefines it after sourcing; a --paginate read prints each page's array.
owner_read() { gh api "$@"; }

# owner_repos_path OWNER: the REST listing of OWNER's repositories for its account
# type, read from users/OWNER. A user's own listing needs affiliation=owner:
# users/OWNER/repos holds public ones only.
owner_repos_path() {
  local kind
  owner_known "$1" owner || return 1
  kind=$(owner_read "users/$1" --jq .type) || return 1
  case "$kind" in
    User) printf '%s\n' 'user/repos?per_page=100&affiliation=owner' ;;
    Organization) printf 'orgs/%s/repos?per_page=100\n' "$1" ;;
    *)
      gha_annotate error 'users/%s answers type %s, neither User nor Organization' "$1" "$kind" >&2
      return 1
      ;;
  esac
}

# owner_repos OWNER: one compact repository object per line, each owned by OWNER;
# a row naming no owner login or full name fails the listing.
owner_repos() {
  local path pages
  owner_known "$1" owner || return 1
  path=$(owner_repos_path "$1") || return 1
  pages=$(owner_read --paginate "$path") || return 1
  # $1 is one of KNOWN_OWNERS here, so it is safe inside the jq program.
  jq -r ".[] |
    if (.owner.login | type) != \"string\" or (.full_name | type) != \"string\" then
      error(\"a repository row names no owner login or full name\")
    elif .owner.login != \"$1\" then empty
    elif (.full_name | test(\"^$1/[A-Za-z0-9._-]{1,100}$\"))
      and (.full_name | split(\"/\")[1] | . != \".\" and . != \"..\") then @json
    else error(\"\\(.full_name) is listed with owner $1\") end" <<<"$pages"
}
