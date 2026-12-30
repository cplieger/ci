"""Tag shapes and repository tables shared by the two-channel release scripts.

DEPLOYED_IMAGE_REPOS mirrors the deployment inventory: a repo joins when its
deployment is onboarded and leaves when that deployment is removed; edit both
together.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

# The release tag grammar for Python: vX.Y.Z on the stable channel, -dev.N appended on the dev
# one, and a nested Go lane's tags carry the lane dir as a prefix (yamlenv/v1.1.0); a published
# package version is the tag after its `v`. release-tag.sh holds the same constants for shell, and
# test_release_tag.py pins them equal. Match with fullmatch: none is anchored.
RELEASE_VERSION = r'[0-9]+\.[0-9]+\.[0-9]+'
# The dev suffix as a literal, for splitting and testing a version.
RELEASE_DEV_MARK = '-dev.'
RELEASE_DEV = RELEASE_DEV_MARK.replace('.', r'\.') + '[0-9]+'
RELEASE_LANE = r'[A-Za-z0-9._/-]+'
STABLE_TAG_RE = re.compile(rf'v{RELEASE_VERSION}')
DEV_TAG_RE = re.compile(rf'v{RELEASE_VERSION}{RELEASE_DEV}')
LANE_STABLE_TAG_RE = re.compile(rf'(?:(?P<lane>{RELEASE_LANE})/)?v{RELEASE_VERSION}')
LANE_DEV_TAG_RE = re.compile(rf'(?:(?P<lane>{RELEASE_LANE})/)?v{RELEASE_VERSION}{RELEASE_DEV}')

DEPLOYED_IMAGE_REPOS = frozenset(
    {
        'cert-converter',
        'docker-age',
        'docker-caddy',
        'docker-fclones-scheduler',
        'docker-keepalived',
        'docker-nut-upsd',
        'docker-radvd',
        'docker-renovate-scheduler',
        'docker-smtp-relay',
        'forge-scout',
        'knell',
        'marotte',
        'pg-autodump',
        'plex-exporter',
        'plex-language-sync',
        'registry-stats',
        'seadex-scout',
        'subflux',
        'tautulli-remap',
        'web-terminal-kiro',
        'web-terminal-server',
    }
)

# Repos that publish from `main` directly and never get a `dev` branch.
SINGLE_MAIN_REPOS = frozenset(
    {'animap', 'ci', '.github', 'tool-catalog', 'unraid-templates', 'web-terminal-glyphs'}
)

# Two-branch repos that publish `dev` pre-releases only. Any merge into their
# `main` publishes a stable release, so no ci job or promotion targets it.
DEV_ONLY_REPOS = frozenset({'access', 'jellyapi', 'manade', 'releasename', 'subflux'})

# Go modules that get no more stable versions, by module path: a stable run and a
# promotion hold such a lane back (purity.py). The next major has a path of its own,
# so it is not held; the entry goes once `main` holds that one.
ENDED_MODULES = frozenset({'github.com/cplieger/go/sse/v2'})

# Repos another repo replaced, kept writable for hotfixes until they are archived: the
# sync gives them nothing, and cplieger/.github's Renovate preset lists the same names.
HOTFIX_ONLY_REPOS = frozenset({'deadset-go', 'deadset-spec', 'deadset-ts'})

# The branches sync-files.py opens its pull requests from.
SYNC_HEAD_PREFIX = 'repo-sync/'

# The only heads a two-branch repo's `main` takes, each with the content rule
# scripts/intake.py applies to it. Sync has one branch per base, so it is exact.
MAIN_INTAKE_PREFIXES = {
    'renovate/main-': 'renovate',
    'rebuild/main-': 'rebuild',
    'hotfix/': 'hotfix',
}
MAIN_SYNC_HEAD = f'{SYNC_HEAD_PREFIX}ci/main'

# The two-branch preset's single `main` group (the owner's .github two-branch.json
# `groupName`) and the branch Renovate names it in multi-base mode: the base
# joins branchPrefix, then the slugified group name.
MAIN_GROUP_NAME = 'weekly dependencies'
MAIN_GROUP_BRANCH = 'renovate/main-weekly-dependencies'

# Renovate runs as this GitHub App bot. A Dependency Dashboard it opened under the
# owner's token stays the owner's, and Renovate keeps editing it, so both authors count.
RENOVATE_BOT_LOGIN = 'tribble-trouble[bot]'
RENOVATE_AUTHORS = frozenset({'cplieger', RENOVATE_BOT_LOGIN})

# The `security-<updateType>` labels the two-branch preset's vulnerabilityAlerts
# writes that release-maintenance.yaml may merge unattended. An allowlist: other
# rules also add `security`, and a major (`security-major`) waits for the owner.
SECURITY_AUTOMERGE_LABELS = frozenset(
    {'security-patch', 'security-minor', 'security-digest', 'security-pin', 'security-pinDigest'}
)

# The receipt a dev tag path leaves on its commit: a commit status in this
# context, posted after the version's last write (with the tag, for a Go root or
# lane tag, whose tag is its publication). Stable tags need none because their
# GitHub Release, authored by the Actions token, is the receipt.
TAG_RECEIPT_PREFIX = 'release/tag/'
# A dev tag whose run published nothing under it, because a later version
# ships its commit's changes, carries this status instead (tag-ref.sh
# handoff_record).
HANDOFF_PREFIX = 'release/handoff/'
RELEASE_AUTHORS = frozenset({'github-actions[bot]'})

# The completion receipt of a two-branch stable publication: a commit status on
# the tag's commit, posted once the lane's Release exists and its registry
# readback passed. A tag alone is not proof; release-state.sh writes and reads it.
COMPLETION_RECEIPT_PREFIX = 'release/complete/'

# GitHub's tag listing pages at 100 and every dev tag is permanent, so a page
# cap bounds the walk on a repo with thousands of dev builds.
TAG_PAGE_SIZE = 100
TAG_PAGE_CAP = 20


class TagListingTruncatedError(Exception):
    """A page source ran out of pages before the requested tags were found;
    the listing read so far is not the repo's tag set and must not be graded.
    The adapter feeding collect_tags raises it for its transport's own cap, so
    this model carries no HTTP client."""


def tag_receipt_context(tag: str) -> str:
    return TAG_RECEIPT_PREFIX + tag


def has_tag_receipt(tag: str, statuses: Iterable[dict]) -> bool:
    """Whether `statuses` (a commit's combined statuses) carry the tag's receipt."""
    context = tag_receipt_context(tag)
    return any(s.get('context') == context and s.get('state') == 'success' for s in statuses)


def has_handoff_record(tag: str, statuses: Iterable[dict]) -> bool:
    """Whether `statuses` carry the record that the tag was handed off."""
    context = HANDOFF_PREFIX + tag
    return any(s.get('context') == context and s.get('state') == 'success' for s in statuses)


def dev_tag_accounted(tag: str, statuses: Iterable[dict]) -> bool:
    """Whether a dev tag's commit shows it published or handed off."""
    statuses = list(statuses)
    return has_tag_receipt(tag, statuses) or has_handoff_record(tag, statuses)


def is_two_branch(repo: Mapping[str, Any]) -> bool:
    """Whether a REST repository object is enrolled: public, not a fork, not
    archived, outside SINGLE_MAIN_REPOS, default branch dev. A missing or
    mistyped field reads as not enrolled."""
    return (
        repo.get('default_branch') == 'dev'
        and repo.get('visibility') == 'public'
        and repo.get('fork') is False
        and repo.get('archived') is False
        and isinstance(repo.get('name'), str)
        and repo['name'] not in SINGLE_MAIN_REPOS
    )


def has_main_channel(repo: Mapping[str, Any]) -> bool:
    """Whether scheduled work may target a REST repository object's `main`: it
    is two-branch and outside DEV_ONLY_REPOS."""
    return is_two_branch(repo) and repo['name'] not in DEV_ONLY_REPOS


def _names(lines: Iterable[str], accept: Callable[[Mapping[str, Any]], bool]) -> list[str]:
    out = []
    for line in lines:
        if not line.strip():
            continue
        repo = json.loads(line)
        if not isinstance(repo, dict):
            raise TypeError(f'not a repository object: {line.strip()!r}')
        if accept(repo):
            out.append(repo['name'])
    return out


def two_branch_names(lines: Iterable[str]) -> list[str]:
    """The names of the REST repository objects, one JSON object per non-blank
    line, that is_two_branch accepts; ValueError or TypeError on any other line."""
    return _names(lines, is_two_branch)


def main_channel_names(lines: Iterable[str]) -> list[str]:
    """two_branch_names, keeping only the names has_main_channel accepts."""
    return _names(lines, has_main_channel)


def main_intake_kind(head: str) -> str | None:
    """`renovate`, `sync`, `rebuild` or `hotfix` for a head `main` takes; None for any other head."""
    if head == MAIN_SYNC_HEAD:
        return 'sync'
    for prefix, kind in MAIN_INTAKE_PREFIXES.items():
        if head.startswith(prefix) and len(head) > len(prefix):
            return kind
    return None


def completion_receipt_context(tag: str) -> str:
    return COMPLETION_RECEIPT_PREFIX + tag


def has_completion_receipt(tag: str, statuses: Iterable[dict]) -> bool:
    """Whether `statuses` (a commit's statuses) carry the tag's completion receipt."""
    context = completion_receipt_context(tag)
    return any(s.get('context') == context and s.get('state') == 'success' for s in statuses)


def release_is_pipeline_authored(release: dict) -> bool:
    return ((release.get('author') or {}).get('login') or '') in RELEASE_AUTHORS


def is_stable_tag(name: str) -> bool:
    return bool(STABLE_TAG_RE.fullmatch(name))


def is_dev_tag(name: str) -> bool:
    return bool(DEV_TAG_RE.fullmatch(name))


def semver_key(tag: str) -> tuple[int, int, int]:
    """Numeric sort key of a stable tag; raises ValueError on any other shape."""
    if not is_stable_tag(tag):
        raise ValueError(f'not a stable tag: {tag!r}')
    major, minor, patch = tag[1:].split('.')
    return int(major), int(minor), int(patch)


def dev_key(tag: str) -> tuple[int, int, int, int]:
    """Numeric sort key of a dev tag; raises ValueError on any other shape."""
    if not is_dev_tag(tag):
        raise ValueError(f'not a dev tag: {tag!r}')
    base, number = tag.split(RELEASE_DEV_MARK)
    return (*semver_key(base), int(number))


def stable_tags_sorted(names: Iterable[str]) -> list[str]:
    """The stable tags among `names`, newest first, by semver rather than list order."""
    return sorted((n for n in names if is_stable_tag(n)), key=semver_key, reverse=True)


def dev_tags_sorted(names: Iterable[str]) -> list[str]:
    """The dev tags among `names`, newest first, by semver then dev number."""
    return sorted((n for n in names if is_dev_tag(n)), key=dev_key, reverse=True)


def newest_stable_tag(names: Iterable[str]) -> str:
    """The highest stable tag among `names`, or '' when there is none."""
    ordered = stable_tags_sorted(names)
    return ordered[0] if ordered else ''


def tag_lane(name: str) -> str | None:
    """'' for a root stable or dev tag, the lane prefix for a lane one, None for
    any other shape."""
    m = LANE_STABLE_TAG_RE.fullmatch(name) or LANE_DEV_TAG_RE.fullmatch(name)
    return (m.group('lane') or '') if m else None


def tags_by_lane(names: Iterable[str]) -> dict[str, tuple[list[str], list[str]]]:
    """{lane: (stable tags, dev tags)}, each newest first, over every stable or
    dev tag of any lane among `names`; the root lane is ''."""
    lanes: dict[str, list[str]] = {}
    for name in names:
        lane = tag_lane(name)
        if lane is not None:
            lanes.setdefault(lane, []).append(name)
    out = {}
    for lane, tags in lanes.items():
        prefix = f'{lane}/' if lane else ''
        bare = [t[len(prefix) :] for t in tags]
        out[lane] = (
            [prefix + t for t in stable_tags_sorted(bare)],
            [prefix + t for t in dev_tags_sorted(bare)],
        )
    return out


def _collect_pages(
    pages: Iterable[list[str]],
    satisfied: Callable[[list[str]], bool],
    request: str,
) -> list[str]:
    names: list[str] = []
    try:
        for batch in pages:
            names.extend(batch)
            if satisfied(names):
                return names
    except TagListingTruncatedError as err:
        raise TagListingTruncatedError(f'{err}, so it did not reach {request}') from None
    return names


def collect_tags(
    pages: Iterable[list[str]],
    want_stable: int,
    want_dev: int = 0,
) -> list[str]:
    """Tag names from `pages`, the repository's tag listing page by page, read
    until at least `want_stable` root stable and `want_dev` root dev tags are
    present or the listing ends. A satisfied request leaves the pages after it
    unread, so it costs no further request. TagListingTruncatedError when the
    listing neither ended nor satisfied the request within `pages`' own bound;
    every other read failure is `pages`' own."""

    def satisfied(names: list[str]) -> bool:
        stable = sum(1 for n in names if is_stable_tag(n))
        dev = sum(1 for n in names if is_dev_tag(n))
        return stable >= want_stable and dev >= want_dev

    return _collect_pages(pages, satisfied, f'{want_stable} stable and {want_dev} dev tags')


def collect_all_tags(pages: Iterable[list[str]]) -> list[str]:
    """Every tag name in the listing, read to the end it advertises: a lane
    cannot be counted before its first tag is seen, so a reader grading every
    lane has no earlier stop. TagListingTruncatedError when the listing did not
    end within `pages`' own bound."""
    return _collect_pages(pages, lambda _names: False, 'the end of the listing')


if __name__ == '__main__':
    import sys

    filters = {'two-branch': two_branch_names, 'main-channel': main_channel_names}
    usage = (
        'usage: release_channels.py two-branch|main-channel'
        ' < REST repository objects, one per line\n'
        '       release_channels.py dev-only <repository name>'
    )
    if len(sys.argv) == 3 and sys.argv[1] == 'dev-only':
        # By name alone: a workflow caller holds no REST repository object to pass.
        if not re.fullmatch(r'[A-Za-z0-9._-]+', sys.argv[2]):
            sys.exit(usage)
        print('true' if sys.argv[2] in DEV_ONLY_REPOS else 'false')
    elif len(sys.argv) == 2 and sys.argv[1] in filters:
        print('\n'.join(filters[sys.argv[1]](sys.stdin)))
    else:
        sys.exit(usage)
