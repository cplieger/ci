"""The release-token check that self-release.yaml and move-major-tag.yaml run first."""

from __future__ import annotations

import os
import pathlib
import subprocess
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOWS = {'self-release.yaml': 'release', 'move-major-tag.yaml': 'move-tags'}


def verify_step(workflow: str) -> dict:
    path = ROOT / '.github' / 'workflows' / workflow
    steps = yaml.safe_load(path.read_text())['jobs'][WORKFLOWS[workflow]]['steps']
    return steps[0]


def run(step: dict, token: str, repository: str) -> subprocess.CompletedProcess:
    env = {
        **os.environ,
        'RELEASE_PAT': token,
        'GITHUB_REPOSITORY': repository,
        'GITHUB_REPOSITORY_OWNER': repository.partition('/')[0],
    }
    return subprocess.run(
        ['bash', '-e', '-c', step['run']], capture_output=True, text=True, env=env, check=False
    )


class VerifyReleaseToken(unittest.TestCase):
    def test_it_is_the_first_step_and_reads_only_the_secret(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                step = verify_step(workflow)
                self.assertEqual(step['name'], 'Verify release token')
                self.assertEqual(step['env'], {'RELEASE_PAT': '${{ secrets.RELEASE_PAT }}'})

    def test_a_missing_token_fails_naming_the_secret_and_no_owner(self):
        """Either owner's ci runs this step, so the scope it asks for is this
        repository, never an owner written into the message."""
        for workflow in WORKFLOWS:
            for repository in ('cplieger/ci', 'escarcelle/ci'):
                with self.subTest(workflow=workflow, repository=repository):
                    proc = run(verify_step(workflow), '', repository)
                    self.assertEqual(proc.returncode, 1)
                    self.assertRegex(
                        proc.stdout,
                        r'^::error::RELEASE_PAT secret is missing or empty\. Set it to a '
                        r'fine-grained PAT scoped to this repository with Contents: write \+ '
                        r'Workflows: write \(',
                    )
                    self.assertNotIn('cplieger', proc.stdout)
                    self.assertNotIn('escarcelle', proc.stdout)

    def test_a_set_token_passes_silently(self):
        for workflow in WORKFLOWS:
            with self.subTest(workflow=workflow):
                proc = run(verify_step(workflow), 'token', 'escarcelle/ci')
                self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, '', ''))


if __name__ == '__main__':
    unittest.main()
