#!/usr/bin/env python3
"""Cross-repo governance audit of the running ci's owner (owner.py).

Grades every non-archived, non-fork repo against the governance standard as HARD
failures and soft WARNINGS; compliance() owns the checks. ACCEPTED deviations are
counted, not listed, and a failed API read is an [error] line, never a finding.

Exit codes: 0 compliant; 1 a HARD failure; 2 usage or infra (an under-scoped token,
or audit errors that prevented a full audit). Needs a CLASSIC PAT with the `repo`
scope: a fine-grained PAT does not serialize the merge-model fields, so it aborts.
--file-issues files a full run's --findings-out file as one `repo-audit` issue per
public repo; it exits 1 when a repo failed to file and 2 on an unusable file.

The run's output is public (the Actions log and job summary), so main() publishes
only a Report: public repos in full, every other repo only inside fixed totals.
Their detail, and anything else the run writes to stdout or stderr, goes only to
--private-out, which GitHub Actions runs refuse. grade() proves every repository
whose data reaches a public line (the row's own, ci, each first-party dependency)
after the run's last read of it, and hands the findings file to --file-issues
bound by its digest.
"""

import argparse
import base64
import contextlib
import copy
import errno
import fcntl
import functools
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import gate_contract
import ghrest
import owner
import release_channels
import tracker_issue
import workflow_commands
import workflow_yaml

try:
    OWNER = owner.context_owner()
except owner.OwnerError:
    # Fixed text: owner.py's refusal would quote the value, which a local caller
    # may have set to a private repository's name, before main()'s boundary exists.
    sys.exit(
        'audit.py: GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY) names no known owner, '
        'so the owner whose repositories this serves is unknown'
    )
CI = f'{OWNER}/ci'
# The run's listing answers grade() sets before any worker starts: ci's id, by
# which every read of ci is addressed, so a name reassigned during the run cannot
# answer for ci.
RUN = {'ci_id': None}
PRESET = f'github>{OWNER}/.github'
# They define the standard: they owe no synced CodeQL or security caller, and
# they do not release through release.yaml.
INFRA = {'.github', 'ci'}
# The deploy orchestrator's host is private, so it comes from AUDIT_WEBHOOK_HOST;
# unset, the webhook check is skipped so a local run does not fail every repo.
WEBHOOK_HOST = os.environ.get('AUDIT_WEBHOOK_HOST', '').strip()
# GitHub creates and manages this ruleset for code-scanning merge protection,
# so it is never drift.
MANAGED_RULESETS = {'code-scanning-merge-protection'}
REPO_ROOT = Path(__file__).resolve().parent.parent
RULESETS_DIR = REPO_ROOT / 'configs' / 'rulesets'
CHANNEL_RULESETS = ('dev', 'main')
# A release tag renamed under legacy/ is never moved or deleted, on every repository.
LEGACY_TAGS_RULESET = 'legacy-tags'
# A repository running the synced perf-trend.yaml keeps its trend's history on this branch.
PERF_TREND_RULESET = 'perf-trend'
# A dev build creates no Release, so a two-channel repo's hook fires on the package push.
REGISTRY_EVENT = 'registry_package'
_expected_rulesets_cache = {}


def expected_ruleset(name):
    """The committed ruleset body for `name`, read once."""
    if name not in _expected_rulesets_cache:
        with open(RULESETS_DIR / f'{name}.json') as fh:
            _expected_rulesets_cache[name] = json.load(fh)
    return _expected_rulesets_cache[name]


def ruleset_matches(expected, actual):
    """Reasons the live ruleset `actual` differs from the committed body
    `expected`; empty when it matches. Ids, timestamps, links, `source`,
    `current_user_can_bypass` and parameter keys the API fills in on its own
    (allowed_merge_methods and the like) are ignored on purpose."""
    reasons = []
    for key in ('enforcement', 'target'):
        if actual.get(key) != expected.get(key):
            reasons.append(f'{key}={actual.get(key)!r} (want {expected.get(key)!r})')
    # An exclude naming the branch disables the ruleset while the include still
    # matches, and another condition key changes the targeting.
    want_cond = expected.get('conditions') or {}
    got_cond = actual.get('conditions') or {}
    if set(got_cond) != set(want_cond):
        reasons.append(f'condition keys {sorted(got_cond)} (want {sorted(want_cond)})')
    want_ref = want_cond.get('ref_name') or {}
    got_ref = got_cond.get('ref_name') or {}
    for key in ('include', 'exclude'):
        want_list, got_list = set(want_ref.get(key) or []), set(got_ref.get(key) or [])
        if want_list != got_list:
            reasons.append(f'branch {key} {sorted(got_list)} (want {sorted(want_list)})')
    extra_ref_keys = set(got_ref) - {'include', 'exclude'}
    if extra_ref_keys:
        reasons.append(f'unexpected ref_name keys {sorted(extra_ref_keys)}')
    want_rules = {r['type']: r for r in expected.get('rules') or []}
    got_rules = {r.get('type'): r for r in actual.get('rules') or []}
    if set(want_rules) != set(got_rules):
        reasons.append(f'rule types {sorted(got_rules)} (want {sorted(want_rules)})')
    for rtype, want in want_rules.items():
        got = got_rules.get(rtype)
        if got is None:
            continue
        got_params = got.get('parameters') or {}
        for k, v in (want.get('parameters') or {}).items():
            if got_params.get(k) != v:
                reasons.append(f'rule {rtype} parameter {k}={got_params.get(k)!r} (want {v!r})')
    got_actors, want_actors = _bypass_actor_set(actual), _bypass_actor_set(expected)
    if got_actors != want_actors:
        reasons.append(
            f'bypass actors {sorted(got_actors, key=str)} (want {sorted(want_actors, key=str)})'
        )
    return reasons


def _bypass_actor_set(ruleset):
    return {
        (a.get('actor_type'), a.get('actor_id'), a.get('bypass_mode'))
        for a in ruleset.get('bypass_actors') or []
    }


@functools.cache
def two_branch_renovate():
    """(dest, parsed body) of the Renovate config classify-repos.py syncs into
    every two-branch repo, read from this checkout."""
    spec = importlib.util.spec_from_file_location(
        'classify_repos', Path(__file__).with_name('classify-repos.py')
    )
    classify = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(classify)
    [(source, dest)] = classify.pairs(classify.TWO_BRANCH_RENOVATE)
    with open(REPO_ROOT / source) as fh:
        return dest, json.load(fh)


DOCKERHUB_SECRETS = frozenset({'DOCKERHUB_USERNAME', 'DOCKERHUB_TOKEN'})


def collect_dockerhub_secrets(name, s):
    """s['dockerhub_secrets'] of an image repo: whether its own secrets and the
    organization secrets shared with it hold both DOCKERHUB_SECRETS, None when a
    failed read leaves that open. Image repos dual-publish, so a missing one
    fails the next release's Docker Hub login. A GHCR-only exemption needs a
    skip here and a REGISTRIES arm in release.yaml."""
    s['dockerhub_secrets'] = None
    if not s.get('has_dockerfile'):
        return
    base = f'repos/{OWNER}/{name}/actions'
    reads = {
        'actions secrets': gh_pages(f'{base}/secrets', key='secrets'),
        # A user's repository has no organization, which GitHub answers with a 422:
        # https://docs.github.com/en/rest/actions/secrets#list-repository-organization-secrets
        'organization secrets': gh_pages(
            f'{base}/organization-secrets', key='secrets', unprocessable_ok=True
        ),
    }
    unread = [label for label, rows in reads.items() if rows is API_ERROR]
    s['errors'].extend(f'{label} unreadable (API)' for label in unread)
    found = {x.get('name') for rows in reads.values() if isinstance(rows, list) for x in rows}
    if found >= DOCKERHUB_SECRETS:
        s['dockerhub_secrets'] = True
    elif not unread:
        s['dockerhub_secrets'] = False


def collect_renovate_config(name, branch, s):
    """The two-branch renovate.json on `branch` into s["renovate_json"]: its
    text, '' on a 404, None with an error line on any other failure."""
    dest, _ = two_branch_renovate()
    s['renovate_json'] = None
    body = gh_json_strict(f'repos/{OWNER}/{name}/contents/{dest}?ref={branch}')
    if body is None:
        s['renovate_json'] = ''
        return
    if body is API_ERROR or not isinstance(body, dict) or not isinstance(body.get('content'), str):
        s['errors'].append(f'{dest} on {branch} unreadable (API), so not graded')
        return
    try:
        content = base64.b64decode(''.join(body['content'].split()), validate=True)
        s['renovate_json'] = content.decode()
    except ValueError:
        s['errors'].append(f'{dest} on {branch} unreadable (API), so not graded')


def renovate_config_findings(text, branch):
    """HARD findings for a two-branch repo's renovate.json `text` ('' when absent)."""
    dest, want = two_branch_renovate()
    shown = json.dumps(want)
    if not text.strip():
        return [f'{dest} missing on {branch} (want {shown}, which the ci sync writes)']
    try:
        got = json.loads(text)
    except json.JSONDecodeError:
        return [f'{dest} on {branch} is not JSON (want {shown}, which the ci sync writes)']
    if got != want:
        return [f'{dest} on {branch} is {json.dumps(got)} (want {shown}, which the ci sync writes)']
    return []


# Repos with no orchestrator relationship, so no deploy hook is graded; a
# missing hook stays HARD everywhere else. A denylist, so a new repo that needs
# a hook is flagged, and each entry says why it needs none: AWS is a private
# workspace that ships nothing, and animap-source runs its weekly job in its own
# Actions and deploys nothing.
NO_DEPLOY_HOOK = {'AWS', 'animap-source'}
# The GitHub App that must report the validate check (15368 = GitHub Actions):
# a context open to any app (-1) or pinned to another lets an integration satisfy it.
ACTIONS_APP_ID = 15368

# Matched as whitespace-normalized substrings, so a reflow passes but the text
# must stay verbatim; `.github` carries the AI note only.
FOOTER_DISCLAIMER = (
    'This project is built with care and follows security best practices, '
    'but it is intended for personal / self-hosted use. No guarantees of '
    'fitness for production environments. Use at your own risk.'
)
FOOTER_AI_NOTE = (
    'This project was built with AI assistance. The human maintainer defines architecture, '
    'supervises implementation, and makes all final decisions.'
)
# The pair the Docker Hub overview renderer (actions/render-hub-overview)
# extracts an image repo's summary from.
HUB_MARKER_BEGIN = '<!-- hub-overview BEGIN -->'
HUB_MARKER_END = '<!-- hub-overview END -->'

# {repo: {warning-prefix: reason}}: matching warnings are counted, not listed.
# Every entry needs a reason; remove it once the deviation is fixed.
ACCEPTED: dict[str, dict[str, str]] = {}

# Private repos whose one branch is `dev`, so that a merge there never needs the
# approval a merge into `main` does: manade-test only runs manade's test jobs.
PRIVATE_ON_DEV = frozenset({'manade-test'})

# Libraries on their way to the organisation escarcelle. Once one is gone from here, a
# requirement on its old name is no fault: GitHub forwards it, and Go's store and npm serve
# the versions in use. It gets no newer one under that name, so there is no major to grade.
MOVING_LIBRARIES = frozenset({
    'access', 'animap', 'arrapi', 'deadset', 'forgeapi', 'go', 'jellyapi', 'langtag', 'plexapi',
    'reactive', 'releasename', 'toolbelt', 'ui', 'web-terminal-engine', 'web-terminal-ui',
})  # fmt: skip

# Expected spdx_id per repo; a repo not listed is Apache-2.0.
# Values are what GitHub's licensee reports: it cannot tell -only from
# -or-later, so a GPL-3.0-or-later repo reads GPL-3.0.
LICENSE_DEFAULT = 'Apache-2.0'
LICENSE_OVERRIDES = {
    # The differentiated product. File-level copyleft asks for improvements
    # back while keeping the component embeddable in a closed larger work.
    'web-terminal-engine': 'MPL-2.0',
    'web-terminal-ui': 'MPL-2.0',
    # Thin hosts over the engine and ui: permissive here would ship the wired
    # app around their copyleft.
    'web-terminal-kiro': 'MPL-2.0',
    'web-terminal-server': 'MPL-2.0',
    # First-party applications. Nobody imports an app, so it never enters a
    # consumer's dependency tree and copyleft costs no adoption.
    'cert-converter': 'GPL-3.0',
    'forge-scout': 'GPL-3.0',
    'knell': 'GPL-3.0',
    'manade': 'GPL-3.0',
    'plex-exporter': 'GPL-3.0',
    'plex-language-sync': 'GPL-3.0',
    'seadex-scout': 'GPL-3.0',
    # Separate-process tools, so the application rule applies; deadset-spec stays
    # Apache-2.0 so anyone can write a conforming analyzer.
    'deadset-go': 'GPL-3.0',
    'deadset-ts': 'GPL-3.0',
    'deadset': 'GPL-3.0',
    # Services a competitor could resell hosted, the one thing AGPL section 13
    # adds; rationed because it also puts AGPL on corporate blocklists.
    'subflux': 'AGPL-3.0',
    'marotte': 'AGPL-3.0',
    'grelot': 'AGPL-3.0',
}

# HARD merge model: squash only, the PR title as the changelog line, and
# COMMIT_MESSAGES, since a BREAKING CHANGE quoted in a Renovate PR body cuts a major.
GOV_HARD = {
    'allow_merge_commit': False,
    'allow_squash_merge': True,
    'allow_rebase_merge': False,
    'delete_branch_on_merge': True,
    'allow_auto_merge': True,
    'squash_merge_commit_title': 'PR_TITLE',
    'squash_merge_commit_message': 'COMMIT_MESSAGES',
}
GOV_SOFT = {
    'has_wiki': False,
    'has_projects': False,
    'has_issues': True,
    'has_discussions': False,
    'allow_update_branch': False,
    'web_commit_signoff_required': False,
}


def gh(*args):
    ghrest.linux_only()
    return subprocess.run(['gh', *args], capture_output=True, text=True)


# The grading run's REST reads go through `gh`, so a test that fakes it drives the real policy.
REST = ghrest.Client(run=lambda args, *_: gh(*args))
# The filing step's transport: each read and write by repository id, no redirect followed.
ID_REST = ghrest.DirectClient()


# A read still failing transiently after retries; distinct from None (a
# definitive absence) so a flaky call never manufactures a HARD failure.
API_ERROR = object()

CONTENTS_404_RECHECK_SECONDS = 3


def gh_retry(path):
    """One GET under ghrest's retry policy: (response, definitive), where the
    response is the ghrest.ApiError when the read failed. definitive=True means
    the outcome can be trusted: success, or a 4xx that is not a rate limit (404
    absence, 403 permission). False means it still failed after the retries for
    a transient reason (rate limit, 5xx, network) and MUST NOT be read as absence.
    """
    try:
        return REST.request('GET', path), True
    except ghrest.NotFoundError as err:
        if '/contents/' not in path:
            return err, True
        first = err
    except ghrest.ApiError as err:
        return err, err.definitive
    # The contents API has answered 404 for a file present before and after
    # (cplieger/ci#838), so an absence is graded only once a second read agrees.
    REST.sleep(CONTENTS_404_RECHECK_SECONDS)
    try:
        return REST.request('GET', path), True
    except ghrest.NotFoundError:
        return first, True
    except ghrest.ApiError as err:
        return err, err.definitive


def gh_json_page(path):
    """One listing page under gh_retry's policy, as its Response; its
    ghrest.ApiError when the read failed. For walk_pages: a listing that cannot
    be read to its end grades nothing, so a page's failure is raised rather than
    answered."""
    r, _definitive = gh_retry(path)
    if isinstance(r, ghrest.ApiError):
        raise r
    return r


def page_list(url, resp, key=None):
    """The items one listing page carries, as ghrest.page_batch reads them: with
    `key`, the object envelope GitHub documents for that listing, else a bare
    list. ghrest.ApiError for a body that is no JSON or not that shape."""
    try:
        body = json.loads(resp.body)
    except ValueError:
        raise ghrest.ApiError(resp.status, f'GET {url}: the page is not JSON') from None
    return ghrest.page_batch(url, body, key)


def gh_pages(path, key=None, per_page=100, cap=10, *, missing_ok=False, unprocessable_ok=False):
    """gh_json's answer for a paged listing read to the end its `Link` header
    advertises: the items; None only for a 404 on its FIRST page when the caller
    passed `missing_ok`, the one answer GitHub gives for "not there", or for a
    422 on it when the caller passed `unprocessable_ok`, for a listing the
    account cannot have; API_ERROR for everything else that stops the walk: a
    403, a 422 the caller did not allow, a transient failure,
    a page that is not the listing's documented shape, an unusable continuation,
    a listing that did not end within `cap` pages, or any failure of a page
    after the first. A permission refusal graded as an empty set clears the
    checks that set feeds."""
    out, first = [], True
    try:
        for url, resp in ghrest.walk_pages(gh_json_page, path, per_page, cap):
            out.extend(page_list(url, resp, key))
            first = False
    except ghrest.NotFoundError:
        return None if first and missing_ok else API_ERROR
    except ghrest.ApiError as err:
        return None if first and unprocessable_ok and err.status == 422 else API_ERROR
    return out


def gh_json(path):
    """Parsed JSON on success; None on definitive absence or a body that is not
    JSON; API_ERROR on a transient failure that survived retries."""
    r, definitive = gh_retry(path)
    if not definitive:
        return API_ERROR
    if isinstance(r, ghrest.ApiError):
        return None
    try:
        return json.loads(r.body)
    except ValueError:
        return None


def gh_json_strict(path):
    """Parsed JSON on success; None on an HTTP 404 alone; API_ERROR on every
    other failure, a success body that is not JSON or is JSON null included.
    For a read whose absence arm grades something: a 403 or 422 must not pass
    as absence, and neither may a null body."""
    r, definitive = gh_retry(path)
    if not definitive:
        return API_ERROR
    if isinstance(r, ghrest.ApiError):
        return None if r.status == 404 else API_ERROR
    try:
        body = json.loads(r.body)
    except ValueError:
        return API_ERROR
    return API_ERROR if body is None else body


def api_status(path):
    """(ok, definitive) for endpoints that signal via HTTP status
    (204 enabled, 404 disabled)."""
    r, definitive = gh_retry(path)
    return not isinstance(r, ghrest.ApiError), definitive


def repo_api(name):
    return f'repos/{OWNER}/{name}'


def ci_api():
    """ci's API path, addressed by the id the run's listing gave it."""
    if not positive_id(RUN['ci_id']):
        raise RuntimeError('ci is read before the listing gave its id')
    return f'repositories/{RUN["ci_id"]}'


def file_text(api, path):
    """Decoded content of the file at `path` of the repository at API path
    `api`; '' when the file is absent (HTTP 404); None on any other failure or
    a body that is not a file (unknown — do not treat as absent)."""
    r, definitive = gh_retry(f'{api}/contents/{path}')
    if not definitive:
        return None
    if isinstance(r, ghrest.ApiError):
        return '' if r.status == 404 else None
    return decoded_file(r.body)


# A file definitively absent (HTTP 404), for a read where an empty file and a
# missing one grade differently.
ABSENT = object()


def present_file_text(api, path):
    """Decoded content of a present file at `path` of the repository at API
    path `api` ('' when it is empty); ABSENT on an HTTP 404 alone; None on every
    other failure, including a body that is not a base64 file that decodes, as
    for a file above 1 MB:
    https://docs.github.com/rest/repos/contents#get-repository-content"""
    r, definitive = gh_retry(f'{api}/contents/{path}')
    if not definitive:
        return None
    if isinstance(r, ghrest.ApiError):
        return ABSENT if r.status == 404 else None
    return decoded_file(r.body, strict=True)


def decoded_file(raw, strict=False):
    """A contents-API body's file text; None when the body is not a file. Content
    that does not decode is '' (file_text's contract), or None when `strict`,
    which also requires `encoding: base64` and refuses non-alphabet characters."""
    try:
        body = json.loads(raw)
    except ValueError:
        return None
    content = body.get('content') if isinstance(body, dict) else None
    if not isinstance(content, str):
        return None
    if strict and body.get('encoding') != 'base64':
        return None
    try:
        decoded = base64.b64decode(''.join(content.split()), validate=strict)
        return decoded.decode(errors='replace')
    except ValueError, UnicodeError:
        return None if strict else ''


AUDIT_UA = 'Mozilla/5.0 (compatible; ci-governance-audit)'


# Synced files with no per-repo content, keyed on a root Dockerfile as in
# classify-repos.py. Opt-in synced files are absent: no copy is not drift.
SYNCED_BYTE_IDENTICAL = {
    'scripts/repin-sha.sh': 'configs/repin-sha.sh',
    'scripts/collect-licenses.sh': 'configs/collect-licenses.sh',
}

_canonical_cache = {}
_canonical_lock = threading.Lock()


def canonical_text(path):
    """This repo's own copy of a synced canonical, read once per run.

    Read through the API rather than off disk on purpose: the audit compares
    against what is actually on ci's default branch, so a run from a feature
    branch or a stale checkout cannot report every repo as drifted against an
    unpublished canonical.
    """
    with _canonical_lock:
        if path not in _canonical_cache:
            _canonical_cache[path] = file_text(ci_api(), path)
        return _canonical_cache[path]


def expected_used_by_package(go_module, package_json_text, *, image):
    """The package a repo's "Used by" counter should represent, or None to
    skip the check.

    An image repo (root Dockerfile) is never imported, so its counter counts
    nothing and is skipped. Otherwise the root go.mod module path (a library
    major moves it, which is the drift being caught), else the npm package
    name (catches renames); a malformed package.json names nothing.
    """
    if image:
        return None
    if go_module:
        return go_module
    if not package_json_text:
        return None
    try:
        return (json.loads(package_json_text) or {}).get('name')
    except json.JSONDecodeError:
        return None


def used_by_package_scrape(name):
    """(current, selectable, definitive) for the repo's "Used by" counter, scraped from
    the public dependents page because no API exposes that setting. `current` is the
    package og:title names (None when it names none), `selectable` the package-switcher
    anchors (empty for a single package; an unindexed Go /vN path is often absent, so
    flag only drift the dropdown can fix). definitive=False: the page was unreadable,
    so skip the check and never infer drift.
    """
    url = f'https://github.com/{OWNER}/{name}/network/dependents'
    delay = 5
    for attempt in range(3):
        try:
            resp = ghrest.request('GET', url, headers={'User-Agent': AUDIT_UA}, timeout=30)
        except ghrest.ApiError:
            resp = None
        if resp is not None and resp.status == 404:
            return None, [], True
        if resp is not None and 200 <= resp.status < 300:
            body = resp.body.decode(errors='replace')
            m = re.search(
                r'property="og:title" content="Network Dependents '
                r'· [^"]+? · (.+?) repositories"',
                body,
            )
            names = set()
            for mm in re.finditer(
                r'href="/[^"]+/network/dependents\?package_id='
                r'[^"]+"[^>]*>(.*?)</a>',
                body,
                re.DOTALL,
            ):
                # anchor bodies may nest tags; reduce to text before judging
                text = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', mm.group(1))).strip()
                if text and not re.fullmatch(r'[\d,]+ Repositor(?:y|ies)', text):
                    names.add(text)
            return (m.group(1) if m else None), sorted(names), True
        if attempt == 2 or (resp is not None and resp.status not in (429, 502, 503)):
            break
        time.sleep(delay)
        delay *= 3
    return None, [], False


# How many of the newest tags of each shape are graded for provenance.
PROVENANCE_TAGS = 5
# Every publishing path creates the tag before its receipt, so a tag on a younger
# commit is not graded: an audit overlapping a release must not fail it.
RECEIPT_GRACE = timedelta(hours=2)


def tag_row(url, tg):
    """(name, commit sha) of one tag row; the sha is '' when the row names no
    commit sha, which provenance grading reports. ghrest.ApiError for a row
    with no text name, or a commit or sha of another type: a row read as an
    empty name drops out of lane grading instead of failing the read."""
    name = tg.get('name') if isinstance(tg, dict) else None
    commit = tg.get('commit') if isinstance(tg, dict) else None
    sha = (commit or {}).get('sha') if isinstance(commit, dict | None) else None
    if not (isinstance(name, str) and name) or not isinstance(commit, dict | None):
        raise ghrest.ApiError(None, f'GET {url}: a tag row has no name or a malformed commit')
    if not isinstance(sha, str | None):
        raise ghrest.ApiError(None, f'GET {url}: tag {name!r} has a malformed commit sha')
    return name, sha or ''


def tag_pages(api, sha_by_tag):
    """The tag listing of the repository at API path `api`, page by page, as
    tag-name lists for release_channels.collect_tags, recording each tag's commit as the pages are
    read. release_channels.TagListingTruncatedError when the walk hits its page
    cap, which keeps the tag model free of the HTTP client. ghrest.ApiError when
    a page could not be read or does not hold tag objects: a batch is checked
    whole before any of it is counted, so a bad continuation cannot pass for the
    end of the listing."""
    try:
        for url, resp in ghrest.walk_pages(
            gh_json_page,
            f'{api}/tags',
            release_channels.TAG_PAGE_SIZE,
            release_channels.TAG_PAGE_CAP,
        ):
            batch = [tag_row(url, tg) for tg in page_list(url, resp)]
            sha_by_tag.update(batch)
            yield [tag for tag, _sha in batch]
    except ghrest.PageCapError as err:
        raise release_channels.TagListingTruncatedError(str(err)) from None


def grade_stable_tags(tags, release_of):
    """(without_release, hand_made) over stable `tags`. `release_of(tag)` is the
    Release object, None when there is none, API_ERROR when unreadable (the tag
    is then skipped). A Release the release pipeline did not author means the
    tag and its Release were made by hand."""
    without, hand_made = [], []
    for tag in tags:
        rel = release_of(tag)
        if rel is API_ERROR:
            continue
        if rel is None:
            without.append(tag)
        elif not release_channels.release_is_pipeline_authored(rel):
            hand_made.append(tag)
    return without, hand_made


def tags_without_receipt(tagged, statuses_of, has_receipt=release_channels.has_tag_receipt):
    """The tags of `tagged` ([(tag, sha)]) whose commit statuses fail
    `has_receipt(tag, statuses)`. `statuses_of(sha)` is the commit's status
    list, API_ERROR when unreadable (the tag is then skipped)."""
    missing = []
    for tag, sha in tagged:
        if not sha:
            continue
        statuses = statuses_of(sha)
        if statuses is API_ERROR:
            continue
        if not has_receipt(tag, statuses):
            missing.append(tag)
    return missing


def commit_date(name, sha):
    """The committer date of `sha`; API_ERROR when unreadable or when the
    response carries no parsable date, since the grace interval is then unknown."""
    data = gh_json(f'repos/{OWNER}/{name}/commits/{sha}')
    if data is API_ERROR:
        return API_ERROR
    iso = (((data or {}).get('commit') or {}).get('committer') or {}).get('date')
    try:
        date = datetime.fromisoformat(iso)
    except TypeError, ValueError:
        return API_ERROR
    return date if date.tzinfo else API_ERROR


# A run can be re-run up to 30 days after it was created, and one attempt lasts
# at most 35 days, so a run created longer ago than both together plus the
# grace window can neither be running nor have ended within it:
# https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs
# https://docs.github.com/en/actions/reference/limits
RUN_SETTLED_AFTER = timedelta(days=30 + 35) + RECEIPT_GRACE
# Pages of release runs read back to that horizon before the answer is
# inconclusive; the busiest repository needs about 12.
RELEASE_RUN_PAGE_CAP = 30


def run_rows(url, resp):
    """The workflow runs one listing page carries: an object with an integer
    `total_count` and a `workflow_runs` list of objects. ghrest.ApiError for
    anything else."""
    try:
        body = json.loads(resp.body)
    except ValueError:
        body = None
    if not isinstance(body, dict) or type(body.get('total_count')) is not int:
        raise ghrest.ApiError(resp.status, f'GET {url}: the page is not a workflow-run listing')
    runs = ghrest.page_batch(url, body, 'workflow_runs')
    if not all(isinstance(r, dict) for r in runs):
        raise ghrest.ApiError(resp.status, f'GET {url}: the page is not a workflow-run listing')
    return runs


def run_time(run, field):
    when = datetime.fromisoformat(run[field])
    if not when.tzinfo:
        raise ValueError(f'{field} {run[field]!r} carries no time zone')
    return when


def release_in_flight(name, now):
    """Whether a run of the repo's release.yaml is unfinished, or ended within
    RECEIPT_GRACE; False for a repo without the workflow (the listing's 404);
    API_ERROR when a read failed or the runs back to RUN_SETTLED_AFTER did not
    fit in RELEASE_RUN_PAGE_CAP pages. A re-run keeps its run's creation time,
    so every run created within RUN_SETTLED_AFTER is read, not only the newest.
    A commit's age cannot stand in: a renumbered dev build tags an old commit.
    Other workflows are not read: the daily security dispatch says nothing about
    a tag."""
    path = f'repos/{OWNER}/{name}/actions/workflows/release.yaml/runs'
    first = True
    try:
        for url, resp in ghrest.walk_pages(gh_json_page, path, 100, RELEASE_RUN_PAGE_CAP):
            first = False
            for run in run_rows(url, resp):
                if not isinstance(run.get('status'), str):
                    return API_ERROR
                if run['status'] != 'completed':
                    return True
                if abs(now - run_time(run, 'updated_at')) < RECEIPT_GRACE:
                    return True
                if now - run_time(run, 'created_at') > RUN_SETTLED_AFTER:
                    return False
    except ghrest.NotFoundError:
        return False if first else API_ERROR
    except ghrest.ApiError:
        return API_ERROR
    except KeyError, TypeError, ValueError:
        return API_ERROR
    return False


def collect_version_tags(name, s, now=None, *, main_channel):
    now = now or datetime.now(UTC)
    live = release_in_flight(name, now)
    if live is API_ERROR:
        s['errors'].append('workflow runs unreadable (API); version tags not graded')
        return
    if live:
        s['version_tags_deferred'] = True
        return
    sha_by_tag = {}
    try:
        names_ = release_channels.collect_all_tags(tag_pages(repo_api(name), sha_by_tag))
    except release_channels.TagListingTruncatedError as err:
        s['errors'].append(f'tags listing truncated ({err}); version tags not graded')
        return
    except ghrest.ApiError:
        s['errors'].append('tags unreadable (API)')
        return

    unreadable = set()

    def release_of(tag):
        rel = gh_json(f'repos/{OWNER}/{name}/releases/tags/{tag}')
        if rel is API_ERROR:
            s['errors'].append(f'release for tag {tag} unreadable (API)')
            unreadable.add(tag)
        return rel

    def statuses_of(sha):
        data = gh_json(f'repos/{OWNER}/{name}/commits/{sha}/status?per_page=100')
        if data is API_ERROR:
            s['errors'].append(f'statuses of {sha[:12]} unreadable (API)')
            return API_ERROR
        statuses = (data or {}).get('statuses') or []
        total = (data or {}).get('total_count')
        if isinstance(total, int) and total > len(statuses):
            s['errors'].append(
                f'statuses of {sha[:12]} truncated at {len(statuses)}, so receipts not graded'
            )
            return API_ERROR
        return statuses

    def settled(tags):
        """The tags of `tags` whose commit is more than RECEIPT_GRACE from now
        in either direction; the younger ones are counted, a tag without a
        commit or with an unreadable one is skipped with an error."""
        kept = []
        for tag in tags:
            sha = sha_by_tag.get(tag, '')
            if not sha:
                s['errors'].append(f'tag {tag} carries no commit sha; not graded')
                continue
            date = commit_date(name, sha)
            if date is API_ERROR:
                s['errors'].append(f'commit of tag {tag} unreadable (API)')
            elif abs(now - date) < RECEIPT_GRACE:
                s['tags_in_grace'] += 1
            else:
                kept.append(tag)
        return kept

    # Each lane is graded on its own newest tags, so the whole listing is read.
    s['stable_tags_without_release'], s['hand_made_stable_tags'] = [], []
    s['dev_tags_without_receipt'] = []
    s['stable_tags_without_receipt'] = []
    s['tags_in_grace'] = 0

    def lane_releases(lane):
        """Whether `lane` still has a module on main, the branch stable runs
        release from. Only a live lane gets its receipt repaired (release-state.sh
        lane_keys), so a retired lane's last tag would stay a finding forever.
        A dev-only repo runs no stable release, so none of its lanes does."""
        if not main_channel:
            return False
        if not lane:
            return True
        unread = f'{lane}/go.mod on main unreadable (API), so its receipt is not graded'
        body = gh_json_strict(f'repos/{OWNER}/{name}/contents/{lane}/go.mod?ref=main')
        if body is API_ERROR:
            s['errors'].append(unread)
            return False
        if body is not None:
            return True
        # A missing ref also answers 404, so a repo without main must not read as retired.
        branch = gh_json_strict(f'repos/{OWNER}/{name}/branches/main')
        if branch is None:
            s['errors'].append(
                f'{name} has no main branch, so the receipt of lane {lane} is not graded'
            )
        elif branch is API_ERROR:
            s['errors'].append(unread)
        return False

    for lane, (stable, dev) in sorted(release_channels.tags_by_lane(names_).items()):
        graded = settled(stable[:PROVENANCE_TAGS])
        without, hand_made = grade_stable_tags(graded, release_of)
        s['stable_tags_without_release'] += without
        s['hand_made_stable_tags'] += hand_made
        s['dev_tags_without_receipt'] += tags_without_receipt(
            [(t, sha_by_tag.get(t, '')) for t in settled(dev[:PROVENANCE_TAGS])],
            statuses_of,
            release_channels.dev_tag_accounted,
        )
        # Only the highest: a receipt covers the history below it, so older
        # tags (every one made before the receipt existed) carry none.
        if (
            stable
            and stable[0] in graded
            and stable[0] not in {*without, *hand_made, *unreadable}
            and lane_releases(lane)
        ):
            s['stable_tags_without_receipt'] += tags_without_receipt(
                [(stable[0], sha_by_tag.get(stable[0], ''))],
                statuses_of,
                release_channels.has_completion_receipt,
            )


# The required gate, graded from the committed caller: the contract is in
# docs/workflows.md (the daily settings audit). The findings print in this public
# repository's run summary, so a finding quotes no value read from a caller, and
# the gate of a repo not proven public is not read.
GATE_CONTEXT = 'ci / validate'
# The workflow that calls the meta ci.yaml: the synced ci.yaml in every repo,
# self-ci.yaml in ci itself, which calls its own ci.yaml at the same commit.
CALLER = '.github/workflows/ci.yaml'
SELF_CALLER = '.github/workflows/self-ci.yaml'
SELF_USES = './.github/workflows/ci.yaml'
CALLER_TEMPLATE = Path(__file__).resolve().parent.parent / '.github/workflow-templates/ci.yml'
PIN = re.compile(rf'{re.escape(CI)}/\.github/workflows/ci\.yaml@([0-9a-f]{{40}})')
# YAML 1.2 nulls and booleans, as the all-strings reader returns them.
YAML_NULLS = {'', '~', 'null', 'Null', 'NULL'}
YAML_TRUE = {'true', 'True', 'TRUE'}
YAML_BOOLS = YAML_TRUE | {'false', 'False', 'FALSE'}
YAML_NUMBER = re.compile(
    r'[-+]?(\.[0-9]+|[0-9]+(\.[0-9]*)?)([eE][-+]?[0-9]+)?|0x[0-9a-fA-F]+|0o[0-7]+'
)
# GitHub's keys for a job that calls a reusable workflow, the other job keys,
# and its pull_request filters: a finding may name these, and only counts any
# other key.
CALL_JOB_KEYS = {
    'name',
    'uses',
    'with',
    'secrets',
    'needs',
    'if',
    'permissions',
    'concurrency',
    'strategy',
}
JOB_KEYS = CALL_JOB_KEYS | {
    'runs-on',
    'steps',
    'env',
    'defaults',
    'timeout-minutes',
    'continue-on-error',
    'container',
    'services',
    'outputs',
    'environment',
}
PULL_REQUEST_KEYS = {'types', 'branches', 'branches-ignore', 'paths', 'paths-ignore'}


@functools.cache
def caller_template_job():
    """jobs.ci of the synced caller this checkout ships."""
    return workflow_yaml.load(CALLER_TEMPLATE.read_text())['jobs']['ci']


def pull_request_problems(on, branch):
    """Why the `on:` value does not run the workflow for every pull request into
    `branch`: no trigger, an event-type or path filter, or a branch filter that
    leaves it out. Valid forms are a name, a list of names and a mapping."""
    if isinstance(on, str):
        on = [on]
    if isinstance(on, list):
        if not all(isinstance(event, str) for event in on):
            return ['on is a list with an entry that is not an event name']
        return [] if 'pull_request' in on else ['no pull_request trigger']
    if not isinstance(on, dict) or 'pull_request' not in on:
        return ['no pull_request trigger']
    pr = on['pull_request']
    if isinstance(pr, str) and pr in YAML_NULLS:
        return []
    if not isinstance(pr, dict):
        return ['on.pull_request is not a mapping']
    problems = [
        f'on.pull_request has {key}, so some pull requests get no check'
        for key in sorted(set(pr) & PULL_REQUEST_KEYS - {'branches'})
    ]
    if set(pr) - PULL_REQUEST_KEYS:
        problems.append(f'on.pull_request has {len(set(pr) - PULL_REQUEST_KEYS)} unknown keys')
    branches = pr.get('branches')
    if branches is None:
        return problems
    if not isinstance(branches, list) or not all(isinstance(b, str) for b in branches):
        problems.append('on.pull_request.branches is not a list of branch names')
    elif any(b.startswith('!') for b in branches):
        problems.append('on.pull_request.branches has an exclusion pattern')
    elif branch not in branches:
        problems.append(f'on.pull_request.branches does not list {branch}')
    return problems


def with_problems(given, inputs, at):
    """Why the `with:` value `given` does not fit the callee inputs `inputs`
    declared by `at`: an input it does not take, a required one missing, or a
    literal that is not of the declared boolean or number type. An expression
    is GitHub's to evaluate at run time."""
    if isinstance(given, str) and given in YAML_NULLS:
        given = {}
    if not isinstance(given, dict):
        return ['jobs.ci with is not a mapping']
    problems = []
    if set(given) - set(inputs):
        problems.append(f'jobs.ci passes {len(set(given) - set(inputs))} inputs {at} does not take')
    for key, decl in sorted(inputs.items()):
        decl = decl if isinstance(decl, dict) else {}
        if key not in given:
            if isinstance(decl.get('required'), str) and decl['required'] in YAML_TRUE:
                problems.append(f'jobs.ci does not pass {key}, which {at} requires')
            continue
        value, kind = given[key], decl.get('type')
        if not isinstance(value, str):
            problems.append(f'jobs.ci passes {key} a list or mapping, which {at} does not take')
        elif value.strip().startswith('${{') and value.strip().endswith('}}'):
            continue
        elif (kind == 'boolean' and value not in YAML_BOOLS) or (
            kind == 'number' and not YAML_NUMBER.fullmatch(value)
        ):
            problems.append(f'jobs.ci passes {key} a value that is not the {kind} {at} declares')
    return problems


def needs_ci(job):
    needs = job.get('needs') if isinstance(job, dict) else None
    return needs == 'ci' or (isinstance(needs, list) and 'ci' in needs)


def ci_job_problems(name, doc, callee):
    """Why jobs.ci in the parsed caller `doc` is not the standard call, or
    API_ERROR when a read it needs failed. `callee(pin)` gives the inputs of the
    ci.yaml the job calls (at the pin; at the caller's own commit in ci, where
    `pin` is None), a problem line, or API_ERROR."""
    jobs = doc.get('jobs')
    job = jobs.get('ci') if isinstance(jobs, dict) else None
    if not isinstance(job, dict):
        return ['no jobs.ci mapping']
    problems = []
    # A job beside ci is outside the required check, so it could fail and still
    # merge. In ci the release and its failure notice wait for ci.
    beside = [j for j in jobs if j != 'ci' and not (name == 'ci' and needs_ci(jobs[j]))]
    if beside:
        problems.append(f'jobs beside ci: {len(beside)} (their failure blocks no merge)')
    template = caller_template_job()
    extra = set(job) - set(template)
    problems += [
        f'jobs.ci has {key}, which the standard call has not' for key in sorted(extra & JOB_KEYS)
    ]
    if extra - JOB_KEYS:
        problems.append(f'jobs.ci has {len(extra - JOB_KEYS)} keys GitHub does not define')
    if job.get('permissions') != template['permissions']:
        problems.append(
            f'jobs.ci permissions are not {template["permissions"]}, which the called jobs need'
        )
    uses = job.get('uses')
    if name == 'ci':
        if uses != SELF_USES:
            return [*problems, f'jobs.ci uses is not {SELF_USES}']
        pin, at = None, 'ci.yaml at this commit'
    else:
        m = PIN.fullmatch(uses) if isinstance(uses, str) else None
        if not m:
            return [*problems, f"jobs.ci uses is not {CI}'s ci.yaml at a full commit sha"]
        pin = m.group(1)
        at = f'ci.yaml at {pin[:12]}'
    inputs = callee(pin)
    if inputs is API_ERROR:
        return API_ERROR
    if isinstance(inputs, str):
        return [*problems, inputs]
    return problems + with_problems(job.get('with', ''), inputs, at)


def caller_problems(name, text, branch, callee):
    """Every reason the committed caller `text` (ABSENT when there is none) on
    `branch` does not give each pull request into it a GATE_CONTEXT check: []
    when the construction holds, API_ERROR when a read it needs failed. `callee`
    is ci_job_problems'."""
    if text is ABSENT:
        return ['absent']
    try:
        doc = workflow_yaml.load(text)
    except workflow_yaml.RefusedError as err:
        where = f' at line {err.line}' if err.line else ''
        why = f' ({err.reason})' if err.reason else ''
        return [f'not parseable by the audit{where}{why}, so the gate is not proven']
    if not isinstance(doc, dict):
        return ['not a workflow mapping']
    job_problems = ci_job_problems(name, doc, callee)
    if job_problems is API_ERROR:
        return API_ERROR
    return pull_request_problems(doc.get('on'), branch) + job_problems


def callee_inputs_of(text):
    """The `on.workflow_call.inputs` mapping of a called ci.yaml's text ({} when
    it declares none), or a problem line when the audit cannot read it or it
    breaks gate_contract, which is what makes its `validate` check fail on any
    failed job it gates."""
    try:
        doc = workflow_yaml.load(text)
    except workflow_yaml.RefusedError:
        return 'is not a workflow the audit can read'
    broken = gate_contract.problems(doc)
    if broken:
        return f'breaks the validate contract ({broken[0]})'
    inputs = doc['on']['workflow_call'] or {}
    inputs = inputs.get('inputs', '') if isinstance(inputs, dict) else ''
    if isinstance(inputs, str) and inputs in YAML_NULLS:
        return {}
    return inputs if isinstance(inputs, dict) else 'declares inputs that are not a mapping'


def callee_at(ref, at):
    """callee_inputs_of ci's ci.yaml at `ref`, its problem line prefixed with
    `at`, or API_ERROR on a failed read."""
    text = present_file_text(ci_api(), f'{CALLER}?ref={ref}')
    if text is None:
        return API_ERROR
    if text is ABSENT:
        return f'{at} is absent'
    got = callee_inputs_of(text)
    return f'{at} {got}' if isinstance(got, str) else got


def own_callee(sha, _pin):
    """ci's own ci.yaml at `sha`, which ci's caller calls."""
    return callee_at(sha, 'ci.yaml at this commit')


# What compare/main...<pin> may answer for a commit of ci.
COMPARE_STATUSES = {'behind', 'identical', 'ahead', 'diverged'}
# A workflow's states and a repo's Actions policies, as GitHub documents them:
# https://docs.github.com/rest/actions/workflows#get-a-workflow
# https://docs.github.com/rest/actions/permissions#get-github-actions-permissions-for-a-repository
WORKFLOW_STATES = {
    'active',
    'deleted',
    'disabled_fork',
    'disabled_inactivity',
    'disabled_manually',
}
ACTIONS_POLICIES = {'all', 'local_only', 'selected'}
_callee_inputs = {}
_callee_locks = {}
_callee_guard = threading.Lock()


def callee_inputs(pin):
    """callee_at the pin when `pin` is on ci's main; a problem line when it is
    not, or is no commit there; API_ERROR on a failed read, which is not kept.
    Many repos share a pin, so each is read once per run, also when several
    workers ask at once."""
    with _callee_guard:
        lock = _callee_locks.setdefault(pin, threading.Lock())
    with lock:
        if pin in _callee_inputs:
            return _callee_inputs[pin]
        cmp = gh_json_strict(f'{ci_api()}/compare/main...{pin}?per_page=1')
        status = cmp.get('status') if isinstance(cmp, dict) else None
        known = isinstance(status, str) and status in COMPARE_STATUSES
        if cmp is not None and not known:
            return API_ERROR
        if cmp is None:
            # Not ci's: the value may be anything, so the finding does not quote it.
            got = f'jobs.ci uses a sha that is not a commit of {CI}'
        elif status not in ('behind', 'identical'):
            got = f'the pin {pin[:12]} is not on {CI} main'
        else:
            got = callee_at(pin, f'ci.yaml at {pin[:12]}')
            if got is API_ERROR:
                return API_ERROR
        _callee_inputs[pin] = got
        return got


def required_contexts(classic, rules):
    """context -> the app each of its requirements names, in the order first
    required (None: any app, which GitHub also writes as -1), from a branch's
    classic protection body and its effective ruleset rules. Each requirement
    binds on its own, so a context can carry several. Lists, so the settings
    dump stays JSON."""
    out = {}

    def add(ctx, app):
        apps = out.setdefault(ctx, [])
        app = None if app in (None, -1) else app
        if app not in apps:
            apps.append(app)

    rsc = (classic or {}).get('required_status_checks') or {}
    for c in rsc.get('checks') or []:
        add(c.get('context'), c.get('app_id'))
    for ctx in rsc.get('contexts') or []:
        if ctx not in out:
            out[ctx] = [None]
    for rule in rules:
        if rule.get('type') != 'required_status_checks':
            continue
        for c in (rule.get('parameters') or {}).get('required_status_checks') or []:
            add(c.get('context'), c.get('integration_id'))
    return out


def branch_head(name, branch):
    """The head commit sha of `branch`, or None when the read failed or did not
    give one."""
    head = gh_json_strict(f'repos/{OWNER}/{name}/branches/{branch}')
    commit = head.get('commit') if isinstance(head, dict) else None
    sha = commit.get('sha') if isinstance(commit, dict) else None
    return sha if isinstance(sha, str) and re.fullmatch(r'[0-9a-f]{40}', sha) else None


def collect_gates(name, s, classic):
    """s['gates']: graded branch -> {'sha', 'contexts', 'caller'}, or None when a
    read failed (already an [error]). 'caller' holds the construction problems
    of the branch's committed caller. `classic`: branch -> its classic
    protection body, None without one, or API_ERROR when its read failed
    (already an [error]). A private repo's gate is not read: the gate rule
    holds public repositories only."""
    s['gates'] = {}
    s['gate_workflow'] = s['actions_permissions'] = None
    if s['visibility'] != 'public':
        return
    caller = SELF_CALLER if name == 'ci' else CALLER
    for branch, prot in classic.items():
        rules = gh_pages(f'repos/{OWNER}/{name}/rules/branches/{branch}')
        if prot is API_ERROR or rules is API_ERROR:
            if rules is API_ERROR:
                s['errors'].append(f'{branch} rules unreadable (API), so its gate is not graded')
            s['gates'][branch] = None
            continue
        sha = branch_head(name, branch)
        text = present_file_text(repo_api(name), f'{caller}?ref={sha}') if sha else None
        problems = API_ERROR
        if text is not None:
            # ci's caller calls the ci.yaml of its own commit.
            callee = functools.partial(own_callee, sha) if name == 'ci' else callee_inputs
            problems = caller_problems(name, text, branch, callee)
        if problems is API_ERROR:
            s['errors'].append(f'{caller} on {branch} unreadable (API), so its gate is not graded')
            s['gates'][branch] = None
            continue
        s['gates'][branch] = {
            'sha': sha,
            'contexts': required_contexts(prot, rules),
            'caller': problems,
        }
    # Only a committed caller makes GitHub register the workflow.
    if any(row and row['caller'] != ['absent'] for row in s['gates'].values()):
        wf = gh_json_strict(f'repos/{OWNER}/{name}/actions/workflows/{caller.rsplit("/", 1)[1]}')
        perms = gh_json_strict(f'repos/{OWNER}/{name}/actions/permissions')
        state = wf.get('state') if isinstance(wf, dict) else None
        enabled = perms.get('enabled') if isinstance(perms, dict) else None
        policy = perms.get('allowed_actions') if isinstance(perms, dict) else None
        if not (
            isinstance(state, str)
            and state in WORKFLOW_STATES
            and isinstance(enabled, bool)
            and (not enabled or (isinstance(policy, str) and policy in ACTIONS_POLICIES))
        ):
            s['errors'].append('Actions state unreadable (API), so the gate workflow is not graded')
        else:
            s['gate_workflow'] = wf.get('state')
            s['actions_permissions'] = perms


def gate_findings(s):
    """HARD and WARN lines for each graded branch's required checks: the
    standard gate proven by construction, and every other context a WARN to
    check by hand. A repo not proven public has none (collect_gates)."""
    hard, warn = [], []
    if s['visibility'] != 'public':
        return hard, warn
    caller = SELF_CALLER if s['name'] == 'ci' else CALLER
    rows = {branch: row for branch, row in (s.get('gates') or {}).items() if row is not None}
    for branch, row in rows.items():
        ctxs = row['contexts']
        apps = set(ctxs.get(GATE_CONTEXT) or ()) if GATE_CONTEXT in ctxs else None
        if apps is None:
            hard.append(f"{branch} does not require '{GATE_CONTEXT}'")
        elif apps - {ACTIONS_APP_ID, None}:
            other = min(a for a in apps if a not in (ACTIONS_APP_ID, None))
            hard.append(
                f"required check '{GATE_CONTEXT}' on {branch} is pinned to app_id={other}, "
                f'so the GitHub Actions check ({ACTIONS_APP_ID}) cannot satisfy it'
            )
        elif apps == {None}:
            # A rule that pins the context to Actions binds every report of it,
            # whatever another rule accepts, so only no pin at all is a finding.
            hard.append(
                f"required check '{GATE_CONTEXT}' on {branch} accepts any app "
                f'(want {ACTIONS_APP_ID} = GitHub Actions)'
            )
        hard += [f'{caller} on {branch} at {row["sha"][:8]}: {p}' for p in row['caller']]
        warn += [
            f"required context '{ctx}' on {branch}: not verifiable, check by hand"
            for ctx in sorted(set(ctxs) - {GATE_CONTEXT})
        ]
    if rows:
        if s.get('gate_workflow') not in (None, 'active'):
            hard.append(f'{caller} workflow is {s["gate_workflow"]} (want active)')
        perms = s.get('actions_permissions') or {}
        allowed = perms.get('allowed_actions')
        if perms.get('enabled') is False:
            hard.append('GitHub Actions is disabled, so no pull request gets a check')
        elif allowed in ('local_only', 'selected'):
            # Also for ci's own local call: the jobs it runs use actions.
            warn.append(
                f'Actions allows {allowed.replace("_", " ")} actions: '
                f'check by hand that the call to {CI} is allowed'
            )
    return hard, warn


def collect_rulesets(name, s):
    """Every repository ruleset in full: the list endpoint returns only id, name
    and enforcement, and both the bypass actors (the stale-app rot class) and
    the two-channel comparison need the body. One failed read leaves the three
    ruleset keys None, so compliance() grades no ruleset finding from a partial
    list; a present ruleset must never be reported missing off a flaky read."""
    s['custom_rulesets'] = []
    s['ruleset_bypass_actors'] = []  # (ruleset_name, actor_type, actor_id, bypass_mode)
    s['rulesets_full'] = {}
    rulesets = gh_pages(f'repos/{OWNER}/{name}/rulesets', missing_ok=True)
    if rulesets is API_ERROR:
        s['errors'].append('rulesets unreadable (API); rulesets not graded')
        s['custom_rulesets'] = s['ruleset_bypass_actors'] = s['rulesets_full'] = None
        return
    for rs in rulesets if isinstance(rulesets, list) else []:
        rname = rs.get('name', '')
        full = gh_json(f'repos/{OWNER}/{name}/rulesets/{rs.get("id")}')
        if full is API_ERROR:
            s['errors'].append(f"ruleset '{rname}' unreadable (API); rulesets not graded")
            s['custom_rulesets'] = s['ruleset_bypass_actors'] = s['rulesets_full'] = None
            return
        full = full or {}
        s['rulesets_full'][rname] = full
        if rname not in MANAGED_RULESETS:
            s['custom_rulesets'].append({'name': rname, 'enforcement': full.get('enforcement')})
        for a in full.get('bypass_actors') or []:
            s['ruleset_bypass_actors'].append(
                (rname, a.get('actor_type'), a.get('actor_id'), a.get('bypass_mode'))
            )


VISIBILITY_UNRESOLVED = (
    'visibility unresolved (the listing and the settings do not give one answer), '
    'so the repository is not graded'
)


def answer_visibility(answer):
    """'public' for a listing row or settings answer giving visibility public
    and private false, 'private' for one giving another visibility and private
    true, 'unresolved' for anything else."""
    visibility, private = answer.get('visibility'), answer.get('private')
    if visibility == 'public' and private is False:
        return 'public'
    if visibility in ('private', 'internal') and private is True:
        return 'private'
    return 'unresolved'


def visibility_of(meta, repo):
    """The repo's visibility when the listing row `meta` and the settings
    `repo` give the same one for the same repository id, else 'unresolved'.
    Which rules apply depends on it, so an unresolved repo is not graded."""
    listed, read = answer_visibility(meta), answer_visibility(repo)
    same = positive_id(meta.get('id')) and meta['id'] == repo['id']
    return listed if listed == read and same else 'unresolved'


SETTINGS_UNREADABLE = 'repo settings unreadable (API)'
SETTINGS_DENIED = (
    'repo settings refused (HTTP 401 or 403): the audit token cannot read this '
    "repository; AUDIT_PAT must be a classic PAT with the 'repo' scope that reaches it"
)
SETTINGS_UNUSABLE = 'repo settings unusable (no settings object with a repository id)'
MERGE_MODEL_HIDDEN = (
    "merge-model fields not exposed to this token (it needs a classic PAT with the 'repo' "
    'scope), so the merge model is not graded'
)


def positive_id(value):
    return type(value) is int and value > 0


def repo_settings(name):
    """(settings, None) when the repo's settings read answers a JSON object
    with a positive int id, else (None, the fixed error that leaves the repo
    ungraded)."""
    r, definitive = gh_retry(f'repos/{OWNER}/{name}')
    if isinstance(r, ghrest.ApiError):
        denied = definitive and r.status in (401, 403)
        return None, SETTINGS_DENIED if denied else SETTINGS_UNREADABLE
    try:
        body = json.loads(r.body)
    except ValueError:
        body = None
    usable = isinstance(body, dict) and positive_id(body.get('id'))
    return (body, None) if usable else (None, SETTINGS_UNUSABLE)


def collect(meta):
    """Gather the full governance-relevant settings surface for one repo.

    s["errors"] records every check whose API reads failed transiently after
    retries; compliance() skips those checks instead of failing them, and
    main() reports them as [error] with exit 2.
    """
    name = meta['name']
    s = {'name': name, 'infra': name in INFRA, 'errors': [], 'fatal': False}
    repo, error = repo_settings(name)
    if error:
        # Without the repo object there is nothing meaningful to audit.
        s['errors'].append(error)
        s['fatal'] = True
        s.update({'visibility': 'unresolved', 'admin_visible': False})
        return s
    s['visibility'] = visibility_of(meta, repo)
    s['repo_id'] = repo['id']
    if s['visibility'] == 'unresolved':
        s['errors'].append(VISIBILITY_UNRESOLVED)
        s['fatal'] = True
        s['admin_visible'] = False
        return s
    branch = repo.get('default_branch') or 'main'
    s['default_branch'] = branch
    s['two_channel'] = release_channels.is_two_branch(repo)
    s['main_channel'] = release_channels.has_main_channel(repo)
    # Only a classic `repo`-scope token gets the merge-model fields; a fine-grained
    # one, admin or not, gets none, so their presence is the guard.
    s['admin_visible'] = all(k in repo for k in GOV_HARD)
    if not s['admin_visible']:
        s['errors'].append(MERGE_MODEL_HIDDEN)
    for k in (
        'allow_merge_commit',
        'allow_squash_merge',
        'allow_rebase_merge',
        'allow_auto_merge',
        'delete_branch_on_merge',
        'has_wiki',
        'has_projects',
        'has_issues',
        'has_discussions',
        'allow_update_branch',
        'web_commit_signoff_required',
        'squash_merge_commit_title',
        'squash_merge_commit_message',
    ):
        s[k] = repo.get(k)
    lic = repo.get('license')
    s['license'] = lic.get('spdx_id') if lic else None
    desc = (repo.get('description') or '').strip()
    s['desc_present'] = bool(desc)
    s['desc_len'] = len(desc)
    s['topics'] = repo.get('topics') or []

    sa = repo.get('security_and_analysis') or {}
    s['secret_scanning'] = (sa.get('secret_scanning') or {}).get('status')
    s['secret_scanning_push_protection'] = (sa.get('secret_scanning_push_protection') or {}).get(
        'status'
    )
    s['dependabot_security_updates'] = (sa.get('dependabot_security_updates') or {}).get('status')

    ok, definitive = api_status(f'repos/{OWNER}/{name}/vulnerability-alerts')
    s['vuln_alerts'] = ok if definitive else None
    if not definitive:
        s['errors'].append('vulnerability-alerts unreadable (API)')

    pvr = gh_json(f'repos/{OWNER}/{name}/private-vulnerability-reporting')
    if pvr is API_ERROR:
        s['private_vuln_reporting'] = None
        s['errors'].append('private-vulnerability-reporting unreadable (API)')
    else:
        s['private_vuln_reporting'] = bool((pvr or {}).get('enabled'))

    # Strict: a 403 must not read as an unprotected branch.
    prot = gh_json_strict(f'repos/{OWNER}/{name}/branches/{branch}/protection')
    if prot is API_ERROR:
        prot = None
        s['has_protection'] = None
        s['errors'].append('branch protection unreadable (API)')
    else:
        s['has_protection'] = isinstance(prot, dict) and 'url' in prot
    # Branch -> classic protection body for the gate (collect_gates).
    classic = {
        branch: API_ERROR
        if s['has_protection'] is None
        else (prot if s['has_protection'] else None)
    }
    if s['has_protection']:
        rsc = prot.get('required_status_checks') or {}
        s['strict'] = rsc.get('strict')
        s['enforce_admins'] = (prot.get('enforce_admins') or {}).get('enabled')
        s['allow_force_pushes'] = (prot.get('allow_force_pushes') or {}).get('enabled')
        s['allow_deletions'] = (prot.get('allow_deletions') or {}).get('enabled')
        # The standard sets none of these, so each is drift or, below, breakage.
        reviews = prot.get('required_pull_request_reviews')
        s['required_reviews_present'] = reviews is not None
        s['required_review_count'] = (reviews or {}).get('required_approving_review_count', 0)
        s['required_conversation_resolution'] = (
            prot.get('required_conversation_resolution') or {}
        ).get('enabled')
        s['required_linear_history'] = (prot.get('required_linear_history') or {}).get('enabled')
        s['required_signatures'] = (prot.get('required_signatures') or {}).get('enabled')
        s['lock_branch'] = (prot.get('lock_branch') or {}).get('enabled')
        s['push_restrictions'] = prot.get('restrictions') is not None
    else:
        s['strict'] = s['enforce_admins'] = s['allow_force_pushes'] = s['allow_deletions'] = None
        s['required_reviews_present'] = s['push_restrictions'] = False
        s['required_review_count'] = 0
        s['required_conversation_resolution'] = s['required_linear_history'] = None
        s['required_signatures'] = s['lock_branch'] = None

    # A two-channel repo's main is governed by its ruleset alone.
    s['main_protection'] = None
    if s['main_channel']:
        mprot = gh_json_strict(f'repos/{OWNER}/{name}/branches/main/protection')
        if mprot is API_ERROR:
            s['errors'].append('main branch protection unreadable (API)')
        else:
            s['main_protection'] = isinstance(mprot, dict) and 'url' in mprot
        if branch != 'main':
            classic['main'] = mprot if mprot is API_ERROR or s['main_protection'] else None

    collect_rulesets(name, s)

    # The newest tags of each shape need the pipeline's receipt, or a hand-made
    # tag becomes git-cliff's version base.
    s['stable_tags_without_release'] = []
    s['hand_made_stable_tags'] = []
    s['dev_tags_without_receipt'] = []
    if s['two_channel']:
        collect_version_tags(name, s, main_channel=s['main_channel'])

    wperm = gh_json(f'repos/{OWNER}/{name}/actions/permissions/workflow')
    if wperm is API_ERROR:
        s['default_workflow_permissions'] = None
        s['workflows_can_approve_prs'] = None
        s['errors'].append('actions workflow permissions unreadable (API)')
    else:
        wperm = wperm or {}
        s['default_workflow_permissions'] = wperm.get('default_workflow_permissions')
        s['workflows_can_approve_prs'] = wperm.get('can_approve_pull_request_reviews')

    wf = gh_json(f'repos/{OWNER}/{name}/contents/.github/workflows')
    if wf is API_ERROR:
        s['has_codeql'] = s['has_security_scan'] = None
        s['release_caller'] = s['own_publisher'] = s['perf_trend'] = None
        s['errors'].append('workflow listing unreadable (API)')
    else:
        wf_names = {f['name'] for f in wf} if isinstance(wf, list) else set()
        s['has_codeql'] = bool({'codeql.yml', 'codeql.yaml'} & wf_names)
        s['has_security_scan'] = bool({'security.yml', 'security.yaml'} & wf_names)
        s['release_caller'] = bool({'release.yaml', 'release.yml'} & wf_names)
        s['own_publisher'] = bool({'publish.yaml', 'publish.yml'} & wf_names)
        s['perf_trend'] = 'perf-trend.yaml' in wf_names

    # Surface probes as in classify-repos.py: go.mod and package.json are read for
    # their text below, the Dockerfile for its presence.
    probe_texts = {}
    for probe_file in ('go.mod', 'package.json', 'Dockerfile'):
        txt = file_text(repo_api(name), probe_file)
        probe_texts[probe_file] = txt
        if txt is None:
            s['errors'].append(f'{probe_file} probe unreadable (API)')
    dockerfile = probe_texts['Dockerfile']
    s['has_dockerfile'] = None if dockerfile is None else bool(dockerfile)
    s['root_manifests'] = {p: probe_texts[p] for p in ('go.mod', 'package.json')}

    # Used-by counter: the selection is scraped (no API), on public repos only;
    # expected_used_by_package owns which package that should be.
    m = re.search(r'^module\s+(\S+)', probe_texts.get('go.mod') or '', re.MULTILINE)
    s['go_module'] = m.group(1) if m else None
    s['expected_package'] = expected_used_by_package(
        s['go_module'], probe_texts.get('package.json'), image=bool(s['has_dockerfile'])
    )
    s['used_by_package'] = None
    s['used_by_selectable'] = []
    s['used_by_attempted'] = False
    s['used_by_readable'] = False
    if s['expected_package'] and s['visibility'] == 'public':
        s['used_by_attempted'] = True
        pkg, selectable, definitive = used_by_package_scrape(name)
        s['used_by_readable'] = definitive
        s['used_by_package'] = pkg
        s['used_by_selectable'] = selectable

    # A committed dependabot.yml enables Dependabot VERSION update PRs, which
    # compete with Renovate (the settings twin of the security-updates check).
    dep_txt = file_text(repo_api(name), '.github/dependabot.yml')
    if dep_txt is None:
        s['has_dependabot_yml'] = None
        s['errors'].append('dependabot.yml probe unreadable (API)')
    else:
        s['has_dependabot_yml'] = bool(dep_txt)

    collect_dockerhub_secrets(name, s)

    # Synced copies that must be byte-identical to their canonical: an edit to
    # one is lost on the next sync, so it is reported here first.
    s['synced_drift'] = []
    for dest, canon_path in SYNCED_BYTE_IDENTICAL.items():
        if not s.get('has_dockerfile'):
            continue
        canon = canonical_text(canon_path)
        got = file_text(repo_api(name), dest)
        if canon is None or got is None:
            s['errors'].append(f'{dest} byte-identity probe unreadable (API)')
        elif got and got != canon:
            s['synced_drift'].append(dest)

    # One README read serves every docs check; public repos only.
    s['readme_text'] = None
    s['compose_example'] = None
    if s['visibility'] == 'public':
        rd = gh_json(f'repos/{OWNER}/{name}/contents/README.md')
        if rd is API_ERROR:
            s['errors'].append('README.md unreadable (API)')
        elif isinstance(rd, dict) and rd.get('content') is not None:
            try:
                s['readme_text'] = base64.b64decode(''.join(rd['content'].split())).decode(
                    errors='replace'
                )
            except ValueError, UnicodeError:
                s['readme_text'] = ''
        else:
            s['readme_text'] = ''  # definitively absent
        if s.get('has_dockerfile'):
            comp = file_text(repo_api(name), 'compose.yaml')
            if comp is None:
                s['errors'].append('compose.yaml probe unreadable (API)')
            else:
                s['compose_example'] = bool(comp)

    collect_gates(name, s, classic)

    # Renovate reaches every repo through the inherited config in .github, so only
    # that file is graded, HARD: without it every repo runs with no preset.
    if name == '.github':
        inherited = file_text(repo_api(name), 'org-inherited-config.json')
        if inherited is None:
            s['renovate_preset'] = None
            s['errors'].append('org-inherited-config.json unreadable (API)')
        else:
            s['renovate_preset'] = PRESET in inherited
    else:
        s['renovate_preset'] = None  # N/A — nothing per-repo to grade
    if s['two_channel']:
        collect_renovate_config(name, branch, s)

    # Every active hook pointing at the orchestrator, with the fields graded later;
    # webhook_readable tells "no hook" from "hooks unreadable" (a global skip).
    s['webhook_readable'] = False
    s['webhooks'] = []
    if WEBHOOK_HOST:
        hooks = gh_pages(f'repos/{OWNER}/{name}/hooks', missing_ok=True)
        if hooks is API_ERROR:
            hooks = None
            s['errors'].append('webhooks unreadable (API)')
        if isinstance(hooks, list):
            s['webhook_readable'] = True
            for h in hooks:
                cfg = h.get('config') or {}
                if WEBHOOK_HOST not in (cfg.get('url') or '') or not h.get('active'):
                    continue
                code = (h.get('last_response') or {}).get('code')
                s['webhooks'].append(
                    {
                        'events': sorted(h.get('events') or []),
                        'content_type': cfg.get('content_type'),
                        'insecure_ssl': str(cfg.get('insecure_ssl', '')),
                        'has_secret': bool(cfg.get('secret')),
                        'bad_delivery': code if isinstance(code, int) and code >= 400 else None,
                    }
                )
    return s


GO_FIRST_PARTY = f'github.com/{OWNER}/'
NPM_SCOPE = f'@{OWNER}/'
NPM_DEPENDENCY_KEYS = (
    'dependencies',
    'devDependencies',
    'peerDependencies',
    'optionalDependencies',
)
# The TS halves of the owner's go repo lanes: the package at <lane>/web, which
# release.yaml publishes at the lane's version, so its lane's tags grade it.
NPM_LANE_HALVES = {f'{NPM_SCOPE}{name}': ('go', name) for name in ('httpwire', 'keyenc', 'sse')}
MANIFESTS = ('go.mod', 'package.json')
# Go skips testdata and directories starting with '.' or '_' when it walks a
# module tree; vendor and node_modules hold other modules' manifests.
SKIPPED_DIRS = ('vendor', 'node_modules', 'testdata')
GO_MAJOR_SUFFIX = re.compile(r'v([2-9]|[1-9]\d+)')
# One version or one caret, tilde or x-range: each pins a single major. A lower
# bound alone admits every later major, so it never pins one behind.
NPM_SINGLE_MAJOR = re.compile(r'[\^~=]?v?(\d+)(?:\.(?:\d+|[xX*])){0,2}(?:-[0-9A-Za-z.-]+)?')


def manifest_paths(tree):
    """The go.mod and package.json paths in a recursive tree listing that the
    repository builds with."""
    paths = []
    for entry in tree:
        *dirs, base = (entry.get('path') or '').split('/')
        if entry.get('type') != 'blob' or base not in MANIFESTS:
            continue
        if any(d in SKIPPED_DIRS or d.startswith(('.', '_')) for d in dirs):
            continue
        paths.append('/'.join([*dirs, base]))
    return sorted(paths)


def go_requirements(text):
    """The module paths go.mod `text` requires, single-line and block forms,
    minus those a replace directive points at a local directory."""
    required, local, block = [], set(), None
    for raw in text.splitlines():
        line = raw.split('//', 1)[0].strip()
        if not line:
            continue
        if block and line == ')':
            block = None
            continue
        verb, rest = (block, line) if block else [*line.split(None, 1), ''][:2]
        if rest == '(':
            block = verb
            continue
        words = rest.split()
        if verb == 'require' and words:
            required.append(words[0].strip('"'))
        elif verb == 'replace' and '=>' in words:
            target = words[words.index('=>') + 1 :]
            if target and target[0].strip('"').startswith(('./', '../', '/')):
                local.add(words[0].strip('"'))
    return [p for p in required if p not in local]


def go_module_target(path):
    """(repo, lane, major) a first-party module path names, major None below
    v2, which carries no suffix; None for any other path."""
    if not path.startswith(GO_FIRST_PARTY):
        return None
    repo, *rest = path[len(GO_FIRST_PARTY) :].split('/')
    major = None
    if rest and GO_MAJOR_SUFFIX.fullmatch(rest[-1]):
        major = int(rest.pop()[1:])
    return repo, '/'.join(rest), major


def npm_requirements(text):
    """[(name, range)] of every first-party dependency in package.json
    `text`; None when it is not a JSON object."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    found = []
    for key in NPM_DEPENDENCY_KEYS:
        deps = data.get(key)
        for dep, spec in deps.items() if isinstance(deps, dict) else ():
            if dep.startswith(NPM_SCOPE) and isinstance(spec, str) and (dep, spec) not in found:
                found.append((dep, spec))
    return found


def npm_major(spec):
    """The one major an npm range pins; None when it pins none, as a lower
    bound alone, a compound range, an alias, a path or a URL do."""
    m = NPM_SINGLE_MAJOR.fullmatch(spec.strip())
    return int(m.group(1)) if m else None


def latest_stable_majors(name, repo_id):
    """{lane: latest stable major} from the tag listing of the repository with
    id `repo_id`, the root lane being ''; a string naming the failure when the
    listing is unusable. Read by id, so a name reassigned during the run cannot
    answer for `name`."""
    try:
        tags = release_channels.collect_all_tags(tag_pages(f'repositories/{repo_id}', {}))
        majors = {
            lane: release_channels.semver_key(stable[0].rsplit('/', 1)[-1])[0]
            for lane, (stable, _dev) in release_channels.tags_by_lane(tags).items()
            if stable
        }
    except release_channels.TagListingTruncatedError as err:
        return f'tags of {name} truncated ({err})'
    except ghrest.ApiError:
        return f'tags of {name} unreadable (API)'
    except Exception:  # one dependency's failure must not stop the run
        return f'tags of {name} unreadable'
    return majors


def manifest_tree(name, branch, s):
    """The manifest paths on `branch`; [] for a repository without a commit;
    None, with an error line, when the tree is unreadable or truncated."""
    r, definitive = gh_retry(f'{repo_api(name)}/git/trees/{branch}?recursive=1')
    if isinstance(r, ghrest.ApiError):
        if definitive and r.status in (404, 409):
            return []
        s['errors'].append('file tree unreadable (API), so first-party majors not graded')
        return None
    try:
        body = json.loads(r.body)
    except ValueError:
        body = None
    if not isinstance(body, dict) or not isinstance(body.get('tree'), list):
        s['errors'].append('file tree unreadable (API), so first-party majors not graded')
        return None
    if body.get('truncated'):
        s['errors'].append('file tree truncated, so first-party majors not graded')
        return None
    return manifest_paths(body['tree'])


def manifest_targets(path, text, s):
    """[(shown requirement, repo, lane, major)] of every first-party requirement
    in manifest `text` at `path`."""
    targets = []
    if path.rsplit('/', 1)[-1] == 'go.mod':
        for mod in go_requirements(text):
            target = go_module_target(mod)
            if target:
                targets.append((mod, *target))
    else:
        deps = npm_requirements(text)
        if deps is None:
            s['errors'].append(f'{path} is not a JSON object, so its first-party majors not graded')
            return []
        for dep, spec in deps:
            major = npm_major(spec)
            if major is not None:
                home = NPM_LANE_HALVES.get(dep, (dep[len(NPM_SCOPE) :], ''))
                targets.append((f'{dep} {spec}', *home, major))
    return targets


def collect_requirements(s):
    """s["requirements"]: one record per first-party requirement on the default
    branch, graded after the run's proof pass (requirement_findings). A failed
    read is an error line and records nothing it covers."""
    s['requirements'] = []
    paths = manifest_tree(s['name'], s['default_branch'], s)
    root = s.get('root_manifests') or {}
    for path in paths or []:
        text = root.get(path)
        if path in root and text is None:
            continue  # collect() recorded the unreadable root file
        if not text:
            # file_text reads an undecodable body as '', so only a non-empty
            # root read is reused.
            text = present_file_text(repo_api(s['name']), path)
        if text is None or text is ABSENT:
            s['errors'].append(f'{path} unreadable (API), so its first-party majors not graded')
            continue
        s['requirements'] += [
            {'path': path, 'shown': shown, 'repo': repo, 'lane': lane, 'major': major}
            for shown, repo, lane, major in manifest_targets(path, text, s)
        ]


def requirement_findings(s, proofs, majors):
    """s["stale_majors"] and error lines from s["requirements"]: a requirement
    whose major is below its target's latest stable one warns. A target's tags
    are consulted only when the proof pass proved it public, and every other
    target gives the one line, so a public line never tells an absent repository
    from a private one. One of MOVING_LIBRARIES that is not listed gives none."""
    s['stale_majors'] = []
    for r in s.get('requirements') or []:
        at = f'{r["path"]}: requires {r["shown"]}'
        if r['repo'] in MOVING_LIBRARIES and r['repo'] not in proofs:
            continue
        if proofs.get(r['repo']) is not True:
            s['errors'].append(f'{at}, which names no public {OWNER} repository')
            continue
        got = majors[r['repo']]
        if isinstance(got, str):
            s['errors'].append(f'{r["path"]}: {r["shown"]} not graded, because {got}')
            continue
        newest = got.get(r['lane'])
        # No suffix is a v0 or v1 path, current until a v2 exists.
        required = 1 if r['major'] is None else r['major']
        if newest is not None and required < newest:
            s['stale_majors'].append(f'{at}, latest is v{newest}')


# GitHub's lookup order; the first file present is the only one it reads:
# https://docs.github.com/repositories/managing-your-repositorys-settings-and-features/customizing-your-repository/about-code-owners#codeowners-file-location
CODEOWNERS_PATHS = ('.github/CODEOWNERS', 'CODEOWNERS', 'docs/CODEOWNERS')


def wildcard_owners(text):
    """The owners of a CODEOWNERS file's last `*` rule; [] when it has none.
    The last matching rule wins, so a later `*` line replaces an earlier one."""
    owners = []
    for line in text.splitlines():
        words = line.split('#', 1)[0].split()
        if words and words[0] == '*':
            owners = words[1:]
    return owners


def collect_codeowners(s):
    """s["codeowners_wildcard"]: the path of the CODEOWNERS file GitHub uses
    when its last `*` rule names the owner, else None. An unreadable file is an
    error line, and an empty one ends the lookup: a later location cannot stand
    in for either."""
    s['codeowners_wildcard'] = None
    for path in CODEOWNERS_PATHS:
        text = present_file_text(repo_api(s['name']), path)
        if text is ABSENT:
            continue
        if text is None:
            s['errors'].append(f'{path} unreadable (API)')
        elif f'@{OWNER}' in (o.lower() for o in wildcard_owners(text)):
            s['codeowners_wildcard'] = path
        return


def codeowners_warning(path):
    return (
        f"{path}: '*' requests review from @{OWNER} on every pull request, "
        'bot-authored ones included'
    )


def compliance(s):
    """Return (hard_failures, warnings, accepted) for one repo's settings dict.

    Checks whose underlying API read failed (value None + an s["errors"]
    entry) are skipped — an API error must never masquerade as
    non-compliance. `accepted` holds warnings matched by the ACCEPTED table:
    known, documented deviations that would otherwise be permanent noise.
    """
    hard, warn = [], []
    if s.get('fatal'):
        return hard, warn, []

    two_channel = bool(s.get('two_channel'))
    main_channel = two_channel and bool(s.get('main_channel'))
    channel_rulesets = CHANNEL_RULESETS if main_channel else ('dev',)
    # collect() records the token hiding the merge model as an error.
    if s.get('admin_visible'):
        for k, exp in GOV_HARD.items():
            if s.get(k) != exp:
                hard.append(f'{k}={s.get(k)} (want {exp})')
    for k, exp in GOV_SOFT.items():
        if s.get(k) != exp:
            warn.append(f'{k}={s.get(k)} (want {exp})')

    if s['default_branch'] == 'dev' and s['name'] in release_channels.SINGLE_MAIN_REPOS:
        hard.append(
            f'default_branch=dev on a single-main repo (want main; {s["name"]} publishes from main directly)'
        )
    elif (
        s['default_branch'] == 'dev'
        and s['visibility'] == 'private'
        and s['name'] not in PRIVATE_ON_DEV
    ):
        hard.append(
            'default_branch=dev on a private repo (want main, because the two-branch model enrols public repos only)'
        )
    elif s['default_branch'] not in ('main', 'dev'):
        hard.append(
            f'default_branch={s["default_branch"]} (want dev, or main for a private or single-main repo)'
        )
    # A public main-default repo outside SINGLE_MAIN_REPOS: a release.yaml
    # caller is HARD because release.yaml refuses it and so it publishes
    # nothing; one publishing through its own publish.yaml only lacks the listing.
    if (
        s['default_branch'] == 'main'
        and s['visibility'] == 'public'
        and s['name'] not in release_channels.SINGLE_MAIN_REPOS
    ):
        if s.get('release_caller'):
            hard.append(
                'default_branch=main with a release.yaml caller '
                '(want dev, because release.yaml publishes only from a dev default)'
            )
        elif s.get('own_publisher'):
            warn.append(
                'default_branch=main publishing through its own publish.yaml '
                '(list the repo in SINGLE_MAIN_REPOS)'
            )

    # Public repos only; the expected license is per repo (LICENSE_OVERRIDES).
    if s['visibility'] == 'public':
        want = LICENSE_OVERRIDES.get(s['name'], LICENSE_DEFAULT)
        if s['license'] is None:
            hard.append('license missing')
        elif s['license'] != want:
            warn.append(f'license {s["license"]} (want {want})')

    for dest in s.get('synced_drift') or []:
        warn.append(
            f'{dest} differs from its canonical in {CI} '
            '(synced file, edit the canonical — the next sync overwrites this copy)'
        )
    warn += s.get('stale_majors') or []
    if s.get('codeowners_wildcard'):
        warn.append(codeowners_warning(s['codeowners_wildcard']))

    if two_channel:
        # Rulesets replace classic protection; a classic rule on main would also
        # block the promotion's fast-forward through the main ruleset's bypass.
        if s['has_protection']:
            hard.append('classic branch protection on dev (two-channel repos use the dev ruleset)')
        if s.get('main_protection'):
            hard.append(
                'classic branch protection on main (two-channel repos use the main ruleset)'
            )
        # rulesets_full is None when a ruleset read failed (already an [error]).
        for rname in channel_rulesets if s.get('rulesets_full') is not None else ():
            actual = s['rulesets_full'].get(rname)
            if actual is None:
                hard.append(
                    f"ruleset '{rname}' missing (want the body in configs/rulesets/{rname}.json)"
                )
                continue
            for reason in ruleset_matches(expected_ruleset(rname), actual):
                hard.append(
                    f"ruleset '{rname}' differs from configs/rulesets/{rname}.json: {reason}"
                )
        for tag in s.get('stable_tags_without_release') or []:
            hard.append(
                f'stable tag {tag} has no GitHub Release (the stable release run '
                'did not finish; rerun it or dispatch release.yaml on main)'
            )
        for tag in s.get('hand_made_stable_tags') or []:
            hard.append(
                f'stable tag {tag} and its Release were not created by the release '
                "pipeline (a hand-made tag becomes git-cliff's version base; delete both)"
            )
        for tag in s.get('dev_tags_without_receipt') or []:
            hard.append(
                f'dev tag {tag} carries no release/tag receipt or release/handoff record on '
                'its commit: rerun all jobs of the release run that claimed it, which '
                'publishes it or records the later version that ships its changes. A run '
                'whose release.yaml pin is older than the ci version of 29 December 2026 '
                'publishes it even when a later version is out: then post that record by '
                'hand (tag-ref.sh handoff_record). Delete '
                'it only when no release run created it, since a hand-made tag skews the '
                '-dev.N counter and, for a Go lane, the change anchor'
            )
        for tag in s.get('stable_tags_without_receipt') or []:
            hard.append(
                f'stable tag {tag} carries no {release_channels.completion_receipt_context(tag)} '
                'receipt on its commit, because its Release or registry readback did not finish. '
                'The next stable release run repairs it first, or rerun this one'
            )
        if s.get('renovate_json') is not None and main_channel:
            hard += renovate_config_findings(s['renovate_json'], s['default_branch'])
        elif s.get('renovate_json'):
            hard.append(
                f'{two_branch_renovate()[0]} on {s["default_branch"]} of a dev-only repo '
                '(delete it, so the repo inherits default.json)'
            )
    elif s['has_protection'] is False:
        hard.append('no branch protection on default branch')
    elif s['has_protection']:
        if s['strict']:
            warn.append('branch protection strict=on (want off)')
        if s['enforce_admins']:
            warn.append('enforce_admins=on (want off)')
        if s['allow_force_pushes']:
            warn.append('allow_force_pushes=on (want off)')
        if s['allow_deletions']:
            warn.append('allow_deletions=on (want off)')
        # No one can self-approve, so a review floor blocks every PR; the toggle at
        # count 0 gates nothing but is still drift.
        if s.get('required_review_count'):
            hard.append(
                f'required approving reviews='
                f'{s["required_review_count"]} — a single-maintainer '
                'repo cannot self-approve; every PR blocks (want off)'
            )
        elif s.get('required_reviews_present'):
            warn.append(
                'required_pull_request_reviews on (count=0, gates nothing; standard is off)'
            )
        if s.get('required_conversation_resolution'):
            warn.append('required_conversation_resolution=on (want off)')
        if s.get('required_linear_history'):
            warn.append(
                'required_linear_history=on (want off; the merge '
                'model already guarantees linear PR merges)'
            )
        if s.get('required_signatures'):
            warn.append(
                'required_signatures=on. Set it to off: the commits '
                'are unsigned, so this would block every merge'
            )
        if s.get('push_restrictions'):
            warn.append('push restrictions set (standard is none)')
        if s.get('lock_branch'):
            hard.append('branch locked (read-only — nothing can merge; want unlocked)')

    gate_hard, gate_warn = gate_findings(s)
    hard += gate_hard
    warn += gate_warn

    if s.get('rulesets_full') is not None:
        actual = s['rulesets_full'].get(LEGACY_TAGS_RULESET)
        if actual is None:
            hard.append(
                f"ruleset '{LEGACY_TAGS_RULESET}' missing "
                f'(want the body in configs/rulesets/{LEGACY_TAGS_RULESET}.json)'
            )
        for reason in (
            ruleset_matches(expected_ruleset(LEGACY_TAGS_RULESET), actual) if actual else ()
        ):
            hard.append(
                f"ruleset '{LEGACY_TAGS_RULESET}' differs from "
                f'configs/rulesets/{LEGACY_TAGS_RULESET}.json: {reason}'
            )

    if s.get('perf_trend') and s.get('rulesets_full') is not None:
        rname = PERF_TREND_RULESET
        actual = s['rulesets_full'].get(rname)
        if actual is None:
            hard.append(
                f"ruleset '{rname}' missing (want the body in configs/rulesets/{rname}.json)"
            )
        for reason in ruleset_matches(expected_ruleset(rname), actual) if actual else ():
            hard.append(f"ruleset '{rname}' differs from configs/rulesets/{rname}.json: {reason}")

    # Rulesets: drift on a single-main repo, and on a two-channel repo any but
    # the channel rulesets (a dev-only repo keeps main expected, though only
    # dev's body is compared). A bypass actor warns unless the committed body
    # lists it, on a dev-only repo's main too; an Integration bypass is HARD
    # everywhere (a stale app the API cannot remove from a user-owned repo).
    expected_names = {*(CHANNEL_RULESETS if two_channel else ()), LEGACY_TAGS_RULESET}
    # An unread workflow listing leaves the trend unknown, so its ruleset is not graded.
    if s.get('perf_trend') is not False:
        expected_names.add(PERF_TREND_RULESET)
    for rs in s.get('custom_rulesets') or []:
        if rs['name'] in expected_names:
            continue
        if not two_channel:
            standard = 'classic branch protection'
        else:
            standard = 'the dev and main rulesets' if main_channel else 'the dev ruleset'
        warn.append(
            f"unexpected custom ruleset '{rs['name']}' ({rs['enforcement']}) "
            f'(standard is {standard})'
        )
    for rname, atype, aid, mode in s.get('ruleset_bypass_actors') or []:
        if atype == 'Integration':
            hard.append(
                f"ruleset '{rname}' has an Integration bypass actor (id {aid}) "
                '— likely a stale/decommissioned app; remove it'
            )
        elif (
            two_channel
            and rname in CHANNEL_RULESETS
            and (atype, aid, mode) in _bypass_actor_set(expected_ruleset(rname))
        ):
            continue
        else:
            warn.append(f"ruleset '{rname}' has a bypass actor ({atype} id {aid})")

    if s['vuln_alerts'] is False:
        hard.append('dependabot vulnerability alerts off (want on)')
    # Private vulnerability reporting is a public-repo feature; N/A on private.
    if s['visibility'] == 'public' and s['private_vuln_reporting'] is False:
        hard.append('private vulnerability reporting off (want on)')
    if s['dependabot_security_updates'] == 'enabled':
        hard.append('dependabot security UPDATES on (want off; Renovate owns deps)')
    if s.get('has_dependabot_yml'):
        warn.append(
            'stray .github/dependabot.yml enables Dependabot version '
            'PRs (want absent; Renovate owns deps)'
        )

    # The read default is defense in depth behind explicit `permissions:` blocks;
    # with auto-merge on, a token that approves PRs lands its own code.
    if s.get('default_workflow_permissions') not in (None, 'read'):
        warn.append(f'default workflow permissions={s["default_workflow_permissions"]} (want read)')
    if s.get('workflows_can_approve_prs'):
        hard.append(
            'workflows can approve PRs (want off — with auto-merge '
            'enabled this lets a workflow land its own code)'
        )

    # Free on public repos, GHAS on private ones.
    if s['visibility'] == 'public':
        if s['secret_scanning'] != 'enabled':  # noqa: S105 — API state, not a password
            warn.append('secret scanning off (want on)')
        if s['secret_scanning_push_protection'] != 'enabled':  # noqa: S105 — API state
            warn.append('secret scanning push protection off (want on)')

    # Synced to repos whose default branch calls the gate; CodeQL is public-only
    # without GHAS.
    default_gate = (s.get('gates') or {}).get(s['default_branch'])
    if (
        default_gate
        and default_gate['caller'] == []
        and not s['infra']
        and s['visibility'] == 'public'
    ):
        if s['has_codeql'] is False:
            warn.append('codeql.yml missing')
        if s['has_security_scan'] is False:
            warn.append('security.yml missing')
    # None: no root Dockerfile, or the read failed (already an [error]). Only a
    # two-channel repo publishes an image (release.yaml refuses the rest), and
    # only a stable release mirrors it to Docker Hub, so a dev-only repo needs none.
    if main_channel and s.get('dockerhub_secrets') is False:
        hard.append(
            'DOCKERHUB_USERNAME/DOCKERHUB_TOKEN secrets missing '
            '(dual-publish image repo — the next release fails at '
            'the Docker Hub login)'
        )

    if s['renovate_preset'] is False:
        hard.append(
            'org-inherited-config.json does not extend the preset '
            '(this file is what delivers Renovate to every repo)'
        )

    # Public repos only; the house standard is 5-10 topics.
    if s['visibility'] == 'public':
        if not s['desc_present']:
            warn.append('description empty')
        elif s['desc_len'] > 100:
            warn.append(f'description {s["desc_len"]} chars (>100; Docker Hub short-desc limit)')
        if not 5 <= len(s['topics']) <= 10:
            warn.append(f'{len(s["topics"])} topics (want 5-10)')
        # The counter never follows a /vN bump or a rename. Judged only when the
        # page named a package and the expected one is selectable (a new /vN path
        # is often never indexed); an unreadable page is skipped.
        exp = (s.get('expected_package') or '').lstrip('@')
        selectable = {p.lstrip('@') for p in s.get('used_by_selectable') or []}
        if (
            s.get('used_by_package')
            and exp
            and s['used_by_package'].lstrip('@') != exp
            and exp in selectable
        ):
            warn.append(
                f"used-by counter shows '{s['used_by_package']}' "
                f"(want '{s['expected_package']}'; no API — fix by "
                'hand: Settings -> Advanced Security -> Used by counter)'
            )
        # Module path: github.com/<owner>/<repo>, plus /vN for a library (never for an
        # image app), else Go tooling cannot fetch it and it indexes a phantom
        # dependency-graph package.
        if s.get('go_module'):
            want = f'github.com/{OWNER}/{s["name"]}'
            mod = s['go_module']
            if s.get('has_dockerfile'):
                if re.fullmatch(re.escape(want) + r'/v\d+', mod):
                    warn.append(
                        f"go.mod module '{mod}' carries a /vN suffix "
                        f"(want '{want}'; apps use the plain module "
                        'path at every major — drop the suffix and '
                        'rewrite internal imports)'
                    )
                elif mod != want:
                    warn.append(
                        f"go.mod module '{mod}' is not the repo path "
                        f"(want '{want}'; unfetchable by Go tooling "
                        'and indexes a phantom dependency-graph '
                        'package)'
                    )
            elif not re.fullmatch(re.escape(want) + r'(/v\d+)?', mod):
                warn.append(
                    f"go.mod module '{mod}' is not the repo "
                    f"path (want '{want}' [+/vN]; unfetchable by Go "
                    'tooling and indexes a phantom dependency-graph '
                    'package)'
                )

    # README presence and the Hub markers are HARD (without the markers the Hub
    # page stops updating); the footer and License-last are warnings.
    # readme_text None is an unread file; '' is absent.
    if s['visibility'] == 'public' and s.get('readme_text') is not None:
        txt = s['readme_text']
        if not txt.strip():
            hard.append('README.md missing')
        else:
            norm = ' '.join(txt.split())
            if FOOTER_AI_NOTE not in norm:
                warn.append(
                    'README missing the canonical AI-assistance note. Copy FOOTER_AI_NOTE exactly'
                )
            if s['name'] != '.github':
                if FOOTER_DISCLAIMER not in norm:
                    warn.append(
                        'README missing the canonical Disclaimer block. '
                        'Copy FOOTER_DISCLAIMER exactly'
                    )
                headings = re.findall(r'^## +(.+?)\s*$', txt, re.MULTILINE)
                if headings and headings[-1] != 'License':
                    warn.append(
                        f"README's last section is '{headings[-1]}'. Make License the last section"
                    )
            if s.get('has_dockerfile') and not (HUB_MARKER_BEGIN in txt and HUB_MARKER_END in txt):
                hard.append(
                    f"README carries no '{HUB_MARKER_BEGIN}' / "
                    f"'{HUB_MARKER_END}' pair, so the release cannot "
                    'build the Docker Hub overview page and the Hub '
                    'listing stops being updated'
                )
        if s.get('compose_example') is False:
            warn.append(
                'compose.yaml example missing. Every image repo ships a reference compose file'
            )

    # Each hook defect here is silent and stops deploys; NO_DEPLOY_HOOK repos have
    # no orchestrator, and an unreadable token is a global skip in main().
    if WEBHOOK_HOST and s['webhook_readable'] and s['name'] not in NO_DEPLOY_HOOK:
        hooks = s.get('webhooks') or []
        # release.yaml refuses a private caller and INFRA does not release
        # through it, so their hooks fire on push@main.
        if s['infra'] or s['visibility'] == 'private':
            want_event = 'push'
        elif two_channel and s['name'] in release_channels.DEPLOYED_IMAGE_REPOS:
            want_event = REGISTRY_EVENT
        elif two_channel:
            # A library on the dev channel triggers nothing at the orchestrator:
            # no hook is expected, and one left on the release event is stale.
            want_event = None
        else:
            want_event = 'release'
        if want_event is None:
            for h in hooks:
                if 'release' in (h['events'] or []):
                    warn.append(
                        f'stale hook: deploy-trigger webhook events={h["events"]} '
                        '(a dev-channel library needs no deploy hook; remove it)'
                    )
            hooks = []
        if want_event is not None and not hooks:
            hard.append("no deploy-trigger webhook (releases won't reach the orchestrator)")
        elif len(hooks) > 1:
            warn.append(
                f'{len(hooks)} deploy-trigger webhooks (want exactly 1; '
                'duplicates double-fire the orchestrator)'
            )
        for h in hooks:
            if not h['has_secret']:
                hard.append(
                    'deploy-trigger webhook has no secret '
                    '(the orchestrator rejects unsigned deliveries)'
                )
            if want_event not in (h['events'] or []):
                hard.append(
                    f'deploy-trigger webhook events={h["events"]} lack '
                    f"'{want_event}' (it never fires, so deploys never "
                    'trigger)'
                )
            elif set(h['events']) != {want_event}:
                warn.append(
                    f"deploy-trigger webhook events={h['events']} (want exactly ['{want_event}'])"
                )
            if h['insecure_ssl'] != '0':
                hard.append(
                    f'deploy-trigger webhook insecure_ssl='
                    f'{h["insecure_ssl"]!r} (TLS verification disabled; '
                    "want '0')"
                )
            if h['content_type'] != 'json':
                warn.append(
                    f'deploy-trigger webhook content_type='
                    f'{h["content_type"]} (want json; the orchestrator '
                    'parses a JSON body)'
                )
            if h['bad_delivery']:
                warn.append(
                    f'deploy-trigger webhook last delivery failed (HTTP {h["bad_delivery"]})'
                )

    # Only warnings can be accepted.
    rules = ACCEPTED.get(s['name'], {})
    kept, accepted = [], []
    for w in warn:
        if any(w.startswith(prefix) for prefix in rules):
            accepted.append(w)
        else:
            kept.append(w)

    return hard, kept, accepted


# A repo younger than this is graded and printed, but nothing is filed or
# closed for it while it is still being set up.
GRACE = timedelta(hours=24)
ISSUE_LABEL = 'repo-audit'
ISSUE_TITLE = 'Repository audit findings'


def in_grace(created_at, now):
    """True when the repo was created less than GRACE before `now`; None when
    `created_at` is not a zoned ISO timestamp."""
    if not isinstance(created_at, str):
        return None
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return None
    if created.tzinfo is None:
        return None
    return now - created < GRACE


def fenced(lines):
    """`lines` inside a code fence longer than any backtick run they hold, so a
    finding renders literally (an HTML comment in one would otherwise vanish)."""
    longest = max((len(run) for line in lines for run in re.findall(r'`+', line)), default=0)
    fence = '`' * max(3, longest + 1)
    return [fence + 'text', *lines, fence]


def run_url(ci_id, ci_name):
    """The link to this run, written into public issues, under the name
    `ci_name` its proof just gave: only when the environment names a run on
    github.com with a numeric id, of the repository with ci's id `ci_id`. Those
    are the variables GitHub Actions sets; outside it they are what the caller
    set."""
    server, run = (
        os.environ.get('GITHUB_SERVER_URL'),
        os.environ.get('GITHUB_RUN_ID') or '',
    )
    if (
        server == 'https://github.com'
        and re.fullmatch(r'[0-9]+', run, re.ASCII)
        and os.environ.get('GITHUB_REPOSITORY_ID') == str(ci_id)
    ):
        return f'{server}/{OWNER}/{ci_name}/actions/runs/{run}'
    return 'a local run'


def issue_intro(ci_name):
    return (
        f'Findings of the governance audit in {OWNER}/{ci_name}. The audit updates this issue '
        'when the findings or the run link change, and closes it after a clean audit.'
    )


def issue_body(hard, warn, run, ci_name):
    lines = [issue_intro(ci_name), '']
    if hard:
        lines += ['## HARD findings', '', *fenced([f'[HARD] {h}' for h in hard]), '']
    if warn:
        lines += ['## Warnings', '', *fenced([f'[warn] {w}' for w in warn]), '']
    return '\n'.join([*lines, f'Run: {run}', ''])


@dataclass
class Report:
    """One run's output: `public` is every line the run publishes, `private`
    what only --private-out receives, and `code` its exit code."""

    public: list = field(default_factory=list)
    private: list = field(default_factory=list)
    code: int = 0


class UsageError(Exception):
    """An argument refusal, or --help: the text to publish and the exit code."""

    def __init__(self, text, code=2):
        super().__init__(text)
        self.text, self.code = text, code


def errno_name(err):
    return errno.errorcode.get(err.errno, type(err).__name__)


class OwnerOnly:
    """A fresh mode-0600 file beside `path`, renamed onto it by commit(), so a
    reader still holding an older file at `path` never sees the new text."""

    def __init__(self, path):
        self.target = Path(path)
        self.fd, self.tmp = tempfile.mkstemp(dir=self.target.parent, prefix=f'.{self.target.name}.')

    def commit(self, lines):
        """Append `lines`, close the file and rename it into place; the errno
        name of the first failure, else None. On a failure `path` keeps what it
        held, and the temp file is unlinked when it can be."""
        error = None
        try:
            write_lines(self.fd, lines)
        except OSError as err:
            error = errno_name(err)
        try:
            os.close(self.fd)
        except OSError as err:
            error = error or errno_name(err)
        if error is None:
            try:
                os.replace(self.tmp, self.target)
            except OSError as err:
                error = errno_name(err)
        if error is not None:
            with contextlib.suppress(OSError):
                os.unlink(self.tmp)
        return error

    def discard(self):
        """Close and unlink the temp file when it can; `path` keeps what it held."""
        with contextlib.suppress(OSError):
            os.close(self.fd)
        with contextlib.suppress(OSError):
            os.unlink(self.tmp)


def write_owner_only(path, lines):
    """Write `lines` to `path` through OwnerOnly; the errno name of a failure,
    else None."""
    try:
        return OwnerOnly(path).commit(lines)
    except OSError as err:
        return errno_name(err)


def hand_on(digest):
    """Under GitHub Actions, the findings digest as the grading step's output
    `findings_sha256`, which the filing step requires; the errno name of a
    failure, else None."""
    path = os.environ.get('GITHUB_OUTPUT')
    if path is None:
        return None
    try:
        with open(path, 'a') as out:
            out.write(f'findings_sha256={digest}\n')
    except OSError as err:
        return errno_name(err)
    return None


class UnprovenError(Exception):
    """A row a proof by id no longer shows public: `withheld` when a source
    answered another visibility, owner, id or name, else a read of one failed."""

    def __init__(self, *, withheld):
        super().__init__('withheld' if withheld else 'unread')
        self.withheld = withheld


def proved_name(repo_id, name=None):
    """(name, has_issues) the repository with id `repo_id`, read by id now,
    answers when it is public under OWNER with that id and, given `name`, a name
    that folds to `name`'s; UnprovenError otherwise."""
    try:
        repo = ID_REST.get(f'repositories/{repo_id}')
    except Exception:  # a proof that fails proves nothing
        raise UnprovenError(withheld=False) from None
    if not isinstance(repo, dict) or not positive_id(repo.get('id')):
        raise UnprovenError(withheld=False)
    held_by = repo.get('owner')
    login = held_by.get('login') if isinstance(held_by, dict) else None
    fresh = repo.get('name')
    visibility = answer_visibility(repo)
    if visibility == 'unresolved' or not isinstance(login, str) or not isinstance(fresh, str):
        raise UnprovenError(withheld=False)
    if not repo_name_ok(fresh) or not isinstance(repo.get('has_issues'), bool):
        raise UnprovenError(withheld=False)
    if (
        visibility != 'public'
        or repo['id'] != repo_id
        or login.casefold() != OWNER.casefold()
        or (name is not None and fresh.casefold() != name.casefold())
    ):
        raise UnprovenError(withheld=True)
    return fresh, repo['has_issues']


def prove_row(row, ci_id):
    """(the row's name, ci's name, the row's has_issues) as reads by id give them
    now: the row's repository under its name, ci and every requirement target the
    row's lines carry, each public under OWNER with its id. UnprovenError at the
    first that is not."""
    name, has_issues = proved_name(row['repo_id'], row['name'])
    ci_name = name if ci_id == row['repo_id'] else proved_name(ci_id)[0]
    for target in row['targets']:
        if target not in (ci_id, row['repo_id']):
            proved_name(target)
    return name, ci_name, has_issues


def unproven(stop):
    return 'withheld' if stop.withheld else 'unread'


def route(path):
    """`path` with its repository id and issue number left out, so a public
    line can name the route a write took."""
    parts = path.partition('?')[0].split('/')
    if parts[0] == 'repositories' and len(parts) > 1:
        parts[1] = '{id}'
    if len(parts) > 3 and parts[2] == 'issues':
        parts[3] = '{number}'
    return '/'.join(parts)


class Written(NamedTuple):
    """What filing one row did: `outcome` is 'filed', 'disabled', 'withheld',
    'unread' or 'failed'; `writes` each write that left with every source
    proven, as [method, route, status], the status its last attempt answered
    (None when no answer came back); `failed` whether a write's own failure
    ended the call; `detail` what ended a failed call, the write it names
    being the one whose request raised the failure."""

    outcome: str
    writes: list
    failed: bool = False
    detail: str | None = None

    @property
    def answered(self) -> int:
        return sum(status is not None and 200 <= status < 300 for _, _, status in self.writes)


def write_failure(write, hook=False) -> tuple[bool, str]:
    """(whether `write` failed itself, the detail naming it) for a call it ended;
    `hook` when the filer's own answer hook failed on it."""
    method, at, status = write
    if hook:
        heard = 'no answer' if status is None else f'HTTP {status}'
        failed = status is None or not 200 <= status < 300
        return failed, f'{heard} on {method} {at}, then the filing step itself failed'
    if status is None:
        return True, f'no usable answer on {method} {at}'
    if 200 <= status < 300:
        return False, f'HTTP {status} on {method} {at}, an answer it could not read'
    return True, f'HTTP {status} on {method} {at}'


def raised_by(err, owners):
    """The write whose request raised `err`, or the error the tracker GhError
    `err` stands for, None when no write's request did."""
    while err is not None:
        for raised, write in owners:
            if raised is err:
                return write
        err = err.error if isinstance(err, tracker_issue.GhError) else None
    return None


def write_issue(row, ci_id, ci_name, mode, text):
    """The Written of filing one row's `mode` (upsert or close-when-clean) with
    `text` as the body or the closing comment, through the tracker's id entry.
    Each attempt of each write is preceded by prove_row, and is refused unless
    ci still has the name `ci_name` that `text` links its run under, so a source
    that stopped being public or a renamed ci stops the write unsent. A call that
    fails before any write left is unread. Each write's record is its own
    request's: the transport sets the status of each attempt on it, and a
    failure is tied to the write whose request raised it, never to the write
    that happened to come last."""
    writes, flight, last, owners = [], [None], [None], []

    def prove(method, path, attempt):
        if prove_row(row, ci_id)[1] != ci_name:
            raise UnprovenError(withheld=False)
        if attempt == 1:
            flight[0] = [method, route(path), None]
            writes.append(flight[0])

    def answered(_method, _path, _attempt, status):
        flight[0][2] = status

    client = copy.copy(ID_REST)
    client.before_write, client.after_attempt = prove, answered
    transport = client.request

    def request(method, path, body=None, headers=()):
        flight[0] = last[0] = None
        try:
            resp = transport(method, path, body, headers)
        except Exception as err:
            if flight[0] is not None:
                if isinstance(err, ghrest.HookError):
                    flight[0][2] = err.status
                owners.append((err, flight[0]))
            raise
        last[0] = flight[0]
        return resp

    client.request = request
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'text.md'
        path.write_text(text)
        flag = '--body-file' if mode == 'upsert' else '--comment-file'
        argv = [
            '--label',
            ISSUE_LABEL,
            '--title',
            ISSUE_TITLE,
            '--mode',
            mode,
            flag,
            str(path),
        ]
        try:
            enabled = tracker_issue.main_by_id(row['repo_id'], argv, client)
        except UnprovenError as stop:
            # Raised by a write's request only before a retry of an attempt that failed.
            if write := raised_by(stop, owners):
                return Written(unproven(stop), writes, failed=True, detail=write_failure(write)[1])
            return Written(unproven(stop), writes)
        except Exception as err:  # one repo's failure must not stop the others
            if not isinstance(err, tracker_issue.GhError):
                traceback.print_exc()
            if not writes:
                return Written('unread', writes)
            if write := raised_by(err, owners):
                hook = isinstance(err, ghrest.HookError)
                return Written('failed', writes, *write_failure(write, hook))
            if last[0] is not None and isinstance(err, tracker_issue.GhError):
                # The tracker refused the answer the last request, a write, just gave.
                return Written('failed', writes, detail=write_failure(last[0])[1])
            return Written('failed', writes, detail='a failure outside its writes')
    return Written('filed' if enabled else 'disabled', writes)


def stage_line(row, outcome, done):
    """The private line of a row whose filing did not end filed or disabled."""
    writes = [f'{m} {r} {s}' for m, r, s in done.writes]
    detail = done.detail or 'no failure'
    return f'{row["name"]} (id {row["repo_id"]}): {outcome}; writes {writes}; {detail}'


def named_line(kind, name, extra, has_issues):
    """The public line of a row the proof before publication named `name`."""
    if kind == 'grace':
        return t'{name}: skipped, created less than {GRACE // timedelta(hours=1)}h ago'
    if kind == 'errors':
        return t"{name}: skipped, this run's audit of it hit errors (its issue is left as it is)"
    if kind == 'failed':
        return t'{name}: filing failed ({extra})'
    hard, warn = extra
    note = '' if has_issues else ' (issues disabled, so the tracker skips it)'
    return t'{name}: would {kind} ({hard} HARD, {warn} warnings){note}'


FINDINGS_ROW_KEYS = {
    'name': str,
    'repo_id': int,
    'has_issues': bool,
    'in_grace': bool,
    'errors': bool,
    'hard': list,
    'warnings': list,
    'targets': list,
}
NOT_PUBLIC_TOTALS = ('repos', 'hard', 'warnings', 'errors')


def repo_name_ok(name):
    try:
        owner.check_name(name, 'a findings row name')
    except owner.OwnerError:
        return False
    return True


def findings_row_ok(r):
    return (
        isinstance(r, dict)
        and r.get('visibility') == 'public'
        and all(type(r.get(k)) is kind for k, kind in FINDINGS_ROW_KEYS.items())
        and repo_name_ok(r['name'])
        and positive_id(r['repo_id'])
        and all(isinstance(line, str) for line in [*r['hard'], *r['warnings']])
        and all(positive_id(t) for t in r['targets'])
        and r['targets'] == sorted(set(r['targets']))
    )


def not_public_ok(totals):
    return (
        isinstance(totals, dict)
        and set(totals) == set(NOT_PUBLIC_TOTALS)
        and all(type(n) is int and n >= 0 for n in totals.values())
    )


def run_identity():
    """This run's id and attempt under GitHub Actions, else 'local'."""
    if 'GITHUB_ACTIONS' not in os.environ:
        return 'local'
    return f'{os.environ.get("GITHUB_RUN_ID")}.{os.environ.get("GITHUB_RUN_ATTEMPT")}'


def load_findings(path, digest, report):
    """The findings dict of a full run's --findings-out file whose bytes have
    the SHA-256 `digest` the grading run handed on and which that run, this
    one, wrote; None, with the reason in `report`, for any other file. The file
    is read once, and its digest checked before it is parsed."""
    try:
        raw = Path(path).read_bytes()
    except OSError as err:
        report.public.append(f'error: findings file unreadable ({type(err).__name__})')
        return None
    if hashlib.sha256(raw).hexdigest() != digest:
        report.public.append(
            'error: the findings file does not match the digest the grading run handed on'
        )
        return None
    try:
        findings = json.loads(raw)
    except ValueError:
        report.public.append('error: findings file is not JSON')
        return None
    if not isinstance(findings, dict) or not isinstance(findings.get('repos'), list):
        report.public.append('error: findings file has no repos list')
        return None
    if not all(findings_row_ok(r) for r in findings['repos']):
        report.public.append(
            'error: findings file has a row that is not a public repository with its name, '
            'id and lists'
        )
        return None
    if not not_public_ok(findings.get('not_public')):
        report.public.append('error: findings file has missing or invalid not_public totals')
        return None
    if not positive_id(findings.get('ci_id')):
        report.public.append('error: findings file has no ci repository id')
        return None
    # The bootstrap gate's --repo run must never file.
    if findings.get('scoped') is not False or findings.get('visibility') != 'all':
        report.public.append(
            'error: the findings come from a scoped run (--repo or --visibility). '
            'Only a full run files issues.'
        )
        return None
    if findings.get('run') != run_identity():
        report.public.append('error: the findings file comes from another run')
        return None
    return findings


def still_public(name, repo_id):
    """True when the repo's settings, read now, give public visibility and the
    id `repo_id`; False when they give another visibility or another id; None
    when the read fails, raises or its visibility is unresolved. It proves the
    repo public at this read only: a repo the owner made private and then public
    again since an earlier read passes it."""
    try:
        repo, error = repo_settings(name)
    except Exception:  # a proof that fails proves nothing
        return None
    if error or answer_visibility(repo) == 'unresolved':
        return None
    return answer_visibility(repo) == 'public' and repo['id'] == repo_id


def file_issues(path, digest, dry_run):
    """The Report of opening, updating or closing each graded repo's audit issue
    from a findings file. Every public outcome of a row waits on prove_row: each
    attempt of each write, the count of a write that succeeded, and the line of a
    named row, proved again just before the lines are published. A row it fails
    counts only as withheld or unread, named nowhere. When a write fails before
    any write of the run got a 2xx answer, nothing else is filed. Exit code:
    0 done, 1 some repo failed to file or was unread, 2 an unusable file."""
    report = Report()
    say = report.public.append
    findings = load_findings(path, digest, report)
    if findings is None:
        report.code = 2
        return report
    ci_id = findings['ci_id']
    counts = dict.fromkeys(
        (
            *('upsert', 'close-when-clean', 'grace', 'errors', 'disabled'),
            *('withheld', 'unread', 'failed', 'not reached'),
        ),
        0,
    )
    named = []
    answered = 0
    stopped = None
    rows = findings['repos']
    for at, row in enumerate(rows):
        try:
            _, ci_name, _ = prove_row(row, ci_id)
        except UnprovenError as stop:
            counts[unproven(stop)] += 1
            continue
        hard, warn = row['hard'], row['warnings']
        mode = 'upsert' if hard or warn else 'close-when-clean'
        # A partial read never opens, edits or closes an issue.
        if row['in_grace'] or row['errors'] or dry_run:
            kind = 'grace' if row['in_grace'] else 'errors' if row['errors'] else mode
            named.append((row, kind, (len(hard), len(warn)), None))
            continue
        run = run_url(ci_id, ci_name)
        text = (
            issue_body(hard, warn, run, ci_name)
            if mode == 'upsert'
            else f'The governance audit found nothing to report in {run}.\n'
        )
        done = write_issue(row, ci_id, ci_name, mode, text)
        answered += done.answered
        outcome = done.outcome
        if outcome in ('filed', 'disabled', 'unread'):
            try:
                prove_row(row, ci_id)
            except UnprovenError as stop:
                outcome = unproven(stop)
        if outcome in ('filed', 'disabled'):
            counts[mode] += 1
            counts['disabled'] += outcome == 'disabled'
        elif outcome == 'failed':
            # Its private line waits for the proof that decides what it is.
            named.append((row, 'failed', done.detail, done))
        else:
            report.private.append(stage_line(row, outcome, done))
            counts[outcome] += 1
        if done.failed and not answered:
            counts['not reached'] = len(rows) - at - 1
            stopped = done.detail
            break
    for row, kind, extra, done in named:
        try:
            name, _, has_issues = prove_row(row, ci_id)
        except UnprovenError as stop:
            counts[unproven(stop)] += 1
            if done is not None:
                report.private.append(stage_line(row, unproven(stop), done))
            continue
        if done is not None:
            report.private.append(stage_line(row, kind, done))
        counts[kind] += 1
        counts['disabled'] += dry_run and kind in ('upsert', 'close-when-clean') and not has_issues
        say(workflow_commands.line(named_line(kind, name, extra, has_issues)))
    if stopped:
        try:
            run = run_url(ci_id, proved_name(ci_id)[0])
        except UnprovenError:
            run = 'this run'
        say(
            f'filing stopped: the first write of {run} failed ({stopped}), so nothing else is filed'
        )
    say(
        f'{"dry run: " if dry_run else ""}{counts["upsert"]} upsert · '
        f'{counts["close-when-clean"]} close-when-clean · {counts["grace"]} in grace · '
        f'{counts["errors"]} skipped on audit errors · {counts["disabled"]} with issues disabled'
        f' · {counts["withheld"]} withheld (no longer the same public repository)'
        f' · {counts["unread"]} unread (not proven either way) · {counts["failed"]} failed'
        f' · {counts["not reached"]} not reached'
    )
    if counts['failed'] or counts['unread'] or stopped:
        report.code = 1
    return report


# The listing fields a repo's meta carries into collect() and the summary.
DISCOVERED = (
    'name',
    'id',
    'archived',
    'fork',
    'private',
    'visibility',
    'default_branch',
    'created_at',
    'has_issues',
)
WORKER_FAILED = 'the audit of this repository failed (its traceback is not published)'
LAST_READ_FAILED = (
    'the last settings read failed or gave no usable answer, so the repository is not graded'
)
VISIBILITY_CHANGED = (
    'visibility changed during the run (the last settings read no longer gives the '
    'same public repository), so the repository is not graded'
)
CI_UNPROVEN = f'{CI} is not proven public, so nothing is graded'
LISTING_CONFLICT = (
    'repo listing failed: rows of two repositories give one name or id, and not all are private'
)
WITHHELD = 'not graded: rows of another repository in the listing give its name or id'
LEGEND = (
    'Legend: [HARD] blocks compliance · [warn] advisory · [error] a read '
    'failed or its answers disagree (check skipped) · GHAS scanning N/A on free private '
    'repos · accepted deviations suppressed (see ACCEPTED)'
)
WEBHOOKS_UNREADABLE = (
    "WARNING: AUDIT_WEBHOOK_HOST is set but no repo's webhooks were "
    'readable; the deploy-trigger webhook check was skipped. The audit '
    "token needs the classic 'repo' scope (or admin:repo_hook)."
)
USED_BY_UNREADABLE = (
    'Note: used-by counter check skipped (github.com dependents '
    'pages unreadable from this network).'
)
UNDER_SCOPED = (
    'ERROR: no repo returned the merge-model fields (allow_merge_commit '
    'etc.). The audit token is under-scoped.\n'
    "These fields are only exposed to a CLASSIC PAT with the 'repo' "
    'scope. A fine-grained PAT does NOT serialize them, even with '
    'Administration:read and an owner role. Set the AUDIT_PAT secret to '
    "a classic PAT with 'repo' scope. The default GITHUB_TOKEN also "
    'cannot read these fields.'
)


def fatal_row(meta, error, visibility='unresolved'):
    return {
        'name': meta['name'],
        'infra': meta['name'] in INFRA,
        'errors': [error],
        'fatal': True,
        'visibility': visibility,
        'admin_visible': False,
    }


def crashed_row(s, crash):
    """The fixed WORKER_FAILED row of the repo `s` names, at the visibility it
    had reached, its traceback `crash` kept for --private-out."""
    crashed = fatal_row(s, WORKER_FAILED, s.get('visibility', 'unresolved'))
    crashed['repo_id'] = s.get('repo_id')
    crashed['crash'] = crash
    return crashed


def audit_repo(meta):
    """One repo's collected settings with its requirement records. An exception
    becomes the row's fixed error with its traceback kept for --private-out,
    since the check it names is a fact about a repository that may be private."""
    s = {'name': meta['name'], 'visibility': answer_visibility(meta), 'repo_id': meta.get('id')}
    try:
        s = collect(meta)
        if not s['fatal']:
            collect_requirements(s)
            collect_codeowners(s)
        return s
    except Exception:  # one repo's failure must not stop the others
        return crashed_row(s, traceback.format_exc())


def project(s, listed, proofs, majors):
    """(row, (hard, warnings, accepted)) of one collected repo after the proof
    pass. A public row stays public only when its first settings read gave the
    listing's id and the proof after every read of the run gives the same public
    repository; its requirements are graded against proven targets alone. A row
    whose collector raised before returning keeps the listing's id and visibility;
    its fixed WORKER_FAILED line is public only when that proof gives the listed
    public repository."""
    same = s.get('repo_id') == listed.get(s['name'])
    proof = proofs.get(s['name']) if same else False
    if s['visibility'] == 'public' and proof is not True:
        if s.get('crash'):
            s['visibility'] = 'unresolved'
        else:
            s = fatal_row(s, VISIBILITY_CHANGED if proof is False else LAST_READ_FAILED)
    try:
        if not s['fatal']:
            requirement_findings(s, proofs, majors)
        return s, compliance(s)
    except Exception:  # one repo's failure must not stop the others
        crashed = crashed_row(s, traceback.format_exc())
        return crashed, compliance(crashed)


def fleet_diagnostics(rows):
    """The run-wide notices over every collected repo `rows`, private ones
    included, with the names of the repos whose version tags were deferred."""
    graded = [s for s in rows if not s['fatal']]
    lines = ['Run-wide notices over every repository:']
    if graded and not any(s['admin_visible'] for s in graded):
        lines += [*UNDER_SCOPED.splitlines(), '']
    lines += fleet_notices(rows)
    deferred = sorted(s['name'] for s in rows if s.get('version_tags_deferred'))
    if deferred:
        lines += [workflow_commands.line(t'version tags deferred: {", ".join(deferred)}'), '']
    return lines if len(lines) > 1 else [*lines, 'none', '']


def crash_lines(rows):
    """The traceback block of each crashed row of `rows`, for the private report
    alone: a traceback can quote a repository's data."""
    lines = []
    for s in rows:
        if s.get('crash'):
            lines += [workflow_commands.line(t'{s["name"]}: worker traceback'), '']
            lines += workflow_commands.lines(s['crash'])
    return lines


def fleet_notices(rows):
    """The run-wide notices the rows `rows` decide."""
    lines = []
    graded = [s for s in rows if not s['fatal']]
    # A set host with no readable hooks anywhere is an under-scoped token (it
    # needs the classic 'repo' scope or admin:repo_hook).
    if WEBHOOK_HOST and graded and not any(s['webhook_readable'] for s in graded):
        lines += [WEBHOOKS_UNREADABLE, '']
    # Every dependents page unreadable means github.com HTML is unreachable here.
    attempted = [s for s in rows if s.get('used_by_attempted')]
    if attempted and not any(s['used_by_readable'] for s in attempted):
        lines += [USED_BY_UNREADABLE, '']
    return lines


def listing_rows(rows):
    """(rows, withheld) of the listing rows `rows`. The rows of one repository, one
    usable id and one full name compared case-insensitively as GitHub compares
    names, become its least public one, since a page boundary repeats a row read at
    another time; at one visibility, an archived row or a fork's is taken, so the
    page order never decides whether the repository is skipped. Rows of two
    repositories giving one name or id are withheld when all of them answer
    private, one row of each in `withheld`; otherwise None."""
    rank = {'private': 0, 'unresolved': 1, 'public': 2}

    def order(m):
        return rank[answer_visibility(m)], not (m.get('archived') or m.get('fork'))

    one = {}
    for m in rows:
        key = (m['id'] if positive_id(m.get('id')) else None, m['full_name'].casefold())
        if key not in one or order(m) <= order(one[key]):
            one[key] = m
    names = Counter(name for _, name in one)
    ids = Counter(i for i, _ in one if i is not None)
    clash = {k for k in one if names[k[1]] > 1 or ids.get(k[0], 0) > 1}
    if any(answer_visibility(one[k]) != 'private' for k in clash):
        return None
    kept = [m for k, m in one.items() if k not in clash]
    return kept, sorted((one[k] for k in clash), key=lambda m: m['name'])


def checkout_is(repo_id):
    """Under GitHub Actions, whether the repository this run checked out, whose
    rulesets and templates every row is graded against, has the id `repo_id`;
    outside Actions the checkout is the operator's own."""
    if 'GITHUB_ACTIONS' not in os.environ:
        return True
    return os.environ.get('GITHUB_REPOSITORY_ID') == str(repo_id)


def row_targets(s, listed, proofs):
    """The ids of the requirement targets whose proven results a projected row
    `s` carries: every target of its requirements the proof pass proved public,
    none for a fatal row."""
    if s['fatal']:
        return []
    required = {r['repo'] for r in s.get('requirements') or ()}
    return sorted({listed[n] for n in required if proofs.get(n) is True})


def proof_pass(pool, settings, listed):
    """(proofs, majors) once every worker has ended: the latest stable majors of
    each requirement target the listing gives as public, then a settings read of
    every public row, every such target and ci, each after all the run's other
    reads of it. A name the listing does not give as public is not proven."""
    required = {r['repo'] for s in settings for r in s.get('requirements') or ()}
    targets = sorted(required & listed.keys())
    tags = pool.map(lambda n: latest_stable_majors(n, listed[n]), targets)
    majors = dict(zip(targets, tags, strict=True))
    shown = {s['name'] for s in settings if s['visibility'] == 'public'}
    names = sorted((shown | required | {'ci'}) & listed.keys())
    proofs = dict(zip(names, pool.map(lambda n: still_public(n, listed[n]), names), strict=True))
    return proofs, majors


def repo_lines(s, hard, warn, errors):
    """The repo's heading and finding lines; [] when it audits clean."""
    if not hard and not warn and not errors:
        return []
    tag = (
        'infra'
        if s['infra']
        else {'public': 'pub', 'private': 'priv'}.get(s['visibility'], 'unresolved')
    )
    return [
        workflow_commands.line(t'{s["name"]}  ({tag})'),
        *(workflow_commands.line(t'  [HARD] {h}') for h in hard),
        *(workflow_commands.line(t'  [warn] {w}') for w in warn),
        *(workflow_commands.line(t'  [error] {e}') for e in errors),
        '',
    ]


def grade(args):
    """The Report of grading the repos `args` selects. A repo not proven public
    is published only inside fixed totals; its lines go to `private`."""
    report = Report()
    out = report.public
    try:
        all_metas = owner.owned_repos(REST, OWNER)
    except (ghrest.ApiError, owner.OwnerError) as err:
        out.append(f'repo listing failed: {type(err).__name__}')
        report.private.append(workflow_commands.line(t'repo listing failed: {err}'))
        if getattr(err, 'detail', None):
            report.private.append(workflow_commands.line(t'  {err.detail}'))
        report.code = 2
        return report
    listing = listing_rows(all_metas)
    if listing is None:
        out.append(LISTING_CONFLICT)
        report.code = 2
        return report
    all_metas, withheld = listing
    report.private += [workflow_commands.line(t'{m["name"]}: {WITHHELD}') for m in withheld]
    # The candidates for a proof: every row the listing itself gives as public
    # with a usable id, archived ones included (a dependency may be archived).
    listed = {
        m['name']: m['id']
        for m in all_metas
        if answer_visibility(m) == 'public' and positive_id(m.get('id'))
    }
    if 'ci' not in listed or not checkout_is(listed['ci']):
        out.append(CI_UNPROVEN)
        report.code = 2
        return report
    RUN['ci_id'] = listed['ci']
    _canonical_cache.clear()
    _callee_inputs.clear()
    # Forks keep upstream's governance, so they are listed and skipped.
    forks = sorted(m['name'] for m in all_metas if m.get('fork') and not m['archived'])
    metas = [
        {k: m.get(k) for k in DISCOVERED}
        for m in all_metas
        if not m['archived'] and not m.get('fork')
    ]
    if args.visibility != 'all':
        # The listing's own answer scopes the run; collect() decides with both.
        metas = [m for m in metas if answer_visibility(m) in (args.visibility, 'unresolved')]
    if args.repo:
        want = set(args.repo)
        unknown = sorted(want - {m['name'] for m in metas})
        if unknown:
            out.append(
                f'error: a --repo name is not an audited repository of {OWNER} '
                '(archived, a fork, filtered out or absent)'
            )
            report.private.append(workflow_commands.line(t'unknown --repo: {", ".join(unknown)}'))
            report.code = 2
            return report
        metas = [m for m in metas if m['name'] in want]
    metas.sort(key=lambda m: m['name'])
    with ThreadPoolExecutor(max_workers=8) as pool:
        settings = list(pool.map(audit_repo, metas))
    with ThreadPoolExecutor(max_workers=8) as pool:
        proofs, majors = proof_pass(pool, settings, listed)
    # The run-wide notices over every collected repo go to the private report
    # before either refusal below.
    report.private += fleet_diagnostics(settings)
    if proofs.get('ci') is not True:
        out.append(CI_UNPROVEN)
        report.private += crash_lines(settings)
        report.code = 2
        return report

    if args.dump is not None:
        error = write_owner_only(
            args.dump, json.dumps(settings, indent=2, sort_keys=True).splitlines()
        )
        if error:
            out.append(f'dump not written: {error}')
            report.code = 2

    results = [project(s, listed, proofs, majors) for s in settings]
    # Every run-wide notice is decided from the repos proven public alone; the
    # same notices over every collected repo go to the private report.
    shown = [s for s, _ in results if s['visibility'] == 'public']
    graded = [s for s in shown if not s['fatal']]
    # No graded repo exposing the merge-model fields means an under-scoped
    # token: abort rather than flag every repo.
    if graded and not any(s['admin_visible'] for s in graded):
        out.extend(UNDER_SCOPED.splitlines())
        report.private += crash_lines(s for s, _ in results)
        report.code = 2
        return report

    named = f', {len(set(args.repo))} named repos' if args.repo else ''
    out.append(
        workflow_commands.line(
            t'GOVERNANCE COMPLIANCE — {len(results)} repos (visibility={args.visibility}{named})'
        )
    )
    out += [LEGEND, '']
    if forks:
        report.private.append(workflow_commands.line(t'forks skipped: {", ".join(forks)}'))
    if not WEBHOOK_HOST:
        out += ['Note: deploy-trigger webhook check skipped (AUDIT_WEBHOOK_HOST unset).', '']
    out += fleet_notices(shown)
    deferred = sorted(s['name'] for s in shown if s.get('version_tags_deferred'))
    if deferred:
        out += [
            workflow_commands.line(
                t'Note: version tags not graded on {len(deferred)} repo(s) with a workflow '
                t'run live or ended within {RECEIPT_GRACE // timedelta(hours=1)}h: '
                t'{", ".join(deferred)}'
            ),
            '',
        ]

    now = datetime.now(UTC)
    rows = []
    totals = {True: dict.fromkeys(TOTALS, 0), False: dict.fromkeys(TOTALS, 0)}
    for meta, (s, (hard, warn, accepted)) in zip(metas, results, strict=True):
        grace = False if s['fatal'] else in_grace(meta.get('created_at'), now)
        if grace is None:
            s.setdefault('errors', []).append(
                'creation time unreadable (listing), so nothing filed'
            )
        errors = s.get('errors') or []
        public = s['visibility'] == 'public'
        lines = repo_lines(s, hard, warn, errors)
        for key, n in (
            ('repos', 1),
            ('clean', not lines),
            ('hard', len(hard)),
            ('warnings', len(warn)),
            ('errors', len(errors)),
            ('accepted', len(accepted)),
            ('tags_in_grace', s.get('tags_in_grace') or 0),
            ('in_grace', bool(grace)),
        ):
            totals[public][key] += n
        report.private += crash_lines([s])
        (out if public else report.private).extend(lines)
        if public:
            rows.append(
                {
                    'name': s['name'],
                    'repo_id': s['repo_id'],
                    'visibility': 'public',
                    'has_issues': meta.get('has_issues') is True,
                    'in_grace': bool(grace),
                    'errors': bool(errors),
                    'hard': hard,
                    'warnings': warn,
                    'targets': row_targets(s, listed, proofs),
                }
            )

    seen, hidden = totals[True], totals[False]
    # A fork or an archived repository is never graded, so it counts in no total.
    counted = sum(1 for m in withheld if not m.get('archived') and not m.get('fork'))
    hidden['repos'] += counted
    hidden['errors'] += counted
    if hidden['repos']:
        out.append(
            f'{hidden["repos"]} repositories not proven public: {hidden["hard"]} HARD, '
            f'{hidden["warnings"]} warnings, {hidden["errors"]} audit errors '
            '(their detail goes only to --private-out, outside GitHub Actions)'
        )
        out.append('')
    out.append('-' * 60)
    out.append(
        f'{seen["clean"]} clean · {seen["hard"]} hard failures · {seen["warnings"]} warnings'
        f' · {seen["accepted"]} accepted deviations · {seen["errors"]} audit errors'
        f' · {seen["tags_in_grace"]} version tags younger than '
        f'{RECEIPT_GRACE // timedelta(hours=1)}h not graded'
        f' · {seen["in_grace"]} repos in grace'
        f' (created < {GRACE // timedelta(hours=1)}h, nothing filed)'
    )
    if args.findings_out:
        findings = {
            'scoped': bool(args.repo),
            'visibility': args.visibility,
            'ci_id': RUN['ci_id'],
            'run': run_identity(),
            'repos': rows,
            'not_public': {k: hidden[k] for k in NOT_PUBLIC_TOTALS},
        }
        lines = json.dumps(findings, indent=2, sort_keys=True).splitlines()
        error = write_owner_only(args.findings_out, lines)
        if error:
            out.append(f'findings file not written: {error}')
            report.code = 2
        else:
            digest = hashlib.sha256(encoded(lines)).hexdigest()
            out.append(f'findings digest: sha256:{digest}')
            error = hand_on(digest)
            if error:
                out.append(f'findings digest not handed on: {error}')
                report.code = 2
    # An output failure's exit 2 stays above drift's exit 1.
    if seen['hard'] or hidden['hard']:
        report.code = max(report.code, 1)
    elif seen['errors'] or hidden['errors']:
        # Exit 2: some checks could not be verified, which is infra, not drift.
        report.code = 2
    return report


TOTALS = (
    'repos',
    'clean',
    'hard',
    'warnings',
    'errors',
    'accepted',
    'tags_in_grace',
    'in_grace',
)


class Parser(argparse.ArgumentParser):
    """argparse that publishes only text this script wrote. argparse's own error
    messages quote the arguments given, which may name a private repo, so they
    are dropped: arguments are parsed before any operator sink exists."""

    def print_help(self, file=None):  # noqa: ARG002 (argparse's signature)
        raise UsageError(self.format_help(), 0)

    def error(self, message):
        del message
        raise UsageError(f'{self.prog}: error: invalid arguments (run with --help)\n')


def parse_args(argv):
    ap = Parser(
        prog='audit.py',
        description=f'governance audit of the {OWNER} repositories',
        allow_abbrev=False,
    )
    ap.add_argument('--visibility', choices=['all', 'public', 'private'], default='all')
    ap.add_argument(
        '--repo',
        action='append',
        metavar='NAME',
        help='audit only this repo. Pass it more than once for several repos',
    )
    ap.add_argument(
        '--dump',
        metavar='PATH',
        help='outside GitHub Actions: write raw collected settings as JSON (mode 0600)',
    )
    ap.add_argument(
        '--private-out',
        metavar='PATH',
        help='outside GitHub Actions: write the detail of every repo not proven public, '
        'and everything the run wrote to stdout and stderr, to PATH (mode 0600)',
    )
    ap.add_argument(
        '--findings-out',
        metavar='PATH',
        help="write each graded public repo's findings as JSON, for --file-issues",
    )
    ap.add_argument(
        '--file-issues',
        metavar='PATH',
        help="open, update or close each repo's audit issue from a full run's "
        '--findings-out file, then exit (needs a token that writes issues)',
    )
    ap.add_argument(
        '--findings-sha256',
        metavar='HEX',
        help='with --file-issues: the digest the grading run printed for its findings file',
    )
    ap.add_argument(
        '--dry-run',
        action='store_true',
        help="with --file-issues: print each repo's planned action and write no issue",
    )
    args = ap.parse_args(argv)
    if args.file_issues and (
        args.repo or args.dump or args.findings_out or args.visibility != 'all'
    ):
        raise UsageError(
            'audit.py: error: --file-issues reads its findings file and takes no audit option\n'
        )
    if (args.dry_run or args.findings_sha256 is not None) and not args.file_issues:
        raise UsageError(
            'audit.py: error: --dry-run and --findings-sha256 apply to --file-issues only\n'
        )
    if args.file_issues and not re.fullmatch(r'[0-9a-f]{64}', args.findings_sha256 or ''):
        raise UsageError(
            'audit.py: error: --file-issues needs --findings-sha256, the 64 hex digits '
            'the grading run printed\n'
        )
    paths = [
        p
        for p in (args.private_out, args.dump, args.findings_out, args.file_issues)
        if p is not None
    ]
    if '' in paths:
        raise UsageError('audit.py: error: an output or input path is empty\n')
    if len({os.path.realpath(p) for p in paths}) != len(paths):
        raise UsageError('audit.py: error: two of the file options name the same file\n')
    # A file written on a runner can reach an artifact or a later step's log.
    if 'GITHUB_ACTIONS' in os.environ and (args.private_out is not None or args.dump is not None):
        raise UsageError(
            'audit.py: error: --private-out and --dump write private detail, '
            'so they are refused under GitHub Actions\n'
        )
    return args


def run(args):
    if args.file_issues:
        return file_issues(args.file_issues, args.findings_sha256, args.dry_run)
    return grade(args)


def crash_line(err):
    """A run-level crash as publishable text: its class and the positions in this
    repository's code it passed through, never its message."""
    frames = [
        f'{Path(f.filename).relative_to(REPO_ROOT)}:{f.lineno}'
        for f in traceback.extract_tb(err.__traceback__)
        if Path(f.filename).is_relative_to(REPO_ROOT)
    ]
    return ' <- '.join([f'audit failed: {type(err).__name__}', *reversed(frames)])


def encoded(lines):
    return ''.join(f'{line}\n' for line in lines).encode(errors='replace')


def write_lines(fd, lines):
    data = encoded(lines)
    while data:
        data = data[os.write(fd, data) :]


def main():
    """The publication boundary. Before anything else runs, fds 1 and 2 point at
    /dev/null, or at the --private-out file once it is parsed, so whatever any
    code or child process writes there stays private. Only the Report's public
    lines reach the original stdout, through a duplicate of it that no child
    process inherits (PEP 446)."""
    # F_DUPFD_CLOEXEC from 3: with fd 2 closed, a plain dup would take 2.
    public = fcntl.fcntl(1, fcntl.F_DUPFD_CLOEXEC, 3)
    devnull = os.open(os.devnull, os.O_WRONLY)
    null = fcntl.fcntl(devnull, fcntl.F_DUPFD_CLOEXEC, 3)
    os.close(devnull)
    os.dup2(null, 1)
    os.dup2(null, 2)
    sink = None
    try:
        args = parse_args(sys.argv[1:])
        if args.private_out is not None:
            try:
                sink = OwnerOnly(args.private_out)
            except OSError as err:
                raise UsageError(f'operator report not written: {errno_name(err)}') from None
            os.dup2(sink.fd, 1)
            os.dup2(sink.fd, 2)
        report = run(args)
    except UsageError as stop:
        report = Report([stop.text.rstrip('\n')], code=stop.code)
    except Exception as err:
        traceback.print_exc()
        report = Report([crash_line(err)], code=2)
    lost = None
    for stream in (sys.stdout, sys.stderr):
        if stream is None:  # Python started with that descriptor closed
            continue
        try:
            stream.flush()
        except OSError as err:
            lost = lost or errno_name(err)
    if sink is not None:
        os.dup2(null, 1)
        os.dup2(null, 2)
        # A report missing what the failed flush held never replaces an older one.
        if lost:
            sink.discard()
        if error := lost or sink.commit(report.private):
            report.public.append(f'operator report not written: {error}')
            report.code = max(report.code, 2)
    write_lines(public, report.public)
    sys.exit(report.code)


if __name__ == '__main__':
    main()
