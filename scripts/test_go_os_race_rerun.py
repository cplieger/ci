"""go-os-ci.yaml runs the race tests again on a fresh runner only when golang/go#81238's crash
alone failed them on Windows: the race step reads its one run, first-run's Check results hands a
crash-only run to fresh-runner, and validate gives the verdict of both."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
CRASH = 'fatal error: exception dispatched below goroutine stack bottom'
HANDED_OFF = (
    '::warning::only Go runtime crash golang/go#81238 failed the race tests, so fresh-runner'
    ' runs them on a new runner'
)
INCOMPLETE = (
    '::error::INCOMPLETE golang/go#81238: the Go runtime crash failed the race tests on a fresh'
    ' runner too'
)
FAILED_LINE = '::error::Failed validation steps: '
SHELL = ('bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c')
SHARED = (
    'Check out the ci source',
    'Move the ci source out of the workspace',
    'Check the repository input',
    'Check the ref input',
    'Checkout',
    'Setup Go',
    'Verify modules',
    'C toolchain',
    'Test (race)',
)
OK = 'ok  \texample.com/m/ok\t1.028s\n'
NO_TESTS = '?   \texample.com/m/none\t[no test files]\n'
END = 'FAIL\n'
SHA = '42744a0873c9e98bc8684bab0937cfe252bd52c2'
# The one go call the race step makes, its arguments each ended by a unit separator: the whole
# suite, under -race, uncached.
RUN = ['test\x1f-count=1\x1f-race\x1f./...\x1f']


def jobs() -> dict:
    return yaml.safe_load((ROOT / '.github/workflows/go-os-ci.yaml').read_text())['jobs']


def step(job: str, name: str) -> dict:
    return next(s for s in jobs()[job]['steps'] if s.get('name') == name)


def crashed(pkg: str, before: str = '') -> str:
    """A package's output when the crash kills its test binary: job 156225240326's first try,
    trimmed (its second runtime fatal error comes during the traceback)."""
    return (
        '2026/12/20 13:13:40 INFO filesafe: no directory sync on this platform\n'
        f'{before}{CRASH}\n'
        '\n'
        'goroutine 239 gp=0xc0005c63c0 m=38 mp=0xc0000d3008 [running]:\n'
        'runtime.throw({0x140668256?, 0x14010afa5?})\n'
        '\tC:/hostedtoolcache/windows/go/1.27.5/x64/src/runtime/panic.go:1245 +0x4d\n'
        'runtime: g 239: unexpected return pc for sigtramp called from 0x7ffac60f3436\n'
        'fatal error: unsafe.Slice: len out of range\n'
        'panic during panic\n'
        '\n'
        'runtime stack:\n'
        'fatal error: unsafe.Slice: len out of range\n'
        'stack trace unavailable\n'
        f'FAIL\texample.com/m/{pkg}\t2.234s\n'
    )


class RaceStep(unittest.TestCase):
    def run_step(self, rc: int, text: str, runner_os: str = 'Windows', tee_rc: int = 0):
        """Run the race step with a stub `go` that prints `text` and exits `rc`: (the argument
        lists it was called with, the step's exit code, the failure markers it wrote, its
        stdout)."""
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            stub = temp / 'bin'
            stub.mkdir()
            (temp / 'out').write_text(text, newline='')
            if tee_rc:
                # tee keeps the whole log and still fails, as a full disk would make it.
                (stub / 'tee').write_text(
                    f'#!/bin/bash\n{shutil.which("tee")} "$@"\nexit {tee_rc}\n'
                )
                (stub / 'tee').chmod(0o755)
            (stub / 'go').write_text(
                f'#!/bin/bash\nprintf "%s\\037" "$@" >> "$STUB/calls"\necho >> "$STUB/calls"\ncat "$STUB/out"\nexit {rc}\n'
            )
            (stub / 'go').chmod(0o755)
            env = {
                **os.environ,
                'PATH': f'{stub}:{os.environ["PATH"]}',
                'STUB': tmp,
                'RUNNER_TEMP': tmp,
                'RUNNER_OS': runner_os,
                'CI_TOOLS': str(ROOT / 'scripts'),
                'GO_TEST_TIMEOUT': '',
            }
            done = subprocess.run(
                [*SHELL, step('first-run', 'Test (race)')['run']],
                env=env,
                cwd=tmp,
                capture_output=True,
                text=True,
                check=False,
            )
            calls = (temp / 'calls').read_text().splitlines()
            failures = temp / '_ci_failures'
            markers = failures.read_text().split() if failures.exists() else []
            return calls, done.returncode, markers, done.stdout

    def assert_crash_only(self, text: str) -> str:
        calls, rc, markers, out = self.run_step(1, text)
        self.assertEqual((calls, rc, markers), (RUN, 1, ['test-race-crash', 'test']))
        return out

    def assert_failed(self, text: str, rc: int = 1, **kw):
        calls, got, markers, out = self.run_step(rc, text, **kw)
        self.assertEqual((calls, got, markers), (RUN, 1, ['test']))
        self.assertNotIn('golang/go#81238', out)

    def test_a_pass_runs_the_whole_suite_once(self):
        self.assertEqual(self.run_step(0, OK)[:3], (RUN, 0, []))

    def test_a_test_failure_is_a_failure(self):
        self.assert_failed(f'--- FAIL: TestX (0.00s)\nFAIL\nFAIL\texample.com/m/a\t0.1s\n{END}')

    def test_the_crash_alone_adds_the_crash_marker_and_runs_once(self):
        out = self.assert_crash_only(crashed('a') + OK + NO_TESTS + END)
        self.assertIn(
            '::warning::Go runtime crash golang/go#81238 killed the race tests of example.com/m/a,'
            ' and nothing else failed',
            out.splitlines(),
        )

    def test_the_crash_in_two_packages_names_both(self):
        out = self.assert_crash_only(crashed('a') + OK + crashed('c') + END)
        self.assertIn('the race tests of example.com/m/a, example.com/m/c,', out)

    def test_windows_line_ends_read_the_same(self):
        self.assert_crash_only((crashed('a') + OK + END).replace('\n', '\r\n'))

    def test_the_crash_after_output_with_no_line_end_still_reads(self):
        self.assert_crash_only(crashed('a', before='=== progress 3/9 ') + END)

    def test_the_crash_off_windows_is_a_failure(self):
        self.assert_failed(crashed('a') + END, runner_os='macOS')

    def test_the_crash_with_another_go_exit_code_is_a_failure(self):
        self.assert_failed(crashed('a') + END, rc=2)

    def test_a_log_that_could_not_be_kept_is_a_failure(self):
        self.assert_failed(crashed('a') + END, tee_rc=1)

    def test_an_output_cut_before_gos_closing_fail_line_is_a_failure(self):
        self.assert_failed(crashed('a'))

    def test_another_runtime_fatal_error_after_the_crash_is_a_failure(self):
        self.assert_failed(
            crashed('a').replace('stack trace unavailable', 'fatal error: out of memory') + END
        )

    def test_a_test_failure_on_a_line_with_other_output_is_a_failure(self):
        self.assert_failed('=== progress 3/9 --- FAIL: TestY (0.01s)\n' + crashed('a') + END)

    def test_the_crashed_packages_own_record_in_another_form_is_a_failure(self):
        self.assert_failed(crashed('a').replace('\t2.234s', '\tsomething new') + END)

    def test_another_runtime_fatal_error_before_the_crash_is_a_failure(self):
        text = 'fatal error: concurrent map writes\n' + crashed('a') + END
        self.assert_failed(text)

    def test_the_crash_beside_a_test_failure_elsewhere_is_a_failure(self):
        other = '--- FAIL: TestY (0.00s)\nFAIL\nFAIL\texample.com/m/b\t0.3s\n'
        self.assert_failed(crashed('a') + other + END)

    def test_a_test_failure_before_the_crash_in_its_package_is_a_failure(self):
        self.assert_failed('--- FAIL: TestA (0.01s)\n' + crashed('a') + END)

    def test_an_indented_subtest_failure_is_a_failure(self):
        self.assert_failed('    --- FAIL: TestA/case (0.01s)\n' + crashed('a') + END)

    def test_a_panic_before_the_crash_in_its_package_is_a_failure(self):
        self.assert_failed('panic: boom\n' + crashed('a') + END)

    def test_the_crash_beside_a_race_report_is_a_failure(self):
        self.assert_failed('==================\nWARNING: DATA RACE\n' + crashed('a') + END)

    def test_the_crash_beside_a_package_that_failed_without_it_is_a_failure(self):
        self.assert_failed(crashed('a') + 'exit status 1\nFAIL\texample.com/m/b\t0.5s\n' + END)

    def test_the_crash_does_not_cover_a_later_package_after_an_ok_line(self):
        self.assert_failed(f'{CRASH}\n{OK}exit status 1\nFAIL\texample.com/m/b\t0.5s\n{END}')

    def test_the_crash_beside_a_timeout_is_a_failure(self):
        timeout = 'panic: test timed out after 10m0s\nFAIL\texample.com/m/b\t600.1s\n'
        self.assert_failed(crashed('a') + timeout + END)

    def test_the_crash_beside_a_build_failure_is_a_failure(self):
        build = '# example.com/m/b\nb.go:3:1: syntax error\nFAIL\texample.com/m/b [build failed]\n'
        self.assert_failed(build + crashed('a') + END)

    def test_the_crash_beside_an_unknown_fail_record_is_a_failure(self):
        self.assert_failed(crashed('a') + 'FAIL\texample.com/m/b\tsomething new\n' + END)

    def test_the_crash_with_no_failed_package_is_a_failure(self):
        self.assert_failed(f'{CRASH}\ngo: error loading module requirements\n{END}')


class CheckResults(unittest.TestCase):
    def run_check(self, job: str, markers: list[str], failed: tuple[str, ...]):
        """Run `job`'s Check results over `markers`, each step in `failed` a failure and every
        other a success: (exit code, stdout lines, stderr lines, GITHUB_OUTPUT text)."""
        check = step(job, 'Check results')
        outcomes = check['env']['STEP_OUTCOMES']
        for line in outcomes.splitlines():
            sid = line.split()[0]
            outcome = 'failure' if sid in failed else 'success'
            outcomes = outcomes.replace(f'${{{{ steps.{sid}.outcome }}}}', outcome)
        with tempfile.TemporaryDirectory() as tmp:
            if markers:
                (Path(tmp) / '_ci_failures').write_text(''.join(f'{m}\n' for m in markers))
            output = Path(tmp) / 'output'
            output.write_text('')
            env = {
                **os.environ,
                'RUNNER_TEMP': tmp,
                'CI_TOOLS': str(ROOT / 'scripts'),
                'STEP_OUTCOMES': outcomes,
                'HAND_OFF': check['env']['HAND_OFF'],
                'GITHUB_OUTPUT': str(output),
            }
            done = subprocess.run(
                [*SHELL, check['run']], env=env, capture_output=True, text=True, check=False
            )
            return (
                done.returncode,
                done.stdout.splitlines(),
                done.stderr.splitlines(),
                output.read_text(),
            )

    def test_first_run_hands_a_crash_only_race_run_to_fresh_runner(self):
        rc, out, err, output = self.run_check(
            'first-run', ['test-race-crash', 'test'], ('test-race',)
        )
        self.assertEqual((rc, out, err, output), (0, [HANDED_OFF], [], 'result=crash-only\n'))

    def test_first_run_keeps_a_real_failure_beside_the_crash(self):
        rc, out, err, output = self.run_check(
            'first-run', ['test-race-crash', 'test', 'vet'], ('vet', 'test-race')
        )
        self.assertEqual(
            (rc, out, output), (1, [FAILED_LINE + 'step test-race,step vet,test,vet'], '')
        )
        self.assertEqual(err, ['step test-race', 'step vet', 'test', 'vet'])

    def test_first_run_fails_a_plain_race_failure(self):
        rc, out, err, output = self.run_check('first-run', ['test'], ('test-race',))
        self.assertEqual(
            (rc, out, err, output),
            (1, [FAILED_LINE + 'step test-race,test'], ['step test-race', 'test'], ''),
        )

    def test_a_race_step_killed_whole_fails_on_its_outcome(self):
        rc, out, err, output = self.run_check('first-run', [], ('test-race',))
        self.assertEqual(
            (rc, out, err, output), (1, [FAILED_LINE + 'step test-race'], ['step test-race'], '')
        )

    def test_first_run_passes_with_nothing_failed(self):
        rc, out, _, output = self.run_check('first-run', [], ())
        self.assertEqual((rc, out, output), (0, ['All validation steps passed'], 'result=passed\n'))

    def test_fresh_runner_fails_the_crash_as_incomplete(self):
        rc, out, err, output = self.run_check(
            'fresh-runner', ['test-race-crash', 'test'], ('test-race',)
        )
        self.assertEqual(
            (rc, out, output), (1, [INCOMPLETE, FAILED_LINE + 'step test-race,test'], '')
        )
        self.assertEqual(err, ['step test-race', 'test'])

    def test_fresh_runner_fails_a_plain_failure_without_the_crash_line(self):
        rc, out, err, _ = self.run_check('fresh-runner', ['test'], ('test-race',))
        self.assertEqual(
            (rc, out, err), (1, [FAILED_LINE + 'step test-race,test'], ['step test-race', 'test'])
        )

    def test_fresh_runner_passes_a_complete_run(self):
        self.assertEqual(
            self.run_check('fresh-runner', [], ())[:2], (0, ['All validation steps passed'])
        )


class RepositoryInput(unittest.TestCase):
    def run_input_check(self, ref: str):
        check = step('first-run', 'Check the repository input')
        env = {
            **os.environ,
            'CI_TOOLS': str(ROOT / 'scripts'),
            'GITHUB_REPOSITORY_OWNER': 'cplieger',
            'REPOSITORY': 'cplieger/grelot',
            'REF': ref,
        }
        done = subprocess.run(
            [*SHELL, check['run']], env=env, capture_output=True, text=True, check=False
        )
        return done.returncode, done.stdout

    def test_a_call_with_repository_passes_a_full_commit_sha(self):
        self.assertEqual(
            step('first-run', 'Check the repository input')['env']['REF'], '${{ inputs.ref }}'
        )
        self.assertEqual(self.run_input_check(SHA)[0], 0)
        for ref in ('', 'main', 'v1.2.3', SHA[:12], SHA.upper()):
            with self.subTest(ref=ref):
                rc, out = self.run_input_check(ref)
                self.assertEqual(rc, 1)
                self.assertIn('is not a full lowercase commit SHA', out)

    def test_a_ref_without_repository_is_refused(self):
        check = step('first-run', 'Check the ref input')
        self.assertEqual(check['if'], "${{ inputs.repository == '' && inputs.ref != '' }}")
        done = subprocess.run(
            [*SHELL, check['run']],
            env=dict(os.environ),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 1)
        self.assertIn('::error::ref is set without repository', done.stdout)


class Wiring(unittest.TestCase):
    def test_fresh_runner_runs_only_after_a_crash_only_first_run(self):
        flow = jobs()
        self.assertEqual(
            flow['first-run']['outputs'], {'result': '${{ steps.check.outputs.result }}'}
        )
        self.assertEqual(step('first-run', 'Check results')['id'], 'check')
        self.assertEqual(flow['fresh-runner']['needs'], 'first-run')
        self.assertEqual(
            flow['fresh-runner']['if'], "needs.first-run.outputs.result == 'crash-only'"
        )

    def test_fresh_runner_repeats_first_runs_steps_through_the_race_tests(self):
        flow = jobs()
        first = {s['name']: s for s in flow['first-run']['steps']}
        fresh = flow['fresh-runner']['steps']
        self.assertEqual([s['name'] for s in fresh], [*SHARED, 'Check results'])
        for s in fresh[:-1]:
            with self.subTest(step=s['name']):
                self.assertEqual(s, first[s['name']])
        for key in ('runs-on', 'timeout-minutes', 'env', 'defaults'):
            with self.subTest(key=key):
                self.assertEqual(flow['fresh-runner'][key], flow['first-run'][key])

    def test_both_jobs_share_one_check_body_and_differ_only_in_the_hand_off(self):
        first, fresh = step('first-run', 'Check results'), step('fresh-runner', 'Check results')
        self.assertEqual(first['run'], fresh['run'])
        self.assertEqual((first['env']['HAND_OFF'], fresh['env']['HAND_OFF']), ('true', 'false'))

    def test_validate_reads_both_jobs_whatever_they_concluded(self):
        validate = jobs()['validate']
        self.assertEqual(validate['needs'], ['first-run', 'fresh-runner'])
        self.assertEqual(validate['if'], 'always()')
        verdict = next(s for s in validate['steps'] if s['name'] == 'Verdict')
        self.assertEqual(
            verdict['env'],
            {
                'FIRST_RUN': '${{ needs.first-run.result }}',
                'RESULT': '${{ needs.first-run.outputs.result }}',
                'FRESH_RUNNER': '${{ needs.fresh-runner.result }}',
            },
        )

    def test_validate_passes_only_a_complete_run(self):
        verdict = next(s for s in jobs()['validate']['steps'] if s['name'] == 'Verdict')
        cases = {
            ('success', 'passed', 'skipped'): 0,
            ('success', 'crash-only', 'success'): 0,
            ('success', '', 'skipped'): 1,
            ('success', 'true', 'success'): 1,
            ('failure', '', 'skipped'): 1,
            ('cancelled', '', 'skipped'): 1,
            ('failure', 'passed', 'skipped'): 1,
            ('cancelled', 'passed', 'skipped'): 1,
            ('success', 'crash-only', 'failure'): 1,
            ('success', 'crash-only', 'cancelled'): 1,
            ('success', 'crash-only', 'skipped'): 1,
            ('success', 'passed', 'success'): 1,
        }
        for (first, result, fresh), want in cases.items():
            with self.subTest(first=first, result=result, fresh=fresh):
                env = {**os.environ, 'FIRST_RUN': first, 'RESULT': result, 'FRESH_RUNNER': fresh}
                done = subprocess.run(
                    [*SHELL, verdict['run']], env=env, capture_output=True, text=True, check=False
                )
                self.assertEqual(done.returncode, want, done.stdout)


if __name__ == '__main__':
    unittest.main()
