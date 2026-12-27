"""The synced read.yml marks a commit as read only for an update the owner's App opened
and pushed itself."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import workflow_replay
import yaml

TEMPLATE = Path(__file__).resolve().parent.parent / '.github' / 'workflow-templates' / 'read.yml'
APP = 338123824
OWNER = 917744


def contexts(*, author=APP, actor=APP, ref='renovate/dev-weekly', head='cplieger/demo'):
    pull = {'user': {'id': author}, 'head': {'repo': {'full_name': head}}}
    return {
        'github': {
            'event': {'pull_request': pull},
            'actor_id': str(actor),
            'head_ref': ref,
            'repository': 'cplieger/demo',
        }
    }


class ReadMark(unittest.TestCase):
    def setUp(self):
        self.workflow = yaml.safe_load(TEMPLATE.read_text())

    def marks(self, **case):
        return workflow_replay.job_condition(self.workflow, 'update', contexts(**case), [])

    def test_only_the_app_s_own_update_is_marked(self):
        for ref in ('renovate/dev-weekly', 'repo-sync/ci/dev', 'rebuild/dev-20270101'):
            self.assertTrue(self.marks(ref=ref), ref)
        for case in (
            {'author': OWNER},
            # Somebody else's commit on the App's branch.
            {'actor': OWNER},
            {'ref': 'feat/renovate/x'},
            {'ref': 'community-data/x'},
            {'head': 'stranger/demo'},
        ):
            with self.subTest(**case):
                self.assertFalse(self.marks(**case))

    def test_the_job_can_write_a_status_and_nothing_else(self):
        self.assertEqual(self.workflow['permissions'], {})
        # YAML 1.1 reads the key `on` as true.
        self.assertEqual(self.workflow[True], {'pull_request': {'branches': ['dev']}})
        [job] = self.workflow['jobs'].values()
        self.assertEqual(job['permissions'], {'statuses': 'write'})
        self.assertFalse(any('uses' in step for step in job['steps']))

    def mark(self, failures):
        """Run the step against a gh that fails this many times: (exit, calls)."""
        [step] = self.workflow['jobs']['update']['steps']
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / 'log'
            for name, body in (
                ('gh', f'echo "$*" >> {log}; [ "$(wc -l < {log})" -gt {failures} ]'),
                ('sleep', 'exit 0'),
            ):
                stub = Path(tmp) / name
                stub.write_text(f'#!/bin/sh\n{body}\n')
                stub.chmod(0o755)
            env = {
                **os.environ,
                'PATH': f'{tmp}:{os.environ["PATH"]}',
                'GITHUB_REPOSITORY': 'cplieger/demo',
                'SHA': 'a' * 40,
            }
            run = subprocess.run(['bash', '-c', step['run']], env=env, check=False)
            return run.returncode, log.read_text().splitlines()

    def test_the_mark_goes_to_the_newest_commit_and_a_lost_call_is_repeated(self):
        code, calls = self.mark(failures=2)
        self.assertEqual((code, len(calls)), (0, 3))
        self.assertTrue(calls[0].startswith(f'api repos/cplieger/demo/statuses/{"a" * 40} '))
        self.assertIn('-f state=success -f context=read ', calls[0])

    def test_a_mark_that_was_never_set_fails(self):
        self.assertEqual(self.mark(failures=9)[0], 1)


if __name__ == '__main__':
    unittest.main()
