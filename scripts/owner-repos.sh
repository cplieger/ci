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

# owner_repos OWNER: one compact repository object per line, each owned by OWNER,
# with a full_name of OWNER/<name> and a name exactly that <name>. Any other row
# of OWNER, or one naming no owner login or full name, fails the listing with
# owned_rows' refusal (owner.py), which names the row by its position only.
owner_repos() {
  local path rows
  owner_known "$1" owner || return 1
  path=$(owner_repos_path "$1") || return 1
  rows=$(gh_walk "$path") || return 1
  # $1 is one of KNOWN_OWNERS here, so it is safe inside the jq program.
  jq -nr "foreach inputs as \$row (0; . + 1; . as \$i | \$row
    | (if type == \"object\" then . else {} end)
    | (.owner | if type == \"object\" then .login else null end) as \$login
    | if (\$login | type) != \"string\" or (.full_name | type) != \"string\" then
      error(\"a repository row names no owner login or full name (row \\(\$i))\")
    elif \$login != \"$1\" then empty
    elif (.full_name | test(\"^$1/[A-Za-z0-9._-]{1,100}\\\\z\") | not)
      or (.full_name | split(\"/\")[1] | . == \".\" or . == \"..\") then
      error(\"repository row \\(\$i): its full_name is not <owner login>/<repository name>\")
    elif .name != (.full_name | split(\"/\")[1]) then
      error(\"repository row \\(\$i): its name is not the part of its full_name after the slash\")
    else @json end)" <<<"$rows"
}

# due_today prints the full names on stdin whose day of the month is the one this run
# was triggered on, in UTC. The runner's clock would skip a day, or take one twice, when
# the run waits in its queue past midnight. A repository's day, 1 to 28, is its name's
# checksum, so a new repository moves no other one's day. No name at all is a listing
# that went wrong, never a day without work, so it fails.
due_today() {
  local full sum today names=0
  today=$(gh_api "repos/${GITHUB_REPOSITORY}/actions/runs/${GITHUB_RUN_ID}" --jq .created_at) || return 1
  today=$((10#${today:8:2}))
  while IFS= read -r full; do
    [ -n "$full" ] || continue
    names=$((names + 1))
    sum=$(printf '%s' "$full" | cksum)
    if [ $((${sum%% *} % 28 + 1)) -eq "$today" ]; then printf '%s\n' "$full"; fi
  done
  [ "$names" -gt 0 ] || {
    gha_annotate error 'no repository was listed, so this run tests nothing' >&2
    return 1
  }
}
