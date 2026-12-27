"""This repository releases only a commit whose every test job passed."""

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
        self.assertGreaterEqual(len(tests), 10)
        for name, job in tests.items():
            with self.subTest(job=name):
                self.assertFalse({'if', 'continue-on-error', 'needs'} & set(job))
                self.assertEqual(job['permissions'], {'contents': 'read'})
                for step in job['steps']:
                    self.assertFalse({'if', 'continue-on-error'} & set(step))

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
