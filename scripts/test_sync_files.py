"""sync-files.py and sync.yaml's auto-merge sweep: one target per base, driven
by stub `git` and `gh` binaries that log every call."""

from __future__ import annotations

import collections
import contextlib
import datetime as dt
import importlib.util
import io
import itertools
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock
import urllib.parse

import owner_fixture
import yaml

owner_fixture.set_context()

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
TESTDATA = SCRIPTS / 'testdata' / 'sync-files'

GIT_STUB = r"""#!/usr/bin/env python3
import json, os, pathlib, re, sys
fx = json.load(open(os.environ['STUB_FIXTURE']))
args = sys.argv[1:]
while args[:1] == ['-c']:
    args = args[2:]
def norm(text):
    return re.sub(r'.*/sync-[^/]+', '<tmp>', text).replace(os.environ['TMPDIR'], '<root>')
with open(os.environ['GIT_LOG'], 'a') as log:
    log.write(json.dumps([norm(os.getcwd()), [norm(a) for a in sys.argv[1:]]]) + '\n')
if args[:1] == ['-C']:
    os.execv(os.environ['REAL_GIT'], ['git', *sys.argv[1:]])
if args[0] == 'clone':
    rest = args[1:]
    base = rest[rest.index('--branch') + 1] if '--branch' in rest else 'default'
    url, dest = rest[-2], pathlib.Path(rest[-1])
    dest.mkdir(parents=True)
    repo = re.fullmatch(r'https://github.com/(.+)\.git', url)[1]
    (dest / '.stub.json').write_text(json.dumps({'repo': repo, 'base': base}))
    for name, text in fx.get('workflows', {}).get(repo, {}).items():
        (dest / '.github' / 'workflows').mkdir(parents=True, exist_ok=True)
        (dest / '.github' / 'workflows' / name).write_text(text)
elif args[:2] == ['add', '--']:
    meta = json.loads(pathlib.Path('.stub.json').read_text())
    with open(os.environ['ADD_LOG'], 'a') as log:
        for path in args[2:]:
            # The mode bit git stages: root's os.access(X_OK) follows ACLs and says
            # yes for a 0644 file on an NFSv4-ACL filesystem.
            entry = [meta['repo'], path, pathlib.Path(path).read_text(), bool(os.stat(path).st_mode & 0o100)]
            log.write(json.dumps(entry) + '\n')
elif args[:3] == ['diff', '--cached', '--name-only']:
    meta = json.loads(pathlib.Path('.stub.json').read_text())
    print('\n'.join(fx['diff'].get(f"{meta['repo']}@{meta['base']}", [])))
elif args == ['rev-parse', '--abbrev-ref', 'HEAD']:
    meta = json.loads(pathlib.Path('.stub.json').read_text())
    print(fx.get('default_branch', {}).get(meta['repo'], 'main'))
elif args[:1] == ['push']:
    meta = json.loads(pathlib.Path('.stub.json').read_text())
    pathlib.Path(os.environ['TMPDIR'], 'pushed-' + meta['repo'].replace('/', '-')).touch()
elif args[:1] == ['fetch'] or args in (
    ['cat-file', '-p', 'refs/sync/merge'],
    ['rev-parse', 'HEAD', 'refs/sync/base'],
    ['write-tree'],
):
    # GitHub's test merge of the target's open sync PR, as fx['merges'][repo@base] gives it
    # ({'tree', 'parents', 'live', 'fail'}); with none the fetch fails, and 'fail' names
    # the one read that then fails. The clone's base is 'base-sha', the destination's live
    # tip 'live' ('base-sha' unless given) and the staged tree 'staged-tree'. Real git's
    # answers are Carries' to show.
    meta = json.loads(pathlib.Path('.stub.json').read_text())
    merge = fx.get('merges', {}).get(f"{meta['repo']}@{meta['base']}")
    if args[0] == 'fetch':
        sys.exit(0 if merge else 128)
    if merge.get('fail') == args[0]:
        sys.exit(1)
    if args[0] == 'cat-file':
        print(f"tree {merge['tree']}")
        print(''.join(f'parent {p}\n' for p in merge['parents']) + '\nmerge')
    elif args[0] == 'rev-parse':
        print('base-sha')
        print(merge.get('live', 'base-sha'))
    else:
        print('staged-tree')
"""

GH_STUB = r"""#!/usr/bin/env python3
import json, os, subprocess, sys, urllib.parse
fx = json.load(open(os.environ['STUB_FIXTURE']))
args = sys.argv[1:]
stdin = sys.stdin.read() if '--input' in args else ''
with open(os.environ['GH_LOG'], 'a') as log:
    log.write(json.dumps(args + ([stdin] if stdin else [])) + '\n')
def reply(status, body=None):
    text = '' if body is None else json.dumps(body)
    if include:
        sys.stdout.write(f'HTTP/2.0 {status} X\nContent-Type: application/json\r\n\r\n{text}')
    elif status < 300 and '--jq' in args:
        jq = args[args.index('--jq') + 1]
        sys.stdout.write(subprocess.run(['jq', '-r', jq], input=text, capture_output=True,
                                        text=True, check=True).stdout)
    elif status < 300:
        sys.stdout.write(text + '\n')
    else:
        sys.stderr.write(f"gh: {(body or {}).get('message', '')} (HTTP {status})\n")
    sys.exit(0 if status < 300 else 1)
if args[:2] == ['pr', 'merge']:
    why = fx.get('merge_fails', {}).get('auto' if '--auto' in args else 'direct')
    if why:
        sys.stderr.write(why if isinstance(why, str) else '')
        sys.exit(1)
    sys.exit(0)
if args[0] != 'api':
    sys.exit(f'gh stub: unexpected {args}')
method, path, include, i = 'GET', None, False, 1
while i < len(args):
    if args[i] in ('-X', '-f', '-F', '-H', '--input', '--jq', '-q'):
        method = args[i + 1] if args[i] == '-X' else method
        i += 2
    elif args[i] == '-i':
        include, i = True, i + 1
    else:
        path, i = args[i].removeprefix('https://api.github.com/'), i + 1
where, _, query = path.partition('?')
q = dict(urllib.parse.parse_qsl(query))
parts = where.split('/')
repo = '/'.join(parts[1:3])
if f'{method} {where}' in fx.get('fail', {}):
    reply(fx['fail'][f'{method} {where}'], {'message': 'Resource not accessible by integration'})
if (method, where) == ('GET', 'installation/repositories') and 'listing' in fx:
    reply(200, fx['listing'])
if (method, where) == ('GET', 'installation/repositories'):
    full = [n if '/' in n else f'cplieger/{n}' for n in fx['repos']]
    rows = [
        {'name': f.split('/')[1], 'full_name': f, 'owner': {'login': f.split('/')[0]},
         'fork': f.split('/')[1] in fx.get('forks', [])}
        for f in full
    ]
    reply(200, {'total_count': len(rows), 'repositories': rows if q.get('page') == '1' else []})
if method == 'GET' and parts[3:] == ['pulls'] and query:
    rows = [r for r in fx.get('pulls', {}).get(repo, []) if q.get('base', r['base']['ref']) == r['base']['ref']]
    # A pull request fx['merged_on_push'] names is merged as the sync's push lands.
    pushed = os.path.join(os.environ['TMPDIR'], 'pushed-' + repo.replace('/', '-'))
    if repo in fx.get('merged_on_push', []) and os.path.exists(pushed):
        rows = []
    per, page = int(q['per_page']), int(q['page'])
    reply(200, rows[(page - 1) * per : page * per])
if method == 'GET' and path in fx.get('api', {}):
    reply(200, fx['api'][path])
if method == 'GET' and len(parts) == 5 and parts[3] == 'commits':
    # A head commit no fixture dates was made when its repository's first listed PR opened.
    first = (fx.get('pulls', {}).get(repo) or [{}])[0]
    reply(200, {'commit': {'committer': {'date': first.get('created_at')}}})
if (method, parts[3:]) == ('GET', ['labels', 'dependencies']):
    reply(404, {'message': 'Not Found'}) if repo in fx.get('unlabelled', []) else reply(200, {})
if (method, parts[3:]) == ('POST', ['pulls']):
    reply(201, {'number': 99, 'html_url': f'https://github.com/{repo}/pull/99'})
if method == 'POST' and parts[3] == 'issues' and parts[5:] in (['labels'], ['comments']):
    reply(200, {})
if method == 'PATCH' and parts[3] == 'pulls' and len(parts) == 5:
    reply(200, {})
if method == 'PUT' and parts[3] == 'pulls' and parts[5:] == ['merge']:
    if fx.get('merge_fails', {}).get('direct'):
        reply(405, {'message': 'Pull Request is not mergeable'})
    reply(200, {'merged': True})
if method == 'DELETE' and parts[3:6] == ['git', 'refs', 'heads']:
    reply(204)
reply(404, {'message': 'Not Found'})
"""


def install_stubs(tmp, fixture):
    real_git = shutil.which('git')
    bin_dir = tmp / 'bin'
    bin_dir.mkdir()
    for name, body in (('git', GIT_STUB), ('gh', GH_STUB)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp / 'fixture.json').write_text(json.dumps(fixture))
    return {
        **os.environ,
        'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
        'STUB_FIXTURE': str(tmp / 'fixture.json'),
        'GIT_LOG': str(tmp / 'git.log'),
        'GH_LOG': str(tmp / 'gh.log'),
        'ADD_LOG': str(tmp / 'add.log'),
        'REAL_GIT': real_git,
        'TMPDIR': str(tmp),
    }


def read_log(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def run_sync(script, manifest, fixture, *extra, source_dir=ROOT, context=None):
    """{rc, stdout, stderr, git, gh, added} of one `script` run over a manifest dict;
    `added` is each staged file as [repo, dest, text, executable]. One worker unless
    `extra` names --workers, so the call logs keep the serial order. `context` is the
    Actions context it runs in (this module's when None)."""
    if '--workers' not in extra:
        extra = (*extra, '--workers', '1')
    with tempfile.TemporaryDirectory() as name:
        tmp = pathlib.Path(name)
        env = install_stubs(tmp, fixture)
        if context is not None:
            for var in ('GITHUB_REPOSITORY_OWNER', 'GITHUB_REPOSITORY'):
                env.pop(var, None)
            env.update(context)
        text = manifest if isinstance(manifest, str) else yaml.safe_dump(manifest, sort_keys=False)
        (tmp / 'sync.yml').write_text(text)
        proc = subprocess.run(
            [
                sys.executable,
                str(script),
                '--manifest',
                str(tmp / 'sync.yml'),
                '--source-dir',
                str(source_dir),
                *extra,
            ],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp,
            check=False,
        )
        return {
            'rc': proc.returncode,
            'stdout': proc.stdout,
            'stderr': proc.stderr,
            'git': read_log(tmp / 'git.log'),
            'gh': read_log(tmp / 'gh.log'),
            'added': read_log(tmp / 'add.log'),
            'manifest': str(tmp / 'sync.yml'),
        }


def group(repos, files, base=None):
    out = {'repos': ''.join(f'cplieger/{r}\n' for r in repos)}
    if base:
        out['base'] = base
    out['files'] = files
    return out


def opened(hours_ago):
    """A `created_at` stamp `hours_ago` hours old, in GitHub's shape."""
    return (dt.datetime.now(dt.UTC) - dt.timedelta(hours=hours_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')


def listed(repo, number, head, base='main', head_repo=None, hours_open=1, base_sha='base-sha'):
    """One row of the open-pulls listing of cplieger/`repo`; `base_sha` is the base commit
    GitHub lists for it, by default the fake clone's live tip."""
    return {
        'number': number,
        'created_at': opened(hours_open),
        'head': {
            'ref': head,
            'sha': f'sha-{repo}-{number}',
            'repo': {'full_name': head_repo or f'cplieger/{repo}'},
        },
        'base': {'ref': base, 'sha': base_sha},
    }


def api_call(args):
    """(METHOD, path, JSON body or None) of a logged `gh api` argv."""
    method, path, i = 'GET', None, 1
    while i < len(args):
        if args[i] in ('-X', '-f', '-F', '-H', '--input', '--jq', '-q'):
            method = args[i + 1] if args[i] == '-X' else method
            i += 2
        elif args[i] == '-i':
            i += 1
        else:
            body = json.loads(args[-1]) if '--input' in args else None
            return method, args[i].removeprefix('https://api.github.com/'), body
    return method, path, None


def api_calls(calls, repo=None):
    """The logged `gh api` calls, those on cplieger/`repo` when it is given."""
    out = [api_call(c) for c in calls if c[:1] == ['api']]
    return [c for c in out if repo is None or c[1].startswith(f'repos/cplieger/{repo}/')]


def lookup(repo, base=None):
    scope = '' if base is None else f'&base={base}'
    return (
        'GET',
        f'repos/cplieger/{repo}/pulls?state=open&sort=created&direction=desc{scope}&per_page=100&page=1',
        None,
    )


FILES = ['.editorconfig', {'source': 'configs/prettier.json', 'dest': '.prettierrc.json'}]
# a: a diff and no PR; b: clean with a stale PR; c: clean; d: a diff and an
# open PR; e: a fork.
MAIN_MANIFEST = {'group': [group(['a', 'b', 'c', 'd', 'e'], FILES)]}
MAIN_FIXTURE = {
    'repos': ['a', 'b', 'c', 'd', 'e'],
    'forks': ['e'],
    'diff': {'cplieger/a@default': ['.editorconfig'], 'cplieger/d@default': ['.prettierrc.json']},
    'pulls': {
        'cplieger/b': [listed('b', 5, 'repo-sync/ci/default')],
        'cplieger/d': [listed('d', 9, 'repo-sync/ci/default')],
    },
}
PR_BODY = (
    'Synced from [cplieger/ci](https://github.com/cplieger/ci) by '
    '`scripts/sync-files.py`. Files carrying a `Synced from cplieger/ci` header are '
    'overwritten on every sync, so change the canonical copy in cplieger/ci '
    "instead. Auto-merges once this repo's required checks pass.\n"
    '\n'
    'Files updated in this run:\n'
    '- `.editorconfig`'
)
RENOVATE = {'source': 'configs/renovate-two-branch.json', 'dest': 'renovate.json'}
# edge: a diff on each base and no PR; rim, dev-only: in sync with a leftover dev PR
# to close.
TWO_BRANCH_MANIFEST = {
    'group': [
        group(['a'], FILES),
        group(['edge', 'rim'], ['.editorconfig', RENOVATE], base='dev'),
        group(['edge'], ['.editorconfig', RENOVATE], base='main'),
    ]
}
TWO_BRANCH_FIXTURE = {
    'repos': ['a', 'edge', 'rim'],
    'diff': {
        'cplieger/a@default': ['.editorconfig'],
        'cplieger/edge@dev': ['renovate.json'],
        'cplieger/edge@main': ['.editorconfig'],
    },
    # edge's default-head PR into dev is one the dev lookup must not see.
    'pulls': {
        'cplieger/edge': [listed('edge', 3, 'repo-sync/ci/default', 'dev')],
        'cplieger/rim': [listed('rim', 4, 'repo-sync/ci/dev', 'dev')],
    },
}


def load_sync():
    spec = importlib.util.spec_from_file_location('sync_files', SCRIPTS / 'sync-files.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class MainDefault(unittest.TestCase):
    def test_every_call_and_the_output_are_unchanged(self):
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, MAIN_FIXTURE)
        golden = json.loads((TESTDATA / 'main-default.json').read_text())
        self.assertEqual(got['rc'], 0, got['stderr'])
        self.assertEqual(
            {k: got[k] for k in ('rc', 'stdout', 'git', 'gh')},
            golden,
        )

    def test_the_pull_request_carries_today_s_branch_title_body_and_label(self):
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, MAIN_FIXTURE)
        writes = [c for c in api_calls(got['gh']) if c[0] != 'GET']
        self.assertEqual(
            writes,
            [
                (
                    'POST',
                    'repos/cplieger/a/pulls',
                    {
                        'title': 'chore(sync): synced file(s) with cplieger/ci',
                        'head': 'repo-sync/ci/default',
                        'base': 'main',
                        'body': PR_BODY,
                    },
                ),
                ('POST', 'repos/cplieger/a/issues/99/labels', {'labels': ['dependencies']}),
                (
                    'POST',
                    'repos/cplieger/b/issues/5/comments',
                    {'body': "Closing: the target branch already contains this sync's content."},
                ),
                ('PATCH', 'repos/cplieger/b/pulls/5', {'state': 'closed'}),
                ('DELETE', 'repos/cplieger/b/git/refs/heads/repo-sync/ci/default', None),
            ],
        )
        self.assertIn('  opened PR: https://github.com/cplieger/a/pull/99\n', got['stdout'])

    def test_an_open_pull_request_whose_merge_gives_this_runs_tree_is_not_pushed(self):
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            MAIN_MANIFEST,
            {**MAIN_FIXTURE, 'merges': {'cplieger/d@default': merge}},
        )
        self.assertEqual(got['rc'], 0, got['stderr'])
        calls = [c[1] for c in got['git']]
        self.assertIn(
            [
                'fetch',
                '--quiet',
                '--depth',
                '1',
                'origin',
                '+refs/pull/9/merge:refs/sync/merge',
                '+refs/heads/main:refs/sync/base',
            ],
            calls,
        )
        # The live tip comes from carries(): the decision reads it once.
        self.assertNotIn(['rev-parse', 'HEAD'], calls)
        self.assertEqual(len([c for c in calls if c[0] == 'push']), 1)
        self.assertIn(
            '  open sync PR #9 already merges to these files: not pushed\n', got['stdout']
        )
        self.assertIn('4 repo(s): 1 synced · 2 already in sync · 1 open PRs kept · ', got['stdout'])
        # The listed base is the live tip, so the check is not read.
        self.assertEqual(api_calls(got['gh'], 'd'), [lookup('d')])

    def test_a_current_pull_request_listing_the_live_tip_as_its_base_is_kept_unread(self):
        """Its head was pushed on the live tip, so its check, whatever it concluded, ran on what
        a push would test again: the head is kept and the check is not read. A base edited
        after a red check lists the tip of the edit, which no check ran on; that head is kept
        too until the branch moves (docs/synced-files.md)."""
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        for status, conclusion in (
            ('completed', 'failure'),
            ('completed', 'cancelled'),
            ('completed', 'success'),
            ('in_progress', None),
        ):
            with self.subTest(conclusion or status):
                check = checks((15368, status, conclusion), sha='sha-d-9', repo='d')
                got = run_sync(
                    SCRIPTS / 'sync-files.py',
                    MAIN_MANIFEST,
                    {**MAIN_FIXTURE, 'merges': {'cplieger/d@default': merge}, 'api': check},
                )
                self.assertEqual(got['rc'], 0, got['stderr'])
                self.assertEqual(
                    len([c for c in got['git'] if c[1][0] == 'push']), 1, got['stdout']
                )
                self.assertIn('· 1 open PRs kept ·', got['stdout'])
                self.assertEqual(api_calls(got['gh'], 'd'), [lookup('d')])

    def test_a_current_pull_request_listing_an_older_base_is_pushed_again_only_when_red(self):
        """A pull request's CI does not run again when its base moves, so one whose check failed
        or was cancelled is pushed again, which re-runs that check on the current base, unless a
        newer run at the head is in flight. Every other state keeps the head: a missing or
        unreadable check is graded by the sweep once the head is past the window."""
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        pulls = {
            **MAIN_FIXTURE['pulls'],
            'cplieger/d': [listed('d', 9, 'repo-sync/ci/default', base_sha='older-base')],
        }
        ci = (
            'repos/cplieger/d/actions/workflows/ci.yaml/runs?head_sha=sha-d-9'
            '&event=pull_request&branch=repo-sync%2Fci%2Fdefault&per_page=100&page=1'
        )

        def ci_run(status):
            return {ci: {'total_count': 1, 'workflow_runs': [{'status': status}]}}

        def check(status, conclusion=None):
            return checks((15368, status, conclusion), sha='sha-d-9', repo='d')

        none = checks(sha='sha-d-9', repo='d')
        unreadable = {'GET repos/cplieger/d/commits/sha-d-9/check-runs': 403}
        no_runs = {'GET repos/cplieger/d/actions/workflows/ci.yaml/runs': 403}
        cases = (
            ('green', check('completed', 'success'), {}, True),
            ('running', check('in_progress'), {}, True),
            ('ci run queued', none | ci_run('queued'), {}, True),
            ('red', check('completed', 'failure'), {}, False),
            ('cancelled', check('completed', 'cancelled'), {}, False),
            (
                'red, a newer run in flight',
                check('completed', 'failure') | ci_run('queued'),
                {},
                True,
            ),
            ('red, the runs unreadable', check('completed', 'failure'), no_runs, True),
            ('ci run done without it', none | ci_run('completed'), {}, True),
            ('no ci workflow', none, {}, True),
            ('unreadable', {}, unreadable, True),
        )
        for name, api, fail, kept in cases:
            with self.subTest(name):
                got = run_sync(
                    SCRIPTS / 'sync-files.py',
                    MAIN_MANIFEST,
                    {
                        **MAIN_FIXTURE,
                        'pulls': pulls,
                        'merges': {'cplieger/d@default': merge},
                        'api': api,
                        'fail': fail,
                    },
                )
                self.assertEqual(got['rc'], 0, got['stderr'])
                pushes = [c for c in got['git'] if c[1][0] == 'push']
                self.assertEqual(len(pushes), 1 if kept else 2, got['stdout'])
                self.assertEqual('· 1 open PRs kept ·' in got['stdout'], kept, got['stdout'])
                # Only the push line names the listed base.
                self.assertEqual('main@older-base' in got['stdout'], not kept, got['stdout'])
                reads = [c for c in api_calls(got['gh'], 'd') if '/check-runs?' in c[1]]
                self.assertEqual(len(reads), 1, got['gh'])

    def test_a_red_current_pull_request_listing_no_base_commit_is_kept_unread(self):
        """Nothing shows that its base moved since its check ran, so the head is kept and the
        check is not read; the sweep grades it once the head is past the window."""
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        pulls = {
            **MAIN_FIXTURE['pulls'],
            'cplieger/d': [listed('d', 9, 'repo-sync/ci/default', base_sha=None)],
        }
        red = checks((15368, 'completed', 'failure'), sha='sha-d-9', repo='d')
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            MAIN_MANIFEST,
            {**MAIN_FIXTURE, 'pulls': pulls, 'merges': {'cplieger/d@default': merge}, 'api': red},
        )
        self.assertEqual(got['rc'], 0, got['stderr'])
        self.assertEqual(len([c for c in got['git'] if c[1][0] == 'push']), 1, got['stdout'])
        self.assertIn('· 1 open PRs kept ·', got['stdout'])
        self.assertEqual(api_calls(got['gh'], 'd'), [lookup('d')])

    def test_a_current_pull_request_into_another_branch_is_pushed_again(self):
        """A default target's sync pull request retargeted to another branch merges somewhere
        else, so a test merge that agrees and a green check keep nothing."""
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        pulls = {
            **MAIN_FIXTURE['pulls'],
            'cplieger/d': [listed('d', 9, 'repo-sync/ci/default', 'release')],
        }
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            MAIN_MANIFEST,
            {
                **MAIN_FIXTURE,
                'pulls': pulls,
                'merges': {'cplieger/d@default': merge},
                'api': checks((15368, 'completed', 'success'), sha='sha-d-9', repo='d'),
            },
        )
        self.assertEqual(got['rc'], 0, got['stderr'])
        self.assertEqual([c[1][0] for c in got['git'] if c[1][0] == 'push'], ['push', 'push'])
        self.assertIn('· 0 open PRs kept ·', got['stdout'])
        self.assertNotIn('refs/pull/9/merge', json.dumps(got['git']))

    def test_a_pull_request_whose_test_merge_is_missing_differs_or_cannot_be_read_is_pushed(self):
        for merge in (
            None,
            {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9'], 'fail': 'cat-file'},
            {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9'], 'fail': 'rev-parse'},
            {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9'], 'fail': 'write-tree'},
            {'tree': 'staged-tree', 'parents': ['older-base', 'sha-d-9']},
            {'tree': 'staged-tree', 'parents': ['base-sha', 'another-head']},
            {'tree': 'tree-with-a-file-no-longer-synced', 'parents': ['base-sha', 'sha-d-9']},
            {
                'tree': 'staged-tree',
                'parents': ['base-sha', 'sha-d-9'],
                'live': 'moved-since-the-clone',
            },
        ):
            with self.subTest(merge=merge):
                merges = {'cplieger/d@default': merge} if merge else {}
                # The tree comparison decides before any CI lookup.
                red = checks((15368, 'completed', 'failure'), sha='sha-d-9', repo='d')
                got = run_sync(
                    SCRIPTS / 'sync-files.py',
                    MAIN_MANIFEST,
                    {**MAIN_FIXTURE, 'merges': merges, 'api': red},
                )
                self.assertEqual(got['rc'], 0, got['stderr'])
                self.assertEqual(
                    [c[1][0] for c in got['git'] if c[1][0] == 'push'], ['push', 'push']
                )
                self.assertIn('  PR already open; force-push refreshed it\n', got['stdout'])
                self.assertIn('· 0 open PRs kept ·', got['stdout'])
                # Read before the push to decide, and again after it, before saying it was refreshed.
                self.assertEqual(api_calls(got['gh'], 'd'), [lookup('d'), lookup('d')])

    def test_a_pull_request_listing_no_head_commit_is_pushed_unread(self):
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        row = listed('d', 9, 'repo-sync/ci/default')
        row['head']['sha'] = None
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            MAIN_MANIFEST,
            {
                **MAIN_FIXTURE,
                'pulls': {**MAIN_FIXTURE['pulls'], 'cplieger/d': [row]},
                'merges': {'cplieger/d@default': merge},
                'api': checks((15368, 'completed', 'failure'), sha='sha-d-9', repo='d'),
            },
        )
        self.assertEqual(got['rc'], 0, got['stderr'])
        self.assertEqual([c[1][0] for c in got['git'] if c[1][0] == 'push'], ['push', 'push'])
        self.assertIn('· 0 open PRs kept ·', got['stdout'])
        self.assertNotIn('refs/pull/9/merge', json.dumps(got['git']))
        self.assertEqual(api_calls(got['gh'], 'd'), [lookup('d'), lookup('d')])

    def test_a_pull_request_merged_before_the_push_lands_gets_a_new_one(self):
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            MAIN_MANIFEST,
            {**MAIN_FIXTURE, 'merged_on_push': ['cplieger/d']},
        )
        self.assertEqual(got['rc'], 0, got['stderr'])
        self.assertEqual(
            [c[:2] for c in api_calls(got['gh'], 'd')][:3],
            [('GET', lookup('d')[1]), ('GET', lookup('d')[1]), ('POST', 'repos/cplieger/d/pulls')],
        )
        self.assertIn('  opened PR: https://github.com/cplieger/d/pull/99\n', got['stdout'])

    def test_a_dry_run_reads_no_open_pull_request(self):
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-d-9']}
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            MAIN_MANIFEST,
            {**MAIN_FIXTURE, 'merges': {'cplieger/d@default': merge}},
            '--dry-run',
        )
        self.assertEqual(got['rc'], 0, got['stderr'])
        self.assertEqual([c for c in got['git'] if c[1][0] == 'fetch'], [])
        self.assertEqual([c for c in api_calls(got['gh']) if '/pulls?' in c[1]], [])
        self.assertIn('2 with pending diffs (dry-run)', got['stdout'])

    def test_the_pull_request_body_is_unwrapped_and_has_no_em_dash(self):
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, MAIN_FIXTURE)
        body = next(
            c[2]['body']
            for c in api_calls(got['gh'])
            if c[:2] == ('POST', 'repos/cplieger/a/pulls')
        )
        intro, _files = body.split('\n\n')
        self.assertNotIn('\n', intro)
        self.assertNotIn('\u2014', body)

    def test_the_lookups_are_unscoped_and_the_base_is_the_clones_default_branch(self):
        fixture = {**MAIN_FIXTURE, 'default_branch': {'cplieger/a': 'trunk'}}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        for call in [c[1] for c in got['git']]:
            self.assertNotIn('--branch', call)
        reads = [c for c in api_calls(got['gh']) if '/pulls?' in c[1]]
        self.assertEqual(reads, [lookup(r) for r in 'abcdd'])
        (create,) = [c for c in api_calls(got['gh']) if c[:2] == ('POST', 'repos/cplieger/a/pulls')]
        self.assertEqual(create[2]['base'], 'trunk')

    def test_a_failed_lookup_on_a_clean_target_is_a_warning_and_the_target_stays_clean(self):
        fixture = {**MAIN_FIXTURE, 'fail': {'GET repos/cplieger/b/pulls': 403}}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertEqual(got['rc'], 0, got['stdout'])
        self.assertIn('::warning::cplieger/b: the open sync PR lookup failed: GET ', got['stdout'])
        self.assertIn('2 already in sync', got['stdout'])
        self.assertIn('· 0 failed\n', got['stdout'])
        self.assertFalse([c for c in api_calls(got['gh'], 'b') if c[0] != 'GET'])

    def test_a_failed_lookup_before_a_pull_request_is_opened_fails_the_target(self):
        fixture = {**MAIN_FIXTURE, 'fail': {'GET repos/cplieger/a/pulls': 403}}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertEqual(got['rc'], 1)
        self.assertIn('::warning::cplieger/a: sync failed — GET ', got['stdout'])
        self.assertIn('1 failed (cplieger/a)', got['stdout'])
        self.assertFalse([c for c in api_calls(got['gh'], 'a') if c[0] == 'POST'])

    def test_a_repo_without_the_label_gets_an_unlabelled_pull_request(self):
        fixture = {**MAIN_FIXTURE, 'unlabelled': ['cplieger/a']}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertEqual(got['rc'], 0, got['stdout'])
        calls = api_calls(got['gh'], 'a')
        self.assertIn(('POST', 'repos/cplieger/a/pulls'), [c[:2] for c in calls])
        self.assertIn(('GET', 'repos/cplieger/a/labels/dependencies', None), calls)
        self.assertFalse([c for c in calls if 'labels' in c[1] and c[0] != 'GET'])
        self.assertNotIn('::warning::', got['stdout'])

    def test_a_fork_pull_request_with_the_default_head_is_neither_reused_nor_closed(self):
        pulls = {
            **MAIN_FIXTURE['pulls'],
            'cplieger/a': [listed('a', 6, 'repo-sync/ci/default', head_repo='someone/a')],
            'cplieger/b': [listed('b', 5, 'repo-sync/ci/default', head_repo='someone/b')],
        }
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, {**MAIN_FIXTURE, 'pulls': pulls})
        self.assertEqual(got['rc'], 0, got['stdout'])
        writes = [c[:2] for c in api_calls(got['gh']) if c[0] != 'GET']
        self.assertEqual(
            writes,
            [('POST', 'repos/cplieger/a/pulls'), ('POST', 'repos/cplieger/a/issues/99/labels')],
        )

    def test_a_failed_close_step_is_a_warning(self):
        fixture = {**MAIN_FIXTURE, 'fail': {'PATCH repos/cplieger/b/pulls/5': 403}}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertEqual(got['rc'], 0, got['stdout'])
        self.assertIn('::warning::cplieger/b: stale sync PR #5: close failed: PATCH', got['stdout'])
        self.assertIn(
            ('DELETE', 'repos/cplieger/b/git/refs/heads/repo-sync/ci/default', None),
            api_calls(got['gh'], 'b'),
        )

    def test_an_already_deleted_head_is_no_warning(self):
        fixture = {
            **MAIN_FIXTURE,
            'fail': {'DELETE repos/cplieger/b/git/refs/heads/repo-sync/ci/default': 422},
        }
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertNotIn('::warning::', got['stdout'])
        fixture['fail'] = {'DELETE repos/cplieger/b/git/refs/heads/repo-sync/ci/default': 403}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertIn('branch delete failed', got['stdout'])

    def test_an_unreadable_repo_list_refuses_to_sync(self):
        fixture = {**MAIN_FIXTURE, 'fail': {'GET installation/repositories': 403}}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertEqual(got['rc'], 1)
        self.assertIn('forks cannot be excluded — refusing to sync', got['stderr'])
        self.assertEqual(got['git'], [])

    def test_a_repo_list_that_is_not_the_documented_listing_refuses_to_sync(self):
        for listing in (
            [],
            {'total_count': 0},
            {'total_count': 1, 'repositories': [{'name': 'e'}]},
            {'total_count': 1, 'repositories': [{'name': 'e', 'fork': 'true'}]},
            {'total_count': 1, 'repositories': [{'fork': True}]},
            {'total_count': 1, 'repositories': ['e']},
        ):
            with self.subTest(listing=listing):
                fixture = {**MAIN_FIXTURE, 'listing': listing}
                got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
                self.assertEqual(got['rc'], 1)
                self.assertIn('forks cannot be excluded — refusing to sync', got['stderr'])
                self.assertEqual(got['git'], [])


class Owner(unittest.TestCase):
    """The engine writes only to the running ci's owner's repositories."""

    @staticmethod
    def manifest(*targets):
        return {
            'group': [{'repos': ''.join(f'{t}\n' for t in targets), 'files': ['.editorconfig']}]
        }

    def test_two_owners_each_sync_writes_only_its_own_repository(self):
        # Each owner holds a `theirs` and only cplieger's is a fork: escarcelle's
        # sync reads its own row alone.
        fixture = {
            'listing': {
                'total_count': 2,
                'repositories': [
                    owner_fixture.repo_row('cplieger', 'theirs', fork=True),
                    owner_fixture.repo_row('escarcelle', 'theirs'),
                ],
            },
            'diff': {'escarcelle/theirs@default': ['.editorconfig']},
        }
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            self.manifest('escarcelle/theirs'),
            fixture,
            context={'GITHUB_REPOSITORY_OWNER': 'escarcelle', 'GITHUB_REPOSITORY': 'escarcelle/ci'},
        )
        self.assertEqual(got['rc'], 0, got['stdout'] + got['stderr'])
        clones = [c[1][-2] for c in got['git'] if 'clone' in c[1]]
        self.assertEqual(clones, ['https://github.com/escarcelle/theirs.git'])
        commits = [c[1] for c in got['git'] if 'commit' in c[1]]
        self.assertEqual(len(commits), 1)
        self.assertIn('chore(sync): synced file(s) with escarcelle/ci', commits[0])
        posts = [
            c for c in api_calls(got['gh']) if c[:2] == ('POST', 'repos/escarcelle/theirs/pulls')
        ]
        self.assertEqual(len(posts), 1)
        body = posts[0][2]
        self.assertEqual(body['title'], 'chore(sync): synced file(s) with escarcelle/ci')
        self.assertTrue(
            body['body'].startswith(
                'Synced from [escarcelle/ci](https://github.com/escarcelle/ci) by '
            ),
            body['body'],
        )
        self.assertIn('change the canonical copy in escarcelle/ci instead', body['body'])
        self.assertEqual([c[1] for c in api_calls(got['gh']) if 'cplieger' in c[1]], [])

    def test_a_target_outside_the_owner_is_refused_before_any_call(self):
        for target in ('escarcelle/theirs', 'evil/x', 'theirs', 'cplieger/a/b', 'cplieger/'):
            for mode in ((), ('--arm-open-prs',), ('--allow-forks',)):
                with self.subTest(target=target, mode=mode):
                    got = run_sync(
                        SCRIPTS / 'sync-files.py',
                        self.manifest('cplieger/a', target),
                        {'repos': ['a']},
                        *mode,
                    )
                    self.assertNotEqual(got['rc'], 0)
                    self.assertIn(
                        f'::error::sync-files: {got["manifest"]}: {target!r} is not <owner>/<name> '
                        'under cplieger, the owner this ci serves',
                        got['stderr'],
                    )
                    self.assertEqual((got['git'], got['gh']), ([], []))

    def test_a_listing_row_that_cannot_be_attributed_refuses_to_sync(self):
        row = {k: v for k, v in owner_fixture.repo_row('cplieger', 'a').items() if k != 'owner'}
        fixture = {**MAIN_FIXTURE, 'listing': {'total_count': 1, 'repositories': [row]}}
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, fixture)
        self.assertEqual(got['rc'], 1)
        self.assertIn('forks cannot be excluded — refusing to sync', got['stderr'])
        self.assertIn('a repository row names no owner login or full name', got['stderr'])
        self.assertEqual(got['git'], [])

    def test_a_third_owner_or_none_is_refused_before_any_call(self):
        for context, words in (
            ({'GITHUB_REPOSITORY_OWNER': 'evil'}, "names 'evil'"),
            ({}, 'is not set'),
        ):
            with self.subTest(context):
                got = run_sync(
                    SCRIPTS / 'sync-files.py', MAIN_MANIFEST, MAIN_FIXTURE, context=context
                )
                self.assertNotEqual(got['rc'], 0)
                self.assertIn('sync-files.py: GITHUB_REPOSITORY_OWNER', got['stderr'])
                self.assertIn(words, got['stderr'])
                self.assertEqual((got['git'], got['gh']), ([], []))


class TwoBranch(unittest.TestCase):
    def setUp(self):
        self.got = run_sync(SCRIPTS / 'sync-files.py', TWO_BRANCH_MANIFEST, TWO_BRANCH_FIXTURE)
        self.assertEqual(self.got['rc'], 0, self.got['stdout'] + self.got['stderr'])

    def git_calls(self, verb):
        return [c[1] for c in self.got['git'] if verb in c[1]]

    def test_each_base_is_cloned_and_branched_on_its_own(self):
        clones = [c for c in self.git_calls('clone') if 'cplieger/edge' in c[-2]]
        self.assertEqual([c[c.index('--branch') + 1] for c in clones], ['dev', 'main'])
        self.assertEqual(
            [c[-1] for c in self.git_calls('checkout')],
            ['repo-sync/ci/default', 'repo-sync/ci/dev', 'repo-sync/ci/main', 'repo-sync/ci/dev'],
        )
        self.assertEqual(
            [c[-1] for c in self.git_calls('push')],
            [
                'HEAD:refs/heads/repo-sync/ci/default',
                'HEAD:refs/heads/repo-sync/ci/dev',
                'HEAD:refs/heads/repo-sync/ci/main',
            ],
        )
        self.assertFalse(
            [c for c in self.got['git'] if 'rev-parse' in c[1] and 'edge' in c[0]],
            'a base target names its base; it reads no default branch',
        )

    def test_every_pr_call_for_a_base_target_carries_its_base(self):
        edge = api_calls(self.got['gh'], 'edge')
        self.assertEqual(
            [c[:2] for c in edge],
            [
                lookup('edge', 'dev')[:2],
                ('POST', 'repos/cplieger/edge/pulls'),
                ('GET', 'repos/cplieger/edge/labels/dependencies'),
                ('POST', 'repos/cplieger/edge/issues/99/labels'),
                lookup('edge', 'main')[:2],
                ('POST', 'repos/cplieger/edge/pulls'),
                ('GET', 'repos/cplieger/edge/labels/dependencies'),
                ('POST', 'repos/cplieger/edge/issues/99/labels'),
            ],
        )
        self.assertEqual(
            (edge[0][2], edge[1][2]['head'], edge[1][2]['base']), (None, 'repo-sync/ci/dev', 'dev')
        )
        self.assertEqual((edge[5][2]['head'], edge[5][2]['base']), ('repo-sync/ci/main', 'main'))

    def test_a_red_base_targets_pull_request_is_pushed_again_only_onto_a_moved_base(self):
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-edge-12']}
        red = checks((15368, 'completed', 'failure'), sha='sha-edge-12')
        for into, (base_sha, pushed) in itertools.product(
            ('dev', 'main'), (('base-sha', False), ('older-base', True))
        ):
            with self.subTest(into, listed=base_sha):
                branch = f'repo-sync/ci/{into}'
                row = listed('edge', 12, branch, into, base_sha=base_sha)
                got = run_sync(
                    SCRIPTS / 'sync-files.py',
                    {'group': [group(['edge'], ['.editorconfig'], base=into)]},
                    {
                        'repos': ['edge'],
                        'diff': {f'cplieger/edge@{into}': ['.editorconfig']},
                        'pulls': {'cplieger/edge': [row]},
                        'merges': {f'cplieger/edge@{into}': merge},
                        'api': red,
                    },
                )
                self.assertEqual(got['rc'], 0, got['stderr'])
                pushes = [c[1] for c in got['git'] if c[1][0] == 'push']
                push = ['push', '--quiet', '--force', 'origin', f'HEAD:refs/heads/{branch}']
                self.assertEqual(pushes, [push] if pushed else [], got['stdout'])

    def test_a_clean_base_target_closes_its_leftover_dev_pull_request(self):
        self.assertEqual(
            [c[:2] for c in api_calls(self.got['gh'], 'rim')],
            [
                lookup('rim', 'dev')[:2],
                ('POST', 'repos/cplieger/rim/issues/4/comments'),
                ('PATCH', 'repos/cplieger/rim/pulls/4'),
                ('DELETE', 'repos/cplieger/rim/git/refs/heads/repo-sync/ci/dev'),
            ],
        )

    def test_a_fork_pull_request_with_the_sync_head_is_neither_reused_nor_closed(self):
        fixture = {
            **TWO_BRANCH_FIXTURE,
            'pulls': {
                'cplieger/edge': [
                    listed('edge', 21, 'repo-sync/ci/dev', 'dev', 'someone/edge'),
                    listed('edge', 23, 'repo-sync/ci/main', 'main', 'someone/edge'),
                ],
                'cplieger/rim': [listed('rim', 22, 'repo-sync/ci/dev', 'dev', 'someone/rim')],
            },
        }
        got = run_sync(SCRIPTS / 'sync-files.py', TWO_BRANCH_MANIFEST, fixture)
        self.assertEqual(got['rc'], 0, got['stdout'] + got['stderr'])
        edge = [c[:2] for c in api_calls(got['gh'], 'edge') if '/labels' not in c[1]]
        self.assertEqual(
            edge,
            [
                lookup('edge', 'dev')[:2],
                ('POST', 'repos/cplieger/edge/pulls'),
                lookup('edge', 'main')[:2],
                ('POST', 'repos/cplieger/edge/pulls'),
            ],
        )
        self.assertEqual([c[:2] for c in api_calls(got['gh'], 'rim')], [lookup('rim', 'dev')[:2]])

    def test_the_summary_counts_targets(self):
        self.assertIn('::group::cplieger/edge (base: dev)', self.got['stdout'])
        self.assertIn('::group::cplieger/edge (base: main)', self.got['stdout'])
        self.assertIn('\n- 4 target(s): 3 synced · 1 already in sync', self.got['stdout'])

    def test_the_main_head_is_the_one_the_intake_accepts(self):
        import release_channels

        self.assertEqual(load_sync().branch_for('main'), release_channels.MAIN_SYNC_HEAD)
        self.assertEqual(release_channels.main_intake_kind(load_sync().branch_for('main')), 'sync')

    def test_an_unknown_base_writes_nothing(self):
        manifest = {'group': [group(['edge'], FILES, base='feature')]}
        got = run_sync(SCRIPTS / 'sync-files.py', manifest, TWO_BRANCH_FIXTURE)
        self.assertEqual(got['rc'], 1)
        self.assertIn("unknown base 'feature'", got['stderr'])
        self.assertIn("want one of ['dev', 'main']", got['stderr'])
        self.assertEqual((got['git'], got['gh']), ([], []))

    def test_only_keeps_both_bases_of_a_repo(self):
        got = run_sync(
            SCRIPTS / 'sync-files.py',
            TWO_BRANCH_MANIFEST,
            TWO_BRANCH_FIXTURE,
            '--only',
            'edge',
            '--dry-run',
        )
        self.assertEqual(len([c for c in got['git'] if 'clone' in c[1]]), 2)
        self.assertIn('2 target(s)', got['stdout'])

    def test_a_run_without_main_leaves_out_the_stable_branches_alone(self):
        context = {'GITHUB_REPOSITORY_OWNER': 'cplieger', 'GITHUB_REPOSITORY': 'cplieger/ci'}
        for value, bases in (
            ('true', ['default', 'dev', 'dev']),
            ('false', ['default', 'dev', 'main', 'dev']),
            ('', ['default', 'dev', 'main', 'dev']),
        ):
            with self.subTest(value=value):
                got = run_sync(
                    SCRIPTS / 'sync-files.py',
                    TWO_BRANCH_MANIFEST,
                    TWO_BRANCH_FIXTURE,
                    '--dry-run',
                    context={**context, 'SYNC_WITHOUT_MAIN': value},
                )
                self.assertEqual(got['rc'], 0, got['stderr'])
                checkouts = [c[1][-1] for c in got['git'] if 'checkout' in c[1]]
                self.assertEqual(checkouts, [f'repo-sync/ci/{b}' for b in bases])

    def test_sync_only_in_the_environment_limits_the_run_as_only_does(self):
        context = {
            'GITHUB_REPOSITORY_OWNER': 'cplieger',
            'GITHUB_REPOSITORY': 'cplieger/ci',
        }
        for only, rc, clones in (('edge', 0, 2), ('', 0, 4), ('edge,edgy', 1, 0), (' , ', 1, 0)):
            with self.subTest(only=only):
                got = run_sync(
                    SCRIPTS / 'sync-files.py',
                    TWO_BRANCH_MANIFEST,
                    TWO_BRANCH_FIXTURE,
                    '--dry-run',
                    context={**context, 'SYNC_ONLY': only},
                )
                self.assertEqual(got['rc'], rc, got['stderr'])
                self.assertEqual(len([c for c in got['git'] if 'clone' in c[1]]), clones)
                if rc:
                    self.assertIn('--only names no target: ', got['stderr'])
                    self.assertNotIn("'edge'", got['stderr'])


class Mapping(unittest.TestCase):
    def setUp(self):
        self.sync = load_sync()

    def load(self, manifest):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / 'sync.yml'
            path.write_text(yaml.safe_dump(manifest, sort_keys=False))
            return self.sync.load_mapping(path)

    def test_a_duplicate_dest_keeps_the_last_group_of_its_target(self):
        mapping = self.load(
            {
                'group': [
                    group(
                        ['edge'],
                        [{'source': 'configs/cliff-stable.toml', 'dest': 'cliff.toml'}],
                        'dev',
                    ),
                    group(
                        ['edge'],
                        [{'source': 'configs/cliff-alpha.toml', 'dest': 'cliff.toml'}],
                        'dev',
                    ),
                    group(
                        ['edge'], [{'source': 'configs/cliff-stable.toml', 'dest': 'cliff.toml'}]
                    ),
                ]
            }
        )
        self.assertEqual(
            mapping['cplieger/edge', 'dev'], {'cliff.toml': 'configs/cliff-alpha.toml'}
        )
        self.assertEqual(
            mapping['cplieger/edge', None], {'cliff.toml': 'configs/cliff-stable.toml'}
        )

    def test_dev_and_main_are_the_sync_bases(self):
        mapping = self.load(
            {'group': [group(['edge'], ['.editorconfig'], base) for base in ('dev', 'main')]}
        )
        self.assertEqual(
            mapping,
            {
                (('cplieger/edge', base)): {'.editorconfig': '.editorconfig'}
                for base in ('dev', 'main')
            },
        )
        self.assertEqual(self.sync.BASES, frozenset({'dev', 'main'}))


class SweepLookups(unittest.TestCase):
    def test_every_open_sync_pull_request_through_the_engines_matching(self):
        fixture = {
            'repos': [],
            'pulls': {
                'cplieger/a': [
                    listed('a', 8, 'repo-sync/ci/default'),
                    listed('a', 6, 'repo-sync/ci/default', head_repo='someone/a'),
                    listed('a', 5, 'renovate/x'),
                ],
                'cplieger/edge': [
                    listed('edge', 12, 'repo-sync/ci/main', 'main'),
                    listed('edge', 11, 'repo-sync/ci/dev', 'dev'),
                    listed('edge', 10, 'repo-sync/ci/dev', 'dev', 'someone/edge'),
                    listed('edge', 3, 'repo-sync/ci/default', 'dev'),
                ],
            },
            'api': pulls({11: 'dev', 12: 'main'}),
        }
        proc, calls = run_sweep(TWO_BRANCH_MANIFEST, fixture)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(
            [line for line in proc.stdout.splitlines() if line.startswith('- Enabling')],
            [
                '- Enabling auto-merge on cplieger/a#8',
                '- Enabling auto-merge on cplieger/edge#11',
                '- Enabling auto-merge on cplieger/edge#12',
            ],
        )
        self.assertEqual(
            [api_call(c) for c in calls if '/pulls?' in c[-1]],
            [lookup('a'), lookup('edge', 'dev'), lookup('edge', 'main'), lookup('rim', 'dev')],
        )

    def test_a_failed_lookup_is_a_warning_and_skips_only_that_target(self):
        fixture = {
            'repos': [],
            'pulls': {'cplieger/edge': [listed('edge', 11, 'repo-sync/ci/dev', 'dev')]},
            'api': pulls({11: 'dev'}),
            'fail': {'GET repos/cplieger/a/pulls': 403},
        }
        proc, _calls = run_sweep(TWO_BRANCH_MANIFEST, fixture)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('::warning::cplieger/a: the open sync PR lookup failed: GET ', proc.stdout)
        enabling = [line for line in proc.stdout.splitlines() if line.startswith('- Enabling')]
        self.assertEqual(enabling, ['- Enabling auto-merge on cplieger/edge#11'])


class Concurrent(unittest.TestCase):
    """Several workers: the same output, calls, and exit as one."""

    def both(self, manifest, fixture):
        serial = run_sync(SCRIPTS / 'sync-files.py', manifest, fixture)
        parallel = run_sync(SCRIPTS / 'sync-files.py', manifest, fixture, '--workers', '4')
        return serial, parallel

    def assert_same(self, serial, parallel):
        self.assertEqual(parallel['rc'], serial['rc'])
        self.assertEqual(parallel['stdout'], serial['stdout'])
        for log in ('git', 'gh'):
            key = json.dumps
            self.assertEqual(sorted(parallel[log], key=key), sorted(serial[log], key=key), log)

    def test_the_output_is_in_manifest_order_and_the_calls_are_the_serial_ones(self):
        serial, parallel = self.both(TWO_BRANCH_MANIFEST, TWO_BRANCH_FIXTURE)
        self.assertEqual(serial['rc'], 0, serial['stdout'] + serial['stderr'])
        self.assert_same(serial, parallel)

    def test_a_kept_target_counts_the_same_on_one_worker_and_on_four(self):
        merge = {'tree': 'staged-tree', 'parents': ['base-sha', 'sha-edge-21']}
        pulls = {
            **TWO_BRANCH_FIXTURE['pulls'],
            'cplieger/edge': [
                *TWO_BRANCH_FIXTURE['pulls']['cplieger/edge'],
                listed('edge', 21, 'repo-sync/ci/main', 'main'),
            ],
        }
        fixture = {
            **TWO_BRANCH_FIXTURE,
            'pulls': pulls,
            'merges': {'cplieger/edge@main': merge},
            'api': checks((15368, 'completed', 'success'), sha='sha-edge-21'),
        }
        serial, parallel = self.both(TWO_BRANCH_MANIFEST, fixture)
        self.assertEqual(serial['rc'], 0, serial['stdout'] + serial['stderr'])
        self.assertIn('· 1 open PRs kept ·', parallel['stdout'])
        self.assert_same(serial, parallel)

    def test_a_failed_target_fails_the_run_and_spares_the_others(self):
        fixture = {**MAIN_FIXTURE, 'fail': {'GET repos/cplieger/a/pulls': 403}}
        serial, parallel = self.both(MAIN_MANIFEST, fixture)
        self.assertEqual(parallel['rc'], 1)
        self.assertIn('1 failed (cplieger/a)', parallel['stdout'])
        self.assertIn('  PR already open; force-push refreshed it', parallel['stdout'])
        self.assert_same(serial, parallel)

    def test_workers_outside_one_to_the_bound_are_refused_before_any_call(self):
        for workers in ('0', '17'):
            got = run_sync(
                SCRIPTS / 'sync-files.py', MAIN_MANIFEST, MAIN_FIXTURE, '--workers', workers
            )
            self.assertEqual(got['rc'], 2, workers)
            self.assertIn('--workers must be 1 to 16', got['stderr'])
            self.assertEqual((got['git'], got['gh']), ([], []))

    def test_every_client_holds_on_the_shared_pacers_rate_limit_pause(self):
        sync = load_sync()
        self.assertEqual(sync.REST.pause, sync.PACER.pause)
        import release_maintenance

        with unittest.mock.patch.object(release_maintenance, 'Api') as api:
            self.assertEqual(sync.arm_open_prs({}, 1), 0)
        self.assertEqual(api.call_args.kwargs, {'run': sync.RUN, 'pause': sync.PACER.pause})

    def test_the_bound_itself_is_accepted(self):
        got = run_sync(SCRIPTS / 'sync-files.py', MAIN_MANIFEST, MAIN_FIXTURE, '--workers', '16')
        self.assertEqual(got['rc'], 0, got['stderr'])

    def test_every_gh_call_is_admitted_by_the_pacer_a_write_as_a_write(self):
        sync, answered = load_with_stub_gh(load_sync)
        with unittest.mock.patch.object(sync.PACER, 'wait') as wait:
            sync.REST.get('repos/cplieger/a')
            sync.REST.send('POST', 'repos/cplieger/a/pulls', {})
            sync.RUN(['pr', 'merge', '--auto', '7'])
        self.assertEqual([c.args for c in wait.call_args_list], [(False,), (True,), (True,)])
        self.assertEqual(len(answered), 3)

    def test_writes_are_spaced_only_when_more_than_one_worker_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = pathlib.Path(tmp) / 'sync.yml'
            manifest.write_text(yaml.safe_dump(MAIN_MANIFEST, sort_keys=False))
            for workers, gap in (('1', 0.0), ('2', 1.0), ('16', 1.0)):
                with self.subTest(workers=workers):
                    sync = load_sync()
                    argv = ['sync-files.py', '--manifest', str(manifest), '--only', 'none']
                    argv += ['--allow-forks', '--workers', workers]
                    with (
                        unittest.mock.patch.object(sys, 'argv', argv),
                        self.assertRaises(SystemExit) as stop,
                    ):
                        sync.main()
                    self.assertIn("names no target: 'none'", stop.exception.code)
                    self.assertEqual(sync.PACER.gap, gap)


class Overlap:
    """`same_repo` lists each repo entered while one of its calls was running;
    `cross_repo` is False when two repos' `dev` calls never ran together."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = collections.Counter()
        self.entered = collections.defaultdict(threading.Event)
        self.same_repo = []
        self.met = threading.Barrier(2, timeout=5)
        self.cross_repo = True

    def call(self, repo, base):
        with self.lock:
            if self.active[repo]:
                self.same_repo.append(repo)
            self.active[repo] += 1
            mine = self.entered[repo, base]
            sibling = self.entered[repo, None if base == 'dev' else 'dev']
        mine.set()
        try:
            if base == 'dev':
                try:
                    self.met.wait()
                except threading.BrokenBarrierError:
                    self.cross_repo = False
            # A bounded window for a sibling on another worker to enter; a sibling run
            # in turn starts only after this call returns.
            sibling.wait(timeout=0.5)
        finally:
            with self.lock:
                self.active[repo] -= 1


# A hand-passed manifest can give one repo two targets, which is what by_repo guards:
# classify-repos.py gives a repo either the default target or the dev one.
TWO_REPOS_MANIFEST = {
    'group': [
        group(['alpha', 'beta'], FILES),
        group(['alpha', 'beta'], FILES, base='dev'),
    ]
}
TWO_REPOS_PRS = {
    ('cplieger/alpha', None): 1,
    ('cplieger/alpha', 'dev'): 2,
    ('cplieger/beta', None): 3,
    ('cplieger/beta', 'dev'): 4,
}


class OneRepoAtATime(unittest.TestCase):
    def run_main(self, sync, *flags, code=0):
        with tempfile.TemporaryDirectory() as tmp:
            manifest = pathlib.Path(tmp) / 'sync.yml'
            manifest.write_text(yaml.safe_dump(TWO_REPOS_MANIFEST, sort_keys=False))
            argv = ['sync-files.py', '--manifest', str(manifest), '--allow-forks']
            out = io.StringIO()
            with (
                unittest.mock.patch.object(sys, 'argv', [*argv, '--workers', '4', *flags]),
                contextlib.redirect_stdout(out),
            ):
                try:
                    sync.main()
                    exited = 0
                except SystemExit as stop:
                    exited = stop.code
            self.assertEqual(exited, code, out.getvalue())
            return out.getvalue()

    def sweep(self, sync, arm, code=0, hours_open=1):
        import release_maintenance

        def open_pulls(repo, base):
            return [{'number': TWO_REPOS_PRS[repo, base], 'created_at': opened(hours_open)}]

        with (
            unittest.mock.patch.object(sync, 'open_pulls', open_pulls),
            unittest.mock.patch.object(sync, 'arm', arm),
            unittest.mock.patch.object(sync, 'fresh', lambda _repo, _number: {'state': 'open'}),
            unittest.mock.patch.object(release_maintenance, 'Api'),
        ):
            return self.run_main(sync, '--arm-open-prs', code=code)

    def test_a_repos_targets_sync_in_turn_while_other_repos_sync_alongside(self):
        sync, seen = load_sync(), Overlap()

        def sync_repo(repo, base, _dest_map, _source_root, _dry_run):
            seen.call(repo, base)
            return 'clean'

        with unittest.mock.patch.object(sync, 'sync_repo', sync_repo):
            out = self.run_main(sync)
        self.assertEqual(seen.same_repo, [])
        self.assertTrue(seen.cross_repo, 'alpha and beta never synced at the same time')
        self.assertEqual(
            [line for line in out.splitlines() if line.startswith('::group::')],
            [
                '::group::cplieger/alpha',
                '::group::cplieger/alpha (base: dev)',
                '::group::cplieger/beta',
                '::group::cplieger/beta (base: dev)',
            ],
        )
        self.assertIn('4 target(s): 0 synced · 4 already in sync', out)

    def test_a_repos_sync_pull_requests_are_armed_in_turn_while_other_repos_alongside(self):
        sync, seen = load_sync(), Overlap()

        def arm(pr, _merge_checked):
            repo, base, number, _created = pr
            print(f'armed {repo}#{number}')
            seen.call(repo, base)

        out = self.sweep(sync, arm)
        self.assertEqual(seen.same_repo, [])
        self.assertTrue(seen.cross_repo, 'alpha and beta were never armed at the same time')
        armed = (('alpha', 1), ('alpha', 2), ('beta', 3), ('beta', 4))
        self.assertEqual(out.splitlines(), [f'armed cplieger/{r}#{n}' for r, n in armed])

    def test_a_failed_target_spares_its_sibling_and_fails_the_run(self):
        sync, synced = load_sync(), []

        def sync_repo(repo, base, _dest_map, _source_root, _dry_run):
            synced.append((repo, base))
            if (repo, base) == ('cplieger/alpha', 'dev'):
                raise subprocess.CalledProcessError(1, 'git', stderr='! [remote rejected]')
            return 'clean'

        with unittest.mock.patch.object(sync, 'sync_repo', sync_repo):
            out = self.run_main(sync, code=1)
        self.assertEqual(
            sorted(synced, key=lambda t: (t[0], t[1] or '')),
            [(f'cplieger/{r}', b) for r in ('alpha', 'beta') for b in (None, 'dev')],
        )
        self.assertIn(
            '::warning::cplieger/alpha (base: dev): sync failed — ! [remote rejected]', out
        )
        self.assertIn(
            '4 target(s): 0 synced · 3 already in sync · 0 open PRs kept · '
            '0 with pending diffs (dry-run) · '
            '1 failed (cplieger/alpha (base: dev))',
            out,
        )

    def test_a_pull_request_open_past_the_stale_window_fails_the_sweep_and_spares_the_rest(self):
        sync, armed = load_sync(), []

        def arm(pr, _merge_checked):
            armed.append(pr[:3])

        out = self.sweep(sync, arm, code=1, hours_open=72)
        self.assertEqual(
            sorted(armed, key=str),
            sorted(((repo, base, n) for (repo, base), n in TWO_REPOS_PRS.items()), key=str),
        )
        self.assertIn('::error::sync pull request(s) stuck past 48h', out)
        for repo, number in (('alpha', 1), ('alpha', 2), ('beta', 3), ('beta', 4)):
            self.assertIn(f'cplieger/{repo}#{number} (72h, not armed)', out)


class Carries(unittest.TestCase):
    """carries() against real git: a bare origin holding the base, the sync head and the
    test merge GitHub keeps at refs/pull/9/merge, and a depth-1 clone of the base whose
    index holds this run's files."""

    def plumb(self, *args, stdin=None):
        env = {
            **os.environ,
            'GIT_INDEX_FILE': str(self.tmp / 'index'),
            'GIT_AUTHOR_NAME': 't',
            'GIT_AUTHOR_EMAIL': 't@example.com',
            'GIT_COMMITTER_NAME': 't',
            'GIT_COMMITTER_EMAIL': 't@example.com',
        }
        return subprocess.run(
            ['git', *args],
            cwd=self.origin,
            env=env,
            input=stdin,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def commit(self, parent, files):
        """A commit over `parent` (a root when None) with `files` written on its tree."""
        (self.tmp / 'index').unlink(missing_ok=True)
        if parent:
            self.plumb('read-tree', parent)
        for name, text in files.items():
            blob = self.plumb('hash-object', '-w', '--stdin', stdin=text)
            self.plumb('update-index', '--add', '--cacheinfo', f'100644,{blob},{name}')
        tree = self.plumb('write-tree')
        return self.plumb('commit-tree', tree, *(['-p', parent] if parent else []), '-m', 'c')

    def merge(self, base, head):
        """GitHub's test merge of `head` onto `base`, kept at refs/pull/9/merge."""
        tree = self.plumb('merge-tree', '--write-tree', base, head).splitlines()[0]
        self.plumb(
            'update-ref',
            'refs/pull/9/merge',
            self.plumb('commit-tree', tree, '-p', base, '-p', head, '-m', 'm'),
        )

    def carries(self, head, staged, after_clone=None):
        clone = self.tmp / f'clone-{len(list(self.tmp.glob("clone-*")))}'
        subprocess.run(
            [
                'git',
                'clone',
                '--quiet',
                '--depth',
                '1',
                '--branch',
                'main',
                self.origin.as_uri(),
                str(clone),
            ],
            capture_output=True,
            check=True,
        )
        for name, text in staged.items():
            (clone / name).parent.mkdir(parents=True, exist_ok=True)
            (clone / name).write_text(text)
        subprocess.run(['git', 'add', '--', *staged], cwd=clone, capture_output=True, check=True)
        if after_clone:
            after_clone()
        return self.sync.carries(clone, 9, head, 'main')

    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.sync, self.origin = load_sync(), self.tmp / 'origin.git'
        subprocess.run(
            ['git', 'init', '--quiet', '--bare', str(self.origin)], capture_output=True, check=True
        )
        self.base = self.commit(None, {'README.md': 'r\n', '.editorconfig': 'old\n'})
        self.plumb('update-ref', 'refs/heads/main', self.base)
        self.head = self.commit(self.base, {'.editorconfig': 'new\n'})
        self.files = {'.editorconfig': 'new\n'}

    def test_a_test_merge_that_gives_this_runs_tree_answers_the_live_tip(self):
        self.merge(self.base, self.head)
        self.assertEqual(self.carries(self.head, self.files), self.base)

    def test_a_fresh_test_merge_on_a_moved_base_answers_the_moved_tip(self):
        moved = self.commit(self.base, {'main.go': 'package main\n'})
        self.plumb('update-ref', 'refs/heads/main', moved)
        self.merge(moved, self.head)
        self.assertEqual(self.carries(self.head, self.files), moved)

    def test_a_test_merge_of_an_older_base_is_pushed_again(self):
        # The newer base has the same tree, so only the parent check can tell.
        self.merge(self.base, self.head)
        self.plumb('update-ref', 'refs/heads/main', self.commit(self.base, {}))
        self.assertIsNone(self.carries(self.head, self.files))

    def test_a_base_that_moves_after_the_clone_is_pushed_again(self):
        def move():
            moved = self.commit(self.base, {})
            self.plumb('update-ref', 'refs/heads/main', moved)
            self.merge(moved, self.head)

        self.merge(self.base, self.head)
        self.assertIsNone(self.carries(self.head, self.files, after_clone=move))

    def test_a_test_merge_github_has_not_remade_since_the_base_moved_is_pushed_again(self):
        # The old test merge still matches the clone's base, head and tree: only the live tip
        # of the destination shows the base moved after the clone.
        def move():
            moved = self.commit(self.base, {'main.go': 'package main\n'})
            self.plumb('update-ref', 'refs/heads/main', moved)

        self.merge(self.base, self.head)
        self.assertIsNone(self.carries(self.head, self.files, after_clone=move))

    def test_a_head_with_a_file_this_run_no_longer_writes_is_pushed_again(self):
        head = self.commit(
            self.base, {'.editorconfig': 'new\n', '.github/workflows/perf-trend.yaml': 'on: push\n'}
        )
        self.merge(self.base, head)
        self.assertIsNone(self.carries(head, self.files))

    def test_a_head_missing_a_file_this_run_writes_is_pushed_again(self):
        self.merge(self.base, self.head)
        self.assertIsNone(self.carries(self.head, {**self.files, '.prettierrc.json': '{}\n'}))

    def test_no_test_merge_or_one_of_another_head_is_pushed_again(self):
        self.assertIsNone(self.carries(self.head, self.files))
        self.merge(self.base, self.head)
        self.assertIsNone(
            self.carries(self.commit(self.base, {'.editorconfig': 'new\n', 'x': 'y\n'}), self.files)
        )


class Stale(unittest.TestCase):
    """graded() grades the listing read before the arms, so it re-reads each candidate,
    and splits it by who can act on it: this engine, or the repository whose own check is
    red or still running."""

    def graded(self, prs, rows=None, error=None, state='green'):
        """((stuck, waiting), the paths it re-read) over `prs`, each pull-request read
        answered from `rows` or failed with `error`, with `state` as the required check's
        state at the head."""
        sync, read = load_sync(), []

        def get(path):
            read.append(path)
            if error:
                raise error
            return rows[path]

        with unittest.mock.patch.object(sync.REST, 'get', get):
            got = sync.graded(
                prs, dt.datetime.now(dt.UTC), lambda _repo, _sha, _branch: state, 'ci / validate'
            )
        return got, read

    def test_a_pull_request_this_sweep_merged_is_not_reported(self):
        prs = [('cplieger/a', 'dev', 7, opened(72)), ('cplieger/b', 'dev', 8, opened(72))]
        rows = {
            'repos/cplieger/a/pulls/7': {'state': 'closed', 'merged_at': '2026-12-06T05:44:00Z'},
            'repos/cplieger/b/pulls/8': {'state': 'open'},
        }
        (stuck, waiting), read = self.graded(prs, rows)
        self.assertEqual((stuck, waiting), (['cplieger/b#8 (72h, not armed)'], []))
        self.assertEqual(read, list(rows))

    def test_a_pull_request_inside_the_window_is_neither_read_nor_reported(self):
        got, read = self.graded([('cplieger/a', 'dev', 7, opened(47))])
        self.assertEqual((got, read), (([], []), []))

    def test_a_candidate_whose_reread_fails_is_the_engines_to_look_at(self):
        import ghrest

        prs = [('cplieger/a', 'dev', 7, opened(72))]
        (stuck, waiting), _ = self.graded(prs, error=ghrest.ApiError(403, 'held'))
        self.assertEqual((stuck, waiting), (['cplieger/a#7 (72h, could not be read)'], []))

    def test_a_draft_names_what_no_run_can_arm(self):
        prs = [('cplieger/a', 'dev', 7, opened(72))]
        rows = {'repos/cplieger/a/pulls/7': {'state': 'open', 'draft': True}}
        (stuck, waiting), _ = self.graded(prs, rows)
        self.assertEqual(
            (stuck, waiting), (['cplieger/a#7 (72h, a draft, which no run can arm)'], [])
        )

    def test_one_armed_and_waiting_on_its_own_check_is_not_the_engines(self):
        prs = [('cplieger/a', 'dev', 7, opened(72))]
        rows = {
            'repos/cplieger/a/pulls/7': {
                'state': 'open',
                'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}},
                'head': {'sha': 'headsha'},
            }
        }
        for state, reason in (
            ('red', 'armed, waiting on its own red `ci / validate`'),
            ('pending', 'armed, and its own `ci / validate` is still running'),
        ):
            with self.subTest(state=state):
                (stuck, waiting), _ = self.graded(prs, rows, state=state)
                self.assertEqual((stuck, waiting), ([], [f'cplieger/a#7 (72h, {reason})']))

    def test_an_armed_pull_request_no_check_run_answers_is_the_engines(self):
        """A head with no `ci / validate` run at all waits on a check that will never
        arrive, and the workflow that would answer it is a file this engine syncs."""
        prs = [('cplieger/a', 'dev', 7, opened(72))]
        rows = {
            'repos/cplieger/a/pulls/7': {
                'state': 'open',
                'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}},
                'head': {'sha': 'headsha'},
            }
        }
        (stuck, waiting), _ = self.graded(prs, rows, state='absent')
        self.assertEqual(
            (stuck, waiting),
            (['cplieger/a#7 (72h, armed, and no `ci / validate` run exists at its head)'], []),
        )

    def test_a_check_row_missing_its_status_or_conclusion_is_read_without_raising(self):
        """A row with no status is a check still running; a finished one with no conclusion
        did not succeed."""
        sync = load_sync()
        for row, want in (({}, 'pending'), ({'status': 'completed'}, 'red')):
            with self.subTest(row=row):

                class Api:
                    @staticmethod
                    def pages(_path, key=None, stop=None, row=row):
                        return [{'app': {'id': 15368}, **row}]

                state = sync.validate_state(Api(), 'cplieger/a', 'h', 'repo-sync/ci/dev')
                self.assertEqual(state, want)

    def test_a_missing_check_reads_only_the_pull_requests_own_ci_runs(self):
        """A dispatched CI run, or one from another branch, at the same head is no run of the
        pull request's: only a pull-request run from the sync head makes a missing check
        'queued'."""
        sync = load_sync()
        runs = [
            {'status': 'queued', 'event': 'workflow_dispatch', 'head_branch': 'repo-sync/ci/dev'},
            {'status': 'queued', 'event': 'pull_request', 'head_branch': 'feature'},
        ]

        class Api:
            """No `ci / validate` run at the head; the workflow runs filtered as GitHub
            filters them by the query's event and branch."""

            @staticmethod
            def pages(_path, key=None, stop=None):
                return []

            @staticmethod
            def runs(path, stop=None):
                q = dict(urllib.parse.parse_qsl(path.partition('?')[2]))
                return [
                    r
                    for r in runs
                    if q.get('event', r['event']) == r['event']
                    and q.get('branch', r['head_branch']) == r['head_branch']
                ]

        state = sync.validate_state(Api(), 'cplieger/a', 'h', 'repo-sync/ci/dev')
        self.assertEqual(state, 'absent')
        runs.append(
            {'status': 'queued', 'event': 'pull_request', 'head_branch': 'repo-sync/ci/dev'}
        )
        state = sync.validate_state(Api(), 'cplieger/a', 'h', 'repo-sync/ci/dev')
        self.assertEqual(state, 'queued')

    def head_graded(self, pushed, commit_error=None):
        """graded() over one armed pull request open 72h whose head commit was made `pushed`
        hours ago, or whose commit read fails with `commit_error`; no check run exists."""
        sync = load_sync()
        rows = {
            'repos/cplieger/a/pulls/7': {
                'state': 'open',
                'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}},
                'head': {'sha': 'headsha'},
            },
            'repos/cplieger/a/commits/headsha': {'commit': {'committer': {'date': opened(pushed)}}},
        }

        read = []

        def get(path):
            read.append(path)
            if commit_error and '/commits/' in path:
                raise commit_error
            return rows[path]

        with unittest.mock.patch.object(sync.REST, 'get', get):
            got = sync.graded(
                [('cplieger/a', 'dev', 7, opened(72))],
                dt.datetime.now(dt.UTC),
                lambda _repo, _sha, _branch: 'absent',
                'ci / validate',
            )
        self.assertEqual(read, list(rows))
        return got

    def test_a_head_pushed_inside_the_window_is_not_graded_on_a_check_not_started(self):
        self.assertEqual(self.head_graded(pushed=1), ([], []))

    def test_a_head_past_the_window_is_graded_by_its_own_age(self):
        (stuck, waiting) = self.head_graded(pushed=50)
        self.assertEqual(
            (stuck, waiting),
            (['cplieger/a#7 (50h, armed, and no `ci / validate` run exists at its head)'], []),
        )

    def test_an_unreadable_head_commit_or_date_grades_the_pull_request_by_its_own_age(self):
        import ghrest

        want = (['cplieger/a#7 (72h, armed, and no `ci / validate` run exists at its head)'], [])
        self.assertEqual(
            self.head_graded(pushed=1, commit_error=ghrest.ApiError(404, 'gone')), want
        )
        for date in (None, 'yesterday', '2026-12-17T10:00:00'):
            with self.subTest(date=date):
                sync = load_sync()
                rows = {
                    'repos/cplieger/a/pulls/7': {
                        'state': 'open',
                        'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}},
                        'head': {'sha': 'h'},
                    },
                    'repos/cplieger/a/commits/h': {'commit': {'committer': {'date': date}}},
                }
                with unittest.mock.patch.object(sync.REST, 'get', rows.__getitem__):
                    got = sync.graded(
                        [('cplieger/a', 'dev', 7, opened(72))],
                        dt.datetime.now(dt.UTC),
                        lambda _repo, _sha, _branch: 'absent',
                        'ci / validate',
                    )
                self.assertEqual(got, want)

    def test_an_armed_pull_request_over_a_green_check_is_the_engines(self):
        prs = [('cplieger/a', 'dev', 7, opened(72))]
        rows = {
            'repos/cplieger/a/pulls/7': {
                'state': 'open',
                'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}},
                'head': {'sha': 'headsha'},
            }
        }
        for state, reason in (
            ('green', 'armed with `ci / validate` green, and GitHub has not merged it'),
            (None, 'armed, and its `ci / validate` could not be read'),
        ):
            with self.subTest(state=state):
                (stuck, waiting), _ = self.graded(prs, rows, state=state)
                self.assertEqual((stuck, waiting), ([f'cplieger/a#7 (72h, {reason})'], []))


class ArmDefault(unittest.TestCase):
    """A main-default arm in-process: only GitHub's refusal of --auto itself leads to the
    direct merge; a refusal that says nothing about the pull request leaves it open."""

    def arm(self, answer, now_merged=False):
        sync = load_sync()

        def run(_args, _stdin=None, _timeout=None):
            if isinstance(answer, BaseException):
                raise answer
            return answer

        out = io.StringIO()
        reread = {'merged_at': '2026-10-10T00:00:00Z' if now_merged is True else None}
        failed = now_merged if isinstance(now_merged, Exception) else None
        with (
            unittest.mock.patch.object(sync, 'RUN', run),
            unittest.mock.patch.object(sync.REST, 'send') as send,
            unittest.mock.patch.object(
                sync.REST, 'get', return_value=reread, side_effect=failed
            ) as get,
            contextlib.redirect_stdout(out),
        ):
            self.assertIsNone(sync.arm(('cplieger/a', None, 7, opened(1)), None))
        self.reads = [c.args for c in get.call_args_list]
        return [c.args[:2] for c in send.call_args_list], out.getvalue()

    def test_a_rate_limited_or_unstarted_arm_leaves_the_pull_request_open(self):
        import ghrest

        for name, answer in (
            ('rate limited', gh_failed(b'GraphQL: API rate limit exceeded for user ID 1.')),
            ('cooldown past the cap', ghrest.ApiError(None, 'held', rate_limited=True)),
            ('gh did not start', FileNotFoundError('gh')),
        ):
            with self.subTest(name):
                sent, out = self.arm(answer)
                self.assertEqual(sent, [])
                self.assertIn('WARN: failed to merge cplieger/a#7', out)

    def test_a_rate_limit_refusal_after_the_merge_reports_it_merged(self):
        sent, out = self.arm(gh_failed(b'API rate limit exceeded'), now_merged=True)
        self.assertEqual(sent, [])
        self.assertEqual(self.reads, [('repos/cplieger/a/pulls/7',)])
        self.assertEqual(out, '- Enabling auto-merge on cplieger/a#7\n- cplieger/a#7: merged\n')
        import ghrest

        sent, out = self.arm(gh_failed(b'API rate limit exceeded'), ghrest.ApiError(403, 'held'))
        self.assertEqual(sent, [])
        self.assertIn('WARN: failed to merge cplieger/a#7: auto-merge rate limited', out)

    def test_an_ordinary_refusal_still_falls_back_to_the_direct_merge(self):
        sent, out = self.arm(gh_failed(b'Pull request is in clean status'))
        self.assertEqual(
            sent,
            [
                ('PUT', 'repos/cplieger/a/pulls/7/merge'),
                ('DELETE', 'repos/cplieger/a/git/refs/heads/repo-sync/ci/default'),
            ],
        )
        self.assertIn('cplieger/a#7: merged', out)


def gh_failed(stderr):
    return subprocess.CompletedProcess(['gh'], 1, b'', stderr)


def load_with_stub_gh(load):
    """(module, answered calls) of `load()` with ghrest.run_process stubbed to a 200
    before the module captures it, so a call through its paced runner reaches no gh."""
    import ghrest

    answered = []

    def stub(args, stdin=None, timeout=None):
        answered.append(args)
        return subprocess.CompletedProcess(['gh'], 0, b'HTTP/2.0 200 OK\n\r\n{}', b'')

    with unittest.mock.patch.object(ghrest, 'run_process', stub):
        return load(), answered


def git(*args, cwd):
    """The real git, with no user or system config, for building a source repo."""
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': os.devnull, 'GIT_CONFIG_NOSYSTEM': '1'}
    ident = ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid']
    out = subprocess.run(['git', *ident, *args], cwd=cwd, env=env, check=True, capture_output=True)
    return out.stdout.decode().strip()


def pin(major, workflow='ci.yaml'):
    return f'jobs:\n  ci:\n    uses: cplieger/ci/.github/workflows/{workflow}@{"a" * 40} {major}\n'


SOURCE_FILES = [
    '.editorconfig',
    {'source': 'templates/ci.yml', 'dest': '.github/workflows/ci.yaml'},
    {'source': 'templates/release.yml', 'dest': '.github/workflows/release.yaml'},
    {'source': 'configs/tool.sh', 'dest': 'scripts/tool.sh'},
    {'source': 'configs/new.json', 'dest': 'renovate.json'},
]


class CheckoutSource(unittest.TestCase):
    def test_a_target_pinned_to_an_older_major_receives_the_checkout(self):
        src = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, src)
        (src / 'configs').mkdir()
        (src / 'templates').mkdir()
        (src / '.editorconfig').write_text('checkout\n')
        (src / 'configs' / 'tool.sh').write_text('#!/bin/sh\necho checkout\n')
        (src / 'configs' / 'tool.sh').chmod(0o755)
        (src / 'configs' / 'new.json').write_text('{}\n')
        for name in ('ci.yml', 'release.yml'):
            (src / 'templates' / name).write_text(pin('# v3', name.replace('.yml', '.yaml')))
        git('init', '-q', cwd=src)
        workflows = {'ci.yaml': pin('# v2'), 'release.yaml': pin('# v2', 'release.yaml')}
        fixture = {'repos': ['a'], 'workflows': {'cplieger/a': workflows}, 'diff': {}}
        manifest = {'group': [group(['a'], SOURCE_FILES)]}
        got = run_sync(SCRIPTS / 'sync-files.py', manifest, fixture, '--dry-run', source_dir=src)
        self.assertEqual(got['rc'], 0, got['stdout'] + got['stderr'])
        self.assertNotIn('source:', got['stdout'])
        added = {dest: (text, x) for name, dest, text, x in got['added'] if name == 'cplieger/a'}
        self.assertEqual(added['.editorconfig'], ('checkout\n', False))
        self.assertEqual(added['scripts/tool.sh'], ('#!/bin/sh\necho checkout\n', True))
        self.assertEqual(added['renovate.json'], ('{}\n', False))
        self.assertEqual(added['.github/workflows/release.yaml'][0], pin('# v3', 'release.yaml'))


class Manifest(unittest.TestCase):
    def test_a_missing_or_empty_manifest_is_refused_in_every_mode(self):
        cases = (('empty file', ''), ('null', None), ('no groups', {'group': []}), ('a list', [1]))
        for name, manifest in cases:
            for mode in ((), ('--arm-open-prs',)):
                with self.subTest(name, mode=mode):
                    got = run_sync(SCRIPTS / 'sync-files.py', manifest, {'repos': []}, *mode)
                    self.assertEqual(got['rc'], 1)
                    self.assertIn('lists no sync group', got['stderr'])
                    self.assertTrue(got['stderr'].startswith('::error::sync-files: '))
                    self.assertEqual((got['git'], got['gh']), ([], []))
        got = run_sync(SCRIPTS / 'sync-files.py', {'group': []}, {'repos': []}, '--manifest', 'x')
        self.assertEqual(got['rc'], 1)
        self.assertIn('::error::sync-files: cannot read the manifest x: ', got['stderr'])


def sweep_body():
    doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'sync.yaml').read_text())
    (step,) = [
        s for s in doc['jobs']['sync']['steps'] if s.get('name') == 'Enable auto-merge on sync PRs'
    ]
    return step['run']


def run_sweep(manifest, fixture, workers=1, extra=(), outputs=None):
    """(process, gh calls) of sync.yaml's sweep step, run as written plus --workers so
    one worker keeps the serial call order, and plus `extra`. `outputs` is the
    $GITHUB_OUTPUT file the step writes its `stuck` output to."""
    with tempfile.TemporaryDirectory() as name:
        tmp = pathlib.Path(name)
        env = install_stubs(tmp, fixture)
        if outputs:
            env['GITHUB_OUTPUT'] = str(outputs)
        (tmp / '.github').mkdir()
        text = manifest if isinstance(manifest, str) else yaml.safe_dump(manifest, sort_keys=False)
        (tmp / '.github' / 'sync.yml').write_text(text)
        (tmp / 'scripts').symlink_to(SCRIPTS)
        flags = ' '.join(['--workers', str(workers), *extra])
        proc = subprocess.run(
            ['bash', '-e', '-c', f'{sweep_body().rstrip()} {flags}'],
            capture_output=True,
            text=True,
            env=env,
            cwd=tmp,
            check=False,
        )
        return proc, read_log(tmp / 'gh.log')


def pulls(heads, armed=False):
    """`gh api` answers for each own sync pull request, {number: base}, at `headsha`;
    `armed` is the auto-merge GitHub records once the sweep's arm took."""
    return {
        f'repos/cplieger/edge/pulls/{n}': {
            'state': 'open',
            'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}} if armed else None,
            'base': {'ref': base},
            'head': {
                'sha': 'headsha',
                'ref': f'repo-sync/ci/{base}',
                'repo': {'full_name': 'cplieger/edge'},
            },
        }
        for n, base in heads.items()
    }


def checks(*runs, sha='headsha', repo='edge'):
    """The `gh api` answer for the required check's latest runs at `sha` in cplieger/`repo`,
    each run an (app id, status, conclusion)."""
    path = (
        f'repos/cplieger/{repo}/commits/{sha}/check-runs'
        '?check_name=ci%20%2F%20validate&filter=latest&per_page=100&page=1'
    )
    return {
        path: {
            'check_runs': [
                {'app': {'id': app}, 'status': status, 'conclusion': conclusion}
                for app, status, conclusion in runs
            ]
        }
    }


def merges(calls):
    """Every merge call: `gh pr merge`, and each REST merge with its body."""
    return [
        c if c[:2] == ['pr', 'merge'] else api_call(c)
        for c in calls
        if c[:2] == ['pr', 'merge'] or (c[:1] == ['api'] and api_call(c)[1].endswith('/merge'))
    ]


DIRECT = ('PUT', 'repos/cplieger/edge/pulls/12/merge', {'merge_method': 'squash', 'sha': 'headsha'})
FORK_LIST = ('GET', 'installation/repositories?per_page=100&page=1', None)


class Sweep(unittest.TestCase):
    def test_main_default_repos_get_the_unscoped_lookup_and_merge(self):
        manifest = {'group': [group(['a', 'b'], FILES), group(['a'], ['.gitattributes'])]}
        proc, calls = run_sweep(
            manifest,
            {'repos': [], 'pulls': {'cplieger/a': [listed('a', 7, 'repo-sync/ci/default')]}},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            [api_call(c) if c[0] == 'api' else c for c in calls],
            [
                FORK_LIST,
                lookup('a'),
                lookup('b'),
                [
                    'pr',
                    'merge',
                    '--auto',
                    '--squash',
                    '--delete-branch',
                    '--repo',
                    'cplieger/a',
                    '7',
                ],
            ],
        )

    def test_a_two_branch_repo_is_swept_on_each_base_head_scoped_to_that_base(self):
        fixture = {
            'repos': [],
            'pulls': {
                'cplieger/edge': [
                    listed('edge', 11, 'repo-sync/ci/dev', 'dev'),
                    listed('edge', 12, 'repo-sync/ci/main', 'main'),
                    listed('edge', 3, 'repo-sync/ci/default', 'dev'),
                ]
            },
            'api': pulls({11: 'dev', 12: 'main'}),
        }
        proc, calls = run_sweep(TWO_BRANCH_MANIFEST, fixture)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        edge = [c for c in calls if any('cplieger/edge' in a for a in c)]
        self.assertEqual(
            [api_call(c) for c in edge if '/pulls?' in c[-1]],
            [lookup('edge', 'dev'), lookup('edge', 'main')],
        )
        self.assertEqual([c[2] for c in edge if c[:2] == ['pr', 'merge']], ['11', '12'])

    def test_a_sync_pull_request_open_past_the_stale_window_fails_the_sweep(self):
        green = (15368, 'completed', 'success')
        for (number, base), (hours, code) in itertools.product(
            ((11, 'dev'), (12, 'main')), ((47, 0), (72, 1))
        ):
            with self.subTest(base=base, hours=hours):
                fixture = {
                    'repos': [],
                    'pulls': {
                        'cplieger/edge': [
                            listed('edge', number, f'repo-sync/ci/{base}', base, hours_open=hours)
                        ]
                    },
                    'api': pulls({number: base}, armed=True) | checks(green),
                }
                proc, _calls = run_sweep(TWO_BRANCH_MANIFEST, fixture)
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                self.assertIn(f'cplieger/edge#{number}: armed', proc.stdout)
                stuck = (
                    f'::error::sync pull request(s) stuck past 48h: cplieger/edge#{number} '
                    '(72h, armed with `ci / validate` green, and GitHub has not merged it)'
                )
                self.assertEqual(stuck in proc.stdout, code == 1, proc.stdout)

    def test_each_stuck_pull_request_reaches_the_tracker_issue_through_the_steps_output(self):
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        green = (15368, 'completed', 'success')
        stuck = (
            '- cplieger/edge#11 (72h, armed with `ci / validate` green, '
            'and GitHub has not merged it)'
        )
        for hours, want in ((1, []), (72, [stuck])):
            with self.subTest(hours=hours):
                fixture = {
                    'repos': [],
                    'pulls': {
                        'cplieger/edge': [
                            listed('edge', 11, 'repo-sync/ci/dev', 'dev', hours_open=hours)
                        ]
                    },
                    'api': pulls({11: 'dev'}, armed=True) | checks(green),
                }
                out = tmp / f'output-{hours}'
                out.write_text('')
                proc, _calls = run_sweep(TWO_BRANCH_MANIFEST, fixture, outputs=out)
                self.assertEqual(proc.returncode, 1 if want else 0, proc.stdout + proc.stderr)
                lines = out.read_text().splitlines()
                if not want:
                    self.assertEqual(lines, [])
                    continue
                self.assertTrue(lines[0].startswith('stuck<<ghadelimiter_'), lines)
                self.assertEqual(lines[1:], [*want, lines[0].removeprefix('stuck<<')])
        doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'sync.yaml').read_text())
        (sweep,) = [s for s in doc['jobs']['sync']['steps'] if s.get('id') == 'sweep']
        self.assertEqual(sweep['name'], 'Enable auto-merge on sync PRs')
        self.assertEqual(
            doc['jobs']['sync']['outputs'], {'stuck': '${{ steps.sweep.outputs.stuck }}'}
        )
        self.assertEqual(
            doc['jobs']['notify']['with']['details'], '${{ needs.sync.outputs.stuck }}'
        )

    def test_a_base_target_is_armed_only_after_a_fresh_read_pinned_to_that_head(self):
        fixture = {
            'repos': [],
            'pulls': {'cplieger/edge': [listed('edge', 12, 'repo-sync/ci/dev', 'dev')]},
            'api': pulls({12: 'dev'}),
        }
        manifest = {'group': [group(['edge'], FILES, base='dev')]}
        proc, calls = run_sweep(manifest, fixture)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        armed = [
            'pr', 'merge', '12', '-R', 'cplieger/edge', '--squash', '--delete-branch',
            '--auto', '--match-head-commit', 'headsha',
        ]  # fmt: skip
        self.assertEqual(merges(calls), [armed])
        read = calls.index(['api', '-i', 'repos/cplieger/edge/pulls/12'])
        self.assertLess(read, calls.index(armed))

    def test_a_main_default_refusal_falls_back_to_the_rest_direct_merge(self):
        manifest = {'group': [group(['a'], FILES)]}
        auto = ['pr', 'merge', '--auto', '--squash', '--delete-branch', '--repo', 'cplieger/a', '7']
        direct = [
            'api', '-i', '-X', 'PUT', 'repos/cplieger/a/pulls/7/merge', '--input', '-',
            '{"merge_method": "squash"}',
        ]  # fmt: skip
        delete = [
            'api',
            '-i',
            '-X',
            'DELETE',
            'repos/cplieger/a/git/refs/heads/repo-sync/ci/default',
        ]
        cases = (
            ('merged', {'auto': True}, [auto, direct, delete], False),
            ('refused', {'auto': True, 'direct': True}, [auto, direct], True),
        )
        for name, fails, want, warned in cases:
            with self.subTest(name):
                proc, calls = run_sweep(
                    manifest,
                    {
                        'repos': [],
                        'pulls': {'cplieger/a': [listed('a', 7, 'repo-sync/ci/default')]},
                        'merge_fails': fails,
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual([c for c in calls if '?' not in c[-1]], want)
                self.assertEqual(
                    'WARN: failed to merge cplieger/a#7' in proc.stdout, warned, proc.stdout
                )
                self.assertNotIn('could not delete', proc.stdout)

    def test_a_main_default_fork_pull_request_with_the_sync_head_is_never_merged(self):
        manifest = {'group': [group(['a'], FILES)]}
        fork = listed('a', 6, 'repo-sync/ci/default', head_repo='someone/a')
        for fails in ({}, {'auto': True}):
            with self.subTest(fails=fails):
                proc, calls = run_sweep(
                    manifest, {'repos': [], 'pulls': {'cplieger/a': [fork]}, 'merge_fails': fails}
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(merges(calls), [])
                self.assertNotIn('Enabling auto-merge', proc.stdout)

    def test_a_main_default_branch_delete_tolerates_only_an_already_deleted_head(self):
        manifest = {'group': [group(['a'], FILES)]}
        row = listed('a', 7, 'repo-sync/ci/default')
        for status, warned in ((422, False), (403, True)):
            with self.subTest(status=status):
                proc, _ = run_sweep(
                    manifest,
                    {
                        'repos': [],
                        'pulls': {'cplieger/a': [row]},
                        'merge_fails': {'auto': True},
                        'fail': {
                            'DELETE repos/cplieger/a/git/refs/heads/repo-sync/ci/default': status
                        },
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    'WARN: merged cplieger/a#7 but could not delete repo-sync/ci/default'
                    in proc.stdout,
                    warned,
                    proc.stdout,
                )

    def fallback(
        self,
        runs,
        fails=None,
        head=None,
        head_repo='cplieger/edge',
        base='dev',
        now_base=None,
        hours_open=1,
        armed=False,
        draft=False,
        ci=(),
        pushed=None,
    ):
        fixture = {
            'repos': [],
            'pulls': {
                'cplieger/edge': [
                    listed('edge', 12, f'repo-sync/ci/{base}', base, hours_open=hours_open)
                ]
            },
            'merge_fails': {'auto': True} if fails is None else fails,
            'api': {
                'repos/cplieger/edge/pulls/12': {
                    'state': 'open',
                    'draft': draft,
                    'auto_merge': {'enabled_by': {'login': 'tribble-trouble[bot]'}}
                    if armed
                    else None,
                    'base': {'ref': now_base or base},
                    'head': {
                        'sha': 'headsha',
                        'ref': head or f'repo-sync/ci/{base}',
                        'repo': {'full_name': head_repo},
                    },
                },
                'repos/cplieger/edge/commits/headsha/check-runs'
                '?check_name=ci%20%2F%20validate&filter=latest&per_page=100&page=1': {
                    'check_runs': [
                        {'app': {'id': app}, 'status': status, 'conclusion': conclusion}
                        for app, status, conclusion in runs
                    ]
                },
                # The CI workflow's runs at the head, read when validate has none.
                'repos/cplieger/edge/actions/workflows/ci.yaml/runs?head_sha=headsha'
                '&event=pull_request&branch='
                + urllib.parse.quote(head or f'repo-sync/ci/{base}', safe='')
                + '&per_page=100&page=1': {
                    'total_count': len(ci),
                    'workflow_runs': [{'status': status} for status in ci],
                },
                **(
                    {
                        'repos/cplieger/edge/commits/headsha': {
                            'commit': {'committer': {'date': opened(pushed)}}
                        }
                    }
                    if pushed is not None
                    else {}
                ),
            },
        }
        manifest = {'group': [group(['edge'], FILES, base=base)]}
        proc, calls = run_sweep(manifest, fixture)
        return proc, merges(calls)

    def test_devs_direct_merge_rereads_the_base_and_only_warns_when_it_is_refused(self):
        proc, got = self.fallback([(15368, 'completed', 'success')])
        self.assertEqual((proc.returncode, got[1:]), (0, [DIRECT]), proc.stderr)
        self.assertNotIn('WARN', proc.stdout)
        proc, got = self.fallback([(15368, 'completed', 'failure')])
        self.assertEqual((proc.returncode, len(got)), (0, 1))
        self.assertIn('`ci / validate` is not green at headsha', proc.stdout)
        self.assertIn('WARN: failed to merge cplieger/edge#12', proc.stdout)

    def test_a_sync_pull_request_retargeted_after_the_listing_is_never_armed_or_merged(self):
        for fails in ({}, {'auto': True}):
            with self.subTest(fails=fails):
                proc, got = self.fallback([(15368, 'completed', 'success')], fails, now_base='main')
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(got, [])
                self.assertIn(
                    'not merged: the pull request is not repo-sync/ci/dev of '
                    'cplieger/edge into dev',
                    proc.stdout,
                )

    def test_a_draft_sync_pull_request_only_warns_until_it_is_stuck(self):
        # GitHub's own refusal: the enablePullRequestAutoMerge mutation rejects a draft,
        # which is what held sync.yaml red for five days once six sync pull requests
        # were drafted by hand.
        draft = 'GraphQL: Pull request Pull request is a draft (enablePullRequestAutoMerge)'
        for hours, code in ((1, 0), (72, 1)):
            with self.subTest(hours=hours):
                proc, got = self.fallback(
                    [(15368, 'completed', 'failure')],
                    {'auto': draft},
                    hours_open=hours,
                    draft=True,
                )
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                self.assertEqual(len(got), 1, 'the refused arm: no merge without a green validate')
                self.assertIn('Pull request is a draft', proc.stdout)
                self.assertIn('`ci / validate` is not green at headsha', proc.stdout)
                self.assertIn('WARN: failed to merge cplieger/edge#12', proc.stdout)
                self.assertEqual('::error::' in proc.stdout, code == 1, proc.stdout)
                if code:
                    self.assertIn(
                        'cplieger/edge#12 (72h, a draft, which no run can arm)', proc.stdout
                    )

    def test_one_armed_and_waiting_on_its_own_check_warns_and_keeps_the_sweep_green(self):
        """A consumer whose own `ci / validate` is red or still running is the consumer's
        to fix: nothing here can clear it, so the wave stays green and names the pull
        request."""
        cases = (
            (
                'red',
                [(15368, 'completed', 'failure')],
                'armed, waiting on its own red `ci / validate`',
            ),
            (
                'still running',
                [(15368, 'in_progress', None)],
                'armed, and its own `ci / validate` is still running',
            ),
        )
        for name, runs, reason in cases:
            with self.subTest(name):
                proc, _got = self.fallback(runs, {}, hours_open=72, armed=True)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn('::error::', proc.stdout)
                self.assertIn(
                    '::warning::sync pull request(s) past 48h on their own checks: '
                    f'cplieger/edge#12 (72h, {reason})',
                    proc.stdout,
                )

    def test_an_armed_pull_request_no_check_run_answers_fails_the_sweep(self):
        """GitHub holding no run of the required check is this engine's to look at: the
        workflow that would answer it is a file this engine syncs, and no waiting brings
        a run that was never created."""
        for name, runs in (('none at all', []), ('only another app', [(99, 'queued', None)])):
            with self.subTest(name):
                proc, _got = self.fallback(runs, {}, hours_open=72, armed=True)
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertIn(
                    '::error::sync pull request(s) stuck past 48h: cplieger/edge#12 '
                    '(72h, armed, and no `ci / validate` run exists at its head)',
                    proc.stdout,
                )

    def test_an_armed_head_whose_ci_run_has_not_reached_the_check_is_waiting(self):
        """A CI run at the head that is still queued or running has not created
        `ci / validate` yet, so a head past the window in that state is waiting on its own
        check, not missing one; a finished CI run without the check leaves it missing."""
        for ci, code in ((['queued'], 0), (['in_progress'], 0), (['completed'], 1)):
            with self.subTest(ci=ci):
                proc, _got = self.fallback([], {}, hours_open=72, armed=True, ci=ci)
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                waiting = (
                    '::warning::sync pull request(s) past 48h on their own checks: cplieger/edge#12 '
                    '(72h, armed, and its own CI run has not reached `ci / validate` yet)'
                )
                self.assertEqual(waiting in proc.stdout, code == 0, proc.stdout)

    def test_a_young_head_of_an_old_pull_request_is_not_graded_on_a_check_not_started(self):
        """A pull request open 72 hours whose head was committed minutes earlier holds no
        `ci / validate` run yet: its head's own age keeps it out of the grade, and a head
        past the window is graded as before."""
        for pushed, code in ((0, 0), (50, 1)):
            with self.subTest(pushed=pushed):
                proc, _got = self.fallback([], {}, hours_open=72, armed=True, pushed=pushed)
                self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                self.assertEqual('stuck past 48h' in proc.stdout, code == 1, proc.stdout)

    def test_an_arm_the_run_could_not_take_is_stuck_past_the_window(self):
        refusal = 'GraphQL: Auto-merge is not allowed for this repository'
        proc, _got = self.fallback(
            [(15368, 'completed', 'failure')], {'auto': refusal}, hours_open=72
        )
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            '::error::sync pull request(s) stuck past 48h: cplieger/edge#12 (72h, not armed)',
            proc.stdout,
        )

    def test_an_arm_that_never_took_over_a_green_check_fails_the_sweep(self):
        proc, _got = self.fallback([(15368, 'completed', 'success')], {}, hours_open=72, armed=True)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn(
            '::error::sync pull request(s) stuck past 48h: cplieger/edge#12 '
            '(72h, armed with `ci / validate` green, and GitHub has not merged it)',
            proc.stdout,
        )

    def test_a_dev_pull_request_without_a_green_validate_stays_open_with_a_warning(self):
        cases = {
            'pending': [(15368, 'in_progress', None)],
            'missing': [],
            'red': [(15368, 'completed', 'failure')],
            'another app': [(99, 'completed', 'success')],
        }
        for name, runs in cases.items():
            with self.subTest(name):
                proc, got = self.fallback(runs)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(len(got), 1)
                self.assertIn('`ci / validate` is not green at headsha', proc.stdout)
                self.assertNotIn('::error::', proc.stdout)
        proc, got = self.fallback([(15368, 'completed', 'success')], {'auto': True, 'direct': True})
        self.assertEqual(
            (proc.returncode, len(got)), (0, 3), 'the arm, the direct merge and its one retry'
        )

    def test_a_direct_merge_refuses_a_pull_request_that_is_not_the_sync_head(self):
        for head, head_repo in (
            ('repo-sync/ci/default', 'cplieger/edge'),
            ('repo-sync/ci/dev', 'someone/edge'),
        ):
            with self.subTest(head=head, repo=head_repo):
                proc, got = self.fallback(
                    [(15368, 'completed', 'success')], head=head, head_repo=head_repo
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(got, [])
                self.assertIn('not merged: the pull request is not repo-sync/ci/dev', proc.stdout)

    def test_a_fork_pull_request_with_the_sync_head_is_never_armed(self):
        fork = listed('edge', 21, 'repo-sync/ci/dev', 'dev', 'someone/edge')
        own = listed('edge', 11, 'repo-sync/ci/dev', 'dev')
        for name, rows, armed in (('fork only', [fork], []), ('both', [fork, own], ['11'])):
            with self.subTest(name):
                proc, calls = run_sweep(
                    TWO_BRANCH_MANIFEST,
                    {
                        'repos': [],
                        'pulls': {'cplieger/edge': rows},
                        'api': pulls({11: 'dev'}),
                    },
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                got = [c[2] for c in calls if c[:2] == ['pr', 'merge'] and 'cplieger/edge' in c]
                self.assertEqual(got, armed)

    def scoped(self, extra=(), fail=None):
        """(process, {repo: its gh calls}, other calls) of a sweep over a, b and the fork
        e, each with an own open sync PR."""
        fixture = {
            'repos': ['a', 'b', 'e'],
            'forks': ['e'],
            'pulls': {f'cplieger/{r}': [listed(r, 7, 'repo-sync/ci/default')] for r in 'abe'},
            'fail': fail or {},
        }
        manifest = {'group': [group(['a', 'b', 'e'], FILES)]}
        proc, calls = run_sweep(manifest, fixture, extra=extra)
        by_repo, other = {}, []
        for call in calls:
            repo = next((r for r in 'abe' if any(f'cplieger/{r}' in a for a in call)), None)
            (by_repo.setdefault(repo, []) if repo else other).append(call)
        return proc, by_repo, other

    def test_the_sweep_writes_only_the_targets_a_sync_would(self):
        for name, extra, swept in (
            ('forks skipped', (), 'ab'),
            ('only', ('--only', 'a'), 'a'),
            ('forks allowed', ('--allow-forks',), 'abe'),
        ):
            with self.subTest(name):
                proc, by_repo, other = self.scoped(extra)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(''.join(sorted(by_repo)), swept)
                for repo in swept:
                    self.assertIn(f'cplieger/{repo}#7: armed', proc.stdout)
                fork_list = [] if '--allow-forks' in extra else [FORK_LIST]
                self.assertEqual([api_call(c) for c in other], fork_list)
                notice = '::notice::cplieger/e: skipped, repo is a fork'
                self.assertEqual(notice in proc.stdout, 'e' not in swept and not extra)

    def test_an_unreadable_repo_list_refuses_the_sweep_before_any_lookup(self):
        proc, by_repo, other = self.scoped(fail={'GET installation/repositories': 403})
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('forks cannot be excluded', proc.stderr)
        self.assertEqual(by_repo, {})
        self.assertEqual([api_call(c) for c in other], [FORK_LIST])

    def test_an_unreadable_manifest_fails_the_step(self):
        proc, calls = run_sweep(
            {'group': [group(['edge'], FILES, base='other')]}, {'repos': [], 'pulls': {}}
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertEqual(calls, [])

    def test_an_empty_manifest_fails_the_step_with_an_error_and_merges_nothing(self):
        # An empty file is what a failed classify step leaves behind.
        for manifest in ('', {'group': []}):
            with self.subTest(manifest=manifest):
                proc, calls = run_sweep(manifest, {'repos': [], 'pulls': {}})
                self.assertNotEqual(proc.returncode, 0)
                self.assertIn('::error::sync-files: ', proc.stderr)
                self.assertNotIn('Traceback', proc.stderr)
                self.assertEqual(calls, [])

    def test_several_workers_arm_the_same_pull_requests_in_the_same_order(self):
        fixture = {
            'repos': [],
            'pulls': {
                'cplieger/a': [listed('a', 7, 'repo-sync/ci/default')],
                'cplieger/edge': [listed('edge', 11, 'repo-sync/ci/dev', 'dev', hours_open=72)],
            },
            'api': pulls({11: 'dev'}, armed=True) | checks((15368, 'completed', 'success')),
        }
        serial, serial_calls = run_sweep(TWO_BRANCH_MANIFEST, fixture)
        parallel, parallel_calls = run_sweep(TWO_BRANCH_MANIFEST, fixture, workers=4)
        self.assertEqual(serial.returncode, 1, serial.stdout + serial.stderr)
        self.assertEqual(parallel.returncode, 1)
        self.assertEqual(parallel.stdout, serial.stdout)
        self.assertIn('cplieger/edge#11: armed', parallel.stdout)
        self.assertIn(
            'cplieger/edge#11 (72h, armed with `ci / validate` green, '
            'and GitHub has not merged it)',
            parallel.stdout,
        )
        key = json.dumps
        self.assertEqual(sorted(parallel_calls, key=key), sorted(serial_calls, key=key))


class Workflow(unittest.TestCase):
    def test_the_sync_runs_on_a_schedule_and_by_hand_never_per_push(self):
        on = yaml.safe_load((ROOT / '.github' / 'workflows' / 'sync.yaml').read_text())[True]
        self.assertEqual(set(on), {'schedule', 'workflow_dispatch'})
        self.assertEqual(on['schedule'], [{'cron': '17 3 * * 1-6'}, {'cron': '17 3 * * 0'}])
        self.assertEqual(set(on['workflow_dispatch']['inputs']), {'only'})
        self.assertEqual(on['workflow_dispatch']['inputs']['only']['type'], 'string')

    def test_a_dispatch_s_repo_list_reaches_the_sync_step_only_by_env(self):
        doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'sync.yaml').read_text())
        steps = {s.get('name'): s for s in doc['jobs']['sync']['steps']}
        sync = steps['Sync files to consumer repos']
        self.assertEqual(sync['env']['SYNC_ONLY'], '${{ inputs.only }}')
        self.assertNotIn('${{', sync['run'])
        # The weekday line of the schedule, word for word: a Sunday and a dispatch take `main` too.
        weekdays = "${{ github.event.schedule == '17 3 * * 1-6' }}"
        self.assertEqual(sync['env']['SYNC_WITHOUT_MAIN'], weekdays)
        # The sweep still arms what a Sunday or a dispatch opened.
        self.assertEqual(set(steps['Enable auto-merge on sync PRs']['env']), {'GH_TOKEN'})
        # A scoped run did not sync what it left out, so it never closes the tracker.
        self.assertEqual(doc['jobs']['notify']['with']['scope'], '${{ inputs.only }}')

    def test_the_sweep_is_the_engines(self):
        body = sweep_body()
        self.assertEqual(
            body.strip(), 'python3 scripts/sync-files.py --manifest .github/sync.yml --arm-open-prs'
        )
        doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'sync.yaml').read_text())
        (step,) = [
            s
            for s in doc['jobs']['sync']['steps']
            if s.get('name') == 'Enable auto-merge on sync PRs'
        ]
        self.assertEqual(step['if'], 'always()')

    def test_every_step_authenticates_with_the_app_token_minted_after_checkout(self):
        text = (ROOT / '.github' / 'workflows' / 'sync.yaml').read_text()
        self.assertNotIn('SYNC_PAT', text)
        steps = yaml.safe_load(text)['jobs']['sync']['steps']
        # Right after Checkout, so a failed mint leaves the always() sweep a
        # checked-out tree to fail in on the missing manifest.
        self.assertEqual([s['name'] for s in steps[:2]], ['Checkout', 'Mint the App token'])
        mint = steps[1]
        self.assertEqual(mint['id'], 'app-token')
        self.assertRegex(mint['uses'], r'^actions/create-github-app-token@[0-9a-f]{40}$')
        self.assertNotIn('continue-on-error', mint)
        self.assertNotIn('if', mint)
        self.assertEqual(
            mint['with'],
            {
                'client-id': '${{ secrets.SYNC_APP_ID }}',
                'private-key': '${{ secrets.SYNC_APP_PRIVATE_KEY }}',
                'owner': '${{ github.repository_owner }}',
                'permission-actions': 'read',
                'permission-checks': 'read',
                'permission-contents': 'write',
                'permission-metadata': 'read',
                'permission-pull-requests': 'write',
                'permission-workflows': 'write',
            },
        )
        tokens = {s['name']: s['env']['GH_TOKEN'] for s in steps if 'GH_TOKEN' in s.get('env', {})}
        self.assertEqual(
            tokens,
            dict.fromkeys(
                (
                    'Auto-classify repos',
                    'Sync files to consumer repos',
                    'Enable auto-merge on sync PRs',
                ),
                '${{ steps.app-token.outputs.token }}',
            ),
        )

    def test_the_sync_and_sweep_steps_run_on_the_default_pool_of_several_workers(self):
        import fanout
        import release_maintenance

        self.assertTrue(2 <= fanout.WORKERS <= fanout.MAX_WORKERS, fanout.WORKERS)
        self.assertEqual(fanout.ordered.__defaults__, (fanout.WORKERS,))
        doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'sync.yaml').read_text())
        runs = {s.get('name'): s.get('run', '') for s in doc['jobs']['sync']['steps']}
        tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        (tmp / '.github').mkdir()
        (tmp / '.github' / 'sync.yml').write_text(yaml.safe_dump(MAIN_MANIFEST, sort_keys=False))
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(tmp)
        for name, fan_outs in (
            ('Sync files to consumer repos', 1),
            ('Enable auto-merge on sync PRs', 2),
        ):
            with self.subTest(name):
                argv = shlex.split(runs[name])
                self.assertEqual(argv[:2], ['python3', 'scripts/sync-files.py'])
                self.assertNotIn('--workers', argv)
                sync = load_sync()
                seen = []

                def recorder(_items, _work, workers, seen=seen):
                    seen.append(workers)
                    return iter(())

                with (
                    unittest.mock.patch.object(sys, 'argv', ['sync-files.py', *argv[2:]]),
                    unittest.mock.patch.object(sync.fanout, 'ordered', recorder),
                    unittest.mock.patch.object(sync, 'fork_names', return_value=set()),
                    unittest.mock.patch.object(release_maintenance, 'Api'),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    try:
                        sync.main()
                    except SystemExit as stop:
                        self.assertEqual(stop.code, 0)
                self.assertEqual(seen, [fanout.WORKERS] * fan_outs)
                self.assertEqual(sync.PACER.gap, sync.WRITE_GAP)


if __name__ == '__main__':
    unittest.main()
