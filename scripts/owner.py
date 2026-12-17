"""The owner whose repositories this ci serves, read from the Actions context.

Each ci serves only its own owner's repositories: a script reads the owner from
GITHUB_REPOSITORY_OWNER (or the owner part of GITHUB_REPOSITORY) and never falls
back to a fixed one. A listing of that owner's repositories reads the endpoint
from the owner's account type, and callers take each repository's `full_name`
from it. scripts/owner.sh is the shell twin.

Stdlib only.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

# The fixed list an owner check accepts. Never a pattern or a prefix: one over any
# owner would accept anyone's fork of ci.
KNOWN_OWNERS = ('cplieger', 'escarcelle')
ACCOUNT_TYPES = ('User', 'Organization')
# The person a tracker issue is assigned to on either owner: an organization owner
# cannot be an assignee. The workflows' ASSIGNEE lines repeat it, as YAML cannot
# import it; test_owner.py holds them equal.
ACCOUNT_HOLDER = 'cplieger'
# GitHub's repository-name rule. '.' and '..' match it but are path segments, so a
# URL or API path built from one leaves the owner; check_name refuses both.
REPOSITORY_NAME = re.compile(r'[A-Za-z0-9._-]{1,100}')


class OwnerError(Exception):
    """A refusal. Its message may reach a public log, so a refusal of a listing row
    names the row's position and field only; `detail` holds a bounded rendering of
    the row or of the fields refused, for a caller's private output alone."""

    def __init__(self, message: str, detail: str | None = None):
        super().__init__(message)
        self.detail = detail


def check_owner(owner: str, source: str) -> str:
    """`owner` when it is one of KNOWN_OWNERS; OwnerError naming `source` otherwise."""
    if not owner:
        raise OwnerError(
            f'{source} is empty, so the owner whose repositories this serves is unknown'
        )
    if owner not in KNOWN_OWNERS:
        raise OwnerError(
            f'{source} names {owner!r}, which is not one of the known owners '
            f'{", ".join(KNOWN_OWNERS)}'
        )
    return owner


def context_owner(env=os.environ) -> str:
    """The running ci's owner: GITHUB_REPOSITORY_OWNER, else the owner part of
    GITHUB_REPOSITORY. OwnerError when neither is set or the owner is not known."""
    if env.get('GITHUB_REPOSITORY_OWNER'):
        return check_owner(env['GITHUB_REPOSITORY_OWNER'], 'GITHUB_REPOSITORY_OWNER')
    repository = env.get('GITHUB_REPOSITORY', '')
    if not repository:
        raise OwnerError(
            'GITHUB_REPOSITORY_OWNER is not set (nor GITHUB_REPOSITORY), so the owner '
            'whose repositories this serves is unknown'
        )
    return check_owner(repository.split('/', 1)[0], 'GITHUB_REPOSITORY')


def argument_or_context(value: str | None, source: str, env=os.environ) -> str:
    """An owner argument `value` checked as `source` when given (even empty), else
    context_owner(env). OwnerError as either raises it."""
    return context_owner(env) if value is None else check_owner(value, source)


def is_name(name) -> bool:
    """Whether `name` is one repository name under REPOSITORY_NAME, never '.' or '..'."""
    return (
        isinstance(name, str) and bool(REPOSITORY_NAME.fullmatch(name)) and name not in ('.', '..')
    )


def check_name(name: str, source: str) -> str:
    """`name` when is_name holds; OwnerError naming `source` otherwise."""
    if not is_name(name):
        raise OwnerError(
            f'{source} is {name!r}, not one repository name '
            '(letters, digits, ".", "_" and "-", never "." or "..")'
        )
    return name


def check_repository(repository: str, source: str, owner: str | None = None) -> str:
    """`repository` when it is `<owner>/<name>` with a known owner (`owner` itself when
    given) and a check_name name; OwnerError naming `source` otherwise."""
    repo_owner, _, name = repository.partition('/')
    if not name or '/' in name:
        raise OwnerError(f'{source} is {repository!r}, not <owner>/<name>')
    check_owner(repo_owner, source)
    if owner is not None and repo_owner != owner:
        raise OwnerError(f'{source} is {repository!r}, not a repository of {owner}')
    check_name(name, source)
    return repository


def context_repository(env=os.environ) -> str:
    """GITHUB_REPOSITORY, `<owner>/<name>` with a known owner; OwnerError otherwise."""
    repository = env.get('GITHUB_REPOSITORY', '')
    if not repository:
        raise OwnerError('GITHUB_REPOSITORY is not set, so the running repository is unknown')
    return check_repository(repository, 'GITHUB_REPOSITORY')


def module_owner() -> str:
    """context_owner for a script's module-level OWNER: the script exits naming the
    variable rather than serve an unknown owner."""
    try:
        return context_owner()
    except OwnerError as err:
        sys.exit(f'{Path(sys.argv[0]).name}: {err}')


def account_type(api, owner: str) -> str:
    """'User' or 'Organization', as `users/<owner>` answers; OwnerError on anything
    else. `api` has `.get(path)`."""
    body = api.get(f'users/{check_owner(owner, "owner")}')
    kind = body.get('type') if isinstance(body, dict) else None
    if kind not in ACCOUNT_TYPES:
        raise OwnerError(f'users/{owner} answers type {kind!r}, neither User nor Organization')
    return kind


def repos_path(kind: str, owner: str) -> str:
    """The listing of `owner`'s repositories for its account type. A user's own
    listing needs `affiliation=owner`: `users/<owner>/repos` holds public ones only."""
    if kind == 'User':
        return 'user/repos?affiliation=owner'
    if kind == 'Organization':
        return f'orgs/{owner}/repos'
    raise OwnerError(f'account type {kind!r} is neither User nor Organization')


def packages_path(kind: str, owner: str) -> str:
    """The package API root of `owner` for its account type:
    https://docs.github.com/en/rest/packages/packages"""
    if kind == 'User':
        return f'users/{owner}/packages'
    if kind == 'Organization':
        return f'orgs/{owner}/packages'
    raise OwnerError(f'account type {kind!r} is neither User nor Organization')


def owned_rows(rows, owner: str) -> list[dict]:
    """The rows of a repository listing that `owner` owns, in order, each with a
    `full_name` of `owner`/<name> and a `name` exactly that <name>. A row naming no
    owner login or full name fails the listing (OwnerError naming the row by its
    position), as does a row of `owner` with another full name or name, since a
    repository that cannot be attributed is never served; any other row of another
    owner is left out."""
    check_owner(owner, 'owner')
    out = []
    for i, row in enumerate(rows, 1):
        account = row.get('owner') if isinstance(row, dict) else None
        login = account.get('login') if isinstance(account, dict) else None
        full = row.get('full_name') if isinstance(row, dict) else None
        if not isinstance(login, str) or not isinstance(full, str):
            raise OwnerError(
                f'a repository row names no owner login or full name (row {i})', f'{row!r:.200}'
            )
        if login != owner:
            continue
        full_owner, _, name = full.partition('/')
        if full_owner != owner or not is_name(name):
            raise OwnerError(
                f'repository row {i}: its full_name is not <owner login>/<repository name>',
                f'{full!r:.200} is listed with owner {login!r}',
            )
        if row.get('name') != name:
            raise OwnerError(
                f'repository row {i}: its name is not the part of its full_name after the slash',
                f'{full!r} is listed with name {row.get("name")!r:.100}',
            )
        out.append(row)
    return out


def owned_repos(api, owner: str) -> list[dict]:
    """owned_rows of `owner`'s listing for its account type. `api` has `.get(path)`
    and `.pages(path)`."""
    return owned_rows(api.pages(repos_path(account_type(api, owner), owner)), owner)
