"""Owner fixtures the tests share: the Actions context the scripts read when they
are imported, and one repository under each known owner."""

from __future__ import annotations

import os

ACCOUNT_TYPES = {'cplieger': 'User', 'escarcelle': 'Organization'}
LISTING_PATHS = {'cplieger': 'user/repos?affiliation=owner', 'escarcelle': 'orgs/escarcelle/repos'}


def repo_row(owner: str, name: str, **fields) -> dict:
    """One row of a repository listing, in the shape GitHub answers."""
    return {
        'name': name,
        'full_name': f'{owner}/{name}',
        'owner': {'login': owner},
        'archived': False,
        'fork': False,
        'private': False,
        'visibility': 'public',
        'default_branch': 'main',
        **fields,
    }


# Every listing answers both rows, so a consumer that reaches the other owner's
# repository has skipped the owner filter, whichever endpoint it read.
TWO_OWNER_LISTING = [repo_row('cplieger', 'mine'), repo_row('escarcelle', 'theirs')]
OWN_REPO = {'cplieger': 'cplieger/mine', 'escarcelle': 'escarcelle/theirs'}


def set_context(owner: str = 'cplieger', name: str = 'ci') -> None:
    """Sets the variables a runner exports, which owner.module_owner reads when a
    script is imported; a test runs as another owner by patching the module's OWNER."""
    os.environ['GITHUB_REPOSITORY_OWNER'] = owner
    os.environ['GITHUB_REPOSITORY'] = f'{owner}/{name}'


class FakeApi:
    """`.get` and `.pages` over the two-owner fixture, recording each path read."""

    def __init__(self, types=None, listing=None):
        self.types = ACCOUNT_TYPES if types is None else types
        self.listing = TWO_OWNER_LISTING if listing is None else listing
        self.paths: list[str] = []

    def get(self, path: str):
        self.paths.append(path)
        owner = path.removeprefix('users/')
        if path.startswith('users/') and owner in self.types:
            return {'login': owner, 'type': self.types[owner]}
        raise AssertionError(f'unexpected GET {path}')

    def pages(self, path: str, *_args, **_kwargs) -> list:
        self.paths.append(path)
        if path in LISTING_PATHS.values():
            return list(self.listing)
        raise AssertionError(f'unexpected listing {path}')
