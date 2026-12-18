#!/usr/bin/env python3
"""The community data refresh: the pull request a listed repository's own
refresh run proposes, and the issues its notices keep in step. Each subcommand
is one step of community-data-refresh.yaml; the proposal format and the issue
rules are in docs/workflows.md. Stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import ghrest
import owner
import workflow_commands

# A function's `repo` is a full name `<OWNER>/<name>`, which listed() checks.
OWNER = owner.module_owner()
BRANCH = 'community-data-refresh'
WORKFLOW = 'community-data-refresh.yaml'
# The proposal's artifact name, which the workflow's download step names too.
ARTIFACT = 'community-data-refresh'
# Keyed by repository name. Each row's paths are every file its refresh may
# propose; a proposal naming any other path is refused, so a repository's run
# reaches only its listed generated files through this job's write token.
REPOS = {
    'access': {
        'branch': 'dev',
        'paths': (
            'internal/blocklist/common.txt',
            'webauthn/aaguids_gen.go',
            'webauthn/testdata/aaguid.json',
        ),
    },
    'arrapi': {
        'branch': 'dev',
        'paths': (
            'releasename/upstream/patterns_gen.go',
            'releasename/upstream/testdata/upstream.json',
            'releasename/upstream/testdata/golden/fixtures.json',
            'releasename/upstream/testdata/golden/labels.json',
        ),
        'upstreams': {
            'trash-guides': 'https://github.com/TRaSH-Guides/Guides',
            'sonarr': 'https://github.com/Sonarr/Sonarr',
            'radarr': 'https://github.com/Radarr/Radarr',
        },
        'labels': ('candidate', 'out-of-model'),
    },
    'go': {
        'branch': 'dev',
        'paths': (
            'secretscan/rules_gen.go',
            'secretscan/internal/gen/pinned/gitleaks.toml.gz',
            'secretscan/testdata/golden.json',
        ),
    },
    'langtag': {
        'branch': 'dev',
        'paths': (
            'internal/cldr/cldr.go',
            'scripttable.go',
            'regiontable.go',
            'registrytable.go',
            'testdata/variant-prefixes.txt',
            'names/table.go',
            'names/testdata/names.golden',
        ),
    },
    'subflux': {
        'branch': 'dev',
        'paths': (
            'internal/release/patterns_gen.go',
            'internal/release/testdata/upstream.json',
            'internal/release/testdata/golden/fixtures.json',
            'internal/release/testdata/golden/labels.json',
        ),
        'upstreams': {
            'trash-guides': 'https://github.com/TRaSH-Guides/Guides',
            'sonarr': 'https://github.com/Sonarr/Sonarr',
            'radarr': 'https://github.com/Radarr/Radarr',
        },
        'labels': ('candidate', 'out-of-model'),
    },
}
# The events of a scheduled or hand-started run on the base branch; a pull
# request's run of the same workflow uploads an artifact anyone can shape.
EVENTS = frozenset({'schedule', 'workflow_dispatch'})
# GitHub's caps on a pull request's title and body, in characters.
TITLE_MAX = 256
BODY_MAX = 65536
# The most one proposal uploads as blobs; langtag's tables total about 240 KB.
FILES_MAX = 8 * 2**20
SHA = re.compile(r'^[0-9a-f]{40}$')
MANIFEST = 'proposal.json'
FILES = 'files'
NOTICES = 'notices.json'
NOTICES_MAX = 50
NOTICE_ID = re.compile(r'^[a-z0-9][a-z0-9-]*$')
NOTICE_ID_MAX = 64
NOTICE_KEYS = frozenset({'id', 'title', 'body', 'labels', 'upstream', 'from', 'to'})
NOTICE_NEEDS = ('id', 'title', 'body', 'labels')
# The attributes whose value is a URL, from HTML's attribute index
# (https://html.spec.whatwg.org/multipage/indices.html#attributes-3) plus the
# obsolete longdesc, which GitHub's sanitizer keeps on an image.
URL_ATTRS = frozenset(
    {
        'action', 'cite', 'data', 'formaction', 'href', 'itemid', 'itemtype',
        'longdesc', 'manifest', 'ping', 'poster', 'src', 'srcset', 'xlink:href',
    }
)  # fmt: skip
# The label on every issue this job keeps; a notice adds its own from its row.
ISSUE_LABEL = 'community-data'
OPENS_MAX = 10
# The most page requests check spends on a repository's issues, open ones
# first, ISSUES_PAGE to a page (read_issues).
ISSUES_REQUESTS = 2
ISSUES_PAGE = 100
# An issue is this job's by its body's last line, so text a person quotes
# above it cannot claim an id.
MARKER = re.compile(rf'<!-- community-data id=([a-z0-9][a-z0-9-]{{0,{NOTICE_ID_MAX - 1}}}) -->')
BULK_MARKER = '<!-- community-data bulk -->'
# issue_plan's key for the bulk issue; no notice id is empty.
BULK = ''
BULK_TITLE = 'Community data notices waiting for a later run'
LABEL_COLOR = 'c5def5'


class RefusedError(Exception):
    """An input or a proposal this job must not act on."""


class Notice(NamedTuple):
    """One validated notice; `body` is the issue body this job writes."""

    id: str
    title: str
    body: str
    labels: tuple[str, ...]
    compare: str = ''


def title_fault(title: str) -> str | None:
    """Why `title` cannot title a pull request or an issue, None when it can."""
    if not title.strip() or '\n' in title or '\r' in title:
        return 'the title must be one non-empty line'
    if len(title) > TITLE_MAX:
        return f'the title is {len(title)} characters, over {TITLE_MAX}'
    return None


def marker(nid: str) -> str:
    return f'<!-- community-data id={nid} -->'


def read_notice(i: int, entry, row: dict) -> Notice:
    """Entry `i` of a NOTICES file, validated against `row`, with the issue
    body this job writes: the compare link from the row's own upstream when it
    names one with `from` and `to`, the notice's body, then the marker."""
    if not isinstance(entry, dict):
        raise RefusedError(f'notice {i} is not an object')
    unknown = sorted(set(entry) - NOTICE_KEYS)
    if unknown:
        raise RefusedError(f'notice {i} holds unknown keys: {", ".join(unknown)}')
    missing = [k for k in NOTICE_NEEDS if k not in entry]
    if missing:
        raise RefusedError(f'notice {i} lacks {", ".join(missing)}')
    nid = entry['id']
    if not isinstance(nid, str) or len(nid) > NOTICE_ID_MAX or not NOTICE_ID.fullmatch(nid):
        raise RefusedError(f'notice {i}: {nid!r} is not a notice id')
    where = f'notice {nid!r}'
    labels = entry['labels']
    if not isinstance(labels, list) or not all(isinstance(n, str) for n in labels):
        raise RefusedError(f'{where}: labels is not a list of labels')
    allowed = row['labels']
    for label in labels:
        if label not in allowed:
            raise RefusedError(f'{where}: label {label!r} is not one of {", ".join(allowed)}')
    if len(set(labels)) != len(labels):
        raise RefusedError(f'{where}: names a label twice')
    upstreams = row.get('upstreams', {})
    upstream = entry.get('upstream')
    if 'upstream' in entry and (not isinstance(upstream, str) or upstream not in upstreams):
        raise RefusedError(f'{where}: upstream {upstream!r} is not one of {", ".join(upstreams)}')
    compare = link = ''
    commits = [entry[k] for k in ('from', 'to') if k in entry]
    if commits:
        if upstream is None:
            raise RefusedError(f'{where}: from and to need an upstream')
        if len(commits) != 2 or not all(isinstance(c, str) and SHA.fullmatch(c) for c in commits):
            raise RefusedError(f'{where}: from and to are two 40-hex commits')
        compare = f'{upstreams[upstream]}/compare/{commits[0]}...{commits[1]}'
        link = f'Upstream change: {compare}'
    title, body = entry['title'], entry['body']
    for field, text in (('title', title), ('body', body)):
        if not isinstance(text, str):
            raise RefusedError(f'{where}: the {field} is not text')
    fault = title_fault(title)
    if fault:
        raise RefusedError(f'{where}: {fault}')
    # The link goes first, so no block the body leaves open can hide it.
    written = '\n\n'.join(b for b in (link, body.rstrip(), marker(nid)) if b) + '\n'
    if len(written) > BODY_MAX:
        raise RefusedError(f'{where}: the body is {len(written)} characters, over {BODY_MAX}')
    return Notice(nid, title, written, tuple(labels), compare)


def read_notices(root: Path, row: dict) -> list[Notice] | None:
    """The notices of the proposal at `root`, None for a row that declares no
    labels. A row that declares labels carries NOTICES in every proposal (an
    empty list reports nothing); a row that declares none carries none."""
    path = root / NOTICES
    present = os.path.lexists(path)
    if 'labels' not in row:
        if present:
            raise RefusedError(f'{NOTICES} is present, but this row declares no labels')
        return None
    if not present:
        raise RefusedError(f'{NOTICES} is missing, and this row declares labels')
    if path.is_symlink() or not path.is_file():
        raise RefusedError(f'{NOTICES} is not a regular file')
    size = path.stat().st_size
    if size > FILES_MAX:
        raise RefusedError(f'{NOTICES} is {size} bytes, over {FILES_MAX}')
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError) as err:
        raise RefusedError(f'{NOTICES} is unreadable: {err}') from None
    if not isinstance(doc, list):
        raise RefusedError(f'{NOTICES} holds no list of notices')
    if len(doc) > NOTICES_MAX:
        raise RefusedError(f'{NOTICES} holds {len(doc)} notices, over {NOTICES_MAX}')
    notices, seen = [], set()
    for i, entry in enumerate(doc):
        n = read_notice(i, entry, row)
        if n.id in seen:
            raise RefusedError(f'notice {n.id!r} is listed twice')
        seen.add(n.id)
        notices.append(n)
    return notices


def value_in(body, keys: tuple[str, ...]):
    """The value `keys` names in `body`, a response body, or None where a step
    of the path is not an object holding the next one."""
    found = body
    for key in keys:
        found = found.get(key) if isinstance(found, dict) else None
    return found


def text_or_none(body, keys: tuple[str, ...]) -> str | None:
    """The text `keys` names in `body`, a response body, None when the path is
    not there or its value is not text."""
    found = value_in(body, keys)
    return found if isinstance(found, str) else None


def text_in(body, keys: tuple[str, ...], where: str, noun: str) -> str:
    """The text `keys` names in `body`, the body `where` answered. Refuses
    unless the path is there and the value is text, so a body this job cannot
    read reaches the log as an error rather than a traceback."""
    found = text_or_none(body, keys)
    if found is None:
        raise RefusedError(f'{where} answered no {noun}')
    return found


def int_in(body, keys: tuple[str, ...], where: str, noun: str) -> int:
    """The integer `keys` names in `body`, the body `where` answered, refused
    like text_in. True is no integer, so a bool never reaches a path or a cap."""
    found = value_in(body, keys)
    if type(found) is not int:
        raise RefusedError(f'{where} answered no {noun}')
    return found


def objects_in(body, where: str, noun: str) -> list[dict]:
    """`body`, the listing `where` answered, as its objects. Refuses unless it
    is a list of objects, so a field read off an item is there to read or
    diagnosed here."""
    if not isinstance(body, list) or not all(isinstance(i, dict) for i in body):
        raise RefusedError(f'{where} answered no list of {noun}')
    return body


def issues_in(body, where: str, repo: str) -> list[dict]:
    """`body`, the issue listing `where` answered, as its issues: each an
    object of `repo` by its `repository_url`, with an integer number, a state
    of open or closed and a list of label objects with text names. The planner reads those fields
    without checking them again and writes to `repo`'s issue of that number,
    and an edit replaces its labels with the ones read, so a listing it cannot
    plan from is refused here."""
    found = objects_in(body, where, 'issues')
    home = f'{ghrest.api_base()}repos/{repo}'.casefold()
    for issue in found:
        labels = issue.get('labels')
        if (
            type(issue.get('number')) is not int
            or issue.get('state') not in ('open', 'closed')
            or not (isinstance(labels, list) and all(text_or_none(n, ('name',)) for n in labels))
        ):
            raise RefusedError(f'{where} answered no list of issues')
        if (text_or_none(issue, ('repository_url',)) or '').casefold() != home:
            raise RefusedError(
                f'{where} answered issue {issue["number"]} of'
                f' {issue.get("repository_url")!r}, not of {repo}'
            )
    return found


class Listing(NamedTuple):
    """What issue_pages read: the issues, pull requests dropped; `listed`, the
    rows its pages carried, pull requests included; `made`, the requests spent;
    and whether the listing ended within them."""

    issues: list[dict]
    listed: int
    made: int
    ended: bool


def issue_pages(gh: ghrest.Client, path: str, repo: str, requests: int) -> Listing:
    """The issues of `repo` the listing at `path` holds within `requests` page
    requests. The end is the page the API does not continue: a page shorter
    than the one asked for is its own choice of page size, not an end, which is
    why rows and requests are counted apart. No request is made, and the
    listing has not ended, when `requests` is not positive."""
    issues: list[dict] = []
    listed = made = 0
    if requests <= 0:
        return Listing(issues, listed, made, ended=False)
    try:
        for url, resp in gh.page_responses(path, ISSUES_PAGE, requests):
            made += 1
            batch = issues_in(gh.json_of('GET', url, resp), f'GET {url}', repo)
            listed += len(batch)
            issues += [i for i in batch if 'pull_request' not in i]
    except ghrest.PageCapError:
        return Listing(issues, listed, made, ended=False)
    return Listing(issues, listed, made, ended=True)


def read_issues(gh: ghrest.Client, repo: str) -> tuple[list[dict], str | None]:
    """`repo`'s ISSUE_LABEL issues within ISSUES_REQUESTS page requests, and
    why their CLOSED history is incomplete, None when it is not: every open
    one, then the closed ones newest update first in the requests left.
    Labelled pull requests are listed with them and dropped. Refused when the
    open listing does not end inside the budget, since a partial open set would
    plan a duplicate or miss a close; an incomplete closed history is reported
    rather than refused, because only a create needs it (issue_plan)."""
    path = f'repos/{repo}/issues?labels={ISSUE_LABEL}&state={{}}&sort=updated&direction=desc'
    where = f'{ISSUE_LABEL} listing of {repo}'
    opened = issue_pages(gh, path.format('open'), repo, ISSUES_REQUESTS)
    if not opened.ended:
        raise RefusedError(
            f'the open {where} did not end within the {ISSUES_REQUESTS} requests this job'
            f' makes: {opened.made} requests listed {opened.listed} issues and pull requests'
        )
    closed = issue_pages(gh, path.format('closed'), repo, ISSUES_REQUESTS - opened.made)
    if closed.ended:
        return opened.issues + closed.issues, None
    if not closed.made:
        gap = (
            f'no request was left for the closed {where}: the open listing spent all'
            f' {ISSUES_REQUESTS} this job makes'
        )
    else:
        gap = (
            f'the closed {where} did not end within the {closed.made} of {ISSUES_REQUESTS}'
            f' requests left to it, which listed {closed.listed} issues and pull requests'
        )
    return opened.issues + closed.issues, gap


def last_line(text: str) -> str:
    return text.rstrip().rpartition('\n')[2]


def issue_key(issue: dict) -> str | None:
    """The notice id on the last line of `issue`'s body, BULK for the bulk
    issue, None for an issue this job did not write."""
    body = issue.get('body')
    if not isinstance(body, str):
        return None
    last = last_line(body)
    if last == BULK_MARKER:
        return BULK
    found = MARKER.fullmatch(last)
    return found[1] if found else None


def is_open(issue: dict) -> bool:
    return issue.get('state') == 'open'


def written(kind: str, title: str, body: str, labels, issue: dict | None, managed) -> dict | None:
    """The `kind` action writing `title`, `body` and `labels` to `issue` (None
    to create one), or None for an edit of an issue already in step. The
    labels a person added outside `managed` are kept."""
    theirs = [n['name'] for n in issue.get('labels', ())] if issue else []
    want = [ISSUE_LABEL, *labels, *(n for n in theirs if n not in managed)]
    if kind == 'edit':
        now = (issue.get('title'), issue.get('body'), set(theirs))
        if now == (title, body, set(want)):
            return None
    action = {'kind': kind, 'title': title, 'body': body, 'labels': want}
    if issue:
        action['number'] = issue['number']
    return action


def code_span(text: str) -> str:
    """`text` as one inline code span, which GitHub shows as text whatever it holds."""
    tick = '`' * (max(map(len, re.findall('`+', text)), default=0) + 1)
    # CommonMark strips one space each side, so `text` may start or end with a
    # backtick: https://spec.commonmark.org/0.31.2/#code-spans
    return f'{tick} {text} {tick}'


def bulk_body(titles: list[str]) -> str:
    listing = ''.join(f'- {code_span(t)}\n' for t in titles)
    return (
        f'This run opened or reopened {OPENS_MAX} issues, the most one run opens. These notices'
        f' wait for a later run:\n\n{listing}\n{BULK_MARKER}\n'
    )


class Plan(NamedTuple):
    """The writes that bring a repository's issues in step with its notices,
    and `held`: the names of the issues this plan does not create because an
    incomplete closed history cannot tell an absent issue from an unread
    closed one (a notice id, or BULK_TITLE for the bulk tracker). A caller
    that applies the plan owes a person a warning naming them, since they stay
    without an issue until a run reads their closed history."""

    actions: list[dict]
    held: list[str]


def issue_plan(
    notices: list[Notice], issues: list[dict], managed, closed_complete: bool = True
) -> Plan:
    """The writes that bring a repository's `issues` in step with `notices`: one
    issue per notice id, created, reopened or edited in notice order, at most
    OPENS_MAX created or reopened (the rest in one bulk issue), then every open
    issue no notice lists closed. Of several with one id, an open one outranks a
    closed one, then the higher number. `managed` is the labels an edit replaces.
    When `closed_complete` is false the closed history was not read whole, so a
    create is held (its closed issue may be unread) and the rest is planned."""
    managed = {ISSUE_LABEL, *managed}
    kept, closes = {}, []
    for issue in sorted(issues, key=lambda i: (is_open(i), i['number']), reverse=True):
        key = issue_key(issue)
        if key is None:
            continue
        if key in kept:
            if is_open(issue):
                closes.append(issue['number'])
            continue
        kept[key] = issue
    actions, deferred, held, opens = [], [], [], 0
    for n in notices:
        issue = kept.get(n.id)
        if issue and is_open(issue):
            action = written('edit', n.title, n.body, n.labels, issue, managed)
        elif opens == OPENS_MAX:
            deferred.append(n.title)
            continue
        else:
            if issue is None and not closed_complete:
                held.append(n.id)
                continue
            opens += 1
            action = written(
                'reopen' if issue else 'create', n.title, n.body, n.labels, issue, managed
            )
        if action:
            actions.append(action)
    bulk = kept.pop(BULK, None)
    if deferred and (bulk is not None or closed_complete):
        kind = 'create' if bulk is None else 'edit' if is_open(bulk) else 'reopen'
        action = written(kind, BULK_TITLE, bulk_body(deferred), (), bulk, managed)
        if action:
            actions.append(action)
    elif deferred:
        held.append(BULK_TITLE)
    elif bulk and is_open(bulk):
        closes.append(bulk['number'])
    listed = {n.id for n in notices}
    closes += [i['number'] for k, i in kept.items() if k not in listed and is_open(i)]
    return Plan(actions + [{'kind': 'close', 'number': n} for n in sorted(closes)], held)


class Rendering(HTMLParser):
    """The URL attribute values, the text and whether the page builds part of
    one HTML rendering in the browser."""

    def __init__(self, html: str):
        super().__init__()
        self.urls: list[str] = []
        self.text: list[str] = []
        self.built = False
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.urls += [value or '' for name, value in attrs if name in URL_ATTRS]
        # GitHub's math (MathJax, whose \href is a link) and its diagram and map
        # fences are built client-side, so their links never reach this HTML:
        # https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/writing-mathematical-expressions
        # https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/creating-diagrams
        classes = next((v or '' for n, v in attrs if n == 'class'), '').split()
        self.built |= tag == 'math-renderer' or 'render-needs-enrichment' in classes

    def handle_data(self, data):
        self.text.append(data)


def check_renders(gh: ghrest.Client, repo: str, notices: list[Notice], actions: list[dict]) -> None:
    """Refuses unless GitHub renders each of `notices`' issue bodies, and the
    bulk issue's body when `actions` write it, as `repo`'s issue page does, with
    no URL but the notice's compare link, nothing the browser builds and its
    marker hidden. A failed render refuses too: the check is never skipped."""
    bodies = [(f'notice {n.id!r}', n.body, n.compare) for n in notices]
    bodies += [('the bulk issue', a['body'], None) for a in actions if issue_key(a) == BULK]
    for where, body, compare in bodies:
        # gfm in the repository's context is the issue page's rendering, where a
        # reference or @name becomes a link:
        # https://docs.github.com/en/get-started/writing-on-github/working-with-advanced-formatting/autolinked-references-and-urls
        sent = {'text': body, 'mode': 'gfm', 'context': repo}
        try:
            resp = gh.request('POST', 'markdown', sent)
        except ghrest.ApiError as err:
            raise RefusedError(f'{where}: GitHub did not render its body: {err}') from None
        seen = Rendering(resp.body.decode(errors='replace'))
        # An empty href is refused too: '' is no notice's compare link.
        if any(not compare or url != compare for url in seen.urls):
            other = ' other than the compare link' if compare else ''
            raise RefusedError(f'{where}: GitHub renders its body with a link or an image{other}')
        if seen.built:
            raise RefusedError(
                f'{where}: GitHub renders its body with math or a diagram, which the page'
                ' builds in the browser'
            )
        if last_line(body) in ''.join(seen.text):
            raise RefusedError(f'{where}: GitHub renders its marker as text')


def apply_issues(gh: ghrest.Client, repo: str, actions: list[dict]) -> list[str]:
    """Write `actions`, an issue plan, to `repo`, creating each label it names
    that `repo` lacks first; one line per action, '<verb> <issue url>'."""
    api = f'repos/{repo}'
    for name in dict.fromkeys(n for a in actions for n in a.get('labels', ())):
        if not present(gh, f'{api}/labels/{quote(name, safe="")}', ('name',), 'label name'):
            gh.send('POST', f'{api}/labels', {'name': name, 'color': LABEL_COLOR})
    said = []
    for a in actions:
        text = {k: a[k] for k in ('title', 'body', 'labels') if k in a}
        issue = f'{api}/issues/{a["number"]}' if 'number' in a else ''
        match a['kind']:
            case 'create':
                verb, method, path, body = 'opened', 'POST', f'{api}/issues', text
            case 'edit':
                verb, method, path, body = 'edited', 'PATCH', issue, text
            case 'reopen':
                verb, method, path = 'reopened', 'PATCH', issue
                body = {'state': 'open', **text}
            case _:
                verb, method, path = 'closed', 'PATCH', issue
                body = {'state': 'closed', 'state_reason': 'completed'}
        done = gh.send(method, path, body)
        said.append(f'{verb} {text_in(done, ("html_url",), f"{method} {path}", "issue url")}')
    return said


def write_outputs(values: dict[str, str]) -> None:
    lines = ''.join(f'{k}={v}\n' for k, v in values.items())
    path = os.environ.get('GITHUB_OUTPUT')
    if path:
        with open(path, 'a') as fh:
            fh.write(lines)
    workflow_commands.say_lines(lines)


def listed(repo: str) -> dict:
    """The REPOS row of `repo`, the full name `<OWNER>/<name>` of a refreshed
    repository; any other name is refused, another owner's included."""
    head, _, name = repo.partition('/')
    if head != OWNER:
        raise RefusedError(f'{repo!r} is not a repository of {OWNER}')
    if name not in REPOS:
        raise RefusedError(f'repo {repo!r} is not refreshed')
    return REPOS[name]


def plan(api, only: str) -> list[dict[str, str]]:
    """The matrix rows, each a REPOS name as `repo` and its `full_name` from
    OWNER's listing, for a run limited to the space- or comma-separated names
    `only` ('' for every one). Only a live, non-fork repository of OWNER is
    refreshed: one `only` names is refused otherwise, and with no `only` a row
    OWNER does not hold so is left out with a notice."""
    names = only.replace(',', ' ').split()
    unknown = [n for n in names if n not in REPOS]
    if unknown:
        raise RefusedError(
            f'{", ".join(unknown)} not refreshed. The repositories are {", ".join(REPOS)}'
        )
    wanted = list(dict.fromkeys(names or REPOS))
    if not wanted:
        raise RefusedError('REPOS lists no repository')
    held = {
        r['full_name'].partition('/')[2]: r['full_name']
        for r in owner.owned_repos(api, OWNER)
        if not r.get('archived') and not r.get('fork')
    }
    missing = [n for n in wanted if n not in held]
    if missing:
        text = f'{OWNER} has no live, non-fork repository {", ".join(missing)}'
        if names:
            raise RefusedError(text)
        print(workflow_commands.command('notice', f'{text}, so this run does not refresh it'))
    rows = [{'repo': n, 'full_name': held[n]} for n in wanted if n in held]
    if not rows:
        raise RefusedError(f'{OWNER} holds none of the repositories REPOS lists')
    return rows


def cmd_plan(a) -> int:
    write_outputs({'matrix': json.dumps(plan(ghrest.DEFAULT, a.only), separators=(',', ':'))})
    return 0


class Run(NamedTuple):
    id: int
    base: str
    url: str


def locate(gh: ghrest.Client, repo: str) -> Run:
    """The newest completed refresh run of `repo` on its base branch, refused
    unless it succeeded and still holds its proposal: an older proposal is
    never read in its place. The listing is walked only until a run on the base
    branch is found, so the usual read is one page. "No run" is a fact about the
    whole listing, and a listing that reaches GitHub's run-search ceiling
    without one is refused as inconclusive (ghrest.SearchCeilingError)."""
    branch = listed(repo)['branch']
    path = (
        f'repos/{repo}/actions/workflows/{WORKFLOW}/runs'
        f'?branch={branch}&status=completed&exclude_pull_requests=true'
    )

    def eligible(r: dict) -> bool:
        event = r.get('event')
        if not isinstance(event, str):
            raise RefusedError(f'GET {path} answered a workflow run with no event')
        return (
            event in EVENTS
            and r.get('head_branch') == branch
            and text_or_none(r, ('head_repository', 'full_name')) == repo
        )

    runs = gh.runs(path, stop=eligible)
    if not runs or not eligible(runs[-1]):
        raise RefusedError(f'{repo} has no completed {WORKFLOW} run on {branch}')
    r = runs[-1]
    if r.get('conclusion') != 'success':
        raise RefusedError(
            f"{repo}'s newest refresh run {r.get('html_url')} concluded"
            f' {r.get("conclusion")}, so it proposes nothing'
        )
    if type(r.get('id')) is not int or not SHA.fullmatch(text_or_none(r, ('head_sha',)) or ''):
        raise RefusedError(f'run {r.get("html_url")} names no run id and commit')
    run = Run(r['id'], r['head_sha'], text_in(r, ('html_url',), f'GET {path}', 'run url'))
    check_proposal_held(gh, repo, run)
    return run


def check_proposal_held(gh: ghrest.Client, repo: str, run: Run) -> None:
    """Refuses unless `run` holds an unexpired ARTIFACT, which the repository's
    own workflow keeps only for its retention-days. The listing is read up to
    the page holding a live one, so a page past it is never requested."""
    path = f'repos/{repo}/actions/runs/{run.id}/artifacts?name={ARTIFACT}'
    named = False
    for url, resp in gh.page_responses(path):
        where = f'GET {url}'
        batch = ghrest.page_batch(url, gh.json_of('GET', url, resp), 'artifacts')
        for a in objects_in(batch, where, 'artifacts'):
            if a.get('name') == ARTIFACT:
                if a.get('expired') is False:
                    return
                named = True
    first = f"Run {repo}'s {WORKFLOW} first, then this workflow"
    if not named:
        raise RefusedError(
            f"{repo}'s newest refresh run {run.url} uploaded no {ARTIFACT} artifact. {first}"
        )
    raise RefusedError(
        f"The {ARTIFACT} artifact of {repo}'s newest refresh run {run.url} has expired. {first}"
    )


def cmd_locate(a) -> int:
    run = locate(ghrest.DEFAULT, a.repo)
    workflow_commands.say(t'reading {run.url}')
    write_outputs({'run-id': str(run.id), 'base': run.base})
    return 0


class Proposal:
    """A validated proposal directory for one REPOS row: `changes`, the paths
    it changes, `title` and `body` when it changes anything, and `notices`, None
    for a row that declares no labels."""

    def __init__(self, root: Path, row: dict):
        self.root = root
        allowed = row['paths']
        try:
            doc = json.loads((root / MANIFEST).read_text())
        except (OSError, ValueError) as err:
            raise RefusedError(f'{MANIFEST} is unreadable: {err}') from None
        changes = doc.get('changes') if isinstance(doc, dict) else None
        if not isinstance(changes, list) or not all(isinstance(c, str) for c in changes):
            raise RefusedError(f'{MANIFEST} holds no list of paths')
        if len(set(changes)) != len(changes):
            raise RefusedError(f'{MANIFEST} names a path twice')
        outside = sorted(set(changes) - set(allowed))
        if outside:
            raise RefusedError(f'{", ".join(outside)} is not a path this refresh may change')
        found = self._files()
        if found != set(changes):
            raise RefusedError(
                f'{FILES}/ holds {sorted(found)}, but {MANIFEST} lists {sorted(changes)}'
            )
        self.changes = changes
        self.title = self.body = ''
        if changes:
            self.title = self._read('title').removesuffix('\n')
            self.body = self._read('body.md')
            fault = title_fault(self.title)
            if fault:
                raise RefusedError(fault)
            if len(self.body) > BODY_MAX:
                raise RefusedError(f'the body is {len(self.body)} characters, over {BODY_MAX}')
        self.notices = read_notices(root, row)

    def _files(self) -> set[str]:
        """The path of every file under FILES, refusing anything but regular
        files and folders, and a total over FILES_MAX."""
        top = self.root / FILES
        if top.is_symlink() or (top.exists() and not top.is_dir()):
            raise RefusedError(f'{FILES} is not a folder')
        found, size = set(), 0
        for folder, dirs, names in os.walk(top):
            for name in dirs + names:
                path = Path(folder) / name
                rel = path.relative_to(top).as_posix()
                if path.is_symlink() or not (path.is_dir() or path.is_file()):
                    raise RefusedError(f'{FILES}/{rel} is not a regular file or folder')
                if name in names:
                    found.add(rel)
                    size += path.stat().st_size
        if size > FILES_MAX:
            raise RefusedError(f'the proposal holds {size} bytes, over {FILES_MAX}')
        return found

    def _read(self, name: str) -> str:
        try:
            return (self.root / name).read_text()
        except (OSError, UnicodeDecodeError) as err:
            raise RefusedError(f'{name} is unreadable: {err}') from None

    def file(self, path: str) -> Path:
        return self.root / FILES / path


def cmd_check(a) -> int:
    row = listed(a.repo)
    p = Proposal(Path(a.proposal), row)
    actions = []
    if p.notices is not None:
        issues, gap = read_issues(ghrest.DEFAULT, a.repo)
        plan = issue_plan(p.notices, issues, row['labels'], gap is None)
        actions = plan.actions
        if plan.held:
            print(
                workflow_commands.command(
                    'warning',
                    f'{gap}, so {", ".join(plan.held)} may already have a closed issue and'
                    ' none is created for them in this run',
                )
            )
        check_renders(ghrest.DEFAULT, a.repo, p.notices, actions)
    Path(a.plan).write_text(json.dumps(actions, indent=2) + '\n')
    write_outputs(
        {
            'changed': 'true' if p.changes else 'false',
            'notices_changed': 'true' if actions else 'false',
        }
    )
    return 0


def present(gh: ghrest.Client, url: str, keys: tuple[str, ...], noun: str) -> bool:
    """Whether GET `url` answers the resource: False only on a 404, True only
    when the body holds the text `keys` names; any other answer refuses, so an
    empty or malformed 2xx never reads as absence or as presence."""
    try:
        found = gh.get(url)
    except ghrest.NotFoundError:
        return False
    text_in(found, keys, f'GET {url}', noun)
    return True


def text_at(gh: ghrest.Client, url: str, keys: tuple[str, ...], noun: str) -> str:
    """The text `keys` names in the one resource GET `url` answers; text_in owns
    the refusal."""
    return text_in(gh.get(url), keys, f'GET {url}', noun)


def commit_tree(gh: ghrest.Client, repo: str, commit: str) -> str:
    return text_at(gh, f'repos/{repo}/git/commits/{commit}', ('tree', 'sha'), 'commit tree')


def tree_of(gh: ghrest.Client, repo: str, base: str, p: Proposal) -> str:
    """The SHA of the tree that is commit `base`'s with `p.changes` applied."""
    api = f'repos/{repo}/git'
    base_tree = commit_tree(gh, repo, base)
    entries = []
    for path in p.changes:
        content = base64.b64encode(p.file(path).read_bytes()).decode()
        blob = gh.send('POST', f'{api}/blobs', {'content': content, 'encoding': 'base64'})
        sha = text_in(blob, ('sha',), f'POST {api}/blobs', 'blob id')
        entries.append({'path': path, 'mode': '100644', 'type': 'blob', 'sha': sha})
    made = gh.send('POST', f'{api}/trees', {'base_tree': base_tree, 'tree': entries})
    return text_in(made, ('sha',), f'POST {api}/trees', 'tree id')


def object_at(gh: ghrest.Client, repo: str, ref: str, path: str) -> str | None:
    """The git object id of `path` at `ref`, None when `ref` has no such path."""
    # The object media type answers one object, with no content past 1 MB, for a
    # file, a folder or a link: https://docs.github.com/en/rest/repos/contents
    url = f'repos/{repo}/contents/{path}?ref={ref}'
    try:
        found = gh.get(url, ('Accept: application/vnd.github.object+json',))
    except ghrest.NotFoundError:
        return None
    return text_in(found, ('sha',), f'GET {url}', 'object id')


def edited_since(gh: ghrest.Client, repo: str, base: str, tip: str, p: Proposal) -> list[str]:
    """Each of `p.changes` whose object differs between commits `base` and
    `tip`, as '<path> (<id at base> to <id at tip>)'."""
    edited = []
    for path in p.changes:
        was, now = object_at(gh, repo, base, path), object_at(gh, repo, tip, path)
        if was != now:
            edited.append(f'{path} ({was or "absent"} to {now or "absent"})')
    return edited


class Outcome(NamedTuple):
    """What propose did; `warning` when it proposed nothing someone must know of."""

    text: str
    warning: bool = False


class Pr(NamedTuple):
    """The open proposal pull request as this job reads it; `body` is '' for the
    empty body GitHub answers as null."""

    number: int
    head: str
    url: str
    title: str
    body: str


def read_pr(gh: ghrest.Client, api: str, base_branch: str) -> Pr | None:
    """The open pull request from BRANCH into `base_branch`, None only when the
    listing ends holding none: a page with no pull request but a next page is
    read on. Refuses unless the first one carries every field this job writes
    against, so no caller indexes the listing itself."""
    path = f'{api}/pulls?state=open&head={OWNER}:{BRANCH}&base={base_branch}'
    for url, resp in gh.page_responses(path):
        where = f'GET {url}'
        found = objects_in(gh.json_of('GET', url, resp), where, 'open pull requests')
        if found:
            break
    else:
        return None
    pr = found[0]
    body = pr.get('body')
    if body is not None and not isinstance(body, str):
        raise RefusedError(f'{where} answered no pull request body')
    head = text_in(pr, ('head', 'sha'), where, 'pull request head commit')
    if not SHA.fullmatch(head):
        raise RefusedError(f'{where} answered no pull request head commit')
    return Pr(
        int_in(pr, ('number',), where, 'pull request number'),
        head,
        text_in(pr, ('html_url',), where, 'pull request url'),
        text_in(pr, ('title',), where, 'pull request title'),
        body or '',
    )


# Requires each ref to point at its beforeOid, all zeros for a ref that must
# not exist, and applies every update or none:
# https://docs.github.com/en/graphql/reference/mutations#updaterefs
UPDATE_REFS = """
mutation($repo: ID!, $ref: GitRefname!, $after: GitObjectID!, $before: GitObjectID!) {
  updateRefs(input: {repositoryId: $repo, refUpdates: [
    {name: $ref, afterOid: $after, beforeOid: $before, force: true}]}) {
    clientMutationId
  }
}
"""
ABSENT = '0' * 40


def branch_oid(gh: ghrest.Client, api: str) -> str:
    """The commit BRANCH points at, ABSENT on the 404 that says it is not there;
    any other answer refuses."""
    url = f'{api}/git/ref/heads/{BRANCH}'
    try:
        found = gh.get(url)
    except ghrest.NotFoundError:
        return ABSENT
    oid = text_in(found, ('object', 'sha'), f'GET {url}', 'commit for the branch')
    if not SHA.fullmatch(oid):
        raise RefusedError(f'GET {url} answered no commit for the branch')
    return oid


def move_branch(gh: ghrest.Client, api: str, before: str, commit: str) -> None:
    """Point BRANCH at `commit` only while it still points at `before`, so a
    push made since `before` was read refuses rather than being overwritten."""
    node = text_at(gh, api, ('node_id',), 'repository id')
    variables = {'repo': node, 'ref': f'refs/heads/{BRANCH}', 'after': commit, 'before': before}
    done = gh.send('POST', 'graphql', {'query': UPDATE_REFS, 'variables': variables})
    errors = value_in(done, ('errors',))
    if errors is not None or not isinstance(value_in(done, ('data', 'updateRefs')), dict):
        raise RefusedError(
            f'{BRANCH} was not moved from {before} to {commit}, so this run proposes'
            f' nothing: {json.dumps(errors if errors is not None else done)[:300]}'
        )


def propose(gh: ghrest.Client, repo: str, bot: str, base: str, p: Proposal) -> Outcome:
    """Open or update the pull request from BRANCH into `repo`'s base branch
    carrying `p` as one commit on `base`, the commit its refresh ran on. An
    open one whose commits are not all `bot`'s holds someone's work, so it is
    left as it is, with a warning; one already carrying the proposed tree gets
    no new commit. Refuses, writing nothing, when `base` is no longer in the
    base branch's history, or when the base branch changed a proposed path
    since `base`, which the proposal would overwrite. A push to BRANCH since
    this run read it refuses too, and the branch keeps that push."""
    base_branch = listed(repo)['branch']
    api = f'repos/{repo}'
    pr = read_pr(gh, api, base_branch)
    if pr:
        listing = f'{api}/pulls/{pr.number}/commits'
        commits = objects_in(gh.pages(listing), f'GET {listing}', 'commits')
        shas = {text_or_none(c, ('sha',)) for c in commits}
        if not all(sha and SHA.fullmatch(sha) for sha in shas):
            raise RefusedError(f'GET {listing} answered a commit with no commit id')
        if pr.head not in shas:
            raise RefusedError(
                f'GET {listing} does not hold {pr.head}, the head of {pr.url}, so it is left'
                ' as it is and this run proposes nothing rather than guess whose work it carries'
            )
        # The listing stops at 250 commits however well it is paged, so it alone
        # cannot say every commit is the bot's; the pull request's own count at
        # the same head is what settles it:
        # https://docs.github.com/en/rest/pulls/pulls#list-commits-on-a-pull-request
        detail = gh.get(f'{api}/pulls/{pr.number}')
        head = text_or_none(detail, ('head', 'sha'))
        counted = value_in(detail, ('commits',))
        if head != pr.head or type(counted) is not int or counted != len(shas):
            raise RefusedError(
                f'{pr.url} reports {counted} commits at {head} and this'
                f' run read {len(shas)} at {pr.head}, so it is left as it is and this'
                f' run proposes nothing rather than guess whose work it carries'
            )
        others = sorted(
            {text_or_none(c, ('author', 'login')) or '(unknown)' for c in commits} - {bot}
        )
        if others:
            return Outcome(
                f'{pr.url} carries commits by {", ".join(others)}, so it is left as it is'
                ' and this run proposes nothing',
                warning=True,
            )
    again = f"Run {repo}'s {WORKFLOW}, then this workflow"
    # One read of the tip, so the history and path checks judge the same commit.
    # git/ref/ answers one exact ref; git/refs/ also answers a list of the refs
    # it prefixes: https://docs.github.com/en/rest/git/refs#get-a-reference
    head_ref = f'{api}/git/ref/heads/{base_branch}'
    ref = gh.get_or_none(head_ref)
    if ref is None:
        raise RefusedError(f'{repo} has no {base_branch} branch to propose to')
    tip = text_in(ref, ('object', 'sha'), f'GET {head_ref}', 'commit for the branch')
    if not SHA.fullmatch(tip):
        raise RefusedError(f'GET {head_ref} answered no commit for the branch')
    # status is not cut by the endpoint's 300-file cap
    # (https://docs.github.com/en/rest/commits/commits#compare-two-commits); a
    # base with no common ancestor, or one GitHub no longer holds, answers 404.
    compare = f'{api}/compare/{base}...{tip}?per_page=1'
    try:
        status = text_at(gh, compare, ('status',), 'comparison status')
    except ghrest.NotFoundError:
        status = 'gone'
    if status not in ('ahead', 'identical'):
        raise RefusedError(
            f'{base} is not in the history of {base_branch} ({status}), so it was rewritten'
            f' after the refresh ran. {again}'
        )
    edited = edited_since(gh, repo, base, tip, p)
    if edited:
        raise RefusedError(
            f'{base_branch} changed {", ".join(edited)} since {base}, the commit the refresh'
            f' ran on, which the proposal would overwrite. {again}'
        )
    tree = tree_of(gh, repo, base, p)
    if pr and commit_tree(gh, repo, pr.head) == tree:
        if (pr.title, pr.body) == (p.title, p.body):
            return Outcome(f'{pr.url} already proposes this change')
        gh.send('PATCH', f'{api}/pulls/{pr.number}', {'title': p.title, 'body': p.body})
        return Outcome(f'updated the text of {pr.url}')
    posted = gh.send(
        'POST', f'{api}/git/commits', {'message': p.title, 'tree': tree, 'parents': [base]}
    )
    commit = text_in(posted, ('sha',), f'POST {api}/git/commits', 'commit id')
    # With a pull request, its head is the one the authorship check judged.
    move_branch(gh, api, pr.head if pr else branch_oid(gh, api), commit)
    if pr:
        gh.send('PATCH', f'{api}/pulls/{pr.number}', {'title': p.title, 'body': p.body})
        return Outcome(f'updated {pr.url}')
    made = gh.send(
        'POST',
        f'{api}/pulls',
        {'title': p.title, 'body': p.body, 'head': BRANCH, 'base': base_branch},
    )
    return Outcome(
        f'opened {text_in(made, ("html_url",), f"POST {api}/pulls", "pull request url")}'
    )


def cmd_propose(a) -> int:
    p = Proposal(Path(a.proposal), listed(a.repo))
    if not p.changes:
        print('no change')
        return 0
    done = propose(ghrest.DEFAULT, a.repo, a.bot, a.base, p)
    if not done.warning:
        workflow_commands.say(t'{done.text}')
        return 0
    print(workflow_commands.command('warning', done.text))
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as fh:
            fh.write(done.text + '\n')
    return 0


def cmd_issues(a) -> int:
    listed(a.repo)
    try:
        actions = json.loads(Path(a.plan).read_text())
    except (OSError, ValueError) as err:
        raise RefusedError(f'the issue plan {a.plan} is unreadable: {err}') from None
    for line in apply_issues(ghrest.DEFAULT, a.repo, actions):
        workflow_commands.say(t'{line}')
    return 0


def parse_args(argv: list[str] | None = None):
    repo_help = f'the full name, {OWNER}/<name>'
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = ap.add_subparsers(dest='command', required=True)
    s = sub.add_parser('plan', help='output the matrix a run covers')
    s.add_argument('--only', default='', help='space/comma-separated repositories (default: all)')
    s.set_defaults(func=cmd_plan)
    s = sub.add_parser('locate', help="output the newest refresh run's id and commit")
    s.add_argument('--repo', required=True, help=repo_help)
    s.set_defaults(func=cmd_locate)
    s = sub.add_parser('check', help='validate a proposal, plan its issues and output what moves')
    s.add_argument('--repo', required=True, help=repo_help)
    s.add_argument('--proposal', required=True)
    s.add_argument('--plan', required=True, help='the file the issue plan is written to')
    s.set_defaults(func=cmd_check)
    s = sub.add_parser('propose', help='open or update the pull request')
    s.add_argument('--repo', required=True, help=repo_help)
    s.add_argument('--base', required=True, help='the commit the refresh run ran on')
    s.add_argument('--proposal', required=True)
    s.add_argument('--bot', required=True, help="the App's bot login, <slug>[bot]")
    s.set_defaults(func=cmd_propose)
    s = sub.add_parser('issues', help="apply check's issue plan")
    s.add_argument('--repo', required=True, help=repo_help)
    s.add_argument('--plan', required=True)
    s.set_defaults(func=cmd_issues)
    return ap.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    a = parse_args(argv)
    try:
        return a.func(a)
    except (RefusedError, ghrest.ApiError, owner.OwnerError) as err:
        print(workflow_commands.command('error', err), file=sys.stderr)
        return 1


if __name__ == '__main__':
    sys.exit(main())
