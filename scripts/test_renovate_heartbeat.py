"""Pin scripts/renovate_heartbeat.py's verdicts against canned search responses.

Run: python3 -m unittest discover -s scripts -p 'test_renovate_heartbeat.py'
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ghrest
import owner_fixture
import renovate_heartbeat
import workflow_replay

SCRIPTS = Path(__file__).resolve().parent
NOW = datetime(2026, 10, 28, 9, 0, tzinfo=UTC)
SINCE = '2026-10-26T09:00:00Z'
PR = {
    'number': 1392,
    'title': 'chore(deps): update renovate/renovate docker tag to v44.190.1 (dev)',
    'html_url': 'https://github.com/cplieger/docker-renovate-scheduler/pull/1392',
    'repository_url': 'https://api.github.com/repos/cplieger/docker-renovate-scheduler',
    'created_at': '2026-10-28T03:06:55Z',
}


def search(total, items=(), *, incomplete=False):
    return 200, {'total_count': total, 'incomplete_results': incomplete, 'items': list(items)}


def answer(args, status, body):
    out = f'HTTP/2.0 {status} X\r\ncontent-type: application/json\r\n\r\n{json.dumps(body)}'
    return subprocess.CompletedProcess(args, 0 if status < 400 else 1, out.encode(), b'')


class FakeGh:
    """Answers the `users/<owner>` type read from `types` and each search with the
    next canned (status, body), recording every path and search query."""

    def __init__(self, *answers, types=None):
        self.answers, self.queries, self.paths = list(answers), [], []
        self.types = owner_fixture.ACCOUNT_TYPES if types is None else types

    def __call__(self, args, stdin=None, timeout=None):
        self.paths.append(args[-1])
        url = urlsplit(args[-1])
        if url.path.startswith('users/'):
            login = url.path.removeprefix('users/')
            if login not in self.types:
                return answer(args, 404, {'message': 'Not Found'})
            return answer(args, 200, {'login': login, 'type': self.types[login]})
        self.queries.append(parse_qs(url.query)['q'][0])
        status, body = self.answers.pop(0)
        return answer(args, status, body)


class HeartbeatTest(unittest.TestCase):
    def run_main(self, gh, *extra, owner='cplieger'):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.body, self.comment = tmp / 'body.md', tmp / 'comment.md'
        argv = [
            '--author',
            'app/tribble-trouble',
            '--owner',
            owner,
            '--run-url',
            'https://example.invalid/run/1',
            '--body-file',
            str(self.body),
            '--comment-file',
            str(self.comment),
            *extra,
        ]
        client = ghrest.Client(run=gh, sleep=lambda _s: None)
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = renovate_heartbeat.main(argv, client=client, now=NOW)
        return code, out.getvalue().strip(), err.getvalue()

    def test_a_recent_pull_request_is_alive_and_words_the_closing_comment(self):
        gh = FakeGh(search(3, [PR]))
        code, verdict, _ = self.run_main(gh)
        self.assertEqual((code, verdict), (0, 'alive'))
        self.assertEqual(
            gh.queries,
            [f'is:pr author:app/tribble-trouble user:cplieger head:renovate created:>={SINCE}'],
        )
        comment = self.comment.read_text()
        self.assertIn('opened 3 pull requests in the last 48 hours', comment)
        self.assertIn('[cplieger/docker-renovate-scheduler#1392](', comment)
        self.assertFalse(self.body.exists())

    def test_a_count_without_items_is_still_alive(self):
        code, verdict, _ = self.run_main(FakeGh(search(2)))
        self.assertEqual((code, verdict), (0, 'alive'))
        self.assertIn(
            'opened 2 pull requests in the last 48 hours. Closing.', self.comment.read_text()
        )

    def test_an_empty_window_is_stalled_and_names_the_newest_pull_request(self):
        gh = FakeGh(search(0), search(812, [PR]))
        code, verdict, _ = self.run_main(gh)
        self.assertEqual((code, verdict), (0, 'stalled'))
        self.assertEqual(
            gh.queries[1], 'is:pr author:app/tribble-trouble user:cplieger head:renovate'
        )
        body = self.body.read_text()
        self.assertIn(f'in the last 48 hours, since {SINCE}', body)
        self.assertIn('Its newest pull request is [cplieger/docker-renovate-scheduler#1392](', body)
        self.assertIn('1. The container is running and healthy', body)
        self.assertIn('Run: https://example.invalid/run/1', body)
        self.assertNotIn('—', body, 'an em dash is refused in public issue text')
        self.assertFalse(self.comment.exists())

    def test_an_author_with_no_pull_request_at_all_is_stalled(self):
        code, verdict, _ = self.run_main(FakeGh(search(0), search(0)))
        self.assertEqual((code, verdict), (0, 'stalled'))
        self.assertIn('finds no pull request by it at all', self.body.read_text())

    def test_the_window_follows_hours(self):
        gh = FakeGh(search(1, [PR]))
        self.run_main(gh, '--hours', '24')
        self.assertTrue(gh.queries[0].endswith('created:>=2026-10-27T09:00:00Z'))

    def test_an_incomplete_empty_search_gives_no_verdict(self):
        code, verdict, err = self.run_main(FakeGh(search(0, incomplete=True)))
        self.assertEqual((code, verdict), (1, ''))
        self.assertIn('incomplete', err)
        self.assertFalse(self.body.exists())

    def test_an_incomplete_empty_lookup_of_the_newest_gives_no_verdict(self):
        code, verdict, err = self.run_main(FakeGh(search(0), search(0, incomplete=True)))
        self.assertEqual((code, verdict), (1, ''))
        self.assertIn('incomplete', err)
        self.assertFalse(self.body.exists())

    def test_a_failed_search_gives_no_verdict(self):
        gh = FakeGh(*[(500, {'message': 'boom'})] * 4)
        code, verdict, err = self.run_main(gh)
        self.assertEqual((code, verdict), (1, ''))
        self.assertIn('pull request search failed', err)
        self.assertFalse(self.body.exists())

    def test_two_owners_each_search_only_their_own_repositories(self):
        for login, scope in (('cplieger', 'user'), ('escarcelle', 'org')):
            with self.subTest(login):
                gh = FakeGh(search(0), search(0))
                code, verdict, _ = self.run_main(gh, owner=login)
                self.assertEqual((code, verdict), (0, 'stalled'))
                self.assertEqual(gh.paths[0], f'users/{login}')
                self.assertEqual(
                    gh.queries,
                    [
                        (
                            f'is:pr author:app/tribble-trouble {scope}:{login} head:renovate '
                            f'created:>={SINCE}'
                        ),
                        f'is:pr author:app/tribble-trouble {scope}:{login} head:renovate',
                    ],
                )
                self.assertIn(f'in any `{login}` repository', self.body.read_text())

    def test_a_third_owner_or_none_is_refused_before_any_call(self):
        for bad in ('evil', '', 'Cplieger', 'cplieger/ci'):
            with self.subTest(bad):
                gh = FakeGh()
                code, verdict, err = self.run_main(gh, owner=bad)
                self.assertEqual((code, verdict), (2, ''))
                self.assertIn('::error::--owner ', err)
                self.assertEqual(gh.paths, [])
                self.assertFalse(self.body.exists())
                self.assertFalse(self.comment.exists())

    def test_an_unknown_account_type_or_a_failed_type_read_gives_no_verdict(self):
        for types in ({'cplieger': 'Bot'}, {}):
            with self.subTest(types):
                gh = FakeGh(types=types)
                code, verdict, err = self.run_main(gh)
                self.assertEqual((code, verdict), (1, ''))
                self.assertIn('cannot tell whether cplieger is a user or an organization', err)
                self.assertEqual(gh.paths, ['users/cplieger'])
                self.assertFalse(self.body.exists())

    def test_hours_below_one_is_refused(self):
        with self.assertRaises(SystemExit) as raised:
            self.run_main(FakeGh(), '--hours', '0')
        self.assertEqual(raised.exception.code, 2)


WORKFLOW = SCRIPTS.parent / '.github' / 'workflows' / 'renovate-heartbeat.yaml'
# Answers the type read from owner_fixture's types and every search with an empty
# window, logging each path; the stub tracker logs its argv.
WORKFLOW_GH = r"""#!/usr/bin/env python3
import json, os, sys
types = json.loads(os.environ['FAKE_TYPES'])
path = sys.argv[-1]
with open(os.environ['FAKE_LOG'], 'a') as f:
    f.write(json.dumps(['gh', path]) + '\n')
if path.startswith('users/') and path[6:] in types:
    body = {'login': path[6:], 'type': types[path[6:]]}
elif path.startswith('search/issues?'):
    body = {'total_count': 0, 'incomplete_results': False, 'items': []}
else:
    sys.stdout.write('HTTP/2.0 404 Not Found\r\n\r\n{"message": "Not Found"}')
    sys.exit(1)
sys.stdout.write('HTTP/2.0 200 OK\r\ncontent-type: application/json\r\n\r\n' + json.dumps(body))
"""
WORKFLOW_TRACKER = """import json, os, sys
with open(os.environ['FAKE_LOG'], 'a') as f:
    f.write(json.dumps(['tracker', *sys.argv[1:]]) + '\\n')
"""


class Workflow(unittest.TestCase):
    """renovate-heartbeat.yaml's check job replayed as each owner's ci, with the real
    heartbeat script over a stub gh and a stub tracker."""

    def replay(self, login):
        """(exit code, gh paths, tracker argv list) of one stalled run as `login`'s ci."""
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cwd, bin_, log = tmp / 'cwd', tmp / 'bin', tmp / 'log'
        (cwd / 'scripts').mkdir(parents=True)
        bin_.mkdir()
        for name in ('renovate_heartbeat.py', 'ghrest.py', 'owner.py', 'workflow_commands.py'):
            (cwd / 'scripts' / name).symlink_to(SCRIPTS / name)
        (cwd / 'scripts' / 'tracker_issue.py').write_text(WORKFLOW_TRACKER)
        (bin_ / 'gh').write_text(WORKFLOW_GH)
        (bin_ / 'gh').chmod(0o755)
        log.write_text('')
        context = {
            'github': {
                'repository': f'{login}/ci',
                'repository_owner': login,
                'server_url': 'https://github.com',
                'run_id': '7',
                'workflow': 'Renovate heartbeat',
            },
            'inputs': {},
            'secrets': {'CI_SCHEDULE': 'x'},
        }
        (tmp / 'ctx.json').write_text(json.dumps(context))
        env = {
            'PATH': f'{bin_}{os.pathsep}{os.environ["PATH"]}',
            'FAKE_LOG': str(log),
            'FAKE_TYPES': json.dumps(owner_fixture.ACCOUNT_TYPES),
        }
        argv = ['--workflow', str(WORKFLOW), '--job', 'check', '--cwd', str(cwd)]
        argv += ['--context', str(tmp / 'ctx.json'), '--out', str(tmp / 'out.json')]
        with unittest.mock.patch.dict(os.environ, env), contextlib.redirect_stderr(io.StringIO()):
            rc = workflow_replay.main(argv)
        calls = [json.loads(line) for line in log.read_text().splitlines()]
        gh = [c[1] for c in calls if c[0] == 'gh']
        tracker = [c[1:] for c in calls if c[0] == 'tracker']
        return rc, gh, tracker

    def test_two_owners_each_file_in_their_own_repository_assigned_to_the_account_holder(self):
        for login, scope in (('cplieger', 'user'), ('escarcelle', 'org')):
            with self.subTest(login):
                rc, gh, tracker = self.replay(login)
                self.assertEqual(rc, 0)
                self.assertEqual(gh[0], f'users/{login}')
                self.assertEqual(len(gh), 3)
                for path in gh[1:]:
                    q = parse_qs(urlsplit(path).query)['q'][0]
                    self.assertIn(f' {scope}:{login} ', q)
                (argv,) = tracker
                self.assertEqual(
                    argv[argv.index('--repo') + 1], f'{login}/docker-renovate-scheduler'
                )
                self.assertEqual(argv[argv.index('--mode') + 1], 'upsert')
                self.assertEqual(argv[argv.index('--assignee') + 1], 'cplieger')

    def test_a_third_owner_is_refused_before_any_call(self):
        rc, gh, tracker = self.replay('evil')
        self.assertEqual(rc, 1)
        self.assertEqual((gh, tracker), ([], []))

    def test_the_check_reads_the_owner_from_the_context(self):
        env = yaml.safe_load(WORKFLOW.read_text())['jobs']['check']['steps'][-1]['env']
        self.assertEqual(env['OWNER'], '${{ github.repository_owner }}')
        self.assertEqual(env['REPO'], '${{ github.repository_owner }}/docker-renovate-scheduler')


if __name__ == '__main__':
    unittest.main()
