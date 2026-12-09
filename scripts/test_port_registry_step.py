"""The scripts job's "Check port registry" step compares ports.yaml with its base.

Runs the step's body in a temporary clone whose origin holds the base commit,
so a change to how the step resolves or fetches its base fails here instead of
silently skipping the history check.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / '.github' / 'workflows' / 'ci.yaml'
FIXTURES = ROOT / 'scripts' / 'testdata' / 'ports'
STEP = 'Check port registry'
MARKER = '/tmp/_ci_failures'
GIT_ENV = {
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_CONFIG_NOSYSTEM': '1',
    'GIT_AUTHOR_NAME': 'test',
    'GIT_AUTHOR_EMAIL': 'test@example.com',
    'GIT_COMMITTER_NAME': 'test',
    'GIT_COMMITTER_EMAIL': 'test@example.com',
}


def step_body() -> str:
    for step in yaml.safe_load(CI.read_text())['jobs']['scripts']['steps']:
        if step.get('name') == STEP:
            return step['run']
    raise AssertionError(f'ci.yaml scripts has no step named {STEP!r}')


class CheckPortRegistry(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='port-registry-step-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = {**os.environ, **GIT_ENV, 'RUNNER_TEMP': str(self.tmp), 'READBACK_SLEEP': '0'}

    def git(self, cwd: Path, *argv: str) -> str:
        return subprocess.run(
            ['git', *argv], cwd=cwd, env=self.env, check=True, capture_output=True, text=True
        ).stdout.strip()

    def base_commit(self, files: dict[str, str]) -> str:
        origin = self.tmp / 'origin'
        origin.mkdir()
        self.git(origin, 'init', '-q')
        (origin / 'README.md').write_text('base\n')
        for name, text in files.items():
            (origin / name).write_text(text)
        self.git(origin, 'add', '-A')
        self.git(origin, 'commit', '-q', '-m', 'base')
        return self.git(origin, 'rev-parse', 'HEAD')

    def run_step(self, head: str, base: str) -> tuple[subprocess.CompletedProcess, str]:
        work = self.tmp / 'work'
        work.mkdir()
        self.git(work, 'init', '-q')
        self.git(work, 'remote', 'add', 'origin', (self.tmp / 'origin').as_uri())
        (work / 'ports.yaml').write_text(head)
        (work / 'scripts').symlink_to(ROOT / 'scripts')
        marker = self.tmp / 'ci_failures'
        script = self.tmp / 'step.sh'
        script.write_text(step_body().replace(MARKER, str(marker)))
        proc = subprocess.run(
            ['bash', '-e', str(script)],
            cwd=work,
            env={**self.env, 'BASE': base},
            capture_output=True,
            text=True,
            timeout=60,
        )
        return proc, marker.read_text() if marker.exists() else ''

    def test_a_reassignment_against_the_base_fails_the_step(self):
        base = self.base_commit({'ports.yaml': (FIXTURES / 'valid.yaml').read_text()})
        proc, recorded = self.run_step((FIXTURES / 'reassigned.yaml').read_text(), base)
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('n 2 was bravo (example/bravo) in the base file', proc.stdout)
        self.assertEqual(recorded, f'{STEP}\n')

    def test_a_rename_against_the_base_passes(self):
        base = self.base_commit({'ports.yaml': (FIXTURES / 'valid.yaml').read_text()})
        proc, recorded = self.run_step((FIXTURES / 'renamed.yaml').read_text(), base)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('checked against the base file', proc.stdout)
        self.assertEqual(recorded, '')

    def test_a_base_without_the_registry_passes_with_no_comparison(self):
        base = self.base_commit({})
        proc, recorded = self.run_step((FIXTURES / 'reassigned.yaml').read_text(), base)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('checked against no base file', proc.stdout)
        self.assertEqual(recorded, '')


if __name__ == '__main__':
    unittest.main()
