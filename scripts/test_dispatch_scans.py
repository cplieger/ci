"""dispatch_scans.py: discovery, and a dispatch that is confirmed rather than repeated.

Every line the script writes goes through workflow_commands, so a failure's text cannot
open a command of its own; the tests read stdout and stderr as one stream."""

from __future__ import annotations

import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock

import ghrest
import owner
import owner_fixture

owner_fixture.set_context()

import dispatch_scans as ds  # noqa: E402

NOW = 1_800_000_000
USER = {'login': 'cplieger', 'type': 'User'}
LISTING_URL = {
    'cplieger': 'https://api.github.com/user/repos?affiliation=owner&per_page=100&page=1',
    'escarcelle': 'https://api.github.com/orgs/escarcelle/repos?per_page=100&page=1',
}


def reply(status: int, body=b'', headers: dict | None = None) -> subprocess.CompletedProcess:
    """What `gh api -i` prints for one response."""
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    head = f'HTTP/2.0 {status} Reason\n'
    head += ''.join(f'{k}: {v}\r\n' for k, v in (headers or {}).items())
    rc = 0 if 200 <= status < 300 else 1
    return subprocess.CompletedProcess(['gh'], rc, (head + '\r\n').encode() + body, b'')


class Script:
    """A `run` answering each call with the next reply, recording what it was asked."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls: list[list[str]] = []

    def __call__(self, args, stdin=None, timeout=None):
        self.calls.append([*args, *([stdin.decode()] if stdin else [])])
        return self.replies.pop(0)

    def paths(self, method: str = 'GET') -> list[str]:
        """The path of every call of `method`, in order."""
        out = []
        for call in self.calls:
            sent = call[call.index('-X') + 1] if '-X' in call else 'GET'
            if sent == method:
                out.append(next(a for a in call[2:] if not a.startswith('-') and a != method))
        return out


def api(*replies, **kw) -> tuple[ghrest.Client, Script, list]:
    sleeps: list = []
    run = Script(*replies)
    return ghrest.Client(run=run, sleep=sleeps.append, now=lambda: NOW, **kw), run, sleeps


def repo(name: str, default_branch: str = 'dev', **over) -> dict:
    return owner_fixture.repo_row('cplieger', name, default_branch=default_branch, **over)


REPOS = [
    repo('docker-age', 'main'),
    repo('knell'),
    repo('private-repo', visibility='private'),
    repo('loki', fork=True),
    repo('old', archived=True),
]


class Discovery(unittest.TestCase):
    def test_only_public_non_fork_live_repositories_are_listed(self):
        client, run, _ = api(reply(200, USER), reply(200, REPOS))
        self.assertEqual([r['name'] for r in ds.owned_repos(client)], ['docker-age', 'knell'])
        self.assertEqual(
            run.paths(),
            [
                'users/cplieger',
                'https://api.github.com/user/repos?affiliation=owner&per_page=100&page=1',
            ],
        )

    def test_a_third_owner_is_refused_before_any_call(self):
        client, run, _ = api()
        with (
            unittest.mock.patch.object(ds, 'OWNER', 'evil'),
            self.assertRaisesRegex(owner.OwnerError, "'evil'"),
        ):
            ds.owned_repos(client)
        self.assertEqual(run.calls, [])

    def test_a_listing_row_without_an_owner_fails_the_listing(self):
        row = repo('subflux')
        del row['owner']
        client, _, _ = api(reply(200, USER), reply(200, [row]))
        with self.assertRaises(owner.OwnerError):
            ds.owned_repos(client)

    def test_a_repo_without_security_yml_is_skipped_and_a_two_branch_one_adds_main(self):
        client, run, _ = api(reply(200, {'id': 1}), reply(404, {'message': 'Not Found'}))
        rows, refused = ds.plan(client, [repo('knell'), repo('tool-catalog', 'main')], workers=1)
        self.assertEqual(
            rows, [ds.Target('cplieger/knell', 'dev'), ds.Target('cplieger/knell', 'main')]
        )
        self.assertEqual(refused, [])
        self.assertEqual(
            run.paths(),
            [
                'repos/cplieger/knell/actions/workflows/security.yml',
                'repos/cplieger/tool-catalog/actions/workflows/security.yml',
            ],
        )

    def test_a_dev_only_repo_gets_a_dev_row_and_no_main_row(self):
        client, _, _ = api(reply(200, {'id': 1}), reply(200, {'id': 2}))
        rows, refused = ds.plan(client, [repo('subflux'), repo('knell')], workers=1)
        self.assertEqual(
            rows,
            [
                ds.Target('cplieger/subflux', 'dev'),
                ds.Target('cplieger/knell', 'dev'),
                ds.Target('cplieger/knell', 'main'),
            ],
        )
        self.assertEqual(refused, [])

    def test_a_main_default_repo_gets_one_row_on_its_default_branch(self):
        client, _, _ = api(reply(200, {'id': 1}))
        self.assertEqual(
            ds.plan(client, [repo('docker-age', 'main')], workers=1),
            ([ds.Target('cplieger/docker-age', 'main')], []),
        )

    def test_the_row_order_follows_the_listing(self):
        client, _, _ = api(reply(200, {'id': 1}), reply(200, {'id': 2}))
        rows, refused = ds.plan(client, [repo('docker-age', 'main'), repo('knell')], workers=2)
        self.assertEqual(
            rows,
            [
                ds.Target('cplieger/docker-age', 'main'),
                ds.Target('cplieger/knell', 'dev'),
                ds.Target('cplieger/knell', 'main'),
            ],
        )
        self.assertEqual(refused, [])

    def test_a_probe_github_refuses_fails_its_row_and_leaves_the_others(self):
        # ci.md: one repository's failure skips that repository, never the fan-out,
        # and a repository that may have a security.yml is not dropped quietly.
        client, _, _ = api(*[reply(500)] * 4, reply(200, {'id': 1}))
        rows, refused = ds.plan(client, [repo('ui'), repo('docker-age', 'main')], workers=1)
        self.assertEqual(rows, [ds.Target('cplieger/docker-age', 'main')])
        self.assertEqual(
            [(r.target, r.state) for r in refused], [(ds.Target('cplieger/ui', 'dev'), 'failed')]
        )
        self.assertIn('probe was refused', refused[0].note)


def runs(*ages: float) -> dict:
    """A run list whose entries were created `ages` seconds before NOW."""
    from datetime import UTC, datetime

    return {
        'total_count': len(ages),
        'workflow_runs': [
            {'created_at': datetime.fromtimestamp(NOW - a, UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}
            for a in ages
        ],
    }


TARGET = ds.Target('cplieger/ui', 'main')
DISPATCH = 'repos/cplieger/ui/actions/workflows/security.yml/dispatches'


class Dispatch(unittest.TestCase):
    def dispatch(self, *replies, **kw):
        client, run, _ = api(*replies)
        sleeps: list = []
        row = ds.dispatch(client, TARGET, sleep=sleeps.append, now=lambda: NOW, **kw)
        return row, run, sleeps

    def test_a_dispatch_sends_the_ref_and_reports_nothing_else(self):
        row, run, sleeps = self.dispatch(reply(204))
        self.assertEqual(row, ds.Row(TARGET, 'dispatched', ''))
        self.assertEqual(run.paths('POST'), [DISPATCH])
        self.assertIn('{"ref": "main"}', run.calls[0])
        self.assertEqual(sleeps, [])

    def test_a_server_failure_whose_run_exists_is_not_sent_again(self):
        row, run, sleeps = self.dispatch(reply(502), reply(200, runs(5)))
        self.assertEqual(row.state, 'dispatched')
        self.assertIn('HTTP 502', row.note)
        self.assertIn('the run was created', row.note)
        self.assertEqual(len(run.paths('POST')), 1)
        self.assertEqual(sleeps, [ds.SETTLE])

    def test_a_server_failure_with_no_run_is_sent_again(self):
        row, run, _ = self.dispatch(reply(500), reply(200, runs()), reply(204))
        self.assertEqual(row, ds.Row(TARGET, 'dispatched', 'on attempt 2'))
        self.assertEqual(run.paths('POST'), [DISPATCH, DISPATCH])

    def test_a_run_older_than_the_window_is_not_this_attempt_s(self):
        row, run, _ = self.dispatch(reply(500), reply(200, runs(ds.SLACK + 60)), reply(204))
        self.assertEqual(row.state, 'dispatched')
        self.assertEqual(len(run.paths('POST')), 2)

    def test_the_confirmation_reads_that_branch_s_dispatch_runs(self):
        _, run, _ = self.dispatch(reply(500), reply(200, runs(1)))
        self.assertEqual(
            run.paths()[0],
            'https://api.github.com/repos/cplieger/ui/actions/workflows/security.yml/runs'
            '?event=workflow_dispatch&branch=main&per_page=20&page=1',
        )

    def test_an_empty_continued_page_is_read_past_and_its_run_confirms(self):
        later = (
            'https://api.github.com/repos/cplieger/ui/actions/workflows/security.yml/runs'
            '?event=workflow_dispatch&branch=main&per_page=20&after=c2'
        )
        row, run, _ = self.dispatch(
            reply(502),
            reply(200, {'total_count': 1, 'workflow_runs': []}, {'Link': f'<{later}>; rel="next"'}),
            reply(200, runs(5)),
        )
        self.assertEqual(row.state, 'dispatched')
        self.assertEqual(len(run.paths('POST')), 1)
        self.assertEqual(run.paths()[1], later)

    def test_a_run_of_unknown_age_fails_the_row_without_a_blind_retry(self):
        for bad in ({}, {'created_at': None}, {'created_at': 'yesterday'}):
            with self.subTest(run=bad):
                row, run, _ = self.dispatch(
                    reply(500), reply(200, {'total_count': 1, 'workflow_runs': [bad]})
                )
                self.assertTrue(row.failed)
                self.assertIn('the run list refused the check', row.note)
                self.assertEqual(len(run.paths('POST')), 1)

    def test_a_confirmation_page_that_is_not_a_run_listing_fails_the_row(self):
        for body in ([], {'workflow_runs': []}, {'total_count': 0}):
            with self.subTest(body=body):
                row, run, _ = self.dispatch(reply(500), reply(200, body))
                self.assertTrue(row.failed)
                self.assertEqual(len(run.paths('POST')), 1)

    def test_a_refusal_that_is_a_fact_about_the_repository_ends_the_row(self):
        row, run, sleeps = self.dispatch(reply(404, {'message': 'Not Found'}))
        self.assertTrue(row.failed)
        self.assertIn('HTTP 404', row.note)
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(sleeps, [])

    def test_a_row_that_never_lands_fails_after_every_attempt(self):
        row, run, sleeps = self.dispatch(
            reply(500),
            reply(200, runs()),
            reply(502),
            reply(200, runs()),
            reply(500),
            reply(200, runs()),
            reply(503),
            attempts=4,
        )
        self.assertTrue(row.failed)
        self.assertIn('HTTP 503', row.note)
        self.assertEqual(len(run.paths('POST')), 4)
        self.assertEqual(sleeps, [ds.SETTLE, ds.SETTLE * 2, ds.SETTLE * 4])

    def test_a_confirmation_that_cannot_be_read_fails_the_row_without_a_blind_retry(self):
        client, run, _ = api(reply(500), *[reply(500)] * 4)
        row = ds.dispatch(client, TARGET, sleep=lambda _: None, now=lambda: NOW)
        self.assertTrue(row.failed)
        self.assertIn('the run list refused the check', row.note)
        self.assertEqual(len(run.paths('POST')), 1)


HOUR = 3600


def scans(*rows: tuple[float, str | None]) -> dict:
    """A run list, newest first: each run's age in hours, and how it ended or None."""
    listing = runs(*(hours * HOUR for hours, _ in rows))
    for i, (run, (_, end)) in enumerate(zip(listing['workflow_runs'], rows, strict=True), 1):
        run |= {
            'status': 'completed' if end else 'in_progress',
            'conclusion': end,
            'html_url': f'https://github.com/cplieger/ui/actions/runs/{i}',
        }
    return listing


class Unscanned(unittest.TestCase):
    def unscanned(self, *replies) -> ds.Row | None:
        client, _, _ = api(*replies)
        return ds.unscanned(client, TARGET, NOW)

    def test_a_branch_without_a_good_scan_for_two_nights_is_a_failed_row(self):
        for rows in (
            ((24, 'failure'), (48, 'failure'), (72, 'success')),
            ((24, None), (48, 'cancelled'), (72, 'failure')),
            ((72, 'success'),),
        ):
            with self.subTest(rows):
                row = self.unscanned(reply(200, scans(*rows)))
                self.assertTrue(row.failed)
                self.assertEqual(
                    row.note,
                    'no scan has succeeded for 60 hours, the newest:'
                    ' https://github.com/cplieger/ui/actions/runs/1',
                )

    def test_one_bad_night_a_running_scan_or_a_new_branch_is_quiet(self):
        for rows in (
            ((24, 'success'), (48, 'failure')),
            ((24, 'failure'), (48, 'success'), (72, 'failure')),
            ((1, None), (24, 'failure'), (48, 'success')),
            ((24, 'failure'), (48, 'failure')),
            (),
        ):
            with self.subTest(rows):
                self.assertIsNone(self.unscanned(reply(200, scans(*rows))))

    def test_scans_that_cannot_be_read_are_a_failed_row(self):
        for answer in (reply(403, {'message': 'no'}), reply(200, {'workflow_runs': [{}]})):
            with self.subTest(answer.returncode):
                row = self.unscanned(answer)
                self.assertTrue(row.failed)
                self.assertIn('could not be read', row.note)


class All(unittest.TestCase):
    def test_one_row_s_refusal_leaves_the_others_dispatched_and_the_writes_paced(self):
        client, run, _ = api(reply(204), reply(404, {'message': 'Not Found'}), reply(204))
        sleeps: list = []
        rows = [ds.Target(f'cplieger/{n}', 'main') for n in 'abc']
        out = ds.dispatch_all(client, rows, sleep=sleeps.append)
        self.assertEqual([r.state for r in out], ['dispatched', 'failed', 'dispatched'])
        self.assertEqual(len(run.paths('POST')), 3)
        self.assertEqual(sleeps, [ds.WRITE_GAP, ds.WRITE_GAP])


class Report(unittest.TestCase):
    def test_the_table_names_every_row_and_a_failure_is_annotated(self):
        rows = [
            ds.Row(ds.Target('cplieger/ui', 'main'), 'dispatched', ''),
            ds.Row(ds.Target('cplieger/go', 'dev'), 'failed', 'HTTP 500'),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            summary = pathlib.Path(tmp) / 'summary.md'
            summary.write_text('')
            output = pathlib.Path(tmp) / 'output'
            out = io.StringIO()
            with (
                unittest.mock.patch.dict(
                    os.environ, {'GITHUB_STEP_SUMMARY': str(summary), 'GITHUB_OUTPUT': str(output)}
                ),
                unittest.mock.patch('sys.stdout', out),
                unittest.mock.patch('sys.stderr', out),
            ):
                ds.report(rows)
            written = summary.read_text()
            details = output.read_text().splitlines()
        self.assertIn('| cplieger/ui | main | dispatched |  |', written)
        self.assertIn('| cplieger/go | dev | failed | HTTP 500 |', written)
        self.assertIn('::error::cplieger/go at dev: HTTP 500', out.getvalue())
        self.assertIn('rows: 2, failed: 1', out.getvalue())
        self.assertEqual(details[1:-1], ['- cplieger/go at dev: HTTP 500'])
        self.assertEqual(details[0], f'failed<<{details[-1]}')


class Main(unittest.TestCase):
    def test_a_malformed_private_row_fails_the_run_naming_no_value(self):
        canary = repo('canary-secret', private=True, visibility='private')
        for label, row in (
            ('no owner', {k: v for k, v in canary.items() if k != 'owner'}),
            ('another owner', {**canary, 'full_name': 'escarcelle/canary-secret'}),
            ('another name', {**canary, 'name': 'x'}),
        ):
            with self.subTest(label):
                rc, out, _ = self.main(reply(200, USER), reply(200, [repo('knell'), row]))
                self.assertEqual(rc, 1)
                self.assertIn('::error::', out)
                self.assertIn('row 2', out)
                self.assertNotIn('canary', out)

    def main(self, *replies, argv=()):
        client, run, _ = api(*replies)
        out = io.StringIO()
        with (
            unittest.mock.patch.object(ds, 'client', return_value=client),
            unittest.mock.patch.object(ds.time, 'sleep', lambda _: None),
            unittest.mock.patch.object(ds.time, 'time', lambda: NOW),
            unittest.mock.patch('sys.stdout', out),
            unittest.mock.patch('sys.stderr', out),
        ):
            rc = ds.main(list(argv))
        return rc, out.getvalue(), run

    def test_a_run_dispatches_every_discovered_row(self):
        rc, out, run = self.main(
            reply(200, USER),
            reply(200, REPOS),
            reply(200, {'id': 1}),
            reply(200, {'id': 2}),
            *[reply(200, scans((24, 'success')))] * 3,
            reply(204),
            reply(204),
            reply(204),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(
            run.paths('POST'),
            [
                'repos/cplieger/docker-age/actions/workflows/security.yml/dispatches',
                'repos/cplieger/knell/actions/workflows/security.yml/dispatches',
                'repos/cplieger/knell/actions/workflows/security.yml/dispatches',
            ],
        )
        self.assertIn('rows: 3, failed: 0', out)

    def test_a_branch_whose_scans_keep_failing_is_dispatched_and_fails_the_run(self):
        rc, out, run = self.main(
            reply(200, USER),
            reply(200, [repo('docker-age', 'main')]),
            reply(200, {'id': 1}),
            reply(200, scans((24, 'failure'), (48, 'failure'), (72, 'success'))),
            reply(204),
        )
        self.assertEqual(rc, 1)
        self.assertEqual(len(run.paths('POST')), 1)
        self.assertIn('::error::cplieger/docker-age at main: no scan has succeeded', out)

    def test_a_row_that_never_landed_fails_the_run(self):
        rc, out, _ = self.main(
            reply(200, USER),
            reply(200, [repo('docker-age', 'main')]),
            reply(200, {'id': 1}),
            reply(200, scans()),
            reply(404, {'message': 'Not Found'}),
        )
        self.assertEqual(rc, 1)
        self.assertIn('::error::cplieger/docker-age at main', out)

    def test_only_limits_the_run_and_an_unknown_name_is_refused(self):
        rc, out, run = self.main(
            reply(200, USER),
            reply(200, REPOS),
            reply(200, {'id': 1}),
            reply(200, scans((24, 'success'))),
            reply(204),
            argv=('--only', 'docker-age'),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(
            run.paths('POST'),
            ['repos/cplieger/docker-age/actions/workflows/security.yml/dispatches'],
        )
        rc, out, run = self.main(reply(200, USER), reply(200, REPOS), argv=('--only', 'loki,nope'))
        self.assertEqual(rc, 1)
        self.assertIn('loki, nope', out)
        self.assertEqual(run.paths('POST'), [])

    def test_no_row_at_all_is_a_defect_not_a_quiet_day(self):
        rc, out, run = self.main(
            reply(200, USER), reply(200, REPOS), reply(404, {}), reply(404, {})
        )
        self.assertEqual(rc, 1)
        self.assertIn('::error::no repository of cplieger', out)
        self.assertEqual(run.paths('POST'), [])

    def test_a_dry_run_dispatches_nothing(self):
        rc, out, run = self.main(
            reply(200, USER),
            reply(200, [repo('knell')]),
            reply(200, {'id': 1}),
            argv=('--dry-run',),
        )
        self.assertEqual(rc, 0, out)
        self.assertEqual(run.paths('POST'), [])
        self.assertIn('would dispatch', out)

    def test_two_owners_each_reach_only_their_own_repository(self):
        for name in owner.KNOWN_OWNERS:
            with self.subTest(owner=name), unittest.mock.patch.object(ds, 'OWNER', name):
                full = owner_fixture.OWN_REPO[name]
                kind = owner_fixture.ACCOUNT_TYPES[name]
                rc, out, run = self.main(
                    reply(200, {'login': name, 'type': kind}),
                    reply(200, owner_fixture.TWO_OWNER_LISTING),
                    reply(200, {'id': 1}),
                    reply(200, scans((24, 'success'))),
                    reply(204),
                )
                self.assertEqual(rc, 0, out)
                self.assertEqual(
                    run.paths(),
                    [
                        f'users/{name}',
                        LISTING_URL[name],
                        f'repos/{full}/actions/workflows/security.yml',
                        (
                            f'https://api.github.com/repos/{full}/actions/workflows/security.yml/runs'
                            '?event=workflow_dispatch&branch=main&per_page=20&page=1'
                        ),
                    ],
                )
                self.assertEqual(
                    run.paths('POST'), [f'repos/{full}/actions/workflows/security.yml/dispatches']
                )

    def test_a_listing_that_cannot_be_attributed_fails_the_run_with_an_error(self):
        rc, out, run = self.main(reply(200, {'login': 'cplieger', 'type': 'Bot'}))
        self.assertEqual(rc, 1)
        self.assertIn("::error::users/cplieger answers type 'Bot'", out)
        self.assertEqual(run.paths('POST'), [])


class Context(unittest.TestCase):
    def run_script(self, env: dict) -> subprocess.CompletedProcess:
        base = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        return subprocess.run(
            ['python3', str(pathlib.Path(ds.__file__)), '--dry-run'],
            env={**base, **env, 'GH_TOKEN': ''},
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_the_script_refuses_a_third_owner_or_none_before_any_call(self):
        for env, named in (
            ({'GITHUB_REPOSITORY_OWNER': 'evil'}, "'evil'"),
            ({}, 'GITHUB_REPOSITORY_OWNER is not set'),
        ):
            with self.subTest(env=env):
                done = self.run_script(env)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(named, done.stderr)


if __name__ == '__main__':
    unittest.main()
