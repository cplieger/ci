#!/usr/bin/env python3
"""Promote a commit on a two-branch repository's `dev` to its `main`.

promote.yaml runs one subcommand per job or step, so a repository's own
configuration and the credential that moves `main` never share a step:

    snapshot  resolves --repo and --target to T on dev's first-parent history
              and main's head M, the run's only authority-bearing values, once
              no release run of M is in flight.
    preview   renders each lane's stable version or `no release`, and its notes,
              for a promotion of T; runs the repository's cliff config and holds
              no token.
    check     runs the six promotion checks over exactly T and M with this
              repository's code and plans R in --plan-file; reads only. The
              declared-major check reads the plan preview renders, so it runs
              the repository's cliff config too, token-free as preview does.
    create    creates R on GitHub, a commit no ref names yet, from the plan it
              checks against the snapshot's own values and against the image
              digest it resolves itself (PROMOTE_PAT).
    tag       tags the promoted dev digest `promoted-<R>` on GHCR (PACKAGES_PAT).
    move      re-reads R and its tag, then moves main to R (force=false, PROMOTE_PAT).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import ghrest
import inventory
import owner
import release_channels as rc
import workflow_commands
from purity import PurityInputError, first_party, lane_holds, purity_violations, tree_files

OWNER = owner.module_owner()
SCRIPTS = Path(__file__).resolve().parent
CI_ROOT = SCRIPTS.parent
COMPUTE = CI_ROOT / 'actions/git-cliff-version/compute.sh'
# scripts/reconciliation.sh matches the same subject.
RECONCILIATION_SUBJECT = 'release: promote dev into main'
DIGEST_TRAILER = 'Promoted-Digest'
REGISTRY = 'ghcr.io'
# Keeps a promoted digest tagged for good, whatever later deletes dev and `sha-` tags.
PROMOTED_TAG_PREFIX = 'promoted-'
DIGEST_RE = re.compile(r'^sha256:[0-9a-f]{64}$')
CLONE_URL = 'https://github.com/{owner}/{repo}'
# release-state.sh `receipt` links the run as <server>/<owner>/<repo>/actions/runs/<id>, and
# docker-release.yaml names the image after <repo> unless a caller sets image-name (none does),
# so a receipt names its tag's package.
RECEIPT_RUN_URL_RE = re.compile(
    r'https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/actions/runs/\d+'
)
FULL_SHA_RE = re.compile(r'^[0-9a-f]{40}$')
VULN_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:-]*$')
TARGET_RE = re.compile(r'^[0-9a-f]{7,40}$')
MAIN_RUN_POLL_SECONDS = 30
MAIN_RUN_WAIT_SECONDS = 45 * 60
# A push to main lists its release run within seconds, so a commit this old
# with no run listed has none in flight.
MAIN_RUN_GRACE_SECONDS = 10 * 60
MANIFEST_ACCEPT = (
    'application/vnd.oci.image.index.v1+json, '
    'application/vnd.docker.distribution.manifest.list.v2+json, '
    'application/vnd.oci.image.manifest.v1+json, '
    'application/vnd.docker.distribution.manifest.v2+json'
)
INDEX_TYPES = frozenset(
    {
        'application/vnd.oci.image.index.v1+json',
        'application/vnd.docker.distribution.manifest.list.v2+json',
    }
)
SINGLE_MANIFEST = 'single'


class GhError(Exception):
    """A GitHub, registry, git or tool read this script cannot proceed past."""


class RegistryNotFoundError(GhError):
    """A registry read answered HTTP 404."""


class ModuleUnnumberableError(GhError):
    """A lane compute.sh computed no version for at all, its `go.mod` declaring no module path the
    rule can read; the message is the condition compute.sh named (its `unnumberable` output) and
    `code` that condition's `manifest.` code (its `unnumberable_code` output)."""

    def __init__(self, message: str, code: str):
        super().__init__(message)
        self.code = code


class RegistryDeniedError(GhError):
    """A registry read answered HTTP 401 or 403: GHCR's answer for a package that does not
    exist or that the reader may not pull."""


def gh_json(path: str):
    try:
        return ghrest.get(path)
    except ghrest.ApiError as err:
        raise GhError(str(err)) from None


def gh_send(method: str, path: str, body: dict):
    try:
        return ghrest.send(method, path, body)
    except ghrest.ApiError as err:
        raise GhError(str(err)) from None


def gh_pages(path: str, key: str | None = None) -> list:
    try:
        return ghrest.pages(path, key)
    except ghrest.ApiError as err:
        raise GhError(str(err)) from None


def gh_runs(path: str, stop=None) -> list[dict]:
    try:
        return ghrest.runs(path, stop)
    except ghrest.ApiError as err:
        raise GhError(str(err)) from None


def git(clone: Path, *args: str, stdin: str | None = None, env: dict | None = None) -> str:
    proc = subprocess.run(
        ['git', '-C', str(clone), *args],
        input=stdin,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    if proc.returncode != 0:
        raise GhError(f'git {" ".join(args[:2])} in {clone} failed: {proc.stderr.strip()}')
    return proc.stdout


def write_summary(text: str) -> None:
    path = os.environ.get('GITHUB_STEP_SUMMARY')
    if path:
        with open(path, 'a', errors='backslashreplace') as fh:
            fh.write(text)
    workflow_commands.say_lines(text)


def md_literal(value: str) -> str:
    """VALUE's shown text as a Markdown code span, which renders it literally; empty for an
    empty VALUE."""
    text = workflow_commands.shown(value)
    if not text:
        return ''
    fence = '`' * (1 + max(map(len, re.findall('`+', text)), default=0))
    # CommonMark strips one padding space from each end unless the span is all spaces.
    pad = ' ' if text.strip(' ') else ''
    return f'{fence}{pad}{text}{pad}{fence}'


def write_outputs(values: dict[str, str]) -> None:
    path = os.environ.get('GITHUB_OUTPUT')
    lines = ''.join(f'{k}={v}\n' for k, v in values.items())
    if path:
        with open(path, 'a') as fh:
            fh.write(lines)
    workflow_commands.say_lines(lines)


def token_free_env(**extra: str) -> dict[str, str]:
    """The environment for a child that runs repository code or reads no API."""
    env = {k: v for k, v in os.environ.items() if k not in ('GH_TOKEN', 'GITHUB_TOKEN')}
    env.update(extra)
    return env


# ── Purity ────────────────────────────────────────────────────────────────────


# Shipped pin files only the inventory reads; lockfiles ship to no consumer.
_PIN_SURFACES = frozenset({'pins', 'bundled-tools'})


def pin_violations(repo: inventory.Repo, target: str) -> list[str]:
    found = []
    owner = repo.owner(target)
    for path in repo.surfaces(target):
        if inventory.surface_kind(path) not in _PIN_SURFACES or owner(path) is None:
            continue
        records, _ = repo.parsed(target, path) or ([], '')
        found += [
            f'{path}: {r.identity} {r.value}'
            for r in records
            if first_party(r.identity) and rc.RELEASE_DEV_MARK in r.value
        ]
    return sorted(found)


def check_purity(repo: inventory.Repo, target: str) -> list[str]:
    """Refusals: a root manifest or a shipped pin file pinning a first-party
    dependency at a dev version, and any manifest the check cannot read. A
    nested lane's own dev pin is no refusal: the stable run holds that lane
    back (held_lanes) and the rest of the promotion publishes. A file no
    artifact ships (inventory.owner_of) is neither."""
    files = tree_files(repo, target)
    owner = repo.owner(target)
    refusals, found = [], []
    for path in sorted(files):
        if owner(path) is None:
            continue
        try:
            violations = purity_violations({path: files[path]})
        except PurityInputError as err:
            refusals.append(
                f'lane {owner(path)}: {err}, so the first-party pins in '
                f'{path} cannot be judged. Fix {path} on dev'
            )
            continue
        if owner(path) == '.':
            found += violations
    found += pin_violations(repo, target)
    return refusals + [
        f'lane {owner(v.split(":", 1)[0])}: a first-party dependency is '
        f'pinned at a dev version ({v}). Promote it first and stabilize this commit'
        for v in found
    ]


def held_lanes(repo: inventory.Repo, target: str) -> dict[str, list[str]]:
    """{lane: [violation, ...]} of the nested lanes `target` holds back, the
    rule release.yaml's stable run applies through purity.py. A manifest the
    check cannot read is skipped here; check_purity refuses it."""
    files = tree_files(repo, target)
    readable = {}
    for path, text in files.items():
        try:
            purity_violations({path: text})
        except PurityInputError:
            continue
        readable[path] = text
    return lane_holds(readable, repo.owner(target))


def held_lines(held: dict[str, list[str]]) -> list[str]:
    return [
        f'Held back: lane `{lane}` pins a first-party dependency at a dev version '
        f'({"; ".join(map(md_literal, found))}). It publishes from the first '
        'stable run whose tree pins it only at stable versions; the other lanes publish as '
        'planned.'
        for lane, found in sorted(held.items())
    ]


# ── Repository layout and path significance ───────────────────────────────────


@dataclass(frozen=True)
class Layout:
    """release.yaml's detect view of one revision: its type, TS subpackages and Go lanes."""

    type: str
    subpackages: list[str]
    lanes: list[str]

    def env(self) -> dict[str, str]:
        return {
            'REPO_TYPE': self.type,
            'SUBPACKAGES_JSON': json.dumps(self.subpackages, separators=(',', ':')),
            'GO_LANES_JSON': json.dumps(self.lanes, separators=(',', ':')),
        }


def layout_of(repo: inventory.Repo, sha: str) -> Layout:
    paths = repo.paths(sha)
    kind = repo.repo_type(sha)
    subs = sorted(
        {p.split('/', 1)[0] for p in paths if p.count('/') == 1 and p.endswith('/jsr.json')}
    )
    return Layout(kind, subs, sorted(repo.lanes(sha)))


def path_significance(clone: Path, base: str, head: str, layout: Layout) -> dict[str, str]:
    """path-significance.sh MODE=paths over the tree diff base..head."""
    proc = subprocess.run(
        ['bash', str(SCRIPTS / 'path-significance.sh')],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
        env=token_free_env(MODE='paths', FROM=base, TO=head, **layout.env()),
    )
    if proc.returncode != 0:
        raise GhError(
            f'path-significance.sh {base[:12]}..{head[:12]} failed: {proc.stderr.strip()}'
        )
    return dict(line.split('=', 1) for line in proc.stdout.splitlines() if '=' in line)


def affected_lanes(sig: dict[str, str]) -> list[str]:
    """'.' when the root publishes (TS subpackages share its version), then each Go lane."""
    lanes = []
    if sig.get('root_changed') == 'true' or json.loads(sig.get('subpackages_to_publish') or '[]'):
        lanes.append('.')
    return lanes + json.loads(sig.get('go_modules_to_release') or '[]')


def check_moves(clone: Path, main: str, target: str) -> list[str]:
    trees = {git(clone, 'rev-parse', f'{c}^{{tree}}').strip() for c in (main, target)}
    if len(trees) == 1:
        return [
            "nothing to move: the target's tree equals main's, so a promotion would change no file"
        ]
    return []


# ── Retained dev digest ───────────────────────────────────────────────────────


def check_digest(
    clone: Path, repo: str, target: str, layout: Layout, sig: dict[str, str]
) -> tuple[str, list[str]]:
    """(digest, refusals): the complete dev image promote-digest.sh resolves for T."""
    proc = subprocess.run(
        ['bash', str(SCRIPTS / 'promote-digest.sh'), '--carry-rebuilds', target],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
        env=token_free_env(
            IMAGE_NAME=f'{OWNER}/{repo}',
            REGISTRY=REGISTRY,
            EXCLUDE_RE=sig.get('exclude_re', ''),
            GITHUB_REPOSITORY=f'{OWNER}/{repo}',
            **layout.env(),
        ),
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()[-1:] or [f'exit {proc.returncode}']
        return '', [
            f'image: promote-digest.sh could not resolve a dev image for the target: {detail[0]}'
        ]
    out = dict(line.split('=', 1) for line in proc.stdout.splitlines() if '=' in line)
    digest = out.get('promote_digest', '')
    if not digest:
        return '', [
            (
                f'image: no complete dev image to re-tag at {target[:12]} or a first-parent '
                'ancestor it carries unchanged (retention deleted it, or its build stopped before '
                'signing). Rebuild on dev and promote the new head'
            )
        ]
    workflow_commands.say(
        t'image: re-tags {digest} built at {out.get("promote_source", "")[:12]} ({out.get("promote_via")})'
    )
    return digest, []


# ── Dominance ─────────────────────────────────────────────────────────────────


def load_classify():
    spec = importlib.util.spec_from_file_location('classify_repos', SCRIPTS / 'classify-repos.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def replaced_copies(sources: dict[str, str]) -> frozenset[tuple[str, str]]:
    """The destination and blob of every sync copy a commit of the last week took out of
    this checkout's history: dev takes the newest each night. By content, so no author or
    title on dev is trusted. A shallow checkout holds none, and dominance is only stricter."""
    args = [
        'log',
        '--since-as-filter=7.days',
        '--first-parent',
        '--format=',
        '--raw',
        '--no-abbrev',
    ]
    proc = subprocess.run(
        ['git', '-C', str(CI_ROOT), *args, '--no-renames', 'HEAD', '--', *set(sources.values())],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GhError(f'the history of the sync copies: {proc.stderr.strip()}')
    rows = [line.split('\t', 1) for line in proc.stdout.splitlines() if line.startswith(':')]
    taken = {(source, meta.split()[2]) for meta, source in rows}
    return frozenset((d, blob) for d, s in sources.items() for source, blob in taken if source == s)


def sync_inputs(
    repo: str, work: Path, classify=None
) -> tuple[Path, Path, frozenset[tuple[str, str]]]:
    """The sync-owned set, the repo's canonical sync copies and replaced_copies(), from classify-repos.py's
    `sync_owned_patterns()` and `canonical_sources(repo)` ({dest: source path}): every
    literal pattern, plus each glob narrowed to the canonical destinations it matches here;
    GhError when either cannot be read."""
    module = classify or load_classify()
    patterns = getattr(module, 'sync_owned_patterns', None)
    sources = getattr(module, 'canonical_sources', None)
    failure = getattr(module, 'ClassifyError', None)
    if not callable(patterns) or not callable(sources) or not isinstance(failure, type):
        raise GhError(
            'classify-repos.py publishes no sync_owned_patterns()/canonical_sources()/'
            'ClassifyError, so dominance cannot judge a sync-owned path'
        )
    try:
        mapping = sources(repo)
    except failure as err:
        raise GhError(f'classify-repos.py: {err}') from None
    # A glob (a module half's ESLint base) owns only the paths the sync writes
    # in this repo, so a hand copy elsewhere under it stays the repo's.
    listed = patterns()
    globs = [inventory.glob_pattern(p) for p in listed if '*' in p]
    narrowed = [p for p in listed if '*' not in p]
    narrowed += sorted(
        d for d in mapping if d not in narrowed and any(g.fullmatch(d) for g in globs)
    )
    owned = work / 'sync-owned.txt'
    owned.write_text(''.join(f'{p}\n' for p in narrowed))
    canonical = work / 'canonical'
    shutil.rmtree(canonical, ignore_errors=True)
    canonical.mkdir(parents=True)
    for dest, source in mapping.items():
        out = canonical / dest
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(CI_ROOT / source, out)
    return owned, canonical, replaced_copies(mapping)


def check_dominance(
    repo: inventory.Repo, main: str, target: str, owned: Path, canonical: Path, replaced=()
) -> list[str]:
    base = repo.git('merge-base', target, main).strip()
    try:
        result = inventory.dominance(
            repo, base, main, target, inventory.load_sync_owned(str(owned)), canonical, replaced
        )
    except inventory.InventoryError as exc:
        return [f'dominance: uncomparable: {exc}']
    rows = inventory.render_dominance(result)
    if result['verdict'] == 'pass':
        for row in rows:
            workflow_commands.say(t'{workflow_commands.shown(row)}')
        return []
    return [
        row if row.startswith('dominance:') else f'dominance: {row}'
        for row in rows
        if not row.startswith('ok ')
    ]


# ── Image vulnerability state ─────────────────────────────────────────────────


def registry_get(url: str, token: str, accept: str = '', method: str = 'GET'):
    """(headers, body bytes) of a registry read; GhError on any failure."""
    return registry_request(url, f'Bearer {token}' if token else '', accept, method)


def registry_request(
    url: str,
    authorization: str,
    accept: str = '',
    method: str = 'GET',
    body: bytes | None = None,
    content_type: str = '',
):
    """(header fields, names lowercased, and body bytes) of a 2xx registry answer;
    GhError naming the request and its status alone, never the registry's own
    words, on any other answer or none."""
    headers = {
        name: value
        for name, value in (
            ('Authorization', authorization),
            ('Accept', accept),
            ('Content-Type', content_type),
        )
        if value
    }
    try:
        resp = ghrest.request(method, url, headers=headers, body=body, timeout=30)
    except ghrest.ApiError as exc:
        raise GhError(str(exc)) from None
    if 200 <= resp.status < 300:
        return resp.headers, resp.body
    failure = {404: RegistryNotFoundError, 401: RegistryDeniedError, 403: RegistryDeniedError}
    raise failure.get(resp.status, GhError)(f'{method} {url}: HTTP {resp.status}')


def registry_json(url: str, token: str, accept: str = ''):
    _, body = registry_get(url, token, accept)
    try:
        return json.loads(body)
    except ValueError:
        raise GhError(f'GET {url}: not JSON') from None


def registry_token(repo: str) -> str:
    doc = registry_json(f'https://{REGISTRY}/token?scope=repository:{OWNER}/{repo}:pull', '')
    if not isinstance(doc, dict) or not isinstance(doc.get('token'), str):
        raise GhError(f'{REGISTRY} answered no pull token for {OWNER}/{repo}')
    return doc['token']


def registry_push_token(repo: str, credential: str) -> str:
    # GHCR authenticates the token and only needs a non-empty user name, so an
    # organization owner's name serves too.
    basic = base64.b64encode(f'{OWNER}:{credential}'.encode()).decode()
    _, body = registry_request(
        f'https://{REGISTRY}/token?scope=repository:{OWNER}/{repo}:pull,push&service={REGISTRY}',
        f'Basic {basic}',
    )
    try:
        token = json.loads(body).get('token')
    except ValueError, AttributeError:
        token = None
    if not isinstance(token, str) or not token:
        raise GhError(f'{REGISTRY} answered no push token for {OWNER}/{repo}')
    return token


def tag_digest(repo: str, tag: str, token: str) -> str:
    headers, _ = registry_get(
        f'https://{REGISTRY}/v2/{OWNER}/{repo}/manifests/{tag}', token, MANIFEST_ACCEPT, 'HEAD'
    )
    digest = headers.get('docker-content-digest', '')
    if not digest.startswith('sha256:'):
        raise GhError(f'{REGISTRY}/{OWNER}/{repo}:{tag} answered no digest')
    return digest


def platforms(repo: str, digest: str, token: str) -> dict[str, str]:
    """{os/arch[/variant]: manifest digest} of every published platform of `digest`."""
    doc = registry_json(
        f'https://{REGISTRY}/v2/{OWNER}/{repo}/manifests/{digest}', token, MANIFEST_ACCEPT
    )
    if doc.get('mediaType') not in INDEX_TYPES and 'manifests' not in doc:
        return {SINGLE_MANIFEST: digest}
    out = {}
    for m in doc.get('manifests') or []:
        p = m.get('platform') or {}
        if p.get('os') in (None, 'unknown'):
            continue  # attestation manifests
        key = '/'.join(x for x in (p.get('os'), p.get('architecture'), p.get('variant')) if x)
        out[key] = m['digest']
    if not out:
        raise GhError(f'{OWNER}/{repo}@{digest} lists no platform image')
    return out


def trivy_findings(ref: str) -> set[tuple[str, str]]:
    """Fixable HIGH and CRITICAL (vulnerability ID, package) pairs, against the one DB
    snapshot in TRIVY_CACHE_DIR (never updated here)."""
    cmd = [
        os.environ.get('TRIVY_BIN', 'trivy'),
        'image',
        '--quiet',
        '--format',
        'json',
        '--scanners',
        'vuln',
        '--severity',
        'HIGH,CRITICAL',
        '--ignore-unfixed',
        '--skip-db-update',
        '--skip-java-db-update',
        '--timeout',
        '15m',
    ]
    if os.environ.get('TRIVY_CACHE_DIR'):
        cmd += ['--cache-dir', os.environ['TRIVY_CACHE_DIR']]
    proc = subprocess.run([*cmd, ref], capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise GhError(f'trivy over {ref} failed: {proc.stderr.strip()[-400:]}')
    try:
        report = json.loads(proc.stdout or '{}')
    except ValueError:
        raise GhError(f'trivy over {ref} printed no JSON report') from None
    return {
        (v['VulnerabilityID'], v['PkgName'])
        for result in report.get('Results') or []
        for v in result.get('Vulnerabilities') or []
    }


# The run states a release can still tag main from; `completed` is the only other.
# https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-workflow
UNFINISHED = ('requested', 'queued', 'waiting', 'pending', 'in_progress')


def release_runs(repo: str, sha: str) -> list[dict]:
    """The release runs of main at `sha` still able to tag it, each read through
    its own status filter, then the newest run listed at all, [] when none is.
    A filtered run search answers at most 1,000 runs, so completed runs never
    stand between the gate and an unfinished one; GhError when a search
    reaches that ceiling without its answer, or a run carries no integer id
    and text status."""
    path = f'repos/{OWNER}/{repo}/actions/workflows/release.yaml/runs?branch=main&head_sha={sha}'
    found: dict[int, dict] = {}
    for listing in (
        *(gh_runs(f'{path}&status={status}') for status in UNFINISHED),
        gh_runs(path, stop=lambda _run: True),
    ):
        for run in listing:
            if type(run.get('id')) is not int or not isinstance(run.get('status'), str):
                raise GhError(f'GET {path}: a release run is malformed {run!r:.200}')
            found.setdefault(run['id'], run)
    return list(found.values())


def main_release_in_flight(repo: str, main: str, committed: datetime) -> list[dict] | None:
    """None once no release run of main's head, committed at `committed`, can still tag it;
    else its runs not yet completed, [] while none is listed yet. One read, no wait."""
    runs = release_runs(repo, main)
    busy = [r for r in runs if r.get('status') != 'completed']
    age = (datetime.now(UTC) - committed).total_seconds()
    if not busy and (runs or age >= MAIN_RUN_GRACE_SECONDS):
        return None
    return busy


def wait_for_main_release(
    repo: str, main: str, committed: datetime, *, sleep=time.sleep, clock=time.monotonic
) -> str:
    """'' once no release run of main's head is in flight, else the reason it timed out."""
    start = clock()
    while True:
        busy = main_release_in_flight(repo, main, committed)
        if busy is None:
            return ''
        if clock() - start >= MAIN_RUN_WAIT_SECONDS:
            what = f'{len(busy)} release run(s) still running' if busy else 'no release run listed'
            return f"main's head {main[:12]} has {what} after {MAIN_RUN_WAIT_SECONDS // 60} minutes"
        sleep(MAIN_RUN_POLL_SECONDS)


def main_stable_tag(clone: Path, main: str) -> str:
    tags = [t for t in git(clone, 'tag', '--merged', main).split() if rc.is_stable_tag(t)]
    return rc.newest_stable_tag(tags)


def receipt_names(repo: str, commit: str, tag: str) -> list[str]:
    """The repository names, newest first, under which the completion receipts of `tag` on
    `commit` link their run: each names the repository as it was called when posted."""
    context = rc.completion_receipt_context(tag)
    names = []
    for status in gh_pages(f'repos/{OWNER}/{repo}/commits/{commit}/statuses'):
        m = RECEIPT_RUN_URL_RE.fullmatch(status.get('target_url') or '')
        if (
            status.get('context') == context
            and status.get('state') == 'success'
            and m
            and m[1] == OWNER
            and m[2] not in names
        ):
            names.append(m[2])
    return names


def stable_image(clone: Path, repo: str, tag: str, token: str) -> tuple[str, str, str]:
    """(package, digest, pull token) of main's `tag`: the repository's own package, else,
    on a 404, the first package a completion receipt of the tag names that serves it;
    ('', '', '') when none does. `token` pulls from the repository's own package."""
    try:
        return repo, tag_digest(repo, tag, token), token
    except RegistryNotFoundError:
        pass
    commit = git(clone, 'rev-list', '-n', '1', tag).strip()
    for name in receipt_names(repo, commit, tag):
        if name == repo:
            continue
        try:
            pull = registry_token(name)
            return name, tag_digest(name, tag, pull), pull
        except RegistryNotFoundError, RegistryDeniedError:
            continue
    return '', '', ''


def check_vulnerabilities(
    clone: Path, repo: str, main: str, digest: str, accepted: frozenset[str] = frozenset()
) -> list[str]:
    """Refusals for each fixable finding the dev image adds over main's stable image; an
    `accepted` ID is printed instead, for a fix no rebuild here can reach."""
    # cmd_snapshot waited out main's release runs before this clone, so it holds M's stable tag.
    tag = main_stable_tag(clone, main)
    if not tag:
        print('image: main has no stable image yet, so a promotion undoes no fix of it')
        return []
    token = registry_token(repo)
    package, main_digest, main_token = stable_image(clone, repo, tag, token)
    if not package:
        refusal = (
            f"main's {tag} image is not {REGISTRY}/{OWNER}/{repo}:{tag}, and no completion "
            f'receipt of {tag} names a package serving it, so the dev image has nothing to be '
            f"compared with. Copy main's {tag} image to {REGISTRY}/{OWNER}/{repo}:{tag}, then "
            'dispatch again'
        )
        return [refusal]
    if package != repo:
        workflow_commands.say(t"image: main's {tag} is {REGISTRY}/{OWNER}/{package}@{main_digest}")
    ours, theirs = platforms(repo, digest, token), platforms(package, main_digest, main_token)
    if (SINGLE_MANIFEST in ours) != (SINGLE_MANIFEST in theirs):
        shape = {True: 'one manifest', False: 'a multi-platform index'}
        mismatch = (
            f"image: main's {tag} is {shape[SINGLE_MANIFEST in theirs]} and the dev image is "
            f'{shape[SINGLE_MANIFEST in ours]}, so no platform of one can be matched to the other. '
            'Rebuild on dev and promote the new head'
        )
        return [mismatch]
    found = [
        f"image {plat}: main's {tag} publishes this platform and the dev image does not. "
        'Build it on dev and promote the new head'
        for plat in sorted(theirs.keys() - ours.keys())
    ]
    for plat, ref in sorted(ours.items()):
        new = trivy_findings(f'{REGISTRY}/{OWNER}/{repo}@{ref}')
        old = (
            trivy_findings(f'{REGISTRY}/{OWNER}/{package}@{theirs[plat]}')
            if plat in theirs
            else set()
        )
        for vid, pkg in sorted(new - old):
            if vid in accepted:
                workflow_commands.say(
                    t'image {plat}: {vid} in {pkg} accepted (accept_vulnerabilities)'
                )
                continue
            found.append(
                f"image {plat}: {vid} in {pkg} is fixable and absent from main's {tag}. "
                'Rebuild on dev and promote the new head. When no rebuild here can fix it '
                "(a base image's payload), dispatch again with accept_vulnerabilities naming it"
            )
    return found


# ── The reconciliation commit ─────────────────────────────────────────────────


def reconciliation_message(digest: str) -> str:
    message = RECONCILIATION_SUBJECT
    if digest:
        message += f'\n\n{DIGEST_TRAILER}: {digest}'
    return message + '\n'


LOCAL_IDENTITY = {
    'GIT_AUTHOR_NAME': 'promote',
    'GIT_AUTHOR_EMAIL': 'promote@invalid',
    'GIT_COMMITTER_NAME': 'promote',
    'GIT_COMMITTER_EMAIL': 'promote@invalid',
}


def build_reconciliation(clone: Path, main: str, target: str, digest: str) -> dict:
    """R (tree T's, parents [M, T]) built locally and read back by reconciliation.sh,
    so the commit written is one the stable pipeline recognises."""
    tree = git(clone, 'rev-parse', f'{target}^{{tree}}').strip()
    message = reconciliation_message(digest)
    sha = git(
        clone,
        'commit-tree',
        tree,
        '-p',
        main,
        '-p',
        target,
        '-F',
        '-',
        stdin=message,
        env=token_free_env(**LOCAL_IDENTITY),
    ).strip()
    proc = subprocess.run(
        [
            'bash',
            '-c',
            '. "$1" && is_reconciliation "$2" && { [ -z "$3" ] || [ "$(promoted_digest "$2")" = "$3" ]; }',
            '_',
            str(SCRIPTS / 'reconciliation.sh'),
            sha,
            digest,
        ],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise GhError(
            f'reconciliation.sh does not recognise the commit built for R: {proc.stderr.strip()}'
        )
    return {'sha': sha, 'tree': tree, 'parents': [main, target], 'message': message}


# ── Clones ────────────────────────────────────────────────────────────────────


def clone_repo(repository: str, dest: Path, *, bare: bool) -> Path:
    """A fresh clone of `<owner>/<name>`, which must name a known owner; bare where nothing
    may read a work tree. owner.OwnerError on another shape."""
    repo_owner, name = owner.check_repository(repository, 'the repository to clone').split('/')
    shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    url = CLONE_URL.format(owner=repo_owner, repo=name)
    args = ['git', 'clone', '--quiet', *(['--bare'] if bare else []), url, str(dest)]
    proc = subprocess.run(args, capture_output=True, text=True, check=False, env=token_free_env())
    if proc.returncode != 0:
        raise GhError(f'clone of {repository} failed: {proc.stderr.strip()}')
    return dest


def branch_head(clone: Path, branch: str, *, bare: bool) -> str:
    ref = f'refs/heads/{branch}' if bare else f'refs/remotes/origin/{branch}'
    return git(clone, 'rev-parse', '--verify', f'{ref}^{{commit}}').strip()


def on_dev_first_parent(clone: Path, target: str, *, bare: bool) -> bool:
    ref = 'refs/heads/dev' if bare else 'refs/remotes/origin/dev'
    return target in git(clone, 'rev-list', '--first-parent', ref).split()


# ── snapshot ──────────────────────────────────────────────────────────────────


def enrolment_refusal(repo: str) -> str:
    """Why `repo` cannot be promoted, or ''; the shape checks read nothing."""
    if repo in rc.SINGLE_MAIN_REPOS:
        return f'{repo} publishes from main directly and has no dev branch'
    if repo in rc.DEV_ONLY_REPOS:
        return f'{repo} is dev-only: it publishes dev pre-releases and promotes nothing'
    meta = gh_json(f'repos/{OWNER}/{repo}') or {}
    # GitHub answers a moved or renamed repository at its old path.
    if meta.get('full_name') != f'{OWNER}/{repo}':
        return (
            f'GitHub answers {OWNER}/{repo} as {meta.get("full_name")}, not a repository of {OWNER}'
        )
    if meta.get('archived') or meta.get('fork'):
        return f'{repo} is archived or a fork'
    if meta.get('visibility') != 'public':
        return f'{repo} is not public, and only a public repository has a dev channel'
    if meta.get('default_branch') != 'dev':
        return f'the default branch of {repo} is {meta.get("default_branch") or "unknown"}, not dev'
    if not rc.is_two_branch(meta):
        return f'{repo} is not a two-branch repository'
    return ''


def cmd_snapshot(args) -> int:
    try:
        refusal = enrolment_refusal(args.repo)
        if refusal:
            print(workflow_commands.command('error', f'refused: {refusal}'), file=sys.stderr)
            return 1
        clone = clone_repo(
            f'{OWNER}/{args.repo}', Path(args.work_dir) / f'{args.repo}.git', bare=True
        )
        main = branch_head(clone, 'main', bare=True)
        target = branch_head(clone, 'dev', bare=True)
        if args.target:
            if not TARGET_RE.fullmatch(args.target):
                print(
                    workflow_commands.command(
                        'error', f'refused: {args.target!r} is not a commit SHA'
                    ),
                    file=sys.stderr,
                )
                return 1
            target = git(clone, 'rev-parse', '--verify', f'{args.target}^{{commit}}').strip()
    except GhError as err:
        print(workflow_commands.command('error', err), file=sys.stderr)
        return 1
    if not on_dev_first_parent(clone, target, bare=True):
        print(
            workflow_commands.command(
                'error', f'refused: {target} is not on the first-parent history of dev'
            ),
            file=sys.stderr,
        )
        return 1
    if git(clone, 'merge-base', target, main).strip() == target:
        print(
            workflow_commands.command('error', f'refused: {target[:12]} is already part of main'),
            file=sys.stderr,
        )
        return 1
    # preview plans each lane against main's stable tags and check_vulnerabilities reads
    # M's stable image, so a release of M still running would leave both reading too early.
    try:
        committed = datetime.fromisoformat(git(clone, 'log', '-1', '--format=%cI', main).strip())
        waited = wait_for_main_release(args.repo, main, committed)
    except GhError as err:
        print(workflow_commands.command('error', err), file=sys.stderr)
        return 1
    if waited:
        print(
            workflow_commands.command('error', f'refused: {waited}, so rerun once it finishes'),
            file=sys.stderr,
        )
        return 1
    write_outputs({'repo': args.repo, 'target': target, 'main': main})
    write_summary(
        f'## Promotion snapshot\n\n**{args.repo}**: dev `{target[:12]}` over main `{main[:12]}`.\n'
    )
    return 0


# ── preview ───────────────────────────────────────────────────────────────────


def run_tool(clone: Path, script: Path, *args: str, **env: str) -> dict[str, str]:
    """Run a release script the way release.yaml does; its $GITHUB_OUTPUT as a dict."""
    out = clone.parent / f'{clone.name}.output'
    out.write_text('')
    # path-significance.sh appends its report to the step summary, which must
    # stay out of the preview's own.
    summary = clone.parent / f'{clone.name}.step-summary'
    summary.write_text('')
    proc = subprocess.run(
        ['bash', str(script), *args],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
        env=token_free_env(GITHUB_OUTPUT=str(out), GITHUB_STEP_SUMMARY=str(summary), **env),
    )
    fields = dict(line.split('=', 1) for line in out.read_text().splitlines() if '=' in line)
    if proc.returncode != 0:
        # A tool that aborted still wrote what it decided before it did, so a condition it named
        # as one lane's costs the caller that lane alone rather than every lane's result.
        name = ' '.join([script.name, *args])
        if unnumberable := fields.get('unnumberable'):
            if not (code := fields.get('unnumberable_code')):
                raise GhError(f'{name} printed unnumberable with no unnumberable_code')
            raise ModuleUnnumberableError(unnumberable, code)
        raise GhError(f'{name} failed: {proc.stderr.strip()[-600:]}')
    return fields


def _field(out: dict[str, str], key: str, tool: str, *, parse: bool = False):
    """out[key], JSON-decoded when `parse`; GhError naming `tool` when it is missing or malformed."""
    if key not in out:
        raise GhError(f'{tool} printed no {key}')
    if not parse:
        return out[key]
    try:
        return json.loads(out[key])
    except ValueError:
        raise GhError(f'{tool} printed malformed {key}') from None


def _declared_refusal(out: dict[str, str]) -> tuple[str, str]:
    """(declared_refusal, declared_refusal_code) of a compute.sh output; GhError when either is
    missing or one is set without the other, a refusal with no code being one no reader can act on."""
    refused = _field(out, 'declared_refusal', 'compute.sh')
    code = _field(out, 'declared_refusal_code', 'compute.sh')
    if bool(refused) != bool(code):
        raise GhError(
            f'compute.sh printed {"declared_refusal" if refused else "declared_refusal_code"} '
            f'without {"declared_refusal_code" if refused else "declared_refusal"}'
        )
    return refused, code


def _lane_rows(state, tool: str) -> dict[str, dict]:
    rows = state if isinstance(state, dict) else None
    if rows is None or not all(
        isinstance(row, dict)
        and isinstance(row.get('h_tag'), str)
        and isinstance(row.get('kind_note'), str)
        and isinstance(row.get('in_range'), bool)
        for row in rows.values()
    ):
        raise GhError(f'{tool} printed malformed state')
    return rows


def release_plan(clone: Path, main: str, r: str, layout: Layout) -> dict[str, dict[str, str]]:
    """{lane key: {version, h_tag, kind_note, held, refused, refused_code}} for every lane of
    main's stable run at R, checked out in `clone`, from release.yaml detect's own steps; version
    '' for no release and for a refused one, held the violations of a lane the run holds back (''
    when it is not held), refused why the lane publishes nothing Go could resolve: a computed
    version outside the major its module path can carry, or a go.mod declaring no module path the
    rule can read. refused_code is that refusal's code (docs/workflows.md "Module path refusal
    codes"), '' exactly when refused is. A root nobody can number is the plan's only entry,
    nothing else being computable past it."""
    env = layout.env()
    tool = 'release-state.sh pending'
    pending = run_tool(clone, SCRIPTS / 'release-state.sh', 'pending', CHANNEL='stable', **env)
    raw_state = _field(pending, 'state', tool)
    rows = _lane_rows(_field(pending, 'state', tool, parse=True), tool)
    try:
        root = run_tool(
            clone,
            COMPUTE,
            CHANNEL='stable',
            PENDING_IN_RANGE=_field(pending, 'root_in_range', tool),
            **env,
        )
    except ModuleUnnumberableError as err:
        # The root's own candidate is computed before anything decides which lanes publish, and
        # path-significance.sh reads the anchor that computation prints, so a root nobody can
        # number prices no lane either. check_declared_major refuses the promotion on it, and
        # preview renders the condition rather than nothing at all.
        row = rows.get('.', {})
        return {
            '.': {
                'version': '',
                'h_tag': row.get('h_tag', ''),
                'kind_note': row.get('kind_note', ''),
                'held': '',
                'refused': f'{err} No lane is priced until that module directive is readable.',
                'refused_code': err.code,
            }
        }
    sig = run_tool(
        clone,
        SCRIPTS / 'path-significance.sh',
        MODE='release',
        BEFORE=main,
        HEAD=r,
        ANCHOR_SHA=_field(root, 'anchor_sha', 'compute.sh'),
        CHANNEL='stable',
        **env,
    )
    sig_tool = 'path-significance.sh'
    if _field(pending, 'in_range_any', tool) == 'true':
        sig = run_tool(
            clone,
            SCRIPTS / 'release-state.sh',
            'publish',
            CHANNEL='stable',
            STATE=raw_state,
            ROOT_CHANGED=_field(sig, 'root_changed', sig_tool),
            SUBPACKAGES_TO_PUBLISH=_field(sig, 'subpackages_to_publish', sig_tool),
            GO_MODULES_TO_RELEASE=_field(sig, 'go_modules_to_release', sig_tool),
            **env,
        )
        sig_tool = 'release-state.sh publish'
    # R is untagged, so detect's anchor-differs test always passes; the significance lists decide.
    root_releases = _field(sig, 'root_changed', sig_tool) == 'true' or bool(
        _field(sig, 'subpackages_to_publish', sig_tool, parse=True)
    )
    modules = _field(sig, 'go_modules_to_release', sig_tool, parse=True)
    if (
        not isinstance(modules, list)
        or not all(isinstance(m, str) for m in modules)
        or not set(modules) <= rows.keys() - {'.'}
    ):
        raise GhError(f'{sig_tool} printed malformed go_modules_to_release')
    # release.yaml's hold step: a lane whose own manifests pin a first-party dev
    # version publishes nothing at R.
    held = held_lanes(inventory.Repo(str(clone)), r)
    plan = {}
    for key, row in rows.items():
        version, refused, code = '', '', ''
        if key == '.' and root_releases:
            version = _field(root, 'base', 'compute.sh')
            refused, code = _declared_refusal(root)
        elif key in modules and key not in held:
            try:
                lane = run_tool(
                    clone,
                    COMPUTE,
                    CHANNEL='stable',
                    LANE=key,
                    PENDING_IN_RANGE='true' if row['in_range'] else 'false',
                )
            except ModuleUnnumberableError as err:
                refused, code = str(err), err.code
            else:
                version = _field(lane, 'base', 'compute.sh')
                refused, code = _declared_refusal(lane)
        plan[key] = {
            # A version Go cannot resolve at the declared path is no plan, so nothing downstream
            # prices one: the refusal is what this lane publishes instead.
            'version': '' if refused else version,
            'h_tag': row['h_tag'],
            'kind_note': row['kind_note'],
            'held': '; '.join(held.get(key, [])),
            'refused': refused,
            'refused_code': code,
        }
    return plan


def plan_at_r(
    clone: Path, main: str, target: str, layout: Layout
) -> tuple[str, dict[str, dict[str, str]]]:
    """(R, main's stable release plan there), the clone left detached at R. compute.sh reads the
    stable tags HEAD contains, which the dev target does not, so preview and check both read the
    plan at R and cannot disagree about it."""
    git(clone, 'checkout', '--quiet', '--detach', target)
    r = build_reconciliation(clone, main, target, '')['sha']
    git(clone, 'checkout', '--quiet', '--detach', r)
    return r, release_plan(clone, main, r, layout)


def render_lane_notes(clone: Path, repo: str, key: str, lane: dict, layout: Layout, r: str) -> str:
    notes = clone.parent / f'{repo}-notes.md'
    site = ['--site', layout.type] if key == '.' else ['--site', 'lane', '--lane', key]
    render = [
        'bash',
        str(SCRIPTS / 'render-notes.sh'),
        *site,
        '--version',
        lane['version'],
        '--release-commit',
        r,
        '--kind-note',
        lane.get('kind_note', ''),
        '--repo',
        f'{OWNER}/{repo}',
        '--go-lanes',
        json.dumps(layout.lanes),
        '--out',
        str(notes),
    ]
    proc = subprocess.run(
        render, cwd=clone, capture_output=True, text=True, check=False, env=token_free_env()
    )
    if proc.returncode != 0:
        raise GhError(f'render-notes.sh for {key} failed: {proc.stderr.strip()[-600:]}')
    return notes.read_text().rstrip()


def cmd_preview(args) -> int:
    """release_plan at a local R, rendered per lane, then its `release-plan:` line."""
    try:
        clone = clone_repo(f'{OWNER}/{args.repo}', Path(args.work_dir) / args.repo, bare=False)
        layout = layout_of(inventory.Repo(str(clone)), args.target)
        r, plan = plan_at_r(clone, args.main, args.target, layout)
        lines = [f'## Promotion preview: {args.repo}', '']
        if not plan:
            lines.append('This repository has no release lane.')
        for key, lane in sorted(plan.items()):
            name = 'root' if key == '.' else key
            if lane['version']:
                notes = render_lane_notes(clone, args.repo, key, lane, layout, r)
                lines += [f'### {name} {lane["version"]}', '', notes, '']
                # pending leaves an image or TS root's kind line to the release
                # run, which names the promoted commit's nearest dev build only
                # when it is proven published, a read this token-free job
                # cannot make.
                if not lane['kind_note']:
                    lines += [
                        (
                            'When the release run writes these notes, their first line names the '
                            "promoted commit's nearest `dev` build when it is proven published by "
                            'then, or the `dev` commit otherwise.'
                        ),
                        '',
                    ]
            elif lane['refused']:
                lines += [
                    f'### {name}: refused',
                    '',
                    f'[{lane["refused_code"]}] {md_literal(lane["refused"])}',
                    '',
                ]
            elif lane.get('held'):
                lines += [
                    f'### {name}: held back',
                    '',
                    (
                        'It pins a first-party dependency at a dev version '
                        f'({md_literal(lane["held"])}), so '
                        'it publishes from the first stable run whose tree pins it only at stable '
                        'versions.'
                    ),
                    '',
                ]
            else:
                since = f' since `{lane["h_tag"]}`' if lane['h_tag'] else ''
                lines += [
                    f'### {name}: no release',
                    '',
                    f'No path {name} ships changed{since}, so it cuts no version.',
                    '',
                ]
    except (GhError, inventory.InventoryError) as err:
        print(workflow_commands.command('error', f'preview: {err}'), file=sys.stderr)
        return 1
    write_summary('\n'.join(lines) + '\n')
    # Printed after every tool that ran the repository's cliff config, so the
    # last line of this shape in the log is this one. A refused lane publishes
    # nothing either, so it carries its own word rather than an empty version a
    # reader cannot tell from `no release`.
    versions = {
        key: 'refused' if lane['refused'] else lane['version'] for key, lane in plan.items()
    }
    workflow_commands.say(
        t'release-plan: {json.dumps(versions, sort_keys=True, separators=(",", ":"))}'
    )
    return 0


# ── check ─────────────────────────────────────────────────────────────────────


def declares_go_module(repo: inventory.Repo, target: str) -> bool:
    """Whether `target` holds a go.mod at all. The rule binds a Go module path, so a tree with no
    module needs no version arithmetic read, and which major a path carries stays compute.sh's
    single parser rather than a second one here."""
    return any(path == 'go.mod' or path.endswith('/go.mod') for path in repo.paths(target))


def check_declared_major(plan: dict[str, dict[str, str]]) -> list[str]:
    """Refusals: the ROOT numbered outside the major its own module path can carry, or carrying a
    go.mod the rule cannot read, which is no release this promotion can make and no lane among
    others, as a root dev pin is for check_purity. A lane in that position is held back instead
    (refused_lines): the promotion publishes every other lane, the held lane cuts no tag, and
    release.yaml verifies its path again before it tags, so main moves carrying no version Go
    could not resolve."""
    root = plan.get('.', {})
    return [f'[{root["refused_code"]}] lane .: {root["refused"]}'] if root.get('refused') else []


def refused_lines(plan: dict[str, dict[str, str]]) -> list[str]:
    return [
        f'[{lane["refused_code"]}] Held back: lane `{key}` publishes nothing at R. '
        f'{md_literal(lane["refused"])}'
        for key, lane in sorted(plan.items())
        if key != '.' and lane['refused']
    ]


def run_checks(
    clone: Path,
    repo: str,
    main: str,
    target: str,
    work: Path,
    classify=None,
    accepted: frozenset[str] = frozenset(),
) -> tuple[list[str], str, dict[str, dict[str, str]]]:
    """(refusals, digest, the release plan at R) of the six promotion checks over exactly `main`
    and `target`; the plan is empty for a tree holding no Go module, which needs none read."""
    inv = inventory.Repo(str(clone))
    layout = layout_of(inv, target)
    refusals = check_purity(inv, target)
    digest = ''
    if layout.type == 'docker':
        sig = path_significance(clone, main, target, layout)
        digest, found = check_digest(clone, repo, target, layout, sig)
        refusals += found
    try:
        owned, canonical, replaced = sync_inputs(repo, work, classify)
        refusals += check_dominance(inv, main, target, owned, canonical, replaced)
    except GhError as err:
        refusals.append(f'dominance: {err}')
    refusals += check_moves(clone, main, target)
    if digest:
        refusals += check_vulnerabilities(clone, repo, main, digest, accepted)
    # Last, because it detaches the clone at R; every check above reads explicit revisions.
    plan: dict[str, dict[str, str]] = {}
    if declares_go_module(inv, target):
        plan = plan_at_r(clone, main, target, layout)[1]
        refusals += check_declared_major(plan)
    return refusals, digest, plan


def cmd_check(args) -> int:
    work = Path(args.work_dir)
    if not all(FULL_SHA_RE.fullmatch(s) for s in (args.main, args.target)):
        print(
            workflow_commands.command('error', 'check needs two full commit SHAs'),
            file=sys.stderr,
        )
        return 2
    accepted = frozenset(args.accept_vulnerabilities.replace(',', ' ').split())
    if bad := sorted(v for v in accepted if not VULN_ID_RE.fullmatch(v)):
        print(
            workflow_commands.command('error', f'not a vulnerability ID: {", ".join(bad)}'),
            file=sys.stderr,
        )
        return 2
    try:
        clone = clone_repo(f'{OWNER}/{args.repo}', work / args.repo, bare=False)
        head = branch_head(clone, 'main', bare=False)
        if head != args.main:
            refusals, digest, at_r = (
                [f'main moved since the snapshot ({args.main[:12]} -> {head[:12]}), so rerun'],
                '',
                {},
            )
        elif not on_dev_first_parent(clone, args.target, bare=False):
            refusals, digest, at_r = (
                [f"{args.target[:12]} is no longer on dev's first-parent history"],
                '',
                {},
            )
        else:
            refusals, digest, at_r = run_checks(
                clone, args.repo, args.main, args.target, work, accepted=accepted
            )
        plan = None if refusals else build_reconciliation(clone, args.main, args.target, digest)
        held = {} if refusals else held_lanes(inventory.Repo(str(clone)), args.target)
    except (GhError, inventory.InventoryError) as err:
        refusals, plan, held, at_r = [f'a read failed: {err}'], None, {}, {}
    lines = [f'## Promotion checks: {args.repo}', '']
    if refusals:
        lines += [f'- {md_literal(r)}' for r in refusals]
        write_summary('\n'.join(lines) + '\n')
        for r in refusals:
            print(workflow_commands.command('error', workflow_commands.shown(r)), file=sys.stderr)
        return 1
    Path(args.plan_file).write_text(
        json.dumps({'repo': args.repo, 'digest': digest, **plan}, indent=2) + '\n'
    )
    lines.append(
        f'Every check passed: R `{plan["sha"][:12]}` (tree of `{args.target[:12]}`, '
        f'parents `{args.main[:12]}` and `{args.target[:12]}`).'
    )
    lines += held_lines(held)
    lines += refused_lines(at_r)
    if accepted:
        lines.append(f'Accepted without a fix here: {", ".join(sorted(accepted))}.')
    if args.dry_run:
        lines.append('Dry run: main is not moved.')
    write_summary('\n'.join(lines) + '\n')
    return 0


# ── write ─────────────────────────────────────────────────────────────────────


def verify_created(created: dict, plan: dict) -> None:
    got = (
        created['tree']['sha'],
        [p['sha'] for p in created['parents']],
        created['message'].rstrip('\n'),
    )
    if got != (plan['tree'], plan['parents'], plan['message'].rstrip('\n')):
        raise GhError(
            f'GitHub created {created["sha"]}, which differs from the checked commit. The main branch did not move.'
        )


def tree_of(repo: str, commit: str) -> str | None:
    return ((gh_json(f'repos/{OWNER}/{repo}/git/commits/{commit}') or {}).get('tree') or {}).get(
        'sha'
    )


def checked_plan(path: str, repo: str, main: str, target: str, digest: str) -> dict:
    """The plan file, GhError unless every value it names R by is the one snapshot's repository
    and commits determine, and its digest the one promote-digest.sh resolves here. The job that
    writes it runs the promoted repository's changelog configuration, which can itself run
    commands, so each value is derived again here rather than trusted."""
    plan = json.loads(Path(path).read_text())
    expected = {
        'repo': repo,
        'parents': [main, target],
        'tree': tree_of(repo, target),
        'digest': digest,
        'message': reconciliation_message(digest),
    }
    disagree = sorted(key for key, value in expected.items() if plan.get(key) != value)
    if disagree:
        raise GhError(
            f'the plan file disagrees with the snapshot on {", ".join(disagree)}, '
            'so no commit was created'
        )
    return plan


def resolved_digest(repo: str, main: str, target: str, work: Path) -> str:
    """The dev image digest promote-digest.sh resolves for the target, empty for a repository
    that builds none. Derived here so `create` anchors the digest too: promote-digest.sh reads
    the tree and the registry and runs no configuration of the promoted repository."""
    clone = clone_repo(f'{OWNER}/{repo}', work / repo, bare=False)
    inv = inventory.Repo(str(clone))
    layout = layout_of(inv, target)
    if layout.type != 'docker':
        return ''
    sig = path_significance(clone, main, target, layout)
    digest, refusals = check_digest(clone, repo, target, layout, sig)
    if refusals:
        raise GhError(refusals[0])
    return digest


def cmd_create(args) -> int:
    """Creates R as planned and outputs its SHA and digest; no ref names it yet."""
    try:
        digest = resolved_digest(args.repo, args.main, args.target, Path(args.work_dir))
        plan = checked_plan(args.plan_file, args.repo, args.main, args.target, digest)
        created = gh_send(
            'POST',
            f'repos/{OWNER}/{args.repo}/git/commits',
            {
                'message': plan['message'],
                'tree': plan['tree'],
                'parents': [args.main, args.target],
            },
        )
        verify_created(created, plan)
    except (GhError, inventory.InventoryError) as err:
        print(workflow_commands.command('error', f'{args.repo}: {err}'), file=sys.stderr)
        return 1
    write_outputs({'r': created['sha'], 'digest': digest})
    return 0


def promoted_tag(r: str) -> str:
    return f'{PROMOTED_TAG_PREFIX}{r}'


def push_tag(repo: str, digest: str, tag: str, credential: str) -> None:
    base = f'https://{REGISTRY}/v2/{OWNER}/{repo}/manifests'
    token = registry_push_token(repo, credential)
    headers, body = registry_get(f'{base}/{digest}', token, MANIFEST_ACCEPT)
    if f'sha256:{hashlib.sha256(body).hexdigest()}' != digest:
        raise GhError(f'{digest} read back as other bytes')
    media = headers.get('content-type', '')
    registry_request(f'{base}/{tag}', f'Bearer {token}', '', 'PUT', body, media)
    tagged = tag_digest(repo, tag, token)
    if tagged != digest:
        raise GhError(f'{tag} names {tagged}, not {digest}')


def cmd_tag(args) -> int:
    """Tags the digest `promoted-<R>` in the repository's own package by pushing back the
    manifest bytes read at that digest, so the digest cannot change; then reads it back."""
    if not (DIGEST_RE.fullmatch(args.digest) and FULL_SHA_RE.fullmatch(args.r)):
        print(
            workflow_commands.command('error', 'tag needs a sha256 digest and R'),
            file=sys.stderr,
        )
        return 2
    credential = os.environ.get('GHCR_TOKEN', '')
    if not credential:
        print(workflow_commands.command('error', 'tag needs GHCR_TOKEN'), file=sys.stderr)
        return 2
    tag = promoted_tag(args.r)
    try:
        push_tag(args.repo, args.digest, tag, credential)
    except GhError as err:
        print(
            workflow_commands.command(
                'error', f'{args.repo}: {err}. The main branch did not move.'
            ),
            file=sys.stderr,
        )
        return 1
    write_summary(f'## Tagged\n\n`{REGISTRY}/{OWNER}/{args.repo}:{tag}` = `{args.digest}`.\n')
    return 0


def verify_move(repo: str, main: str, target: str, digest: str, r: str) -> None:
    """GhError unless R on GitHub is the commit the checks planned over `main` and
    `target` and, for an image lane, `promoted-<R>` names `digest`."""
    created = gh_json(f'repos/{OWNER}/{repo}/git/commits/{r}') or {}
    expected = {
        'tree': tree_of(repo, target),
        'parents': [main, target],
        'message': reconciliation_message(digest),
    }
    verify_created(created, expected)
    if digest:
        tagged = tag_digest(repo, promoted_tag(r), registry_token(repo))
        if tagged != digest:
            raise GhError(
                f'{promoted_tag(r)} names {tagged}, not {digest}. The main branch did not move.'
            )


def cmd_move(args) -> int:
    """Re-reads R as the checks planned it and, for an image lane, its `promoted-<R>` tag,
    then one force=false update of refs/heads/main: a main that moved since the snapshot
    is not an ancestor of R, so GitHub refuses and main is untouched."""
    shas = (args.main, args.target, args.r)
    if not (
        all(FULL_SHA_RE.fullmatch(s) for s in shas)
        and (not args.digest or DIGEST_RE.fullmatch(args.digest))
    ):
        print(
            workflow_commands.command('error', 'move needs three full SHAs and a digest or none'),
            file=sys.stderr,
        )
        return 2
    repo = args.repo
    try:
        verify_move(repo, args.main, args.target, args.digest, args.r)
        gh_send(
            'PATCH',
            f'repos/{OWNER}/{repo}/git/refs/heads/main',
            {'sha': args.r, 'force': False},
        )
    except (GhError, KeyError, TypeError) as err:
        print(workflow_commands.command('error', f'{repo}: {err}'), file=sys.stderr)
        return 1
    write_summary(
        f'## Promoted\n\n**{repo}**: main -> `{args.r[:12]}` (dev `{args.target[:12]}`).\n'
    )
    return 0


def repo_name(value: str) -> str:
    """argparse type of every repository name argument: owner.check_name, so no path
    is built from a name that leaves the owner."""
    try:
        return owner.check_name(value, 'the name')
    except owner.OwnerError as err:
        raise argparse.ArgumentTypeError(str(err)) from None


def parse_args(argv: list[str] | None = None):
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument('--work-dir', default='promote-work', help='clones and plan files live here')
    sub = p.add_subparsers(dest='command', required=True)

    snap = sub.add_parser('snapshot', help='resolve the repository, T and M')
    snap.add_argument(
        '--repo', required=True, type=repo_name, help='repository name, without the owner'
    )
    snap.add_argument('--target', default='', help='commit on dev (default: the head of dev)')
    snap.set_defaults(func=cmd_snapshot)

    for name, func, text in (
        ('preview', cmd_preview, "render each lane's version or no release, and the notes"),
        ('check', cmd_check, 'run the promotion checks and plan R'),
    ):
        s = sub.add_parser(name, help=text)
        s.add_argument('--repo', required=True, type=repo_name)
        s.add_argument('--target', required=True, help="snapshot's T")
        s.add_argument('--main', required=True, help="snapshot's M")
        s.set_defaults(func=func)
        if name == 'check':
            s.add_argument('--plan-file', required=True)
            s.add_argument('--dry-run', action='store_true', help='say so in the summary')
            s.add_argument(
                '--accept-vulnerabilities',
                default='',
                help='vulnerability IDs, comma or space separated, the image check lets through',
            )

    create = sub.add_parser('create', help='create R, a commit no ref names yet')
    create.add_argument('--repo', required=True, type=repo_name)
    create.add_argument('--main', required=True, help="snapshot's M")
    create.add_argument('--target', required=True, help="snapshot's T")
    create.add_argument('--plan-file', required=True)
    create.set_defaults(func=cmd_create)

    tag = sub.add_parser('tag', help="tag the promoted digest `promoted-<R>` in the repo's package")
    tag.add_argument('--repo', required=True, type=repo_name)
    tag.add_argument('--digest', required=True)
    tag.add_argument('--r', required=True, help="create's R")
    tag.set_defaults(func=cmd_tag)

    move = sub.add_parser('move', help='move main to R')
    move.add_argument('--repo', required=True, type=repo_name)
    move.add_argument('--main', required=True, help="snapshot's M")
    move.add_argument('--target', required=True, help="snapshot's T")
    move.add_argument('--digest', default='', help="create's digest, empty for no image lane")
    move.add_argument('--r', required=True, help="create's R")
    move.set_defaults(func=cmd_move)
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    return args.func(args)


if __name__ == '__main__':
    sys.exit(main())
