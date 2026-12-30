from __future__ import annotations

import base64
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import ghrest
import owner_fixture
import workflow_replay
import yaml

owner_fixture.set_context()

import community_data_refresh as cdr  # noqa: E402

BASE = 'b' * 40
TIP = 'd' * 40
WORKFLOW = Path(__file__).resolve().parent.parent / '.github/workflows/community-data-refresh.yaml'
SCRIPT = Path(__file__).resolve().parent / 'community_data_refresh.py'
BOT = 'tribble-trouble[bot]'
API = 'repos/cplieger/langtag'
ROW = cdr.REPOS['langtag']
PATHS = ROW['paths']


def owner_api(owner='cplieger', names=tuple(cdr.REPOS), **fields):
    """A FakeApi whose listing holds `names` under `owner` and every REPOS name
    under the other known owner, so a plan that skips the owner filter shows."""
    other = 'escarcelle' if owner == 'cplieger' else 'cplieger'
    rows = [owner_fixture.repo_row(owner, n, **fields) for n in names]
    rows += [owner_fixture.repo_row(other, n) for n in cdr.REPOS]
    return owner_fixture.FakeApi(listing=rows)


def rows_of(owner, names):
    return [{'repo': n, 'full_name': f'{owner}/{n}'} for n in names]


class Plan(unittest.TestCase):
    def plan(self, only, api=None):
        """plan's rows and its stdout over `api` (owner_api by default)."""
        out = io.StringIO()
        with redirect_stdout(out):
            rows = cdr.plan(api or owner_api(), only)
        return rows, out.getvalue()

    def test_an_empty_only_covers_every_repository_the_owner_holds(self):
        api = owner_api()
        self.assertEqual(self.plan('', api), (rows_of('cplieger', cdr.REPOS), ''))
        self.assertEqual(api.paths, ['users/cplieger', 'user/repos?affiliation=owner'])

    def test_only_selects_named_repositories_once(self):
        self.assertEqual(self.plan('langtag, langtag'), (rows_of('cplieger', ['langtag']), ''))

    def test_an_unlisted_repository_is_refused_before_any_call(self):
        api = owner_api()
        with self.assertRaisesRegex(
            cdr.RefusedError,
            r'\Anope not refreshed\. The repositories are access, go, langtag, releasename\Z',
        ):
            cdr.plan(api, 'nope')
        self.assertEqual(api.paths, [])

    def test_subflux_is_not_refreshed_since_releasename_ships_its_patterns(self):
        listing = [owner_fixture.repo_row('cplieger', n) for n in ('releasename', 'subflux')]
        rows, _ = self.plan('', owner_fixture.FakeApi(listing=listing))
        self.assertEqual(rows, rows_of('cplieger', ['releasename']))
        api = owner_fixture.FakeApi(listing=listing)
        with self.assertRaisesRegex(
            cdr.RefusedError,
            r'\Asubflux not refreshed\. The repositories are access, go, langtag, releasename\Z',
        ):
            cdr.plan(api, 'releasename, subflux')
        self.assertEqual(api.paths, [])

    def test_two_owners_each_plan_only_their_own_repository(self):
        listing = [
            owner_fixture.repo_row('cplieger', 'langtag'),
            owner_fixture.repo_row('escarcelle', 'releasename'),
        ]
        for name, own in (('cplieger', 'langtag'), ('escarcelle', 'releasename')):
            with self.subTest(name), unittest.mock.patch.object(cdr, 'OWNER', name):
                api = owner_fixture.FakeApi(listing=listing)
                rows, out = self.plan('', api)
                self.assertEqual(rows, rows_of(name, [own]))
                left = ', '.join(n for n in cdr.REPOS if n != own)
                self.assertEqual(
                    out,
                    f'::notice::{name} has no live, non-fork repository {left},'
                    ' so this run does not refresh it\n',
                )
                self.assertEqual(api.paths, [f'users/{name}', owner_fixture.LISTING_PATHS[name]])

    def test_a_named_repository_the_owner_does_not_hold_is_refused_naming_the_owner(self):
        api = owner_api(names=('langtag',))
        with self.assertRaisesRegex(
            cdr.RefusedError, r'\Acplieger has no live, non-fork repository releasename\Z'
        ):
            cdr.plan(api, 'langtag releasename')

    def test_an_archived_or_forked_repository_is_not_refreshed(self):
        for field in ('archived', 'fork'):
            with self.subTest(field):
                api = owner_api(names=('langtag',))
                api.listing += [owner_fixture.repo_row('cplieger', 'go', **{field: True})]
                rows, out = self.plan('', api)
                self.assertEqual(rows, rows_of('cplieger', ['langtag']))
                self.assertIn('repository access, go,', out)
                with self.assertRaisesRegex(cdr.RefusedError, 'non-fork repository go'):
                    self.plan('go', api)

    def test_an_owner_holding_none_of_them_fails_rather_than_covering_nothing(self):
        with self.assertRaisesRegex(
            cdr.RefusedError, 'cplieger holds none of the repositories REPOS lists'
        ):
            self.plan('', owner_api(names=()))

    def test_a_listing_that_cannot_be_attributed_fails_the_plan(self):
        api = owner_api()
        api.listing.append({'name': 'langtag', 'full_name': 'cplieger/langtag'})
        with self.assertRaisesRegex(cdr.owner.OwnerError, 'names no owner login'):
            self.plan('', api)

    def test_every_row_is_well_formed(self):
        name = re.compile(r'[a-z0-9][a-z0-9-]*')
        for repo, row in cdr.REPOS.items():
            with self.subTest(repo):
                self.assertRegex(repo, name.pattern)
                self.assertLessEqual(set(row), {'branch', 'paths', 'upstreams', 'labels'})
                self.assertIsInstance(row['branch'], str)
                self.assertIsInstance(row['paths'], tuple)
                for key, url in row.get('upstreams', {}).items():
                    self.assertRegex(key, name.pattern)
                    self.assertRegex(url, r'\Ahttps://github\.com/[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z')
                labels = row.get('labels', ())
                self.assertIsInstance(labels, tuple)
                for label in labels:
                    self.assertTrue(name.fullmatch(label), label)
                self.assertNotIn(cdr.ISSUE_LABEL, labels)
                self.assertEqual(len(set(labels)), len(labels))

    def test_an_empty_list_fails_rather_than_covering_nothing(self):
        api = owner_api()
        with (
            unittest.mock.patch.dict(cdr.REPOS, clear=True),
            self.assertRaisesRegex(cdr.RefusedError, 'lists no repository'),
        ):
            cdr.plan(api, '')
        self.assertEqual(api.paths, [])

    def test_the_command_writes_the_matrix_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out'
            with (
                unittest.mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(out)}),
                unittest.mock.patch.object(ghrest, 'DEFAULT', owner_api()),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cdr.main(['plan', '--only', 'langtag']), 0)
            key, _, value = out.read_text().strip().partition('=')
            self.assertEqual((key, json.loads(value)), ('matrix', rows_of('cplieger', ['langtag'])))

    def test_a_refusal_exits_1_with_an_error_annotation(self):
        unattributable = owner_fixture.FakeApi(listing=[{'full_name': 'cplieger/langtag'}])
        for only, api, want in (
            ('nope', owner_api(), '::error::nope not refreshed'),
            ('', unattributable, '::error::a repository row names no owner login'),
        ):
            with self.subTest(want):
                err = io.StringIO()
                with unittest.mock.patch.object(ghrest, 'DEFAULT', api), redirect_stderr(err):
                    self.assertEqual(cdr.main(['plan', '--only', only]), 1)
                self.assertTrue(err.getvalue().startswith(want), err.getvalue())


def write_proposal(
    root: Path, changes, files=None, title='feat: x\n', body='Body.\n', notices=None
):
    (root / cdr.FILES).mkdir(parents=True, exist_ok=True)
    if notices is not None:
        raw = notices if isinstance(notices, str) else json.dumps(notices)
        (root / cdr.NOTICES).write_text(raw)
    for path, data in (files or {}).items():
        (root / cdr.FILES / path).parent.mkdir(parents=True, exist_ok=True)
        (root / cdr.FILES / path).write_bytes(data)
    (root / cdr.MANIFEST).write_text(json.dumps({'changes': changes}))
    if title is not None:
        (root / 'title').write_text(title)
    if body is not None:
        (root / 'body.md').write_text(body)
    return root


class Check(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_a_valid_proposal_reads(self):
        write_proposal(
            self.root,
            ['names/table.go', 'scripttable.go'],
            {'names/table.go': b'n', 'scripttable.go': b's'},
        )
        p = cdr.Proposal(self.root, ROW)
        self.assertEqual(
            (p.changes, p.title, p.body),
            (['names/table.go', 'scripttable.go'], 'feat: x', 'Body.\n'),
        )
        self.assertEqual(p.file('names/table.go').read_bytes(), b'n')

    def test_a_pin_move_reads(self):
        # Every file langtag's refresh writes when it moves the CLDR pin
        # (langtag internal/gen/refresh/main.go, `generated`).
        paths = [
            'internal/cldr/cldr.go',
            'names/table.go',
            'names/testdata/names.golden',
            'regiontable.go',
            'registrytable.go',
            'scripttable.go',
            'testdata/variant-prefixes.txt',
        ]
        write_proposal(self.root, paths, dict.fromkeys(paths, b'x'))
        self.assertEqual(cdr.Proposal(self.root, ROW).changes, paths)

    def test_a_proposal_of_no_change_needs_no_text_or_files(self):
        (self.root / cdr.MANIFEST).write_text('{"changes": []}')
        p = cdr.Proposal(self.root, ROW)
        self.assertEqual((p.changes, p.title, p.body), ([], '', ''))

    def test_refusals(self):
        one = {'changes': ['scripttable.go'], 'files': {'scripttable.go': b'x'}}
        for name, kw, want in (
            ('not a list', {'changes': 'scripttable.go'}, 'holds no list of paths'),
            ('not a path', {'changes': [7]}, 'holds no list of paths'),
            (
                'twice',
                {'changes': ['scripttable.go', 'scripttable.go']},
                'names a path twice',
            ),
            (
                'outside the allowed paths',
                {
                    'changes': ['.github/workflows/ci.yaml'],
                    'files': {'.github/workflows/ci.yaml': b'x'},
                },
                r'\.github/workflows/ci\.yaml is not a path this refresh may change',
            ),
            (
                'missing file',
                {'files': {}},
                r"holds \[\], but proposal.json lists \['scripttable.go'\]",
            ),
            (
                'extra file',
                {'files': {'scripttable.go': b'x', 'regiontable.go': b'y'}},
                r"holds \['regiontable.go', 'scripttable.go'\]",
            ),
            ('no title', {'title': None}, 'title is unreadable'),
            ('blank title', {'title': ' \n'}, 'one non-empty line'),
            ('two lines', {'title': 'a\nb\n'}, 'one non-empty line'),
            ('long title', {'title': 'x' * 257}, 'over 256'),
            ('long body', {'body': 'x' * 65537}, 'over 65536'),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                write_proposal(Path(tmp), **{**one, **kw})
                with self.assertRaisesRegex(cdr.RefusedError, want):
                    cdr.Proposal(Path(tmp), ROW)

    def test_a_link_is_refused_wherever_it_sits(self):
        for name, plant in (
            ('file', lambda f: (f / 'scripttable.go').symlink_to('/etc/passwd')),
            ('folder', lambda f: (f / 'names').symlink_to('/etc')),
            ('files', None),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                write_proposal(root, ['scripttable.go'])
                if plant is None:
                    (root / cdr.FILES).rmdir()
                    (root / cdr.FILES).symlink_to('/etc')
                    want = 'files is not a folder'
                else:
                    plant(root / cdr.FILES)
                    want = f'files/{"names" if name == "folder" else "scripttable.go"} is not a regular'
                with self.assertRaisesRegex(cdr.RefusedError, want):
                    cdr.Proposal(root, ROW)

    def test_a_proposal_over_the_size_cap_is_refused(self):
        write_proposal(self.root, ['scripttable.go'], {'scripttable.go': b'x' * 11})
        with (
            unittest.mock.patch.object(cdr, 'FILES_MAX', 10),
            self.assertRaisesRegex(cdr.RefusedError, 'holds 11 bytes, over 10'),
        ):
            cdr.Proposal(self.root, ROW)
        with unittest.mock.patch.object(cdr, 'FILES_MAX', 11):
            cdr.Proposal(self.root, ROW)

    def test_an_unreadable_manifest_is_refused(self):
        with self.assertRaisesRegex(cdr.RefusedError, 'proposal.json is unreadable'):
            cdr.Proposal(self.root, ROW)
        (self.root / cdr.MANIFEST).write_text('[]')
        with self.assertRaisesRegex(cdr.RefusedError, 'holds no list of paths'):
            cdr.Proposal(self.root, ROW)

    def test_the_command_outputs_whether_it_changes_anything(self):
        for changes, files, want in (
            ([], {}, 'changed=false'),
            (['scripttable.go'], {'scripttable.go': b'x'}, 'changed=true'),
        ):
            with self.subTest(want), tempfile.TemporaryDirectory() as tmp:
                write_proposal(Path(tmp) / 'p', changes, files)
                out, plan = Path(tmp) / 'out', Path(tmp) / 'plan.json'
                with (
                    unittest.mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(out)}),
                    unittest.mock.patch.object(cdr, 'read_issues', side_effect=AssertionError),
                    redirect_stdout(io.StringIO()),
                ):
                    argv = [
                        'check',
                        '--repo',
                        'cplieger/langtag',
                        '--proposal',
                        str(Path(tmp) / 'p'),
                    ]
                    self.assertEqual(cdr.main([*argv, '--plan', str(plan)]), 0)
                self.assertEqual(out.read_text(), f'{want}\nnotices_changed=false\n')
                self.assertEqual(json.loads(plan.read_text()), [])

    def test_the_command_refuses_an_unlisted_repository(self):
        write_proposal(self.root, [])
        with redirect_stderr(io.StringIO()):
            argv = ['check', '--repo', 'cplieger/nope', '--proposal', str(self.root)]
            self.assertEqual(cdr.main([*argv, '--plan', str(self.root / 'plan.json')]), 1)


JSON_NULL = object()


def reply(status: int, body=None, link=None) -> subprocess.CompletedProcess:
    """A `gh api -i` answer; a None body is an empty one, JSON_NULL is `null`."""
    data = b'null' if body is JSON_NULL else b'' if body is None else json.dumps(body).encode()
    rc = 0 if 200 <= status < 300 else 1
    head = f'HTTP/2.0 {status} R\n'
    if link:
        head += f'Link: <{link}>; rel="next"\n'
    return subprocess.CompletedProcess(['gh'], rc, f'{head}\r\n'.encode() + data, b'')


class FakeGitHub:
    """`gh api -i` over a route table of (method, path) to a JSON body, a
    missing route answering 404; `links` gives a path the next page its Link
    header advertises; every write is logged with its JSON body and every
    request's path in `asked`. `prefix` is the API root the paths hang off."""

    def __init__(self, routes, links=None, prefix='https://api.github.com/'):
        self.routes = routes
        self.links = links or {}
        self.prefix = prefix
        self.writes = []
        self.asked = []

    def __call__(self, args, stdin=None, timeout=None):
        method = args[args.index('-X') + 1] if '-X' in args else 'GET'
        path = (args[args.index('--input') - 1] if '--input' in args else args[-1]).removeprefix(
            self.prefix
        )
        self.asked.append(path)
        if method != 'GET':
            self.writes.append((method, path, json.loads(stdin)))
        if (method, path) not in self.routes:
            return reply(404, {'message': 'Not Found'})
        return reply(200, self.routes[method, path], self.links.get(path))


LISTING = f'{API}/pulls?state=open&head=cplieger:{cdr.BRANCH}&base=dev&per_page=100&page=1'
HEAD = 'a' * 40
NEW = 'c' * 40


def bot_commit(sha=HEAD):
    return {'sha': sha, 'author': {'login': BOT}}


def moved(before, after=NEW):
    """The one branch write propose makes: BRANCH to `after` while it is `before`."""
    variables = {
        'repo': 'R_langtag',
        'ref': f'refs/heads/{cdr.BRANCH}',
        'after': after,
        'before': before,
    }
    return ('POST', 'graphql', {'query': cdr.UPDATE_REFS, 'variables': variables})


def base_routes(extra=None):
    routes = {
        ('GET', LISTING): [],
        ('GET', API): {'node_id': 'R_langtag'},
        ('GET', f'{API}/git/ref/heads/dev'): {'object': {'sha': TIP}},
        ('GET', f'{API}/compare/{BASE}...{TIP}?per_page=1'): {'status': 'ahead'},
        ('GET', f'{API}/git/commits/{BASE}'): {'tree': {'sha': 'basetree'}},
        ('POST', f'{API}/git/blobs'): {'sha': 'blob1'},
        ('POST', f'{API}/git/trees'): {'sha': 'newtree'},
        ('POST', f'{API}/git/commits'): {'sha': 'c' * 40},
        ('POST', 'graphql'): {'data': {'updateRefs': {'clientMutationId': None}}},
        ('POST', f'{API}/pulls'): {'html_url': 'https://github.com/cplieger/langtag/pull/9'},
        ('PATCH', f'{API}/pulls/7'): {},
    }
    for path in ('scripttable.go', 'names/table.go'):
        for ref in (BASE, TIP):
            routes['GET', f'{API}/contents/{path}?ref={ref}'] = {'sha': f'{path} blob'}
    routes.update(extra or {})
    return routes


def open_pr(head_sha=HEAD, title='feat: x', body='Body.\n'):
    pr = {'number': 7, 'html_url': 'https://github.com/cplieger/langtag/pull/7', 'title': title}
    return {**pr, 'body': body, 'head': {'sha': head_sha}}


class Propose(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        write_proposal(
            Path(tmp.name),
            ['scripttable.go', 'names/table.go'],
            {'scripttable.go': b'new\n', 'names/table.go': b'names\n'},
        )
        self.proposal = cdr.Proposal(Path(tmp.name), ROW)

    def run_propose(self, routes, links=None):
        fake = FakeGitHub(routes, links)
        gh = ghrest.Client(run=fake, sleep=lambda _: None)
        return cdr.propose(gh, 'cplieger/langtag', BOT, BASE, self.proposal), fake.writes

    def with_pr(self, pr, commits, head_tree='oldtree', listed=None):
        """Routes for an open pull request whose commit listing is `commits`.
        Its detail reports as many commits as the listing holds unless `listed`
        says otherwise, which is how a listing cut by GitHub's 250-commit
        ceiling shows."""
        return base_routes(
            {
                ('GET', LISTING): [pr],
                ('GET', f'{API}/pulls/7/commits?per_page=100&page=1'): commits,
                ('GET', f'{API}/pulls/7'): {
                    'head': {'sha': pr['head']['sha']},
                    'commits': len(commits) if listed is None else listed,
                },
                ('GET', f'{API}/git/commits/{pr["head"]["sha"]}'): {'tree': {'sha': head_tree}},
            }
        )

    def refused_by_main(self, routes) -> tuple[str, list]:
        """propose through the command boundary, which is where a body it
        cannot read shows either as an annotated refusal or as a traceback
        naming no cause."""
        fake = FakeGitHub(routes)
        err = io.StringIO()
        with (
            unittest.mock.patch.object(
                ghrest, 'DEFAULT', ghrest.Client(run=fake, sleep=lambda _: None)
            ),
            redirect_stderr(err),
            redirect_stdout(io.StringIO()),
        ):
            argv = ['propose', '--repo', 'cplieger/langtag', '--base', BASE]
            argv += ['--proposal', str(self.proposal.root), '--bot', BOT]
            self.assertEqual(cdr.main(argv), 1)
        self.assertIn('::error::', err.getvalue())
        return err.getvalue(), fake.writes

    def test_a_commit_listing_the_pull_request_does_not_account_for_is_refused(self):
        """GitHub lists at most 250 commits, so the listing alone cannot say
        every commit is the bot's; a count that disagrees with the pull
        request's own is refused rather than read as all-bot."""
        routes = self.with_pr(open_pr(), [bot_commit()], listed=251)
        with self.assertRaisesRegex(cdr.RefusedError, 'reports 251 commits .* and this run read 1'):
            self.run_propose(routes)

    def test_a_head_that_moved_under_the_commit_read_is_refused(self):
        pr = open_pr()
        routes = self.with_pr(pr, [bot_commit()])
        routes['GET', f'{API}/pulls/7'] = {'head': {'sha': 'f' * 40}, 'commits': 1}
        with self.assertRaisesRegex(cdr.RefusedError, 'commits at ffff'):
            self.run_propose(routes)

    def test_a_first_proposal_opens_the_pull_request(self):
        said, writes = self.run_propose(base_routes())
        self.assertEqual(said, cdr.Outcome('opened https://github.com/cplieger/langtag/pull/9'))

        def blob(data):
            return (
                'POST',
                f'{API}/git/blobs',
                {'content': base64.b64encode(data).decode(), 'encoding': 'base64'},
            )

        def entry(path):
            return {'path': path, 'mode': '100644', 'type': 'blob', 'sha': 'blob1'}

        self.assertEqual(
            writes,
            [
                blob(b'new\n'),
                blob(b'names\n'),
                (
                    'POST',
                    f'{API}/git/trees',
                    {
                        'base_tree': 'basetree',
                        'tree': [entry('scripttable.go'), entry('names/table.go')],
                    },
                ),
                (
                    'POST',
                    f'{API}/git/commits',
                    {'message': 'feat: x', 'tree': 'newtree', 'parents': [BASE]},
                ),
                moved(cdr.ABSENT),
                (
                    'POST',
                    f'{API}/pulls',
                    {'title': 'feat: x', 'body': 'Body.\n', 'head': cdr.BRANCH, 'base': 'dev'},
                ),
            ],
        )

    def test_a_branch_left_by_a_closed_pull_request_is_moved(self):
        routes = base_routes(
            {('GET', f'{API}/git/ref/heads/{cdr.BRANCH}'): {'object': {'sha': 'd' * 40}}}
        )
        said, writes = self.run_propose(routes)
        self.assertEqual(said.text, 'opened https://github.com/cplieger/langtag/pull/9')
        self.assertEqual([w for w in writes if w[1] == 'graphql'], [moved('d' * 40)])

    def test_a_branch_answer_naming_no_commit_moves_no_ref(self):
        """Only a 404 says the branch is not there to create, and only a ref
        naming its commit says it is there to move."""
        for name, body in (
            ('an empty body', None),
            ('a null body', JSON_NULL),
            ('an object without the commit', {'object': {}}),
            ('a list of refs', [{'object': {'sha': 'd' * 40}}]),
            ('a commit that is no commit id', {'object': {'sha': 'd1'}}),
        ):
            with self.subTest(name):
                routes = base_routes({('GET', f'{API}/git/ref/heads/{cdr.BRANCH}'): body})
                err, writes = self.refused_by_main(routes)
                self.assertIn(f'heads/{cdr.BRANCH} answered no commit for the branch', err)
                self.assertFalse([w for w in writes if w[1] == 'graphql' or '/pulls' in w[1]])

    def test_an_open_bot_pull_request_is_updated(self):
        said, writes = self.run_propose(self.with_pr(open_pr(), [bot_commit()]))
        self.assertEqual(said.text, 'updated https://github.com/cplieger/langtag/pull/7')
        self.assertEqual(
            [w[:2] for w in writes][-3:],
            [
                ('POST', f'{API}/git/commits'),
                ('POST', 'graphql'),
                ('PATCH', f'{API}/pulls/7'),
            ],
        )
        self.assertEqual(writes[-2], moved(HEAD))
        self.assertEqual(writes[-1][2], {'title': 'feat: x', 'body': 'Body.\n'})

    def test_an_open_pull_request_with_the_same_change_gets_no_commit(self):
        routes = self.with_pr(open_pr(), [bot_commit()], head_tree='newtree')
        said, writes = self.run_propose(routes)
        self.assertEqual(
            said.text, 'https://github.com/cplieger/langtag/pull/7 already proposes this change'
        )
        self.assertEqual(
            [w[:2] for w in writes],
            [
                ('POST', f'{API}/git/blobs'),
                ('POST', f'{API}/git/blobs'),
                ('POST', f'{API}/git/trees'),
            ],
        )

    def test_an_open_pull_request_with_the_same_files_gets_the_new_text(self):
        routes = self.with_pr(open_pr(body='Old.\n'), [bot_commit()], head_tree='newtree')
        said, writes = self.run_propose(routes)
        self.assertEqual(
            said.text, 'updated the text of https://github.com/cplieger/langtag/pull/7'
        )
        self.assertEqual(
            writes[-1], ('PATCH', f'{API}/pulls/7', {'title': 'feat: x', 'body': 'Body.\n'})
        )
        self.assertFalse([w for w in writes if w[1].endswith(('/git/commits', 'graphql'))])

    def test_an_open_pull_request_carrying_someone_elses_commit_is_left_alone(self):
        commits = [
            bot_commit(),
            {'sha': 'e' * 40, 'author': {'login': 'cplieger'}},
            {'sha': 'f' * 40, 'author': None},
        ]
        said, writes = self.run_propose(self.with_pr(open_pr(), commits))
        self.assertEqual(
            said,
            cdr.Outcome(
                'https://github.com/cplieger/langtag/pull/7 carries commits by (unknown), '
                'cplieger, so it is left as it is and this run proposes nothing',
                warning=True,
            ),
        )
        self.assertEqual(writes, [])

    def test_a_base_still_in_the_base_branch_history_is_proposed_on(self):
        for status in ('identical', 'ahead'):
            with self.subTest(status):
                routes = base_routes()
                routes['GET', f'{API}/compare/{BASE}...{TIP}?per_page=1'] = {'status': status}
                said, writes = self.run_propose(routes)
                self.assertEqual(said.text, 'opened https://github.com/cplieger/langtag/pull/9')
                self.assertIn(
                    (
                        'POST',
                        f'{API}/git/commits',
                        {'message': 'feat: x', 'tree': 'newtree', 'parents': [BASE]},
                    ),
                    writes,
                )

    def test_a_base_gone_from_the_base_branch_history_writes_nothing(self):
        for status in ('diverged', 'behind', 'gone'):
            with self.subTest(status):
                routes = self.with_pr(open_pr(), [bot_commit()])
                compare = 'GET', f'{API}/compare/{BASE}...{TIP}?per_page=1'
                if status == 'gone':
                    del routes[compare]
                else:
                    routes[compare] = {'status': status}
                fake = FakeGitHub(routes)
                gh = ghrest.Client(run=fake, sleep=lambda _: None)
                with self.assertRaisesRegex(
                    cdr.RefusedError, f'{BASE} is not in the history of dev \\({status}\\)'
                ):
                    cdr.propose(gh, 'cplieger/langtag', BOT, BASE, self.proposal)
                self.assertEqual(fake.writes, [])

    def test_a_missing_base_branch_writes_nothing(self):
        routes = base_routes()
        del routes['GET', f'{API}/git/ref/heads/dev']
        fake = FakeGitHub(routes)
        gh = ghrest.Client(run=fake, sleep=lambda _: None)
        with self.assertRaisesRegex(cdr.RefusedError, 'langtag has no dev branch to propose to'):
            cdr.propose(gh, 'cplieger/langtag', BOT, BASE, self.proposal)
        self.assertEqual(fake.writes, [])

    def test_a_base_branch_tip_that_is_no_commit_id_writes_nothing_and_names_it(self):
        """The tip is put into the compare path and the object reads, so a
        value of any other shape would be read as a commit it is not."""
        for name, sha in (('a JSON number', int('1' * 40)), ('a short id', 'd' * 7)):
            routes = base_routes({('GET', f'{API}/git/ref/heads/dev'): {'object': {'sha': sha}}})
            with self.subTest(name):
                err, writes = self.refused_by_main(routes)
                self.assertIn('answered no commit for the branch', err)
                self.assertEqual(writes, [])

    def test_a_base_commit_naming_no_tree_writes_nothing_and_names_it(self):
        """Indexing a single resource for its field raises past main's
        handlers, so the step would end in a traceback with no cause logged."""
        for name, body in (
            ('an object without the key', {'sha': BASE}),
            ('a tree that is not an object', {'tree': 'basetree'}),
            ('a list', [{'tree': {'sha': 'basetree'}}]),
        ):
            with self.subTest(name):
                routes = base_routes({('GET', f'{API}/git/commits/{BASE}'): body})
                err, writes = self.refused_by_main(routes)
                self.assertIn(f'GET {API}/git/commits/{BASE} answered no commit tree', err)
                self.assertEqual(writes, [])

    def test_a_comparison_naming_no_status_writes_nothing_and_names_it(self):
        compare = 'GET', f'{API}/compare/{BASE}...{TIP}?per_page=1'
        for name, body in (
            ('an object without the key', {'ahead_by': 1}),
            ('a status that is not text', {'status': ['ahead']}),
            ('a list', [{'status': 'ahead'}]),
        ):
            with self.subTest(name):
                err, writes = self.refused_by_main(base_routes({compare: body}))
                self.assertIn(f'GET {compare[1]} answered no comparison status', err)
                self.assertEqual(writes, [])

    def test_a_head_commit_naming_no_tree_proposes_nothing_and_names_it(self):
        head = HEAD
        for name, body in (
            ('an object without the key', {'sha': head}),
            ('a tree that is not an object', {'tree': 'oldtree'}),
            ('a list', [{'tree': {'sha': 'oldtree'}}]),
        ):
            with self.subTest(name):
                routes = self.with_pr(open_pr(head_sha=head), [bot_commit()])
                routes['GET', f'{API}/git/commits/{head}'] = body
                err, writes = self.refused_by_main(routes)
                self.assertIn(f'GET {API}/git/commits/{head} answered no commit tree', err)
                self.assertFalse([w for w in writes if w[1].endswith(('/git/commits', '/pulls'))])
                self.assertFalse([w for w in writes if w[1] == 'graphql'])

    def test_a_base_branch_edit_to_a_proposed_path_writes_nothing(self):
        routes = self.with_pr(open_pr(), [bot_commit()])
        routes['GET', f'{API}/contents/scripttable.go?ref={TIP}'] = {'sha': 'by hand'}
        del routes['GET', f'{API}/contents/names/table.go?ref={TIP}']
        fake = FakeGitHub(routes)
        gh = ghrest.Client(run=fake, sleep=lambda _: None)
        with self.assertRaisesRegex(
            cdr.RefusedError,
            re.escape(
                'dev changed scripttable.go (scripttable.go blob to by hand), names/table.go'
                f' (names/table.go blob to absent) since {BASE}, the commit the refresh ran on,'
                " which the proposal would overwrite. Run cplieger/langtag's community-data-refresh.yaml"
            ),
        ):
            cdr.propose(gh, 'cplieger/langtag', BOT, BASE, self.proposal)
        self.assertEqual(fake.writes, [])

    def test_a_pull_request_left_alone_warns_on_the_run(self):
        left = cdr.Outcome('https://github.com/cplieger/langtag/pull/7 is left', warning=True)
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / 'summary'
            out = io.StringIO()
            with (
                unittest.mock.patch.object(cdr, 'propose', return_value=left),
                unittest.mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}),
                redirect_stdout(out),
            ):
                argv = ['propose', '--repo', 'cplieger/langtag', '--base', BASE]
                argv += ['--proposal', str(self.proposal.root), '--bot', BOT]
                self.assertEqual(cdr.main(argv), 0)
            self.assertEqual(out.getvalue(), f'::warning::{left.text}\n')
            self.assertEqual(summary.read_text(), left.text + '\n')

    def pr_routes(self, pr, commits=None, head_tree='oldtree'):
        """with_pr's routes for a well-formed open pull request, with `pr` as
        the one the listing answers, so a field missing from it is reached at
        the line that reads it rather than at a 404 on a path built from it."""
        if commits is None:
            commits = [bot_commit()]
        routes = self.with_pr(open_pr(), commits, head_tree=head_tree)
        routes['GET', LISTING] = [pr]
        return routes

    def test_a_pull_request_listing_that_is_no_list_is_refused(self):
        """open_prs[0] reads an object body as a key and an empty body as a
        subscript of None, both past main's handlers."""
        for name, body in (
            ('an object', {'message': 'x'}),
            ('an empty body', None),
            ('a list of something else', ['x']),
        ):
            with self.subTest(name):
                err, writes = self.refused_by_main(base_routes({('GET', LISTING): body}))
                self.assertIn('answered no list of open pull requests', err)
                self.assertEqual(writes, [])

    def test_an_open_pull_request_missing_a_field_this_job_writes_against(self):
        """Each field is indexed somewhere in propose, one of them only after
        the branch has been written, so the refusal belongs at the read."""

        def without(key):
            return {k: v for k, v in open_pr().items() if k != key}

        for name, pr, want in (
            ('no number', without('number'), 'answered no pull request number'),
            ('a number that is text', {**open_pr(), 'number': '7'}, 'no pull request number'),
            ('no head commit', {**open_pr(), 'head': {}}, 'no pull request head commit'),
            ('a head that is no object', {**open_pr(), 'head': []}, 'no pull request head commit'),
            ('no url', without('html_url'), 'answered no pull request url'),
            ('no title', without('title'), 'answered no pull request title'),
            ('a body that is no text', {**open_pr(), 'body': {'x': 1}}, 'no pull request body'),
        ):
            with self.subTest(name):
                err, writes = self.refused_by_main(self.pr_routes(pr, head_tree='newtree'))
                self.assertIn(want, err)
                self.assertEqual(writes, [])

    def test_a_commit_listing_item_that_is_no_object_is_refused(self):
        routes = self.pr_routes(open_pr())
        routes['GET', f'{API}/pulls/7/commits?per_page=100&page=1'] = ['c1']
        err, writes = self.refused_by_main(routes)
        self.assertIn('answered no list of commits', err)
        self.assertEqual(writes, [])

    def test_a_pull_request_detail_that_is_no_object_is_refused(self):
        """The count check reads the detail's head and commit count, so a body
        that is no object answers neither and the counts cannot agree."""
        routes = self.pr_routes(open_pr())
        routes['GET', f'{API}/pulls/7'] = ['x']
        err, writes = self.refused_by_main(routes)
        self.assertIn('reports None commits at None', err)
        self.assertEqual(writes, [])

    def test_a_push_since_the_authorship_check_is_not_overwritten(self):
        """The branch moves only while it is still the head the check judged;
        GitHub refusing that answers in a 200 body, which is no move."""
        for name, body in (
            ('a stale head', {'data': {'updateRefs': None}, 'errors': [{'message': 'stale'}]}),
            ('no update', {'data': {'updateRefs': None}}),
            ('an empty body', None),
        ):
            with self.subTest(name):
                routes = self.with_pr(open_pr(), [bot_commit()])
                routes['POST', 'graphql'] = body
                err, writes = self.refused_by_main(routes)
                self.assertIn(f'{cdr.BRANCH} was not moved from {HEAD} to {NEW}', err)
                self.assertEqual(writes[-1], moved(HEAD))

    def test_a_repository_answering_no_id_moves_no_branch(self):
        for name, body in (('no id', {'name': 'langtag'}), ('a list', [{'node_id': 'R'}])):
            with self.subTest(name):
                err, writes = self.refused_by_main(base_routes({('GET', API): body}))
                self.assertIn(f'GET {API} answered no repository id', err)
                self.assertFalse([w for w in writes if w[1] == 'graphql' or '/pulls' in w[1]])

    def test_a_pull_request_on_a_later_listing_page_is_checked(self):
        """A first page holding none is not "no pull request": opening a second
        one would skip the authorship check on the first."""
        routes = self.with_pr(open_pr(), [bot_commit()])
        later = LISTING.replace('&page=1', '&after=p2')
        routes['GET', LISTING], routes['GET', later] = [], [open_pr()]
        said, writes = self.run_propose(routes, {LISTING: f'https://api.github.com/{later}'})
        self.assertEqual(said.text, 'updated https://github.com/cplieger/langtag/pull/7')
        self.assertIn(moved(HEAD), writes)
        self.assertFalse([w for w in writes if w[:2] == ('POST', f'{API}/pulls')])

    def test_a_commit_listing_row_naming_no_commit_id_is_refused(self):
        """A row without its id would count as one more distinct commit."""
        for name, row in (
            ('no sha', {'author': {'login': BOT}}),
            ('a sha that is no text', {'sha': 1, 'author': {'login': BOT}}),
            ('a sha that is no commit id', {'sha': 'c1', 'author': {'login': BOT}}),
        ):
            with self.subTest(name):
                routes = self.pr_routes(open_pr(), commits=[bot_commit(), row])
                err, writes = self.refused_by_main(routes)
                self.assertIn('answered a commit with no commit id', err)
                self.assertEqual(writes, [])

    def test_a_commit_listing_without_the_head_is_refused(self):
        routes = self.pr_routes(open_pr(), commits=[bot_commit('e' * 40)])
        err, writes = self.refused_by_main(routes)
        self.assertIn(f'does not hold {HEAD}, the head of', err)
        self.assertEqual(writes, [])

    def test_a_commit_count_that_is_no_integer_is_refused(self):
        """True and 1.0 both equal one, so only an exact integer is a count."""
        for counted in (True, 1.0, '1'):
            with self.subTest(counted):
                routes = self.pr_routes(open_pr())
                routes['GET', f'{API}/pulls/7'] = {'head': {'sha': HEAD}, 'commits': counted}
                err, writes = self.refused_by_main(routes)
                self.assertIn(f'reports {counted} commits at {HEAD}', err)
                self.assertEqual(writes, [])

    def test_a_pull_request_head_that_is_no_commit_id_is_refused(self):
        err, writes = self.refused_by_main(self.pr_routes({**open_pr(), 'head': {'sha': 'h1'}}))
        self.assertIn('answered no pull request head commit', err)
        self.assertEqual(writes, [])

    def test_a_branch_ref_naming_no_commit_is_refused(self):
        for name, body in (
            ('an object without the commit', {'object': {}}),
            ('an object whose object is a list', {'object': []}),
            ('a list of refs', [{'object': {'sha': TIP}}]),
        ):
            with self.subTest(name):
                routes = base_routes({('GET', f'{API}/git/ref/heads/dev'): body})
                err, writes = self.refused_by_main(routes)
                self.assertIn('answered no commit for the branch', err)
                self.assertEqual(writes, [])

    def test_a_contents_answer_naming_no_object_id_is_refused(self):
        for name, body in (('an object without it', {}), ('a list of entries', [{'sha': 'x'}])):
            with self.subTest(name):
                path = f'{API}/contents/scripttable.go?ref={BASE}'
                err, writes = self.refused_by_main(base_routes({('GET', path): body}))
                self.assertIn(f'GET {path} answered no object id', err)
                self.assertEqual(writes, [])

    def test_a_path_absent_at_the_base_and_unread_at_the_tip_is_refused(self):
        """A 404 is the one answer of absence, so a tip answering no object
        cannot pass for the same absence the base reported."""
        for name, body in (('an empty body', None), ('a null body', JSON_NULL)):
            with self.subTest(name):
                tip = f'{API}/contents/scripttable.go?ref={TIP}'
                routes = base_routes({('GET', tip): body})
                del routes['GET', f'{API}/contents/scripttable.go?ref={BASE}']
                err, writes = self.refused_by_main(routes)
                self.assertIn(f'GET {tip} answered no object id', err)
                self.assertEqual(writes, [])

    def test_a_write_answer_naming_no_id_or_url_is_refused(self):
        """Each of these is a POST, so the refusal is diagnosed after the write
        it reports; the write before it is still logged."""
        for name, route, want in (
            ('a blob', ('POST', f'{API}/git/blobs'), 'answered no blob id'),
            ('a tree', ('POST', f'{API}/git/trees'), 'answered no tree id'),
            ('a commit', ('POST', f'{API}/git/commits'), 'answered no commit id'),
            ('a pull request', ('POST', f'{API}/pulls'), 'answered no pull request url'),
        ):
            for shape, body in (('an object without it', {}), ('an empty body', None)):
                with self.subTest(f'{name}, {shape}'):
                    err, _ = self.refused_by_main(base_routes({route: body}))
                    self.assertIn(want, err)

    def test_the_command_writes_nothing_for_an_unchanged_proposal(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proposal(Path(tmp), [], title=None, body=None)
            out = io.StringIO()
            with (
                unittest.mock.patch.object(cdr, 'propose', side_effect=AssertionError),
                redirect_stdout(out),
            ):
                argv = ['propose', '--repo', 'cplieger/langtag', '--base', BASE, '--proposal', tmp]
                self.assertEqual(cdr.main([*argv, '--bot', BOT]), 0)
            self.assertEqual(out.getvalue(), 'no change\n')

    def test_the_command_refuses_an_unlisted_repository(self):
        err = io.StringIO()
        argv = ['propose', '--repo', 'cplieger/nope', '--base', BASE]
        argv += ['--proposal', str(self.proposal.root), '--bot', BOT]
        with (
            unittest.mock.patch.object(cdr, 'propose', side_effect=AssertionError),
            redirect_stderr(err),
        ):
            self.assertEqual(cdr.main(argv), 1)
        self.assertIn("repo 'cplieger/nope' is not refreshed", err.getvalue())


GIT_ENV = {
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@example.invalid',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@example.invalid',
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_CONFIG_NOSYSTEM': '1',
}


class GitGitHub:
    """`gh api -i` over a real git repository: the git data, refs, contents and
    compare endpoints propose calls act on it, so git, not a route table,
    decides what the proposal commit holds and whether its pull request merges."""

    def __init__(self, root: Path):
        self.root = root
        self.pulls = []
        self.writes = []
        self.git('init', '-q', '-b', 'dev')

    def git(self, *args, stdin=None, env=None, check=True) -> str:
        return (
            subprocess.run(
                ['git', *args],
                cwd=self.root,
                input=stdin,
                capture_output=True,
                check=check,
                env={**os.environ, **GIT_ENV, **(env or {})},
            )
            .stdout.decode()
            .strip()
        )

    def commit(self, files: dict[str, bytes | None]) -> str:
        """A commit writing `files` (None deletes one) on dev's tip, or a root
        commit when dev is gone; dev moves to it."""
        parent = self.git('rev-parse', '-q', '--verify', 'dev', check=False)
        index = {'GIT_INDEX_FILE': str(self.root / '.git' / 'test-index')}
        self.git('read-tree', *([parent] if parent else ['--empty']), env=index)
        for path, data in files.items():
            if data is None:
                self.git('update-index', '--force-remove', path, env=index)
                continue
            blob = self.git('hash-object', '-w', '--stdin', stdin=data)
            self.git('update-index', '--add', '--cacheinfo', f'100644,{blob},{path}', env=index)
        tree = self.git('write-tree', env=index)
        sha = self.git('commit-tree', tree, *(['-p', parent] if parent else []), '-m', 'c')
        self.git('update-ref', 'refs/heads/dev', sha)
        return sha

    def mergeable(self) -> bool:
        merge = ['merge-tree', '--write-tree', 'dev', cdr.BRANCH]
        return (
            subprocess.run(
                ['git', *merge], cwd=self.root, capture_output=True, check=False
            ).returncode
            == 0
        )

    def update_refs(self, v) -> dict:
        """updateRefs on the one ref it names: git's own expected-old-value
        check, all zeros for a ref that must not exist, decides whether it moves."""
        moved = subprocess.run(
            ['git', 'update-ref', v['ref'], v['after'], v['before']],
            cwd=self.root,
            capture_output=True,
            check=False,
        )
        if moved.returncode:
            return {'data': {'updateRefs': None}, 'errors': [{'message': 'stale beforeOid'}]}
        return {'data': {'updateRefs': {'clientMutationId': None}}}

    def answer(self, method, path, body, headers):
        git = path.removeprefix(f'{API}/git/')
        if (method, path) == ('GET', LISTING):
            return self.pulls
        if (method, path) == ('GET', API):
            return {'node_id': 'R_langtag'}
        if method == 'GET' and (
            m := re.fullmatch(rf'{API}/compare/(\w+)\.\.\.(\w+)\?per_page=1', path)
        ):
            base, dev = m[1], m[2]
            ancestor = self.git('merge-base', base, dev, check=False)
            if not ancestor:
                return None
            if base == dev:
                return {'status': 'identical'}
            if ancestor in (base, dev):
                return {'status': 'ahead' if ancestor == base else 'behind'}
            return {'status': 'diverged'}
        if method == 'GET' and (m := re.fullmatch(rf'{API}/contents/(.+)\?ref=(\w+)', path)):
            sha = self.git('rev-parse', '-q', '--verify', f'{m[2]}:{m[1]}', check=False)
            if not sha:
                return None
            # The default media type answers a folder as the list of its entries:
            # https://docs.github.com/en/rest/repos/contents
            folder = self.git('cat-file', '-t', sha) == 'tree'
            if folder and 'Accept: application/vnd.github.object+json' not in headers:
                return [{'sha': e.split()[2]} for e in self.git('ls-tree', sha).splitlines()]
            return {'sha': sha}
        if method == 'GET' and git.startswith('commits/'):
            return {
                'tree': {'sha': self.git('rev-parse', git.removeprefix('commits/') + '^{tree}')}
            }
        if method == 'GET' and git.startswith('ref/heads/'):
            sha = self.git('rev-parse', '-q', '--verify', 'refs/' + git[4:], check=False)
            return {'object': {'sha': sha}} if sha else None
        if (method, git) == ('POST', 'blobs'):
            data = base64.b64decode(body['content'])
            return {'sha': self.git('hash-object', '-w', '--stdin', stdin=data)}
        if (method, git) == ('POST', 'trees'):
            index = {'GIT_INDEX_FILE': str(self.root / '.git' / 'api-index')}
            self.git('read-tree', body['base_tree'], env=index)
            for e in body['tree']:
                info = f'{e["mode"]},{e["sha"]},{e["path"]}'
                self.git('update-index', '--add', '--cacheinfo', info, env=index)
            return {'sha': self.git('write-tree', env=index)}
        if (method, git) == ('POST', 'commits'):
            parents = [a for p in body['parents'] for a in ('-p', p)]
            return {'sha': self.git('commit-tree', body['tree'], *parents, '-m', body['message'])}
        if (method, path) == ('POST', 'graphql'):
            return self.update_refs(body['variables'])
        if method == 'POST' and path == f'{API}/pulls':
            self.pulls.append({**body, 'number': 9, 'html_url': 'https://example.invalid/9'})
            return self.pulls[-1]
        return None

    def __call__(self, args, stdin=None, timeout=None):
        method = args[args.index('-X') + 1] if '-X' in args else 'GET'
        path = (args[args.index('--input') - 1] if '--input' in args else args[-1]).removeprefix(
            'https://api.github.com/'
        )
        body = json.loads(stdin) if stdin else None
        headers = [args[i + 1] for i, a in enumerate(args) if a == '-H']
        if method != 'GET':
            self.writes.append((method, path))
        out = self.answer(method, path, body, headers)
        return reply(404, {'message': 'Not Found'}) if out is None else reply(200, out)


class ProposeOnGit(unittest.TestCase):
    """The proposal commit sits on the refresh's commit and goes ahead only
    while dev still holds that commit and every proposed path as it was."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'repo').mkdir()
        self.gh = GitGitHub(root / 'repo')
        self.root = self.gh.commit({'README.md': b'readme\n'})
        self.base = self.gh.commit({'scripttable.go': b'one\ntwo\nthree\n'})
        write_proposal(root / 'p', ['scripttable.go'], {'scripttable.go': b'one\ntwo\n3\n'})
        self.proposal = cdr.Proposal(root / 'p', ROW)

    def propose(self):
        gh = ghrest.Client(run=self.gh, sleep=lambda _: None)
        return cdr.propose(gh, 'cplieger/langtag', BOT, self.base, self.proposal)

    def refused(self, want: str):
        with self.assertRaisesRegex(cdr.RefusedError, want):
            self.propose()
        self.assertEqual(self.gh.writes, [])

    def test_a_branch_pushed_after_its_read_is_not_overwritten(self):
        """git's own expected-old-value check is what refuses, as updateRefs'
        beforeOid does, so the push made between the read and the write stays."""
        self.gh.git('update-ref', f'refs/heads/{cdr.BRANCH}', self.root)
        answer = self.gh.answer

        def push_after_read(method, path, body, headers):
            out = answer(method, path, body, headers)
            if (method, path) == ('GET', f'{API}/git/ref/heads/{cdr.BRANCH}'):
                self.gh.git('update-ref', f'refs/heads/{cdr.BRANCH}', self.base)
            return out

        self.gh.answer = push_after_read
        with self.assertRaisesRegex(cdr.RefusedError, f'was not moved from {self.root}'):
            self.propose()
        self.assertEqual(self.gh.git('rev-parse', cdr.BRANCH), self.base)
        self.assertEqual(self.gh.writes[-1], ('POST', 'graphql'))

    def test_dev_moved_on_an_unlisted_path_proceeds_and_merges(self):
        self.gh.commit({'README.md': b'edited\n'})
        self.assertEqual(self.propose().text, 'opened https://example.invalid/9')
        self.assertEqual(self.gh.git('rev-parse', f'{cdr.BRANCH}^'), self.base)
        self.assertTrue(self.gh.mergeable())

    def test_dev_edited_a_listed_path_elsewhere_in_the_file_is_refused(self):
        was = self.gh.git('rev-parse', f'{self.base}:scripttable.go')
        self.gh.commit({'scripttable.go': b'1\ntwo\nthree\n'})
        now = self.gh.git('rev-parse', 'dev:scripttable.go')
        self.refused(re.escape(f'dev changed scripttable.go ({was} to {now}) since {self.base}'))

    def test_dev_deleted_a_listed_path_is_refused(self):
        was = self.gh.git('rev-parse', f'{self.base}:scripttable.go')
        self.gh.commit({'scripttable.go': None})
        self.refused(re.escape(f'dev changed scripttable.go ({was} to absent)'))

    def test_dev_replaced_a_listed_path_with_a_folder_is_refused(self):
        was = self.gh.git('rev-parse', f'{self.base}:scripttable.go')
        self.gh.commit({'scripttable.go': None, 'scripttable.go/x.go': b'x\n'})
        now = self.gh.git('rev-parse', 'dev:scripttable.go')
        self.refused(re.escape(f'dev changed scripttable.go ({was} to {now})'))

    def test_dev_rewritten_from_a_shared_commit_is_refused(self):
        self.gh.git('update-ref', 'refs/heads/dev', self.root)
        self.gh.commit({'scripttable.go': b'one\ntwo\nthree\n', 'README.md': b'again\n'})
        self.refused(r'is not in the history of dev \(diverged\)')

    def test_dev_rewritten_from_no_shared_commit_is_refused(self):
        self.gh.git('update-ref', '-d', 'refs/heads/dev')
        self.gh.commit({'scripttable.go': b'one\ntwo\nthree\n'})
        self.refused(r'is not in the history of dev \(gone\), so it was rewritten')

    def test_the_proposal_commit_changes_only_its_listed_paths(self):
        self.gh.commit({'README.md': b'edited\n', 'names/table.go': b'n\n'})
        self.propose()
        changed = self.gh.git('diff', '--name-only', self.base, cdr.BRANCH).split()
        self.assertEqual(changed, self.proposal.changes)


RUNS = (
    f'{API}/actions/workflows/{cdr.WORKFLOW}/runs'
    '?branch=dev&status=completed&exclude_pull_requests=true&per_page=100&page=1'
)


def a_run(run_id=41, **kw):
    run = {
        'id': run_id,
        'event': 'schedule',
        'head_branch': 'dev',
        'head_sha': BASE,
        'head_repository': {'full_name': 'cplieger/langtag'},
        'conclusion': 'success',
        'html_url': f'https://github.com/cplieger/langtag/actions/runs/{run_id}',
    }
    return {**run, **kw}


def runs_page(runs, total=None):
    """A workflow-run listing page, its total_count the runs it holds unless
    `total` says otherwise."""
    return {'total_count': len(runs) if total is None else total, 'workflow_runs': runs}


def artifacts_of(run_id, api=API):
    return f'{api}/actions/runs/{run_id}/artifacts?name=community-data-refresh&per_page=100&page=1'


def an_artifact(**kw):
    return {'id': 9, 'name': 'community-data-refresh', 'expired': False, **kw}


def as_owner(owner, text):
    """`text`, a path or route key under cplieger, under `owner` instead."""
    return text.replace('repos/cplieger/', f'repos/{owner}/').replace(
        'head=cplieger:', f'head={owner}:'
    )


class Locate(unittest.TestCase):
    def locate(self, runs, artifacts=None, later=None, art_later=None):
        """locate over `runs`, each run holding a live proposal unless
        `artifacts` maps its id to another artifact list. `later` is a second
        page of runs the first advertises, and `art_later` a second page of a
        run's artifacts, so a decision made off page one alone shows; a run
        mapped to None there advertises a second page that answers 404."""
        routes = {('GET', RUNS): runs_page(runs, len(runs) + len(later or []))}
        links = {}
        if later is not None:
            second = RUNS.replace('&page=1', '&after=t2')
            routes['GET', second] = runs_page(later, len(runs) + len(later))
            links[RUNS] = f'https://api.github.com/{second}'
        for r in runs + (later or []):
            listed = (artifacts or {}).get(r['id'], [an_artifact()])
            first = artifacts_of(r['id'])
            routes['GET', first] = {'total_count': len(listed), 'artifacts': listed}
            if art_later is not None and r['id'] in art_later:
                second = first.replace('&page=1', '&after=t2')
                if art_later[r['id']] is not None:
                    routes['GET', second] = {'artifacts': art_later[r['id']]}
                links[first] = f'https://api.github.com/{second}'
        fake = FakeGitHub(routes, links)
        return cdr.locate(
            ghrest.Client(run=fake, sleep=lambda _: None), 'cplieger/langtag'
        ), fake.writes

    def test_a_matching_run_on_a_later_page_is_found(self):
        """Page one holding only other branches' runs is not "no run": the
        listing was reported empty of refresh runs off its first page alone."""
        run, _ = self.locate([a_run(3, head_branch='other')], later=[a_run(8)])
        self.assertEqual(run, cdr.Run(8, BASE, a_run(8)['html_url']))

    def test_no_run_is_a_fact_about_the_whole_listing(self):
        with self.assertRaisesRegex(cdr.RefusedError, 'has no completed .* run on dev'):
            self.locate([a_run(3, head_branch='other')], later=[a_run(4, head_branch='other')])

    def test_a_live_artifact_on_a_later_page_is_not_an_expired_proposal(self):
        run, _ = self.locate(
            [a_run(7)],
            artifacts={7: [an_artifact(expired=True)]},
            art_later={7: [an_artifact(id=10)]},
        )
        self.assertEqual(run.id, 7)

    def test_a_live_artifact_ends_the_artifact_listing(self):
        """A page past the one holding the live proposal is never asked for, so
        its failure cannot refuse a run that holds one."""
        run, _ = self.locate([a_run(7)], art_later={7: None})
        self.assertEqual(run.id, 7)

    def test_a_failing_artifact_page_before_any_live_one_raises(self):
        with self.assertRaises(ghrest.NotFoundError):
            self.locate([a_run(7)], artifacts={7: [an_artifact(expired=True)]}, art_later={7: None})

    def test_an_artifact_page_that_is_no_envelope_raises(self):
        for body in ([an_artifact()], {'total_count': 1}, None):
            with self.subTest(body=body):
                fake = FakeGitHub({('GET', artifacts_of(7)): body})
                gh = ghrest.Client(run=fake, sleep=lambda _: None)
                with self.assertRaisesRegex(ghrest.ApiError, 'the page is not'):
                    cdr.check_proposal_held(gh, 'cplieger/langtag', cdr.Run(7, BASE, 'u'))

    def test_the_newest_run_of_the_base_branch_is_read(self):
        runs = [
            a_run(1, event='pull_request', conclusion='failure'),
            a_run(2, event='push'),
            a_run(3, head_branch='other'),
            a_run(4, head_repository={'full_name': 'someone/langtag'}),
            a_run(5, event='workflow_dispatch', head_sha='e' * 40),
            a_run(6),
        ]
        run, writes = self.locate(runs)
        self.assertEqual(run, cdr.Run(5, 'e' * 40, a_run(5)['html_url']))
        self.assertEqual(writes, [])

    def test_a_failed_newest_run_is_refused_rather_than_an_older_one_read(self):
        with self.assertRaisesRegex(
            cdr.RefusedError, r'runs/7 concluded failure, so it proposes nothing'
        ):
            self.locate([a_run(7, conclusion='failure'), a_run(6)])

    def test_a_run_whose_proposal_is_gone_is_refused_rather_than_an_older_one_read(self):
        url = re.escape(a_run(7)['html_url'])
        first = re.escape(
            "Run cplieger/langtag's community-data-refresh.yaml first, then this workflow"
        )
        expired = f"community-data-refresh artifact of cplieger/langtag's newest refresh run {url} has expired"
        for name, listed, want in (
            ('no artifact', [], f'{url} uploaded no community-data-refresh artifact'),
            (
                'only another name',
                [an_artifact(name='other')],
                f'{url} uploaded no community-data-refresh artifact',
            ),
            ('expired', [an_artifact(expired=True)], expired),
            ('no expiry state', [{'id': 9, 'name': 'community-data-refresh'}], expired),
        ):
            with (
                self.subTest(name),
                self.assertRaisesRegex(cdr.RefusedError, f'{want}\\. {first}\\Z'),
            ):
                self.locate([a_run(7), a_run(6)], {7: listed})

    def test_a_run_holding_its_proposal_is_read(self):
        run, _ = self.locate([a_run(7)], {7: [an_artifact(name='other'), an_artifact()]})
        self.assertEqual(run, cdr.Run(7, BASE, a_run(7)['html_url']))

    def test_the_artifact_checked_is_the_one_the_workflow_downloads(self):
        steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['propose']['steps']
        (download,) = [s for s in steps if s['name'] == 'Download the proposal']
        self.assertEqual(download['with']['name'], cdr.ARTIFACT)

    def test_refusals(self):
        for name, runs, want in (
            (
                'no run',
                [a_run(1, event='pull_request')],
                'langtag has no completed community-data-refresh.yaml run on dev',
            ),
            ('no commit', [a_run(head_sha='HEAD')], 'names no run id and commit'),
            ('a commit and a newline', [a_run(head_sha=f'{BASE}\n')], 'names no run id and commit'),
            ('no id', [a_run(run_id='41')], 'names no run id and commit'),
        ):
            with self.subTest(name), self.assertRaisesRegex(cdr.RefusedError, want):
                self.locate(runs)

    def test_an_unusable_continuation_is_an_annotated_refusal_not_a_traceback(self):
        """LinkError and PageCapError are ghrest.ApiError subclasses, so the
        command boundary translates them or the step ends in a traceback and the
        log names no cause."""
        fake = FakeGitHub(
            {('GET', RUNS): runs_page([a_run(3, head_branch='other')])},
            {RUNS: 'https://evil.example/steal?t=1'},
        )
        err = io.StringIO()
        with (
            unittest.mock.patch.object(
                ghrest, 'DEFAULT', ghrest.Client(run=fake, sleep=lambda _: None)
            ),
            redirect_stderr(err),
            redirect_stdout(io.StringIO()),
        ):
            self.assertEqual(cdr.main(['locate', '--repo', 'cplieger/langtag']), 1)
        self.assertIn('::error::', err.getvalue())
        self.assertIn('evil.example', err.getvalue())

    def test_a_page_carrying_no_list_of_runs_is_an_annotated_refusal(self):
        """Indexing a page body for its key raises past main's handlers, so the
        step would end in a traceback with no cause in the log. Page one carried
        the shape before this listing was walked; a later page is new."""
        second = RUNS.replace('&page=1', '&after=t2')
        for name, body, want in (
            (
                'an object without the key',
                {'total_count': 1},
                "not an object with a 'workflow_runs'",
            ),
            ('a list', [a_run(8)], "not an object with a 'workflow_runs'"),
            ('no total count', {'workflow_runs': [a_run(8)]}, 'not a workflow-run listing'),
            (
                'a total count that is text',
                runs_page([a_run(8)], '2'),
                'not a workflow-run listing',
            ),
        ):
            fake = FakeGitHub(
                {
                    ('GET', RUNS): runs_page([a_run(3, head_branch='other')], 2),
                    ('GET', second): body,
                },
                {RUNS: f'https://api.github.com/{second}'},
            )
            err = io.StringIO()
            with (
                self.subTest(name),
                unittest.mock.patch.object(
                    ghrest, 'DEFAULT', ghrest.Client(run=fake, sleep=lambda _: None)
                ),
                redirect_stderr(err),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cdr.main(['locate', '--repo', 'cplieger/langtag']), 1)
            self.assertIn('::error::', err.getvalue())
            self.assertIn(want, err.getvalue())

    def test_a_run_field_of_another_type_is_an_annotated_refusal(self):
        """Each field locate reads is held to the type it is used as: the event
        to text before it is looked up among EVENTS, the id to an int that is
        no bool, and the commit to text before it is matched and passed on."""
        for name, run, want in (
            ('an event that is a list', a_run(event=[]), 'answered a workflow run with no event'),
            ('no event', {k: v for k, v in a_run().items() if k != 'event'}, 'with no event'),
            ('an id that is a bool', a_run(run_id=True), 'names no run id and commit'),
            ('a commit that is a number', a_run(head_sha=int('1' * 40)), 'names no run id'),
            ('a commit that is a list', a_run(head_sha=[BASE]), 'names no run id and commit'),
        ):
            fake = FakeGitHub(
                {
                    ('GET', RUNS): runs_page([run]),
                    ('GET', artifacts_of(run.get('id'))): {'artifacts': [an_artifact()]},
                }
            )
            err, out = io.StringIO(), io.StringIO()
            with (
                self.subTest(name),
                unittest.mock.patch.object(
                    ghrest, 'DEFAULT', ghrest.Client(run=fake, sleep=lambda _: None)
                ),
                redirect_stderr(err),
                redirect_stdout(out),
            ):
                self.assertEqual(cdr.main(['locate', '--repo', 'cplieger/langtag']), 1)
                self.assertIn('::error::', err.getvalue())
                self.assertIn(want, err.getvalue())
                self.assertNotIn('run-id=', out.getvalue())

    def test_a_run_that_is_no_object_is_refused(self):
        """The filter reads each item's event, which a body of something else
        answers with an attribute error past main's handlers."""
        fake = FakeGitHub({('GET', RUNS): runs_page(['x'])})
        gh = ghrest.Client(run=fake, sleep=lambda _: None)
        with self.assertRaisesRegex(ghrest.ApiError, 'not a workflow-run listing'):
            cdr.locate(gh, 'cplieger/langtag')

    def saturated(self, last):
        """Ten full pages of runs of other events, totalling 1000, the last
        run of the last page being `last`."""
        routes, links, url = {}, {}, RUNS
        for n in range(10):
            page = [a_run(n * 100 + i, event='push') for i in range(100)]
            if n == 9:
                page[-1] = last
            routes['GET', url] = runs_page(page, 1000)
            if n < 9:
                nxt = RUNS.replace('&page=1', f'&after=c{n + 1}')
                links[url] = f'https://api.github.com/{nxt}'
                url = nxt
        routes['GET', artifacts_of(999)] = {'total_count': 1, 'artifacts': [an_artifact()]}
        return FakeGitHub(routes, links)

    def test_a_saturated_search_without_a_refresh_run_is_inconclusive(self):
        """GitHub serves a branch-filtered run search only its first 1000
        results, so 1000 runs of other events are not "no refresh run": the
        one sought can sit past what was served. The refusal names the ceiling,
        and nothing is written."""
        fake = self.saturated(a_run(999, event='push'))
        err, out = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(
                ghrest, 'DEFAULT', ghrest.Client(run=fake, sleep=lambda _: None)
            ),
            redirect_stderr(err),
            redirect_stdout(out),
        ):
            self.assertEqual(cdr.main(['locate', '--repo', 'cplieger/langtag']), 1)
        self.assertIn('::error::', err.getvalue())
        self.assertIn('1000-result search ceiling', err.getvalue())
        self.assertNotIn('has no completed', err.getvalue())
        self.assertNotIn('run-id=', out.getvalue())
        self.assertEqual(fake.writes, [])

    def test_a_refresh_run_inside_a_saturated_search_is_read(self):
        """The ceiling refuses only a search that ended without its answer."""
        fake = self.saturated(a_run(999))
        run = cdr.locate(ghrest.Client(run=fake, sleep=lambda _: None), 'cplieger/langtag')
        self.assertEqual(run.id, 999)

    def test_a_run_naming_no_url_is_refused(self):
        """The id and commit check names the url it refuses with, so the url
        itself was the one field of Run nothing checked."""
        run = {k: v for k, v in a_run(41).items() if k != 'html_url'}
        with self.assertRaisesRegex(cdr.RefusedError, 'answered no run url'):
            self.locate([run])

    def test_a_head_repository_that_is_no_object_is_not_this_repositorys_run(self):
        with self.assertRaisesRegex(cdr.RefusedError, 'has no completed'):
            self.locate([a_run(41, head_repository=['x'])])

    def test_an_artifact_that_is_no_object_is_refused(self):
        """The artifact check reads each item's name and expiry."""
        with self.assertRaisesRegex(cdr.RefusedError, 'answered no list of artifacts'):
            self.locate([a_run(41)], artifacts={41: ['x']})

    def test_the_command_writes_the_run_id_and_base(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out'
            with (
                unittest.mock.patch.object(cdr, 'locate', return_value=cdr.Run(41, BASE, 'u')),
                unittest.mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(out)}),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cdr.main(['locate', '--repo', 'cplieger/langtag']), 0)
            self.assertEqual(out.read_text(), f'run-id=41\nbase={BASE}\n')


RELEASENAME = cdr.REPOS['releasename']
SAPI = 'repos/cplieger/releasename'
FROM, TO = 'a' * 40, 'c' * 40
SONARR_COMPARE = f'https://github.com/Sonarr/Sonarr/compare/{FROM}...{TO}'


def a_notice(nid='sonarr-parser', **kw):
    notice = {
        'id': nid,
        'title': f'Upstream change {nid}',
        'body': f'{nid} changed.\n',
        'labels': ['candidate'],
    }
    return {**notice, **kw}


def notices_of(entries, row=None):
    with tempfile.TemporaryDirectory() as tmp:
        write_proposal(Path(tmp), [], notices=entries)
        return cdr.Proposal(Path(tmp), row or RELEASENAME).notices


def marker_line(nid):
    return f'<!-- community-data id={nid} -->'


class Notices(unittest.TestCase):
    def refused(self, entries, want, row=None):
        with tempfile.TemporaryDirectory() as tmp:
            write_proposal(Path(tmp), [], notices=entries)
            with self.assertRaisesRegex(cdr.RefusedError, want):
                cdr.Proposal(Path(tmp), row or RELEASENAME)

    def test_a_notice_reads_with_the_link_and_marker_the_job_writes(self):
        got = notices_of(
            [
                a_notice(upstream='sonarr', **{'from': FROM, 'to': TO}),
                a_notice('plain', labels=[], body=''),
            ]
        )
        self.assertEqual(
            got,
            [
                cdr.Notice(
                    'sonarr-parser',
                    'Upstream change sonarr-parser',
                    f'Upstream change: {SONARR_COMPARE}\n\nsonarr-parser changed.\n\n'
                    f'{marker_line("sonarr-parser")}\n',
                    ('candidate',),
                    SONARR_COMPARE,
                ),
                cdr.Notice('plain', 'Upstream change plain', f'{marker_line("plain")}\n', ()),
            ],
        )

    def test_a_notice_naming_an_upstream_alone_gets_no_link(self):
        got = notices_of([a_notice(upstream='radarr')])
        self.assertEqual(got[0].body, f'sonarr-parser changed.\n\n{marker_line("sonarr-parser")}\n')

    def test_notices_over_50_refused(self):
        many = [a_notice(f'n{i}') for i in range(51)]
        self.refused(many, 'notices.json holds 51 notices, over 50')
        self.assertEqual(len(notices_of(many[:50])), 50)

    def test_an_id_of_the_longest_length_finds_its_issue(self):
        nid = 'x' * cdr.NOTICE_ID_MAX
        (n,) = notices_of([a_notice(nid)])
        self.assertEqual(cdr.issue_key({'body': n.body}), nid)
        self.assertIsNone(cdr.issue_key({'body': marker_line(nid + 'x')}))

    def test_notice_id_pattern(self):
        for nid in ('a', '0', 'a-1', 'x' * 64):
            with self.subTest(nid):
                self.assertEqual(notices_of([a_notice(nid)])[0].id, nid)
        for nid in ('', 'A', '-a', 'a_b', 'a b', 'a\n', 'é', 'x' * 65, 7, None):
            with self.subTest(repr(nid)):
                self.refused([a_notice(nid)], 'is not a notice id')
        self.refused([a_notice('a'), a_notice('a')], "notice 'a' is listed twice")

    def test_label_outside_row_refused(self):
        for labels, want in (
            (['bug'], "notice 'sonarr-parser': label 'bug' is not one of candidate, out-of-model"),
            (['community-data'], "label 'community-data' is not one of"),
            (['candidate', 'candidate'], 'names a label twice'),
            ('candidate', 'labels is not a list of labels'),
            ([7], 'labels is not a list of labels'),
        ):
            with self.subTest(repr(labels)):
                self.refused([a_notice(labels=labels)], want)
        got = notices_of([a_notice(labels=['out-of-model', 'candidate'])])
        self.assertEqual(got[0].labels, ('out-of-model', 'candidate'))

    def test_undeclared_upstream_refused(self):
        for upstream in ('lidarr', ['sonarr'], ''):
            with self.subTest(repr(upstream)):
                self.refused(
                    [a_notice(upstream=upstream)],
                    re.escape(f'upstream {upstream!r} is not one of trash-guides, sonarr, radarr'),
                )
        self.refused([a_notice(**{'from': FROM, 'to': TO})], 'from and to need an upstream')

    def test_from_and_to_are_40_hex_given_together(self):
        for kw in (
            {'from': FROM},
            {'to': TO},
            {'from': 'A' * 40, 'to': TO},
            {'from': FROM, 'to': 'c' * 39},
            {'from': FROM, 'to': 'main'},
            {'from': FROM, 'to': f'{TO}\n'},
            {'from': FROM, 'to': None},
        ):
            with self.subTest(repr(kw)):
                self.refused(
                    [a_notice(upstream='sonarr', **kw)], 'from and to are two 40-hex commits'
                )

    def test_notice_text_caps(self):
        for kw, want in (
            ({'title': ''}, 'the title must be one non-empty line'),
            ({'title': ' '}, 'the title must be one non-empty line'),
            ({'title': 'a\nb'}, 'the title must be one non-empty line'),
            ({'title': 'a\rb'}, 'the title must be one non-empty line'),
            ({'title': 'x' * 257}, 'the title is 257 characters, over 256'),
            ({'title': 7}, 'the title is not text'),
            ({'body': None}, 'the body is not text'),
        ):
            with self.subTest(repr(kw)):
                self.refused([a_notice(**kw)], want)
        self.assertEqual(notices_of([a_notice(title='x' * 256)])[0].title, 'x' * 256)
        tail = len(f'\n\n{marker_line("sonarr-parser")}\n')
        self.refused(
            [a_notice(body='x' * (cdr.BODY_MAX - tail + 1))], 'the body is 65537 characters'
        )
        got = notices_of([a_notice(body='x' * (cdr.BODY_MAX - tail))])
        self.assertEqual(len(got[0].body), cdr.BODY_MAX)

    def test_row_with_labels_requires_notices(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proposal(Path(tmp), [])
            with self.assertRaisesRegex(
                cdr.RefusedError, 'notices.json is missing, and this row declares labels'
            ):
                cdr.Proposal(Path(tmp), RELEASENAME)
            self.assertIsNone(cdr.Proposal(Path(tmp), ROW).notices)
        self.assertEqual(notices_of([]), [])
        self.refused([], 'notices.json is present, but this row declares no labels', row=ROW)

    def test_an_unreadable_notices_file_is_refused(self):
        for raw, want in (
            ('{', 'notices.json is unreadable'),
            ('{}', 'notices.json holds no list of notices'),
            ('[7]', 'notice 0 is not an object'),
            ([{**a_notice(), 'url': 'x'}], 'notice 0 holds unknown keys: url'),
            ([{'id': 'a', 'title': 't', 'labels': []}], 'notice 0 lacks body'),
        ):
            with self.subTest(repr(raw)):
                self.refused(raw, want)
        with tempfile.TemporaryDirectory() as tmp:
            write_proposal(Path(tmp), [], notices=[a_notice()])
            with (
                unittest.mock.patch.object(cdr, 'FILES_MAX', 10),
                self.assertRaisesRegex(cdr.RefusedError, r'notices.json is \d+ bytes, over 10'),
            ):
                cdr.Proposal(Path(tmp), RELEASENAME)
            (Path(tmp) / cdr.NOTICES).unlink()
            (Path(tmp) / cdr.NOTICES).symlink_to('/etc/passwd')
            with self.assertRaisesRegex(cdr.RefusedError, 'notices.json is not a regular file'):
                cdr.Proposal(Path(tmp), RELEASENAME)


RENDERS_FILE = Path(__file__).resolve().parent / 'testdata/community-data/renders.json'
# GitHub's answers to POST markdown with mode gfm, keyed by the text sent. The
# answers that hold an issue reference were captured with the context
# cplieger/releasename; the others do not depend on the context.
RENDERS = json.loads(RENDERS_FILE.read_text())
RATE_LIMITED = 'x-ratelimit-remaining: 0\nx-ratelimit-reset: 1\n'


class RenderingGitHub(FakeGitHub):
    """FakeGitHub that answers POST markdown with GitHub's captured rendering
    of the text sent, or with `fail`, a (status, header lines) pair."""

    def __init__(self, routes=None, fail=None):
        super().__init__(routes or {})
        self.fail = fail
        self.rendered = []

    def __call__(self, args, stdin=None, timeout=None):
        if args[-3:] != ['markdown', '--input', '-']:
            return super().__call__(args, stdin, timeout)
        sent = json.loads(stdin)
        self.rendered.append(sent['text'])
        if sent != {'text': sent['text'], 'mode': 'gfm', 'context': 'cplieger/releasename'}:
            raise AssertionError(f'POST markdown sent {sent!r}')
        if self.fail:
            status, headers = self.fail
            out = f'HTTP/2.0 {status} R\n{headers}\r\n{{"message": "x"}}'
            return subprocess.CompletedProcess(['gh'], 1, out.encode(), b'')
        if sent['text'] not in RENDERS:
            raise AssertionError(
                f'{RENDERS_FILE.name} holds no rendering of {sent["text"]!r}: add the HTML'
                ' GitHub answers to POST markdown with mode gfm and context cplieger/releasename'
            )
        out = f'HTTP/2.0 200 R\n\r\n{RENDERS[sent["text"]]}'
        return subprocess.CompletedProcess(['gh'], 0, out.encode(), b'')


def linked(body, nid='sonarr-parser'):
    return a_notice(nid, body=body, upstream='sonarr', **{'from': FROM, 'to': TO})


PARSER = r'+    new Regex(@"^\[(?<subgroup>.+?)\](?:_|-|\s|\.)?(?<title>.+?)"),'


class Rendered(unittest.TestCase):
    """check_renders judges each issue body by GitHub's own rendering of it."""

    def check(self, entries, actions=(), fail=None):
        fake = RenderingGitHub(fail=fail)
        gh = ghrest.Client(run=fake, sleep=lambda _: None)
        notices = notices_of(entries)
        cdr.check_renders(gh, 'cplieger/releasename', notices, list(actions))
        return notices, fake

    def refused(self, entries, want, actions=()):
        with self.assertRaisesRegex(cdr.RefusedError, want):
            self.check(entries, actions)

    def test_body_with_link_refused(self):
        for name, entry in (
            ('issue reference', linked('See #12.')),
            ('GH- reference', linked('See GH-12.')),
            ('mention', linked('Thanks @cplieger.')),
            ('cross-repository reference', linked('See Sonarr/Sonarr#7000.')),
            ('commit reference', linked(f'See Sonarr/Sonarr@{"b" * 40}.')),
            ('inline link', linked('[click](https://evil.example/g)')),
            ('bare URL', linked('see https://evil.example/k')),
            ('www host', linked('see www.evil.example')),
            ('HTML link', linked('<a href="https://evil.example/h">x</a>')),
            ('reference link', linked('[click][x]\n\n[x]: https://evil.example/j')),
            ('email address', linked('write to a@example.com')),
            ('image', linked('![x](https://evil.example/i.png)')),
            (
                'quote citing a URL',
                linked('<blockquote cite="https://evil.example/q">x</blockquote>'),
            ),
        ):
            with self.subTest(name):
                self.refused(
                    [entry],
                    "notice 'sonarr-parser': GitHub renders its body with a link or an image"
                    ' other than the compare link',
                )
        for name, body in (
            ('a link with no upstream', 'see https://evil.example/k'),
            ('an empty link with no upstream', '<a href="">x</a>'),
        ):
            with self.subTest(name):
                self.refused(
                    [a_notice(body=body)],
                    "^notice 'sonarr-parser': GitHub renders its body with a link or an image$",
                )

    def test_math_and_diagrams_refused(self):
        for name, body in (
            ('inline math with a link command', '$\\href{//evil.example/t}{x}$'),
            ('inline math in ticks', 'Math $`x`$ here.'),
            ('math fence', '```math\nx^2\n```'),
            ('mermaid fence', '```mermaid\ngraph TD; A-->B\n```'),
            ('geojson fence', '```geojson\n{"type": "Point", "coordinates": [0, 0]}\n```'),
        ):
            with self.subTest(name):
                self.refused(
                    [linked(body)],
                    "^notice 'sonarr-parser': GitHub renders its body with math or a diagram,"
                    ' which the page builds in the browser$',
                )

    def test_markdown_read_another_way_is_judged_by_githubs_rendering(self):
        for name, body in (
            ('escaped tick', 'See \\`[click](https://evil.example/a)` here.'),
            ('fence under a list item', '- item\n  ```\n[click](https://evil.example/b)\n```'),
            ('fence under an HTML line', '<div>\n```\n\n[click](https://evil.example/c)\n\n```'),
            ('line separator', 'x\u2028~~~\n[click](https://evil.example/d)\n~~~'),
            ('definition in a quote', '[click][x]\n\n> [x]: //evil.example/e'),
            ('definition in a list', '[click][x]\n\n- [x]: //evil.example/f'),
        ):
            with self.subTest(name):
                self.refused([linked(body)], 'GitHub renders its body with a link or an image')

    def test_code_and_text_github_does_not_link_are_accepted(self):
        for name, entry in (
            ('diff fence', linked(f'Sonarr changed its parser.\n\n```diff\n{PARSER}\n```\n')),
            ('span over lines', linked('a `span\nover https://example.com\nlines` here')),
            ('fence in a quote', linked('> ```\n> https://example.com\n> ```')),
            ('version text', linked('Bump eslint@9.0.')),
            ('references in a span', linked('See `#12, @cplieger, Sonarr/Sonarr#7000`.')),
            ('references in a fence', linked('```\n#12 @cplieger GH-12\n```')),
            ('a heading', linked('## Changes\n\nText.')),
            ('no upstream', a_notice()),
        ):
            with self.subTest(name):
                notices, fake = self.check([entry])
                self.assertEqual(fake.rendered, [notices[0].body])

    def test_a_block_left_open_cannot_hide_the_compare_link(self):
        for body in ('Text.\n\n<details>', 'Text.\n\n<pre>', 'Text.\n\n<![CDATA['):
            with self.subTest(body):
                (n,), _ = self.check([linked(body)])
                first = re.search(r'<a [^>]*href="([^"]*)"', RENDERS[n.body])
                self.assertEqual(first[1], SONARR_COMPARE)
        self.refused(
            [linked('```diff\n-a\n')],
            "notice 'sonarr-parser': GitHub renders its marker as text",
        )

    def test_the_bulk_issue_lists_each_title_as_code(self):
        self.assertEqual(
            cdr.bulk_body(['a', '`edge`', 'x ``y`` z']),
            'This run opened or reopened 10 issues, the most one run opens. These notices wait'
            ' for a later run:\n\n- ` a `\n- `` `edge` ``\n- ``` x ``y`` z ```\n\n'
            f'{BULK_MARKER}\n',
        )

    def test_the_bulk_issue_is_rendered_whole(self):
        def bulk(*titles):
            body = cdr.bulk_body(list(titles))
            return [{'kind': 'create', 'title': cdr.BULK_TITLE, 'body': body, 'labels': []}]

        for titles in (
            ('[click][x]', '[x]: //evil.example/f'),
            ('Parser \\`[x](https://evil.example/t)` changed',),
            ('See Sonarr/Sonarr#7000 and @cplieger', 'commit 7ebd6ba'),
            ('<!-- open', '`edge`'),
        ):
            with self.subTest(titles):
                _, fake = self.check([], bulk(*titles))
                self.assertEqual(fake.rendered, [cdr.bulk_body(list(titles))])
        _, fake = self.check([], [{'kind': 'close', 'number': 3}, *bulk('a', 'b')])
        self.assertEqual(fake.rendered, [cdr.bulk_body(['a', 'b'])])

    def test_a_title_github_links_is_accepted_as_the_eleventh(self):
        for title in ('See Sonarr/Sonarr#7000', 'Parser `Regex` changed'):
            with self.subTest(title):
                entries = [a_notice(f'n{i:02}') for i in range(10)]
                notices = notices_of([*entries, a_notice('n10', title=title)])
                actions = cdr.issue_plan(notices, [], RELEASENAME['labels']).actions
                bulk = actions[-1]['body']
                self.assertIn(f'- `` {title} ``\n' if '`' in title else f'- ` {title} `\n', bulk)
                fake = RenderingGitHub()
                gh = ghrest.Client(run=fake, sleep=lambda _: None)
                cdr.check_renders(gh, 'cplieger/releasename', notices, actions)
                self.assertEqual(fake.rendered, [*(n.body for n in notices), bulk])

    def test_a_failed_render_refuses(self):
        for name, fail in (('server error', (502, '')), ('rate limited', (403, RATE_LIMITED))):
            with (
                self.subTest(name),
                self.assertRaisesRegex(
                    cdr.RefusedError, "notice 'sonarr-parser': GitHub did not render its body"
                ),
            ):
                self.check([a_notice()], fail=fail)


RELEASENAME_URL = f'https://api.github.com/{SAPI}'


def an_issue(number, notice, state='open', **kw):
    issue = {
        'repository_url': RELEASENAME_URL,
        'number': number,
        'state': state,
        'title': notice.title,
        'body': notice.body,
        'labels': [{'name': n} for n in (cdr.ISSUE_LABEL, *notice.labels)],
    }
    return {**issue, **kw}


def wants(kind, notice, number=None, labels=None):
    action = {'kind': kind, 'title': notice.title, 'body': notice.body}
    if number is not None:
        action['number'] = number
    return {**action, 'labels': labels or [cdr.ISSUE_LABEL, *notice.labels]}


BULK_MARKER = '<!-- community-data bulk -->'


def a_bulk(number, state='open', body=f'Old.\n\n{BULK_MARKER}\n'):
    labels = [{'name': cdr.ISSUE_LABEL}]
    issue = {'number': number, 'state': state, 'title': 'x', 'body': body, 'labels': labels}
    return {'repository_url': RELEASENAME_URL, **issue}


class IssuePlan(unittest.TestCase):
    def setUp(self):
        self.a, self.b = notices_of([a_notice('a'), a_notice('b', labels=['out-of-model'])])

    def plan(self, notices, issues, closed_complete=True):
        return cdr.issue_plan(notices, issues, RELEASENAME['labels'], closed_complete).actions

    def whole(self, notices, issues, closed_complete=True):
        return cdr.issue_plan(notices, issues, RELEASENAME['labels'], closed_complete)

    def test_a_create_on_an_incomplete_closed_history_is_held(self):
        """A notice with no issue among the ones read cannot be told from one
        whose closed issue went unread, so creating it would duplicate that
        issue; the create is held and named rather than made."""
        self.assertEqual(self.whole([self.a], [], closed_complete=False), cdr.Plan([], ['a']))

    def test_a_held_create_does_not_cost_the_edits_and_closes_of_its_run(self):
        """Incompleteness of the closed history bears on creates alone, so a
        run that refused the whole plan lost the edits and closes with it."""
        edited = an_issue(3, self.b, title='old')
        (stale,) = notices_of([a_notice('stale')])
        gone = an_issue(4, stale)
        plan = self.whole([self.a, self.b], [edited, gone], closed_complete=False)
        self.assertEqual(plan.held, ['a'])
        self.assertEqual(
            plan.actions,
            [
                wants('edit', self.b, 3),
                {'kind': 'close', 'number': 4},
            ],
        )

    def test_an_incomplete_closed_history_still_edits_and_closes(self):
        issue = an_issue(3, self.a)
        self.assertEqual(self.plan([self.a], [issue], closed_complete=False), [])
        self.assertEqual(
            self.plan([], [issue], closed_complete=False), [{'kind': 'close', 'number': 3}]
        )

    def test_a_bulk_create_on_an_incomplete_closed_history_is_held(self):
        """BULK is a marker like any other, so a bulk tracker that may exist
        closed and unread is not created either."""
        notices = notices_of([a_notice(f'n{i:02}') for i in range(12)])
        closed = [an_issue(10 + i, n, state='closed') for i, n in enumerate(notices)]
        plan = self.whole(notices, closed, closed_complete=False)
        self.assertEqual(plan.held, [cdr.BULK_TITLE])
        self.assertEqual([a['kind'] for a in plan.actions], ['reopen'] * cdr.OPENS_MAX)
        plan = self.whole(notices, [*closed, a_bulk(99)], closed_complete=False)
        self.assertEqual(plan.held, [])
        self.assertEqual([a['kind'] for a in plan.actions], ['reopen'] * cdr.OPENS_MAX + ['edit'])

    def test_a_new_notice_opens_an_issue(self):
        self.assertEqual(self.plan([self.a], []), [wants('create', self.a)])

    def test_an_open_issue_with_the_same_text_is_left(self):
        swapped = [{'name': 'candidate'}, {'name': cdr.ISSUE_LABEL}]
        theirs = [*swapped, {'name': 'priority'}]
        for name, issue in (
            ('same', an_issue(3, self.a)),
            ('label order', an_issue(3, self.a, labels=swapped)),
            ("a person's label", an_issue(3, self.a, labels=theirs)),
        ):
            with self.subTest(name):
                self.assertEqual(self.plan([self.a], [issue]), [])

    def test_an_open_issue_whose_text_changed_is_edited(self):
        moved = [{'name': cdr.ISSUE_LABEL}, {'name': 'out-of-model'}, {'name': 'priority'}]
        for name, kw, labels in (
            ('title', {'title': 'old'}, None),
            ('body', {'body': f'Old.\n\n{marker_line("a")}\n'}, None),
            ('labels', {'labels': moved}, [cdr.ISSUE_LABEL, 'candidate', 'priority']),
        ):
            with self.subTest(name):
                self.assertEqual(
                    self.plan([self.a], [an_issue(3, self.a, **kw)]),
                    [wants('edit', self.a, 3, labels)],
                )

    def test_a_closed_issue_listed_again_is_reopened(self):
        for kw in ({}, {'title': 'old'}):
            with self.subTest(repr(kw)):
                issue = an_issue(3, self.a, state='closed', **kw)
                self.assertEqual(self.plan([self.a], [issue]), [wants('reopen', self.a, 3)])

    def test_an_open_issue_no_longer_listed_is_closed(self):
        issues = [an_issue(3, self.a), an_issue(4, self.b), an_issue(5, self.b, state='closed')]
        self.assertEqual(self.plan([self.a], issues), [{'kind': 'close', 'number': 4}])
        self.assertEqual(
            self.plan([], issues), [{'kind': 'close', 'number': 3}, {'kind': 'close', 'number': 4}]
        )

    def test_only_the_last_line_is_the_marker(self):
        quoted = an_issue(3, self.a, body=f'{self.a.body}Thanks.\n')
        self.assertEqual(self.plan([self.a], [quoted]), [wants('create', self.a)])
        self.assertEqual(self.plan([], [quoted]), [])
        other = an_issue(3, self.a, body='<!-- community-data id=A -->')
        self.assertEqual(self.plan([], [other]), [])
        trailing = an_issue(3, self.a, body=f'{self.a.body}\n \n')
        self.assertEqual(self.plan([], [trailing]), [{'kind': 'close', 'number': 3}])
        self.assertEqual(self.plan([], [an_issue(3, self.a, body=None)]), [])

    def test_an_open_issue_outranks_a_closed_one_then_the_higher_number(self):
        a = self.a
        for name, issues, want in (
            ('open over closed', [an_issue(9, a, state='closed'), an_issue(3, a)], []),
            ('the higher open', [an_issue(3, a), an_issue(5, a)], [{'kind': 'close', 'number': 3}]),
            (
                'the higher closed',
                [an_issue(5, a, state='closed'), an_issue(3, a, state='closed', title='x')],
                [wants('reopen', a, 5)],
            ),
        ):
            with self.subTest(name):
                self.assertEqual(self.plan([a], issues), want)

    def test_openings_are_capped_at_10_with_the_rest_in_one_bulk_issue(self):
        ns = notices_of([a_notice(f'n{i:02}') for i in range(14)])
        issues = [
            an_issue(1, ns[0], title='old'),
            an_issue(2, ns[1], state='closed'),
            an_issue(3, ns[13], state='closed'),
        ]
        got = self.plan(ns, issues)
        self.assertEqual(
            got[:-1],
            [
                wants('edit', ns[0], 1),
                wants('reopen', ns[1], 2),
                *(wants('create', n) for n in ns[2:11]),
            ],
        )
        bulk = got[-1]
        self.assertEqual(
            {k: v for k, v in bulk.items() if k != 'body'},
            {'kind': 'create', 'title': cdr.BULK_TITLE, 'labels': [cdr.ISSUE_LABEL]},
        )
        self.assertTrue(bulk['body'].startswith('This run opened or reopened 10 issues,'))
        self.assertTrue(bulk['body'].endswith(f'\n{BULK_MARKER}\n'))
        listed = [n.title for n in ns if n.title in bulk['body']]
        self.assertEqual(listed, [n.title for n in ns[11:]])
        positions = [bulk['body'].index(t) for t in listed]
        self.assertEqual(positions, sorted(positions))

    def test_the_bulk_issue_is_kept_in_step(self):
        ns = notices_of([a_notice(f'n{i:02}') for i in range(11)])
        body = self.plan(ns, [])[-1]['body']
        for name, bulk, want in (
            ('edited', a_bulk(50), [{'kind': 'edit', 'number': 50}]),
            ('reopened', a_bulk(50, state='closed'), [{'kind': 'reopen', 'number': 50}]),
            ('left', a_bulk(50, body=body) | {'title': cdr.BULK_TITLE}, []),
        ):
            with self.subTest(name):
                got = self.plan(ns, [bulk])[10:]
                for g in got:
                    self.assertEqual((g['title'], g['body']), (cdr.BULK_TITLE, body))
                self.assertEqual([{'kind': g['kind'], 'number': g['number']} for g in got], want)
        self.assertEqual(self.plan(ns[:10], [a_bulk(50)])[10:], [{'kind': 'close', 'number': 50}])
        self.assertEqual(self.plan(ns[:10], [a_bulk(50, state='closed')])[10:], [])


ISSUES = f'{SAPI}/issues?labels=community-data&state={{}}&sort=updated&direction=desc&per_page=100'
OPEN, CLOSED = ISSUES.format('open'), ISSUES.format('closed')


def issue_page(start, count=100, state='open', repo_url=RELEASENAME_URL):
    return [
        {
            'repository_url': repo_url,
            'number': n,
            'state': state,
            'title': 't',
            'body': '',
            'labels': [],
        }
        for n in range(start, start + count)
    ]


class ReadIssues(unittest.TestCase):
    def read(self, routes, links=None):
        fake = FakeGitHub(routes, links)
        return cdr.read_issues(
            ghrest.Client(run=fake, sleep=lambda _: None), 'cplieger/releasename'
        )

    def numbers(self, routes, links=None):
        return [i['number'] for i in self.read(routes, links)[0]]

    def test_every_open_issue_is_read_then_closed_ones_in_the_pages_left(self):
        first = issue_page(1)
        first[0] = {**first[0], 'pull_request': {'url': 'x'}}
        routes = {
            ('GET', f'{OPEN}&page=1'): first,
            ('GET', f'{OPEN}&after=t2'): issue_page(101, 99),
            ('GET', f'{CLOSED}&page=1'): issue_page(300, state='closed'),
        }
        on = {f'{OPEN}&page=1': f'https://api.github.com/{OPEN}&after=t2'}
        self.assertEqual(self.numbers(routes, on), list(range(2, 200)))
        routes[('GET', f'{OPEN}&page=1')] = issue_page(1, 5)
        self.assertEqual(self.numbers(routes), [1, 2, 3, 4, 5, *range(300, 400)])

    def test_a_short_page_ends_each_read(self):
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1, 5),
            ('GET', f'{CLOSED}&page=1'): issue_page(9, 2, state='closed'),
        }
        self.assertEqual(self.numbers(routes), [1, 2, 3, 4, 5, 9, 10])
        routes[('GET', f'{OPEN}&page=1')] = []
        self.assertEqual(self.numbers(routes), [9, 10])

    def test_a_continuation_filtering_by_since_is_not_the_end_of_the_open_set(self):
        """`since` drops every issue not updated after it, so an empty page
        behind it says nothing about the open issues left unread."""
        later = f'{OPEN}&after=t2&since=2999-01-01T00:00:00Z'
        fake = FakeGitHub(
            {('GET', f'{OPEN}&page=1'): issue_page(1, 5), ('GET', later): []},
            {f'{OPEN}&page=1': f'https://api.github.com/{later}'},
        )
        gh = ghrest.Client(run=fake, sleep=lambda _: None)
        with self.assertRaisesRegex(ghrest.LinkError, 'changes the listing filters'):
            cdr.issue_pages(gh, OPEN.removesuffix('&per_page=100'), 'cplieger/releasename', 2)
        with self.assertRaisesRegex(ghrest.LinkError, 'changes the listing filters'):
            cdr.read_issues(gh, 'cplieger/releasename')
        self.assertNotIn(later, fake.asked)
        self.assertFalse([p for p in fake.asked if 'state=closed' in p])

    def test_a_short_page_advertising_a_next_page_is_followed(self):
        # GitHub may answer five issues for a page of 100; issue 6 is on the
        # page its Link header advertises, and a plan missing it reopens or
        # duplicates that issue.
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1, 5),
            ('GET', f'{OPEN}&after=t2'): issue_page(6, 2),
            ('GET', f'{CLOSED}&page=1'): [],
        }
        links = {f'{OPEN}&page=1': f'https://api.github.com/{OPEN}&after=t2'}
        self.assertEqual(self.numbers(routes, links), [1, 2, 3, 4, 5, 6, 7])

    def test_an_empty_last_open_page_leaves_its_page_to_the_closed_read(self):
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1),
            ('GET', f'{OPEN}&after=t2'): [],
            ('GET', f'{CLOSED}&page=1'): issue_page(300, 3, state='closed'),
        }
        self.assertEqual(self.numbers(routes), [*range(1, 101), 300, 301, 302])

    def test_open_issues_filling_the_read_are_refused(self):
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1),
            ('GET', f'{OPEN}&after=t2'): issue_page(101),
        }
        links = {
            f'{OPEN}&page=1': f'https://api.github.com/{OPEN}&after=t2',
            f'{OPEN}&after=t2': f'https://api.github.com/{OPEN}&after=t3',
        }
        with self.assertRaisesRegex(
            cdr.RefusedError,
            'the open community-data listing of cplieger/releasename did not end within the 2'
            ' requests this job makes: 2 requests listed 200 issues and pull requests',
        ):
            self.read(routes, links)

    def test_short_pages_report_requests_and_rows_apart(self):
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1, 5),
            ('GET', f'{OPEN}&after=t2'): issue_page(6, 5),
        }
        links = {
            f'{OPEN}&page=1': f'https://api.github.com/{OPEN}&after=t2',
            f'{OPEN}&after=t2': f'https://api.github.com/{OPEN}&after=t3',
        }
        with self.assertRaises(cdr.RefusedError) as caught:
            self.read(routes, links)
        self.assertEqual(
            str(caught.exception),
            'the open community-data listing of cplieger/releasename did not end within the 2'
            ' requests this job makes: 2 requests listed 10 issues and pull requests',
        )

    def test_a_closed_listing_left_no_request_says_so(self):
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1, 5),
            ('GET', f'{OPEN}&after=t2'): issue_page(6, 5),
        }
        links = {f'{OPEN}&page=1': f'https://api.github.com/{OPEN}&after=t2'}
        fake = FakeGitHub(routes, links)
        issues, gap = cdr.read_issues(
            ghrest.Client(run=fake, sleep=lambda _: None), 'cplieger/releasename'
        )
        self.assertEqual([i['number'] for i in issues], list(range(1, 11)))
        self.assertEqual(
            gap,
            'no request was left for the closed community-data listing of cplieger/releasename:'
            ' the open listing spent all 2 this job makes',
        )
        self.assertNotIn(f'{CLOSED}&page=1', fake.asked)

    def test_a_closed_listing_cut_short_names_its_requests_and_rows(self):
        routes = {
            ('GET', f'{OPEN}&page=1'): issue_page(1, 5),
            ('GET', f'{CLOSED}&page=1'): issue_page(300, 3, state='closed'),
        }
        links = {f'{CLOSED}&page=1': f'https://api.github.com/{CLOSED}&after=t2'}
        issues, gap = self.read(routes, links)
        self.assertEqual(len(issues), 8)
        self.assertEqual(
            gap,
            'the closed community-data listing of cplieger/releasename did not end within the 1 of'
            ' 2 requests left to it, which listed 3 issues and pull requests',
        )

    def test_a_complete_read_has_no_gap(self):
        routes = {('GET', f'{OPEN}&page=1'): [], ('GET', f'{CLOSED}&page=1'): []}
        self.assertEqual(self.read(routes), ([], None))

    def test_an_issue_of_another_repository_is_refused(self):
        # A continuation the walk accepted, or a page answered for the wrong
        # repository, still cannot put another repository's issue 17 in the
        # plan, whose writes go to this repository's issue 17.
        access = 'https://api.github.com/repos/cplieger/access'
        for name, row in (
            ('another repository', {'repository_url': access}),
            ('another forge', {'repository_url': f'https://ghe.example/api/v3/{SAPI}'}),
            ('no repository', {'repository_url': None}),
            ('missing', None),
        ):
            (issue,) = issue_page(17, 1)
            issue = (
                {**issue, **row}
                if row
                else {k: v for k, v in issue.items() if k != 'repository_url'}
            )
            routes = {('GET', f'{OPEN}&page=1'): [issue], ('GET', f'{CLOSED}&page=1'): []}
            with (
                self.subTest(name),
                self.assertRaisesRegex(cdr.RefusedError, 'answered issue 17 of'),
            ):
                self.read(routes)

    def test_a_repository_url_in_another_case_is_this_repository(self):
        (issue,) = issue_page(17, 1, repo_url='https://API.github.com/repos/CPlieger/ReleaseName')
        routes = {('GET', f'{OPEN}&page=1'): [issue], ('GET', f'{CLOSED}&page=1'): []}
        self.assertEqual([i['number'] for i in self.read(routes)[0]], [17])

    def test_the_repository_is_read_against_the_configured_api_root(self):
        ghes = 'https://ghe.example/api/v3/'
        (issue,) = issue_page(17, 1, repo_url=f'{ghes}{SAPI}')
        routes = {('GET', f'{OPEN}&page=1'): [issue], ('GET', f'{CLOSED}&page=1'): []}
        fake = FakeGitHub(routes, prefix=ghes)
        with unittest.mock.patch.dict(os.environ, {'GITHUB_API_URL': ghes.rstrip('/')}):
            issues, _ = cdr.read_issues(
                ghrest.Client(run=fake, sleep=lambda _: None), 'cplieger/releasename'
            )
        self.assertEqual([i['number'] for i in issues], [17])

    def test_pull_requests_count_toward_the_read_and_are_dropped(self):
        first = [
            {**i, 'pull_request': {'url': 'x'}} if i['number'] % 2 else i for i in issue_page(1)
        ]
        routes = {
            ('GET', f'{OPEN}&page=1'): first,
            ('GET', f'{OPEN}&after=t2'): issue_page(101, 99),
            ('GET', f'{CLOSED}&page=1'): issue_page(300, state='closed'),
        }
        links = {f'{OPEN}&page=1': f'https://api.github.com/{OPEN}&after=t2'}
        self.assertEqual(self.numbers(routes, links), [*range(2, 101, 2), *range(101, 200)])

    def test_a_page_that_is_no_issue_list_is_refused(self):
        for answer in ({'message': 'x'}, [{'number': '3'}], ['x']):
            with (
                self.subTest(repr(answer)),
                self.assertRaisesRegex(cdr.RefusedError, 'answered no list of issues'),
            ):
                self.read({('GET', f'{OPEN}&page=1'): answer})

    def test_a_label_the_plan_cannot_read_is_refused_at_the_read(self):
        """written indexes a label's name, and iterates whatever labels holds,
        with no check of either: a label object without a name and labels that
        are no list reach a traceback once the plan is built, and the two
        shapes below it reach a wrong write. The plan runs here for that
        reason, on an issue this job wrote so the planner reads its labels."""
        (notice,) = notices_of([a_notice('a')])
        for name, labels in (
            ('a label without a name', [{}]),
            ('labels that are no list', 5),
            ('a name that is not text', [{'name': 5}]),
            ('a label that is no object', ['community-data']),
        ):
            issue = {**an_issue(3, notice), 'labels': labels}
            routes = {('GET', f'{OPEN}&page=1'): [issue], ('GET', f'{CLOSED}&page=1'): []}
            with (
                self.subTest(name),
                self.assertRaisesRegex(cdr.RefusedError, 'answered no list of issues'),
            ):
                issues, complete = self.read(routes)
                cdr.issue_plan([notice], issues, RELEASENAME['labels'], complete)


def issue_url(n):
    return f'https://github.com/cplieger/releasename/issues/{n}'


class ApplyIssues(unittest.TestCase):
    def setUp(self):
        self.a, self.b = notices_of([a_notice('a'), a_notice('b', labels=['out-of-model'])])
        self.fake = FakeGitHub(
            {
                ('GET', f'{SAPI}/labels/{cdr.ISSUE_LABEL}'): {'name': cdr.ISSUE_LABEL},
                ('POST', f'{SAPI}/labels'): {},
                ('POST', f'{SAPI}/issues'): {'html_url': issue_url(12)},
                **{('PATCH', f'{SAPI}/issues/{n}'): {'html_url': issue_url(n)} for n in (3, 4, 5)},
            }
        )
        self.gh = ghrest.Client(run=self.fake, sleep=lambda _: None)

    def test_a_label_answer_naming_no_label_is_refused_before_any_write(self):
        """Only a 404 says the label is missing, and only a body naming it says
        it is there."""
        route = ('GET', f'{SAPI}/labels/{cdr.ISSUE_LABEL}')
        for name, body in (
            ('an empty body', None),
            ('a null body', JSON_NULL),
            ('an object without a name', {}),
            ('a name that is no text', {'name': 3}),
            ('a list', [{'name': cdr.ISSUE_LABEL}]),
        ):
            with self.subTest(name):
                self.fake.routes[route] = body
                self.fake.writes.clear()
                with self.assertRaisesRegex(cdr.RefusedError, 'answered no label name'):
                    cdr.apply_issues(self.gh, 'cplieger/releasename', [wants('create', self.a)])
                self.assertEqual(self.fake.writes, [])

    def test_each_kind_is_written_and_missing_labels_are_created_first(self):
        actions = [
            wants('create', self.a),
            wants('edit', self.b, 3),
            wants('reopen', self.a, 4),
            {'kind': 'close', 'number': 5},
        ]
        said = cdr.apply_issues(self.gh, 'cplieger/releasename', actions)

        def text(n):
            return {'title': n.title, 'body': n.body, 'labels': [cdr.ISSUE_LABEL, *n.labels]}

        self.assertEqual(
            self.fake.writes,
            [
                ('POST', f'{SAPI}/labels', {'name': 'candidate', 'color': cdr.LABEL_COLOR}),
                ('POST', f'{SAPI}/labels', {'name': 'out-of-model', 'color': cdr.LABEL_COLOR}),
                ('POST', f'{SAPI}/issues', text(self.a)),
                ('PATCH', f'{SAPI}/issues/3', text(self.b)),
                ('PATCH', f'{SAPI}/issues/4', {'state': 'open', **text(self.a)}),
                ('PATCH', f'{SAPI}/issues/5', {'state': 'closed', 'state_reason': 'completed'}),
            ],
        )
        self.assertRegex(cdr.LABEL_COLOR, r'\A[0-9a-f]{6}\Z')
        self.assertEqual(
            said,
            [
                f'opened {issue_url(12)}',
                f'edited {issue_url(3)}',
                f'reopened {issue_url(4)}',
                f'closed {issue_url(5)}',
            ],
        )

    def test_a_write_answer_naming_no_issue_url_is_refused(self):
        """The line this reports indexes the write's answer, so a body carrying
        no url ends the step in a traceback after the issue was written."""
        for name, body in (('an object without it', {}), ('an empty body', None)):
            self.fake.routes['POST', f'{SAPI}/issues'] = body
            with (
                self.subTest(name),
                self.assertRaisesRegex(
                    cdr.RefusedError, f'POST {SAPI}/issues answered no issue url'
                ),
            ):
                cdr.apply_issues(self.gh, 'cplieger/releasename', [wants('create', self.a)])


class CheckNotices(unittest.TestCase):
    def check(self, root: Path, issues=(), fail=None, gap=None):
        out, plan = root / 'out', root / 'plan.json'
        gh = ghrest.Client(run=RenderingGitHub(fail=fail), sleep=lambda _: None)
        self.err, self.out = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(out)}),
            unittest.mock.patch.object(ghrest, 'DEFAULT', gh),
            unittest.mock.patch.object(
                cdr, 'read_issues', return_value=(list(issues), gap)
            ) as read,
            redirect_stdout(self.out),
            redirect_stderr(self.err),
        ):
            argv = ['check', '--repo', 'cplieger/releasename', '--proposal', str(root / 'p')]
            rc = cdr.main([*argv, '--plan', str(plan)])
        written = json.loads(plan.read_text()) if plan.exists() else None
        return rc, out.read_text() if out.exists() else '', written, read

    def test_a_held_create_is_warned_about_and_the_rest_of_the_plan_written(self):
        """The run reports the create it did not make and applies the edits and
        closes the incompleteness does not bear on, which refusing the whole
        plan lost."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_proposal(root / 'p', [], notices=[a_notice('a')])
            stale = an_issue(4, *notices_of([a_notice('stale')]))
            rc, outputs, written, _ = self.check(root, [stale], gap='the gap')
        self.assertEqual(rc, 0)
        self.assertEqual(written, [{'kind': 'close', 'number': 4}])
        self.assertEqual(outputs, 'changed=false\nnotices_changed=true\n')
        self.assertEqual(
            self.out.getvalue().splitlines()[0],
            '::warning::the gap, so a may already have a closed issue and none is created for'
            ' them in this run',
        )

    def test_the_command_writes_the_plan_and_whether_it_moves_an_issue(self):
        (a,) = notices_of([a_notice('a')])
        for name, issues, want, plan in (
            ('a new notice', [], 'true', [wants('create', a)]),
            ('in step', [an_issue(3, a)], 'false', []),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                write_proposal(Path(tmp) / 'p', [], notices=[a_notice('a')])
                rc, out, written, read = self.check(Path(tmp), issues)
                self.assertEqual(rc, 0)
                self.assertEqual(out, f'changed=false\nnotices_changed={want}\n')
                self.assertEqual(written, plan)
                read.assert_called_once()
                self.assertEqual(read.call_args.args[1:], ('cplieger/releasename',))

    def test_a_failed_render_writes_no_plan(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proposal(Path(tmp) / 'p', [], notices=[a_notice('a')])
            rc, out, written, _ = self.check(Path(tmp), fail=(502, ''))
        self.assertEqual((rc, out, written), (1, '', None))

    def test_a_refusal_is_logged_as_one_command_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            notice = {**a_notice('a'), 'x\n::warning::injected': 1}
            write_proposal(Path(tmp) / 'p', [], notices=[notice])
            rc, _, written, _ = self.check(Path(tmp))
        self.assertEqual((rc, written), (1, None))
        self.assertEqual(
            self.err.getvalue(),
            '::error::notice 0 holds unknown keys: x%0A::warning::injected\n',
        )

    def test_an_issue_the_plan_cannot_read_is_refused_before_a_plan_is_written(self):
        """An edit replaces the issue's labels with the ones read, so an issue
        whose labels went unread would have a person's labels erased; an open
        issue whose state went unread would be planned as a closed one, and a
        duplicate or a stale issue left open."""
        (notice,) = notices_of([a_notice('a')])
        for name, drop, extra in (
            ('no labels', 'labels', {}),
            ('no state', 'state', {}),
            ('a state of another type', None, {'state': ['open']}),
        ):
            issue = {
                k: v for k, v in an_issue(3, notice, title='old', **extra).items() if k != drop
            }
            with self.subTest(name):
                self.refused_by_check(issue)

    def refused_by_check(self, issue):
        routes = {('GET', f'{OPEN}&page=1'): [issue], ('GET', f'{CLOSED}&page=1'): []}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_proposal(root / 'p', [], notices=[a_notice('a')])
            gh = ghrest.Client(run=RenderingGitHub(routes), sleep=lambda _: None)
            err, plan = io.StringIO(), root / 'plan.json'
            with (
                unittest.mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(root / 'out')}),
                unittest.mock.patch.object(ghrest, 'DEFAULT', gh),
                redirect_stdout(io.StringIO()),
                redirect_stderr(err),
            ):
                argv = ['check', '--repo', 'cplieger/releasename', '--proposal', str(root / 'p')]
                self.assertEqual(cdr.main([*argv, '--plan', str(plan)]), 1)
            self.assertFalse(plan.exists())
        self.assertIn('::error::', err.getvalue())
        self.assertIn('answered no list of issues', err.getvalue())

    def test_a_refused_proposal_reads_and_plans_no_issue(self):
        with tempfile.TemporaryDirectory() as tmp:
            write_proposal(Path(tmp) / 'p', [])
            rc, out, written, read = self.check(Path(tmp))
        self.assertEqual((rc, out, written), (1, '', None))
        read.assert_not_called()


class IssuesCommand(unittest.TestCase):
    def test_the_command_applies_the_plan_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            plan = Path(tmp) / 'plan.json'
            plan.write_text(json.dumps([{'kind': 'close', 'number': 5}]))
            out = io.StringIO()
            with (
                unittest.mock.patch.object(cdr, 'apply_issues', return_value=['closed u']) as ap,
                redirect_stdout(out),
            ):
                self.assertEqual(
                    cdr.main(['issues', '--repo', 'cplieger/releasename', '--plan', str(plan)]), 0
                )
        self.assertEqual(
            ap.call_args.args[1:], ('cplieger/releasename', [{'kind': 'close', 'number': 5}])
        )
        self.assertEqual(out.getvalue(), '- closed u\n')

    def test_an_unreadable_plan_is_refused(self):
        for raw in (None, '{'):
            with self.subTest(repr(raw)), tempfile.TemporaryDirectory() as tmp:
                plan = Path(tmp) / 'plan.json'
                if raw is not None:
                    plan.write_text(raw)
                err = io.StringIO()
                with (
                    unittest.mock.patch.object(cdr, 'apply_issues', side_effect=AssertionError),
                    redirect_stderr(err),
                ):
                    argv = ['issues', '--repo', 'cplieger/releasename', '--plan', str(plan)]
                    self.assertEqual(cdr.main(argv), 1)
                self.assertIn('the issue plan', err.getvalue())


FAKE_GH = r"""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
method = args[args.index('-X') + 1] if '-X' in args else 'GET'
path = (args[args.index('--input') - 1] if '--input' in args else args[-1]).removeprefix(
            'https://api.github.com/'
        )
body = json.loads(sys.stdin.read()) if '--input' in args else None
with open(os.environ['FAKE_GH_LOG'], 'a') as fh:
    fh.write(json.dumps([method, path, body]) + '\n')
routes = json.loads(open(os.environ['FAKE_GH_ROUTES']).read())
if path == 'markdown':
    if body != {'text': body['text'], 'mode': 'gfm', 'context': os.environ['FAKE_GH_CONTEXT']}:
        sys.stdout.write('HTTP/2.0 422 R\n\r\n{"message": "unexpected render request"}')
        sys.exit(1)
    renders = json.loads(open(os.environ['FAKE_GH_RENDERS']).read())
    sys.stdout.write('HTTP/2.0 200 R\n\r\n' + renders[body['text']])
    sys.exit(0)
found = f'{method} {path}' in routes
out = routes.get(f'{method} {path}', {'message': 'Not Found'})
sys.stdout.write(f'HTTP/2.0 {200 if found else 404} R\n\r\n' + json.dumps(out))
sys.exit(0 if found else 1)
"""
PERMISSIONS = ('actions', 'contents', 'issues', 'pull-requests')
FAKE_TOKEN = {
    'inputs': {
        k: {}
        for k in (
            'client-id',
            'private-key',
            'owner',
            'repositories',
            *(f'permission-{p}' for p in PERMISSIONS),
        )
    },
    'outputs': {'token': {'value': 't'}, 'app-slug': {'value': 'tribble-trouble'}},
    'runs': {
        'using': 'composite',
        'steps': [
            {
                'shell': 'bash',
                'run': 'echo "mint owner=${{ inputs.owner }} repositories=${{ inputs.repositories }}'
                + ''.join(f' {p}=${{{{ inputs.permission-{p} }}}}' for p in PERMISSIONS)
                + '" >> "$FAKE_GH_LOG"\n',
            }
        ],
    },
}
FAKE_DOWNLOAD = {
    'inputs': {k: {} for k in ('name', 'path', 'github-token', 'repository', 'run-id')},
    'runs': {
        'using': 'composite',
        'steps': [
            {
                'shell': 'bash',
                'run': 'mkdir -p "${{ inputs.path }}"\n'
                'cp -R "$FAKE_PROPOSAL/." "${{ inputs.path }}/"\n',
            }
        ],
    },
}
APP_MINT = {
    'contents': 'write',
    'issues': 'write',
    'pull-requests': 'write',
    'actions': '',
}
READ_MINT = {'actions': 'read', 'issues': 'read', 'contents': '', 'pull-requests': ''}


class WorkflowRun(unittest.TestCase):
    """The propose job replayed end to end on this workflow: gh answers from a
    route table, and the token and download actions are local stand-ins that
    record what they were asked for."""

    def replay(self, repo, routes, proposal, owner='cplieger'):
        """(exit code, replay result, gh calls, token mints) of one run as
        `owner`'s ci, on its matrix row for `repo`."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            cwd, bin_ = tmp / 'cwd', tmp / 'bin'
            cwd.mkdir()
            bin_.mkdir()
            (cwd / 'scripts').symlink_to(Path(__file__).resolve().parent)
            (bin_ / 'gh').write_text(FAKE_GH)
            (bin_ / 'gh').chmod(0o755)
            for name, spec in (('token', FAKE_TOKEN), ('download', FAKE_DOWNLOAD)):
                (cwd / 'fake' / name).mkdir(parents=True)
                (cwd / 'fake' / name / 'action.yml').write_text(yaml.safe_dump(spec))
            doc = yaml.safe_load(WORKFLOW.read_text())
            for step in doc['jobs']['propose']['steps']:
                uses = step.get('uses', '')
                if uses.startswith('actions/create-github-app-token@'):
                    step['uses'] = './fake/token'
                elif uses.startswith('actions/download-artifact@'):
                    step['uses'] = './fake/download'
            (tmp / 'wf.yaml').write_text(yaml.safe_dump(doc))
            proposal(tmp / 'proposal')
            (tmp / 'routes.json').write_text(json.dumps(routes))
            (tmp / 'runner').mkdir()
            context = {
                'github': {'repository_owner': owner, 'repository': f'{owner}/ci'},
                'matrix': {'repo': repo, 'full_name': f'{owner}/{repo}'},
                'secrets': {'SYNC_APP_ID': 'id', 'SYNC_APP_PRIVATE_KEY': 'key'},
                'needs': {'plan': {'result': 'success', 'outputs': {}}},
                'runner': {'temp': str(tmp / 'runner')},
            }
            (tmp / 'ctx.json').write_text(json.dumps(context))
            log = tmp / 'log'
            log.touch()
            env = {
                'PATH': f'{bin_}:{os.environ["PATH"]}',
                'FAKE_GH_LOG': str(log),
                'FAKE_GH_ROUTES': str(tmp / 'routes.json'),
                'FAKE_PROPOSAL': str(tmp / 'proposal'),
                'FAKE_GH_RENDERS': str(RENDERS_FILE),
                'FAKE_GH_CONTEXT': f'{owner}/{repo}',
            }
            argv = ['--workflow', str(tmp / 'wf.yaml'), '--job', 'propose']
            argv += ['--context', str(tmp / 'ctx.json'), '--cwd', str(cwd)]
            argv += ['--out', str(tmp / 'out.json')]
            with unittest.mock.patch.dict(os.environ, env), redirect_stderr(io.StringIO()):
                rc = workflow_replay.main(argv)
            result = json.loads((tmp / 'out.json').read_text())
            calls, mints = [], []
            for line in log.read_text().splitlines():
                if line.startswith('mint '):
                    mints.append(dict(kv.split('=', 1) for kv in line[5:].split(' ')))
                else:
                    calls.append(tuple(json.loads(line)))
        return rc, result, calls, mints

    def releasename_routes(self, issues=(), runs=None):
        runs_path = RUNS.replace(API, SAPI)
        run = a_run(41, head_repository={'full_name': 'cplieger/releasename'})
        routes = {
            f'GET {runs_path}': runs_page(runs or [run]),
            f'GET {artifacts_of(41, SAPI)}': {'total_count': 1, 'artifacts': [an_artifact()]},
            f'GET {OPEN}&page=1': [i for i in issues if i['state'] == 'open'],
            f'GET {CLOSED}&page=1': [i for i in issues if i['state'] != 'open'],
            f'POST {SAPI}/issues': {'html_url': issue_url(20)},
            f'POST {SAPI}/labels': {},
        }
        for label in (cdr.ISSUE_LABEL, *RELEASENAME['labels']):
            routes[f'GET {SAPI}/labels/{label}'] = {'name': label}
        for n in range(1, 60):
            routes[f'PATCH {SAPI}/issues/{n}'] = {'html_url': issue_url(n)}
        return routes

    @staticmethod
    def notices_proposal(entries):
        return lambda root: write_proposal(root, [], notices=entries)

    @staticmethod
    def writes(calls):
        return [c for c in calls if c[0] != 'GET' and c[1] != 'markdown']

    def mint(self, permissions, repo='releasename', owner='cplieger'):
        return {'owner': owner, 'repositories': repo, **permissions}

    def test_notices_only_mints_issue_token(self):
        gone = an_issue(3, notices_of([a_notice('gone')])[0])
        entries = [a_notice('a'), a_notice('b')]
        a, b = notices_of(entries)
        rc, result, calls, mints = self.replay(
            'releasename', self.releasename_routes([gone]), self.notices_proposal(entries)
        )
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(mints, [self.mint(READ_MINT), self.mint(APP_MINT)])

        def text(n):
            return {'title': n.title, 'body': n.body, 'labels': [cdr.ISSUE_LABEL, *n.labels]}

        self.assertEqual(
            self.writes(calls),
            [
                ('POST', f'{SAPI}/issues', text(a)),
                ('POST', f'{SAPI}/issues', text(b)),
                ('PATCH', f'{SAPI}/issues/3', {'state': 'closed', 'state_reason': 'completed'}),
            ],
        )
        self.assertFalse([c for c in calls if '/pulls' in c[1] or '/git/' in c[1]])
        self.assertIn("Propose ${{ matrix.full_name }}'s refresh (if false)", result['ran'])

    def test_no_change_mints_no_token(self):
        (a,) = notices_of([a_notice('a')])
        rc, result, calls, mints = self.replay(
            'releasename',
            self.releasename_routes([an_issue(3, a)]),
            self.notices_proposal([a_notice('a')]),
        )
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(mints, [self.mint(READ_MINT)])
        self.assertEqual(self.writes(calls), [])
        for step in ('Mint the App token', "Write the notices' issues"):
            self.assertIn(f'{step} (if false)', result['ran'])

    def test_failed_refresh_closes_nothing(self):
        (a,) = notices_of([a_notice('a')])
        open_issues = [an_issue(3, a), an_issue(4, notices_of([a_notice('b')])[0])]
        failed = a_run(
            42, conclusion='failure', head_repository={'full_name': 'cplieger/releasename'}
        )
        older = a_run(41, head_repository={'full_name': 'cplieger/releasename'})
        expired = self.releasename_routes(open_issues)
        expired[f'GET {artifacts_of(41, SAPI)}'] = {
            'total_count': 1,
            'artifacts': [an_artifact(expired=True)],
        }
        for name, routes, proposal, step in (
            (
                'an expired proposal',
                expired,
                self.notices_proposal([]),
                'Find the refresh run',
            ),
            (
                'a failed newest run',
                self.releasename_routes(open_issues, runs=[failed, older]),
                self.notices_proposal([]),
                'Find the refresh run',
            ),
            (
                'a proposal without notices.json',
                self.releasename_routes(open_issues),
                lambda root: write_proposal(root, []),
                'Check the proposal',
            ),
        ):
            with self.subTest(name):
                rc, result, calls, mints = self.replay('releasename', routes, proposal)
                self.assertEqual(rc, 1)
                self.assertIn(f"step '{step}' exited 1", result['failed'])
                self.assertEqual(mints, [self.mint(READ_MINT)])
                self.assertEqual(self.writes(calls), [])
                self.assertFalse([c for c in calls if '/issues' in c[1]])

    def test_a_fixture_run_opens_edits_reopens_and_closes_and_caps_at_10(self):
        entries = [a_notice(f'n{i:02}') for i in range(13)]
        entries[2] = a_notice('n02', upstream='sonarr', **{'from': FROM, 'to': TO})
        ns = notices_of(entries)
        issues = [
            an_issue(1, ns[0], title='old'),
            an_issue(2, ns[1], state='closed'),
            an_issue(3, notices_of([a_notice('gone')])[0]),
        ]
        rc, result, calls, _ = self.replay(
            'releasename', self.releasename_routes(issues), self.notices_proposal(entries)
        )
        self.assertEqual(rc, 0, result.get('failed'))
        writes = self.writes(calls)
        self.assertEqual(
            [(m, p) for m, p, _ in writes],
            [
                ('PATCH', f'{SAPI}/issues/1'),
                ('PATCH', f'{SAPI}/issues/2'),
                *[('POST', f'{SAPI}/issues')] * 10,
                ('PATCH', f'{SAPI}/issues/3'),
            ],
        )
        self.assertEqual(writes[0][2]['title'], ns[0].title)
        self.assertEqual(writes[1][2]['state'], 'open')
        self.assertEqual([w[2]['title'] for w in writes[2:11]], [n.title for n in ns[2:11]])
        linked = [w[2]['body'] for w in writes if w[2] and '://' in w[2].get('body', '')]
        self.assertEqual(linked, [ns[2].body])
        self.assertEqual(re.findall(r'\S+://\S+', ns[2].body), [SONARR_COMPARE])
        bulk = writes[11][2]
        rendered = [c[2]['text'] for c in calls if c[1] == 'markdown']
        self.assertEqual(rendered, [*(n.body for n in ns), bulk['body']])
        self.assertEqual(bulk['title'], cdr.BULK_TITLE)
        self.assertIn(ns[11].title, bulk['body'])
        self.assertIn(ns[12].title, bulk['body'])
        self.assertEqual(writes[12][2], {'state': 'closed', 'state_reason': 'completed'})

    def test_a_failed_issue_write_still_opens_the_pull_request(self):
        path = 'upstream/patterns_gen.go'
        routes = self.releasename_routes()
        del routes[f'POST {SAPI}/issues']
        for (m, p), v in base_routes().items():
            routes[f'{m} {p.replace(API, SAPI)}'] = v
        for ref in (BASE, TIP):
            routes[f'GET {SAPI}/contents/{path}?ref={ref}'] = {'sha': 'blob'}

        def proposal(root):
            write_proposal(root, [path], {path: b'new\n'}, notices=[a_notice('a')])

        rc, result, calls, mints = self.replay('releasename', routes, proposal)
        self.assertEqual(rc, 1)
        self.assertIn('step "Write the notices\' issues" exited 1', result['failed'])
        self.assertEqual(mints, [self.mint(READ_MINT), self.mint(APP_MINT)])
        writes = self.writes(calls)
        self.assertEqual(writes[0][:2], ('POST', f'{SAPI}/issues'))
        self.assertEqual(writes[-1][:2], ('POST', f'{SAPI}/pulls'))

    def test_files_only_opens_the_pull_request_and_writes_no_issue(self):
        routes = {f'{m} {p}': v for (m, p), v in base_routes().items()}
        routes[f'GET {RUNS}'] = runs_page([a_run(41)])
        routes[f'GET {artifacts_of(41)}'] = {'total_count': 1, 'artifacts': [an_artifact()]}

        def proposal(root):
            write_proposal(root, ['scripttable.go'], {'scripttable.go': b'new\n'})

        rc, result, calls, mints = self.replay('langtag', routes, proposal)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(mints, [self.mint(READ_MINT, 'langtag'), self.mint(APP_MINT, 'langtag')])
        self.assertEqual(self.writes(calls)[-1][:2], ('POST', f'{API}/pulls'))
        self.assertFalse([c for c in calls if '/issues' in c[1] or '/labels' in c[1]])
        self.assertIn("Write the notices' issues (if false)", result['ran'])

    def test_an_organization_owner_reads_and_writes_only_its_own_repository(self):
        own = 'escarcelle/langtag'
        routes = {as_owner('escarcelle', f'{m} {p}'): v for (m, p), v in base_routes().items()}
        routes[as_owner('escarcelle', f'GET {RUNS}')] = runs_page(
            [
                a_run(42, head_repository={'full_name': 'cplieger/langtag'}),
                a_run(41, head_repository={'full_name': own}),
            ]
        )
        for run_id in (41, 42):
            routes[as_owner('escarcelle', f'GET {artifacts_of(run_id)}')] = {
                'total_count': 1,
                'artifacts': [an_artifact()],
            }

        def proposal(root):
            write_proposal(root, ['scripttable.go'], {'scripttable.go': b'new\n'})

        rc, result, calls, mints = self.replay('langtag', routes, proposal, owner='escarcelle')
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(
            mints,
            [
                self.mint(READ_MINT, 'langtag', 'escarcelle'),
                self.mint(APP_MINT, 'langtag', 'escarcelle'),
            ],
        )
        self.assertEqual(
            [c[1] for c in calls if not c[1].startswith(f'repos/{own}') and c[1] != 'graphql'], []
        )
        self.assertNotIn(as_owner('escarcelle', artifacts_of(42)), [c[1] for c in calls])
        self.assertEqual(self.writes(calls)[-1][:2], ('POST', f'repos/{own}/pulls'))


# The first page ghrest reads of each owner's listing.
LISTING_PAGES = {
    o: f'{path}{"&" if "?" in path else "?"}per_page=100&page=1'
    for o, path in owner_fixture.LISTING_PATHS.items()
}


class Workflow(unittest.TestCase):
    def replay_plan(self, owner, only=''):
        """(exit code, replay result, gh calls) of the plan job run as `owner`'s
        ci over a listing holding langtag under cplieger and releasename under
        escarcelle."""
        listing = [
            owner_fixture.repo_row('cplieger', 'langtag'),
            owner_fixture.repo_row('escarcelle', 'releasename'),
        ]
        routes = {
            f'GET users/{o}': {'login': o, 'type': t}
            for o, t in owner_fixture.ACCOUNT_TYPES.items()
        }
        for page in LISTING_PAGES.values():
            routes[f'GET {page}'] = listing
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'cwd').mkdir()
            (tmp / 'cwd' / 'scripts').symlink_to(Path(__file__).resolve().parent)
            (tmp / 'bin').mkdir()
            (tmp / 'bin' / 'gh').write_text(FAKE_GH)
            (tmp / 'bin' / 'gh').chmod(0o755)
            (tmp / 'routes.json').write_text(json.dumps(routes))
            (tmp / 'log').touch()
            context = {
                'github': {'repository_owner': owner, 'repository': f'{owner}/ci'},
                'inputs': {'only': only},
                'secrets': {'CI_SCHEDULE': 'tok'},
            }
            (tmp / 'ctx.json').write_text(json.dumps(context))
            argv = ['--workflow', str(WORKFLOW), '--job', 'plan']
            argv += ['--context', str(tmp / 'ctx.json')]
            argv += ['--cwd', str(tmp / 'cwd'), '--out', str(tmp / 'out.json')]
            env = {
                'PATH': f'{tmp / "bin"}:{os.environ["PATH"]}',
                'FAKE_GH_LOG': str(tmp / 'log'),
                'FAKE_GH_ROUTES': str(tmp / 'routes.json'),
            }
            with unittest.mock.patch.dict(os.environ, env), redirect_stderr(io.StringIO()):
                rc = workflow_replay.main(argv)
            result = json.loads((tmp / 'out.json').read_text())
            calls = [json.loads(line)[1] for line in (tmp / 'log').read_text().splitlines()]
        return rc, result, calls

    def test_two_owners_each_plan_only_their_own_repository(self):
        for owner, own in (('cplieger', 'langtag'), ('escarcelle', 'releasename')):
            with self.subTest(owner):
                rc, result, calls = self.replay_plan(owner)
                self.assertEqual(rc, 0, result.get('failed'))
                self.assertEqual(json.loads(result['outputs']['matrix']), rows_of(owner, [own]))
                self.assertEqual(calls, [f'users/{owner}', LISTING_PAGES[owner]])

    def test_only_limits_the_matrix(self):
        rc, result, _ = self.replay_plan('cplieger', 'langtag')
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(json.loads(result['outputs']['matrix']), rows_of('cplieger', ['langtag']))

    def test_a_third_owner_is_refused_before_any_call(self):
        rc, result, calls = self.replay_plan('evil')
        self.assertEqual(rc, 1)
        self.assertIn("'evil'", result['failed'])
        self.assertEqual(calls, [])


APP_KEY = {
    'client-id': '${{ secrets.SYNC_APP_ID }}',
    'private-key': '${{ secrets.SYNC_APP_PRIVATE_KEY }}',
    'owner': '${{ github.repository_owner }}',
    'repositories': '${{ matrix.repo }}',
}
CHECKOUT = {
    'name': 'Checkout',
    'uses': 'actions/checkout@SHA',
    'with': {'persist-credentials': False},
}
SETUP_PYTHON = {
    'name': 'Setup Python',
    'uses': 'actions/setup-python@SHA',
    'with': {'python-version': '3.15'},
}
JOBS = {
    'plan': {
        'cache-mode': 'none',
        'runs-on': 'ubuntu-26.04',
        'timeout-minutes': 5,
        'outputs': {'matrix': '${{ steps.plan.outputs.matrix }}'},
        'steps': [
            CHECKOUT,
            SETUP_PYTHON,
            {
                'name': 'Plan the repositories',
                'id': 'plan',
                'env': {'GH_TOKEN': '${{ secrets.CI_SCHEDULE }}', 'ONLY': '${{ inputs.only }}'},
                'run': 'set -euo pipefail\n'
                'python3 scripts/community_data_refresh.py plan --only "$ONLY"\n',
            },
        ],
    },
    'propose': {
        'cache-mode': 'none',
        'name': 'propose (${{ matrix.repo }})',
        'needs': 'plan',
        'strategy': {
            'fail-fast': False,
            'matrix': {'include': '${{ fromJSON(needs.plan.outputs.matrix) }}'},
        },
        'runs-on': 'ubuntu-26.04',
        'timeout-minutes': 10,
        'permissions': {'contents': 'read'},
        'concurrency': {
            'group': 'community-data-refresh-${{ matrix.repo }}',
            'cancel-in-progress': False,
        },
        'steps': [
            CHECKOUT,
            SETUP_PYTHON,
            {
                'name': 'Mint the read token',
                'id': 'read-token',
                'uses': 'actions/create-github-app-token@SHA',
                'with': {**APP_KEY, 'permission-actions': 'read', 'permission-issues': 'read'},
            },
            {
                'name': 'Find the refresh run',
                'id': 'run',
                'env': {
                    'GH_TOKEN': '${{ steps.read-token.outputs.token }}',
                    'REPO': '${{ matrix.full_name }}',
                },
                'run': 'set -euo pipefail\n'
                'python3 scripts/community_data_refresh.py locate --repo "$REPO"\n',
            },
            {
                'name': 'Download the proposal',
                'uses': 'actions/download-artifact@SHA',
                'with': {
                    'name': 'community-data-refresh',
                    'path': '${{ runner.temp }}/proposal',
                    'github-token': '${{ steps.read-token.outputs.token }}',
                    'repository': '${{ matrix.full_name }}',
                    'run-id': '${{ steps.run.outputs.run-id }}',
                },
            },
            {
                'name': 'Check the proposal',
                'id': 'check',
                'env': {
                    'GH_TOKEN': '${{ steps.read-token.outputs.token }}',
                    'REPO': '${{ matrix.full_name }}',
                    'PROPOSAL': '${{ runner.temp }}/proposal',
                    'PLAN': '${{ runner.temp }}/issues.json',
                },
                'run': 'set -euo pipefail\n'
                'python3 scripts/community_data_refresh.py check --repo "$REPO"'
                ' --proposal "$PROPOSAL" --plan "$PLAN"\n',
            },
            {
                'name': 'Mint the App token',
                'if': "steps.check.outputs.changed == 'true'"
                " || steps.check.outputs.notices_changed == 'true'",
                'id': 'app-token',
                'uses': 'actions/create-github-app-token@SHA',
                'with': {
                    **APP_KEY,
                    'permission-contents': 'write',
                    'permission-issues': 'write',
                    'permission-pull-requests': 'write',
                },
            },
            {
                'name': "Write the notices' issues",
                'if': "${{ !cancelled() && steps.app-token.outcome == 'success'"
                " && steps.check.outputs.notices_changed == 'true' }}",
                'env': {
                    'GH_TOKEN': '${{ steps.app-token.outputs.token }}',
                    'REPO': '${{ matrix.full_name }}',
                    'PLAN': '${{ runner.temp }}/issues.json',
                },
                'run': 'set -euo pipefail\n'
                'python3 scripts/community_data_refresh.py issues --repo "$REPO" --plan "$PLAN"\n',
            },
            {
                'name': "Propose ${{ matrix.full_name }}'s refresh",
                'if': "${{ !cancelled() && steps.app-token.outcome == 'success'"
                " && steps.check.outputs.changed == 'true' }}",
                'env': {
                    'GH_TOKEN': '${{ steps.app-token.outputs.token }}',
                    'APP_SLUG': '${{ steps.app-token.outputs.app-slug }}',
                    'REPO': '${{ matrix.full_name }}',
                    'BASE': '${{ steps.run.outputs.base }}',
                    'PROPOSAL': '${{ runner.temp }}/proposal',
                },
                'run': 'set -euo pipefail\n'
                'python3 scripts/community_data_refresh.py propose --repo "$REPO"'
                ' --base "$BASE" --proposal "$PROPOSAL" --bot "${APP_SLUG}[bot]"\n',
            },
        ],
    },
    'notify': {
        'needs': ['plan', 'propose'],
        'if': 'always()',
        'permissions': {'actions': 'read', 'contents': 'read', 'issues': 'write'},
        'uses': './.github/workflows/notify-failure.yaml',
        'with': {
            'workflow': '${{ github.workflow }}',
            'run-url': '${{ github.server_url }}/${{ github.repository }}'
            '/actions/runs/${{ github.run_id }}',
            'scope': '${{ inputs.only }}',
        },
    },
}


class Owner(unittest.TestCase):
    """Each command acts only on a repository of the running ci's owner."""

    def test_every_command_refuses_a_repository_outside_the_owner_before_any_call(self):
        tail = {
            'locate': [],
            'check': ['--proposal', 'p', '--plan', 'plan.json'],
            'propose': ['--base', BASE, '--proposal', 'p', '--bot', BOT],
            'issues': ['--plan', 'plan.json'],
        }
        for name, other in (('cplieger', 'escarcelle'), ('escarcelle', 'cplieger')):
            for repo in ('langtag', f'{other}/langtag', 'evil/langtag', f'{name}/langtag/x', ''):
                for command, rest in tail.items():
                    with self.subTest(owner=name, repo=repo, command=command):
                        fake, err = FakeGitHub({}), io.StringIO()
                        gh = ghrest.Client(run=fake, sleep=lambda _: None)
                        with (
                            unittest.mock.patch.object(cdr, 'OWNER', name),
                            unittest.mock.patch.object(ghrest, 'DEFAULT', gh),
                            redirect_stderr(err),
                            redirect_stdout(io.StringIO()),
                        ):
                            self.assertEqual(cdr.main([command, '--repo', repo, *rest]), 1)
                        self.assertTrue(err.getvalue().startswith('::error::'))
                        self.assertIn(repr(repo), err.getvalue())
                        self.assertEqual(fake.asked, [])

    def test_a_run_of_the_other_owner_s_repository_is_never_this_owner_s(self):
        own = 'escarcelle/langtag'
        runs = [
            a_run(42, head_repository={'full_name': 'cplieger/langtag'}),
            a_run(41, head_repository={'full_name': own}),
        ]
        routes = {('GET', as_owner('escarcelle', RUNS)): runs_page(runs)}
        for run_id in (41, 42):
            routes['GET', as_owner('escarcelle', artifacts_of(run_id))] = {
                'artifacts': [an_artifact()]
            }
        fake = FakeGitHub(routes)
        with unittest.mock.patch.object(cdr, 'OWNER', 'escarcelle'):
            run = cdr.locate(ghrest.Client(run=fake, sleep=lambda _: None), own)
        self.assertEqual(run.id, 41)
        self.assertTrue(all(path.startswith(f'repos/{own}/') for path in fake.asked), fake.asked)

    def test_an_issue_the_listing_answers_for_the_other_owner_is_refused(self):
        own = 'escarcelle/releasename'
        theirs = {'repository_url': RELEASENAME_URL, 'number': 3, 'state': 'open', 'labels': []}
        mine = {**theirs, 'repository_url': f'https://api.github.com/repos/{own}'}
        self.assertEqual(cdr.issues_in([mine], 'GET x', own), [mine])
        with self.assertRaisesRegex(
            cdr.RefusedError, rf"issue 3 of '{re.escape(RELEASENAME_URL)}', not of {own}\Z"
        ):
            cdr.issues_in([theirs], 'GET x', own)

    def test_the_script_refuses_a_third_owner_or_none_before_any_call(self):
        base = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        for env, named in (
            ({'GITHUB_REPOSITORY_OWNER': 'evil'}, "'evil'"),
            ({}, 'GITHUB_REPOSITORY_OWNER is not set'),
        ):
            with self.subTest(env=env), tempfile.TemporaryDirectory() as tmp:
                done = subprocess.run(
                    [sys.executable, str(SCRIPT), 'plan'],
                    env={**base, **env, 'GH_TOKEN': '', 'PATH': tmp},
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(named, done.stderr)
                self.assertEqual(done.stdout, '')


# YAML 1.1 resolves on as true, which PyYAML follows: https://yaml.org/type/bool.html
TOP = {
    'name': 'Community data refresh',
    True: {
        'schedule': [{'cron': '17 8 3 * *'}],
        'workflow_dispatch': {
            'inputs': {
                'only': {
                    'description': 'Space/comma-separated repo names to limit the run.'
                    ' Empty runs every listed repository.',
                    'type': 'string',
                    'required': False,
                    'default': '',
                }
            }
        },
    },
    'permissions': {'contents': 'read'},
}


class WorkflowShape(unittest.TestCase):
    """The trust boundary is the whole workflow, compared exactly: it runs only
    on schedule or by hand, no job checks out or runs a refreshed repository's
    code, the read token can only read its runs and issues, and the write token
    is minted only for a checked change and reaches only the issue and propose
    steps. Changing any key or step changes TOP or JOBS."""

    def unpinned(self, job):
        """`job` with each action's commit SHA replaced by `SHA`, after checking
        it is one."""
        steps = []
        for step in job.get('steps', []):
            if 'uses' in step:
                action, _, sha = step['uses'].partition('@')
                self.assertRegex(sha, r'\A[0-9a-f]{40}\Z', step['uses'])
                step = {**step, 'uses': f'{action}@SHA'}
            steps.append(step)
        return {**job, 'steps': steps} if 'steps' in job else job

    def test_the_workflow_is_exactly_the_reviewed_one(self):
        doc = yaml.safe_load(WORKFLOW.read_text())
        self.assertEqual({k: v for k, v in doc.items() if k != 'jobs'}, TOP)
        self.assertEqual(list(doc['jobs']), list(JOBS))
        for name, want in JOBS.items():
            with self.subTest(name):
                self.assertEqual(self.unpinned(doc['jobs'][name]), want)


if __name__ == '__main__':
    unittest.main()
