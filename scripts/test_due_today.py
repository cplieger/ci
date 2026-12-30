"""Each repository's mutation tests run on one fixed day of every month."""

from __future__ import annotations

import collections
import os
import pathlib
import subprocess
import tempfile
import unittest

import gh_stub
import workflow_replay as wr
import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
WORKFLOWS = SCRIPTS.parent / '.github' / 'workflows'
# Answers the read of the run's own start with $CREATED.
GH = """#!/bin/sh
[ "$*" = 'api repos/cplieger/ci/actions/runs/7 --jq .created_at' ] || exit 1
echo "$CREATED"
"""


class DueToday(unittest.TestCase):
    def run_due(self, names: list[str], today: int) -> subprocess.CompletedProcess:
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        gh_stub.install(tmp, GH)
        body = '. scripts/gha-log.sh; . scripts/owner-repos.sh; due_today'
        return subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', body],
            cwd=SCRIPTS.parent,
            env={
                **os.environ,
                'PATH': f'{tmp}:{os.environ["PATH"]}',
                'CREATED': f'2027-03-{today:02}T23:59:58Z',
                'GITHUB_REPOSITORY': 'cplieger/ci',
                'GITHUB_RUN_ID': '7',
            },
            input=''.join(f'{n}\n' for n in names),
            capture_output=True,
            text=True,
            check=False,
        )

    def due(self, names: list[str], today: int) -> list[str]:
        proc = self.run_due(names, today)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout.split()

    def test_each_repository_has_one_day_from_1_to_28(self):
        names = [f'cplieger/r{i}' for i in range(60)]
        days = collections.Counter(n for day in range(1, 32) for n in self.due(names, day))
        self.assertEqual(days, dict.fromkeys(names, 1))
        self.assertEqual([self.due(names, day) for day in (29, 30, 31)], [[], [], []])

    def test_a_new_repository_moves_no_other_day(self):
        for day in range(1, 29):
            alone = self.due(['cplieger/go'], day)
            self.assertEqual(
                [n for n in self.due(['cplieger/a', 'cplieger/go'], day) if n != 'cplieger/a'],
                alone,
            )

    def test_an_empty_listing_fails(self):
        for names in ([], ['']):
            proc = self.run_due(names, 1)
            self.assertEqual((proc.returncode, proc.stdout), (1, ''))
            self.assertIn('::error::no repository was listed', proc.stderr)

    def test_only_a_scheduled_run_may_find_nothing_to_test(self):
        for name in ('weekly-gremlins.yaml', 'weekly-stryker.yaml'):
            with self.subTest(name):
                jobs = yaml.safe_load((WORKFLOWS / name).read_text())['jobs']
                body = next(s for s in jobs['fanout']['steps'] if s.get('id') == 'fanout')['run']
                self.assertIn('-eq 0 ] && [ "$EVENT" != schedule ]; then', body)
                self.assertIn("needs.fanout.outputs.repos != '[]'", jobs['repo']['if'])
                self.assertIn("needs.fanout.outputs.repos != '[]'", jobs['summary']['if'])

    def test_a_scheduled_run_names_its_repositories_as_its_scope(self):
        for name in ('weekly-gremlins.yaml', 'weekly-stryker.yaml'):
            jobs = yaml.safe_load((WORKFLOWS / name).read_text())['jobs']
            scope = jobs['notify']['with']['scope']
            for event, only, repos, want in (
                ('schedule', '', '["go"]', '["go"]'),
                ('schedule', '', '', 'not known, the listing failed'),
                ('workflow_dispatch', 'access', '["go"]', 'access'),
                ('workflow_dispatch', '', '["go"]', ''),
            ):
                with self.subTest(name, event=event, only=only, repos=repos):
                    contexts = {
                        'inputs': {'only': only},
                        'github': {'event_name': event},
                        'needs': {'fanout': {'outputs': {'repos': repos}}},
                    }
                    self.assertEqual(wr.Scope(contexts, {}, []).render(scope), want)


if __name__ == '__main__':
    unittest.main()
