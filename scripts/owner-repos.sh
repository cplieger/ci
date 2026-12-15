# shellcheck shell=bash
# The owner's repository listing over REST; apart from owner.sh because it runs
# Python (gh-api.sh), so a job that only checks names sets no Python up.
# Sourced after gha-log.sh, never run.
# shellcheck source=SCRIPTDIR/owner.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/owner.sh"
# shellcheck source=SCRIPTDIR/gh-api.sh
. "$(dirname -- "${BASH_SOURCE[0]}")/gh-api.sh"

# owner_repos_path OWNER: the REST listing of OWNER's repositories for its account
# type, read from users/OWNER. A user's own listing needs affiliation=owner:
# users/OWNER/repos holds public ones only.
owner_repos_path() {
  local kind
  owner_known "$1" owner || return 1
  kind=$(gh_api "users/$1" --jq .type) || return 1
  case "$kind" in
    User) printf '%s\n' 'user/repos?affiliation=owner' ;;
    Organization) printf 'orgs/%s/repos\n' "$1" ;;
    *)
      gha_annotate error 'users/%s answers type %s, neither User nor Organization' "$1" "$kind" >&2
      return 1
      ;;
  esac
}

# owner_repos OWNER: one compact repository object per line, each owned by OWNER;
# a row naming no owner login or full name fails the listing.
owner_repos() {
  local path rows
  owner_known "$1" owner || return 1
  path=$(owner_repos_path "$1") || return 1
  rows=$(gh_walk "$path") || return 1
  # $1 is one of KNOWN_OWNERS here, so it is safe inside the jq program.
  jq -r "
    if (.owner.login | type) != \"string\" or (.full_name | type) != \"string\" then
      error(\"a repository row names no owner login or full name\")
    elif .owner.login != \"$1\" then empty
    elif (.full_name | test(\"^$1/[A-Za-z0-9._-]{1,100}\\\\z\"))
      and (.full_name | split(\"/\")[1] | . != \".\" and . != \"..\") then @json
    else error(\"\\(.full_name) is listed with owner $1\") end" <<<"$rows"
}
