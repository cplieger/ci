"""This repository releases only a commit whose every test job passed."""

import json
import os
import subprocess
import unittest
from pathlib import Path

import yaml

WORKFLOWS = Path(__file__).resolve().parent.parent / '.github' / 'workflows'


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


class ReleaseWaitsTest(unittest.TestCase):
    def setUp(self):
        self.jobs = load('self-ci.yaml')['jobs']

    def test_the_release_needs_every_test_job(self):
        self.assertEqual(set(self.jobs['release']['needs']), set(self.jobs) - {'release', 'notify'})

    def test_a_failed_test_job_stops_the_release(self):
        # A status function in `if:` replaces the implied success(), and a job that may fail
        # counts as passed.
        self.assertNotRegex(self.jobs['release']['if'], r'(success|always|failure|cancelled)\(')
        self.assertEqual([n for n, j in self.jobs.items() if 'continue-on-error' in j], [])

    def test_every_own_test_is_part_of_the_required_check(self):
        # A job beside `ci` fails without failing `ci / validate`, so it would not block the merge.
        self.assertEqual(set(self.jobs), {'ci', 'release', 'notify'})
        tests = load('self-tests.yaml')['jobs']
        last = tests.pop('all-passed')
        self.assertEqual(set(last['needs']), set(tests))
        self.assertEqual(last['if'], 'always()')
        for name, job in tests.items():
            with self.subTest(job=name):
                self.assertFalse({'if', 'continue-on-error', 'needs'} & set(job))
                self.assertEqual(job['permissions'], {'contents': 'read'})
                for step in job['steps']:
                    self.assertFalse({'if', 'continue-on-error'} & set(step))

    def test_a_test_that_did_not_pass_fails_the_last_job(self):
        [step] = load('self-tests.yaml')['jobs']['all-passed']['steps']
        for results, passed in (
            (['success', 'success'], True),
            (['success', 'skipped'], False),
            (['failure', 'success'], False),
            (['cancelled', 'success'], False),
            ([], False),
        ):
            with self.subTest(results=results):
                needs = {f'job-{i}': {'result': r, 'outputs': {}} for i, r in enumerate(results)}
                run = subprocess.run(
                    ['bash', '-c', step['run']],
                    env={**os.environ, 'NEEDS': json.dumps(needs)},
                    capture_output=True,
                )
                self.assertEqual(run.returncode == 0, passed, run.stderr)

    def test_every_probe_is_named_by_a_step(self):
        # Discovery finds only test_*.py; a probe named test-* runs where a step names it.
        runs = '\n'.join(
            step.get('run', '')
            for name in ('self-tests.yaml', 'ci.yaml')
            for job in load(name)['jobs'].values()
            for step in job.get('steps', [])
        )
        probes = [p.name for p in Path(__file__).parent.glob('test-*')]
        self.assertGreater(len(probes), 10)
        self.assertEqual([p for p in probes if f'scripts/{p}' not in runs], [])

    def test_nothing_else_starts_a_release(self):
        # YAML 1.1 reads the key `on` as true.
        self.assertEqual(set(load('self-release.yaml')[True]), {'workflow_call'})
        callers = {
            (path.name, name)
            for path in WORKFLOWS.glob('*.y*ml')
            for name, job in load(path.name)['jobs'].items()
            if 'self-release.yaml' in job.get('uses', '')
        }
        self.assertEqual(callers, {('self-ci.yaml', 'release')})

    def test_the_failure_tracker_reads_every_job(self):
        self.assertEqual(set(self.jobs['notify']['needs']), set(self.jobs) - {'notify'})


if __name__ == '__main__':
    unittest.main()
