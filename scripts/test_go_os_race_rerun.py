"""go-os-ci.yaml's race step runs the tests once more only after golang/go#81238's crash, and
Check results names the crash in an error line only when the retry dies of it too."""

from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CRASH = 'fatal error: exception dispatched below goroutine stack bottom'
ERROR_LINE = '::error::the race tests hit Go runtime crash golang/go#81238 on both tries'
FAILED_LINE = '::error::Failed validation steps:'


def step(match) -> dict:
    workflow = yaml.safe_load((ROOT / '.github/workflows/go-os-ci.yaml').read_text())
    return next(s for s in workflow['jobs']['validate']['steps'] if match(s))


def race_step() -> str:
    return step(lambda s: s.get('id') == 'test-race')['run']


class RaceRerun(unittest.TestCase):
    def run_step(self, outputs: list[tuple[int, str]]):
        """Run the step with a stub `go` that answers each call from `outputs` in turn:
        (the calls it took, the step's exit code, the failure markers it wrote)."""
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            stub = temp / 'bin'
            stub.mkdir()
            for i, (rc, text) in enumerate(outputs):
                (temp / f'out{i}').write_text(text)
                (temp / f'rc{i}').write_text(str(rc))
            (stub / 'go').write_text(
                '#!/bin/bash\n'
                'n=$(cat "$STUB/calls" 2>/dev/null || echo 0)\n'
                'echo $((n + 1)) > "$STUB/calls"\n'
                'cat "$STUB/out$n"\n'
                'exit "$(cat "$STUB/rc$n")"\n'
            )
            (stub / 'go').chmod(0o755)
            env = {
                **os.environ,
                'PATH': f'{stub}:{os.environ["PATH"]}',
                'STUB': tmp,
                'RUNNER_TEMP': tmp,
                'CI_TOOLS': str(ROOT / 'scripts'),
                'GO_TEST_TIMEOUT': '',
            }
            done = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', race_step()],
                env=env,
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            calls = int((temp / 'calls').read_text())
            failures = temp / '_ci_failures'
            markers = failures.read_text().split() if failures.exists() else []
            return calls, done.returncode, markers, done.stdout

    def test_a_pass_runs_once(self):
        self.assertEqual(self.run_step([(0, 'ok\n')])[:3], (1, 0, []))

    def test_a_test_failure_is_not_rerun(self):
        calls, rc, markers, out = self.run_step([(1, '--- FAIL: TestX\n'), (0, '')])
        self.assertEqual((calls, rc, markers), (1, 1, ['test']))
        self.assertNotIn('::error::', out)

    def test_the_crash_reruns_once_and_a_pass_clears_it(self):
        calls, rc, markers, out = self.run_step([(2, f'{CRASH}\n'), (0, 'ok\n')])
        self.assertEqual((calls, rc, markers), (2, 0, []))
        self.assertIn('golang/go#81238', out)
        self.assertNotIn('::error::', out)

    def test_the_crash_twice_fails_with_the_crash_marker(self):
        steps = [(2, f'{CRASH}\n'), (2, f'{CRASH}\n'), (0, '')]
        calls, rc, markers, out = self.run_step(steps)
        self.assertEqual((calls, rc, markers), (2, 1, ['test-race-crash', 'test']))
        self.assertNotIn('::error::', out)

    def test_a_crash_then_a_test_failure_carries_no_crash_marker(self):
        steps = [(2, f'{CRASH}\n'), (1, '--- FAIL: TestX\n'), (0, '')]
        calls, rc, markers, out = self.run_step(steps)
        self.assertEqual((calls, rc, markers), (2, 1, ['test']))
        self.assertNotIn('::error::', out)


class CheckResults(unittest.TestCase):
    def run_check(self, markers: list[str]):
        """Run Check results over the race step's failure and `markers`: (exit code, stdout,
        stderr)."""
        check = step(lambda s: s.get('name') == 'Check results')
        with tempfile.TemporaryDirectory() as tmp:
            if markers:
                (Path(tmp) / '_ci_failures').write_text(''.join(f'{m}\n' for m in markers))
            outcomes = check['env']['STEP_OUTCOMES'].replace(
                '${{ steps.test-race.outcome }}', 'failure'
            )
            done = subprocess.run(
                ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', check['run']],
                env={**os.environ, 'RUNNER_TEMP': tmp, 'STEP_OUTCOMES': outcomes},
                capture_output=True,
                text=True,
                check=False,
            )
            return done.returncode, done.stdout, done.stderr

    def test_the_crash_marker_becomes_the_error_line(self):
        rc, out, err = self.run_check(['test-race-crash', 'test'])
        self.assertEqual(rc, 1)
        self.assertEqual(out.splitlines(), [ERROR_LINE, FAILED_LINE])
        self.assertEqual(err.splitlines(), ['step test-race', 'test'])

    def test_a_plain_test_failure_names_no_crash(self):
        rc, out, err = self.run_check(['test'])
        self.assertEqual(rc, 1)
        self.assertEqual(out.splitlines(), [FAILED_LINE])
        self.assertEqual(err.splitlines(), ['step test-race', 'test'])

    def test_the_race_outcome_alone_is_a_failed_step(self):
        rc, out, err = self.run_check([])
        self.assertEqual(rc, 1)
        self.assertEqual(out.splitlines(), [FAILED_LINE])
        self.assertEqual(err.splitlines(), ['step test-race'])


if __name__ == '__main__':
    unittest.main()
