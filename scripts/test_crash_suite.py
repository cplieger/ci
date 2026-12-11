"""crash-suite.yaml runs the caller's crash suite as root and hands its result to the job.

Each case replays one leg of the `suite` job with scripts/workflow_replay.py and stub
`sudo`, `modprobe` and `go` binaries: the modules it loads, the environment it hands
root, the directory, `-work` and leg arguments it runs the suite with, the legs it
refuses before any `sudo`, and that the suite's annotations and exit code reach the
job unchanged. Each leg-argument case is also run on a copy of the workflow that
word-splits the arguments or passes them as one word, and must fail there.
test_schedule_token_scope.py holds the job to no secret and no checkout credential.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
WORKFLOW = SCRIPTS.parent / '.github' / 'workflows' / 'crash-suite.yaml'

_spec = importlib.util.spec_from_file_location('workflow_replay', SCRIPTS / 'workflow_replay.py')
workflow_replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow_replay)

# Each stub logs its name and arguments, one tab-separated line per call.
LOG = 'printf %s "$(basename "$0")" >>"$STUB_LOG"; printf "\\t%s" "$@" >>"$STUB_LOG"; echo >>"$STUB_LOG"\n'
SUDO_STUB = f'#!/usr/bin/env bash\n{LOG}exec "$@"\n'
MODPROBE_STUB = f'#!/usr/bin/env bash\n{LOG}'
# `go env GOTOOLCHAIN` answers as setup-go leaves it; the suite itself logs where
# it ran, prints one annotation of each kind and exits $GO_RC.
ERROR_LINE = '::error file=suite.go::the dm-log-writes replay lost a write'
NOTICE_LINE = '::notice::crash suite: 12 of 12 scenarios ran'
GO_STUB = f"""#!/usr/bin/env bash
if [ "$1 $2" = "env GOTOOLCHAIN" ]; then echo local; exit 0; fi
{LOG}printf 'pwd\\t%s\\nGOWORK\\t%s\\n' "$PWD" "$GOWORK" >>"$STUB_LOG"
echo '{ERROR_LINE}'
echo '{NOTICE_LINE}'
exit "$GO_RC"
"""


ARGS_STEP = "Read the leg's arguments"
READ_ARGS = 'mapfile -t args <"$RUNNER_TEMP/crash-suite-args"'
PASS_ARGS = '"${args[@]}"'


def mutant(path: pathlib.Path, old: str, new: str) -> pathlib.Path:
    """A copy of the workflow with `old` replaced once by `new`."""
    text = WORKFLOW.read_text()
    if text.count(old) != 1:
        raise AssertionError(f'{old!r} is not in crash-suite.yaml exactly once')
    path.write_text(text.replace(old, new))
    return path


def without_checks(path: pathlib.Path) -> pathlib.Path:
    """Rewrites the copy at `path` so its argument step refuses nothing."""
    wf = yaml.safe_load(path.read_text())
    (step,) = [s for s in wf['jobs']['suite']['steps'] if s.get('name') == ARGS_STEP]
    step['run'] = 'set -euo pipefail\njq -r \'.[]\' <<<"$LEG" >"$RUNNER_TEMP/crash-suite-args"\n'
    path.write_text(yaml.safe_dump(wf, sort_keys=False))
    return path


class CrashSuite(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.tmp / 'cwd'
        (self.cwd / 'v2').mkdir(parents=True)
        self.temp = self.tmp / 'runner-temp'
        self.temp.mkdir()
        self.bindir = self.tmp / 'bin'
        self.bindir.mkdir()
        for name, body in (('sudo', SUDO_STUB), ('modprobe', MODPROBE_STUB), ('go', GO_STUB)):
            (self.bindir / name).write_text(body)
            (self.bindir / name).chmod(0o755)
        self.path = f'{self.bindir}:{os.environ["PATH"]}'
        self.split = without_checks(
            mutant(
                self.tmp / 'split.yaml',
                READ_ARGS,
                'read -r -a args <<<"$(tr \'\\n\' \' \' <"$RUNNER_TEMP/crash-suite-args")"',
            )
        )
        self.joined = mutant(self.tmp / 'joined.yaml', PASS_ARGS, '"${args[*]}"')

    def replay(
        self,
        work_dir: str,
        go_rc: int,
        leg: object = None,
        index: int = 0,
        total: int = 1,
        workflow: pathlib.Path = WORKFLOW,
        logged: str = 'Run the crash suite',
    ) -> tuple[int, dict, list[list[str]], str]:
        """Replays leg `index` of `total` of `suite` on module v2; its rc, result,
        stub calls and the log of step `logged`."""
        context = {
            'github': {'repository': 'cplieger/x', 'sha': 'f00d'},
            'inputs': {'working-directory': 'v2', 'work-dir': work_dir, 'timeout-minutes': 60},
            'matrix': {'leg': [] if leg is None else leg},
            'strategy': {'job-index': index, 'job-total': total},
        }
        (self.tmp / 'ctx.json').write_text(json.dumps(context))
        log = self.tmp / 'stub.log'
        log.unlink(missing_ok=True)
        argv = ['--workflow', str(workflow), '--job', 'suite']
        argv += ['--context', str(self.tmp / 'ctx.json'), '--cwd', str(self.cwd)]
        argv += ['--out', str(self.tmp / 'out.json'), '--runner-temp', str(self.temp)]
        argv += ['--skip', 'Set up Go']
        env = {
            'STUB_LOG': str(log),
            'GO_RC': str(go_rc),
            'PATH': self.path,
        }
        with unittest.mock.patch.dict(os.environ, env), redirect_stderr(io.StringIO()):
            rc = workflow_replay.main(argv)
        result = json.loads((self.tmp / 'out.json').read_text())
        calls = [line.split('\t') for line in log.read_text().splitlines()] if log.exists() else []
        step = result['ran'].index(logged)
        return rc, result, calls, (self.temp / f'log-{step}.txt').read_text()

    def assert_suite_ran(self, calls: list[list[str]], work: str, args: tuple = ()) -> None:
        modules = ['modprobe', '-a', 'dm-log-writes', 'dm-mod', 'loop']
        suite = ['go', 'run', './internal/crashload', 'suite', '-work', work, *args]
        # Root gets the PATH setup-go built, so its `go` is the stub, and the
        # toolchain choice setup-go made.
        root_env = ['env', f'PATH={self.path}', 'GOTOOLCHAIN=local', 'GOWORK=off']
        self.assertEqual(
            calls,
            [
                ['sudo', *modules],
                modules,
                ['sudo', *root_env, *suite],
                suite,
                ['pwd', str(self.cwd / 'v2')],
                ['GOWORK', 'off'],
            ],
        )

    def test_a_failing_suite_fails_the_job_with_its_annotations_intact(self):
        rc, result, calls, output = self.replay('', go_rc=3)
        self.assertEqual(rc, 1)
        self.assertIn("step 'Run the crash suite' exited 3", result['failed'])
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'))
        self.assertEqual(output.splitlines(), [ERROR_LINE, NOTICE_LINE])

    def test_a_passing_suite_passes_the_job_in_a_relative_work_dir(self):
        rc, result, calls, output = self.replay('rel/work', go_rc=0)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_suite_ran(calls, 'rel/work')
        self.assertEqual(output.splitlines(), [ERROR_LINE, NOTICE_LINE])

    def test_each_leg_gets_its_own_index_on_a_caller_set_work_dir(self):
        _, _, calls, _ = self.replay('rel/work', go_rc=0, index=2, total=3)
        self.assert_suite_ran(calls, 'rel/work-2')
        _, _, calls, _ = self.replay('', go_rc=0, index=2, total=3)
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'))

    def test_the_job_is_named_suite_plus_its_leg_arguments(self):
        name = yaml.safe_load(WORKFLOW.read_text())['jobs']['suite']['name']
        for leg, want in (([], 'suite'), (['-seed', '1'], 'suite -seed 1')):
            with self.subTest(leg=leg):
                scope = workflow_replay.Scope({'matrix': {'leg': leg}}, {}, [])
                self.assertEqual(scope.render(name), want)

    # Each check runs one leg on `workflow` and fails unless it went as specified.

    def check_the_default_leg_adds_no_argument(self, workflow: pathlib.Path) -> None:
        rc, result, calls, _ = self.replay('', go_rc=0, leg=[], workflow=workflow)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'))

    def check_a_leg_adds_exactly_its_words(self, workflow: pathlib.Path) -> None:
        rc, result, calls, _ = self.replay('', go_rc=0, leg=['-seed', '1'], workflow=workflow)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'), ('-seed', '1'))

    def check_a_value_with_a_space_stays_one_word(self, workflow: pathlib.Path) -> None:
        leg = ['-label', 'two words']
        rc, result, calls, _ = self.replay('', go_rc=0, leg=leg, workflow=workflow)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'), tuple(leg))

    def check_refused(self, workflow: pathlib.Path, leg: object, why: str) -> None:
        """Leg 1 of 3 fails at the argument step, naming the leg, before any sudo."""
        rc, result, calls, output = self.replay(
            '', 0, leg=leg, index=1, total=3, workflow=workflow, logged=ARGS_STEP
        )
        self.assertEqual(rc, 1)
        self.assertIn(f'step {ARGS_STEP!r} exited 1', result['failed'])
        self.assertEqual(calls, [])
        self.assertEqual(output, f'::error::{why}\n')

    REFUSED = (
        (['-seed', 1], 'legs[1][1] is a number, not a string'),
        (['-seed', ''], 'legs[1][1] is empty'),
        (['-label', 'two\nlines'], 'legs[1][1] holds a newline or NUL'),
        (['-label', 'a\x00b'], 'legs[1][1] holds a newline or NUL'),
        ('-seed', 'legs[1] is a string, not an array'),
    )

    def test_the_default_leg_adds_no_argument(self):
        self.check_the_default_leg_adds_no_argument(WORKFLOW)

    def test_a_leg_adds_exactly_its_words(self):
        self.check_a_leg_adds_exactly_its_words(WORKFLOW)

    def test_a_value_with_a_space_stays_one_word(self):
        self.check_a_value_with_a_space_stays_one_word(WORKFLOW)

    def test_a_bad_leg_is_refused_before_any_sudo_naming_it(self):
        for leg, why in self.REFUSED:
            with self.subTest(leg=leg):
                self.check_refused(WORKFLOW, leg, why)

    def test_each_leg_case_fails_on_a_copy_that_splits_or_joins_the_arguments(self):
        cases = [
            ('default', self.check_the_default_leg_adds_no_argument, self.joined),
            ('words', self.check_a_leg_adds_exactly_its_words, self.joined),
            ('space', self.check_a_value_with_a_space_stays_one_word, self.split),
        ]
        cases += [
            (why, lambda wf, leg=leg, why=why: self.check_refused(wf, leg, why), self.split)
            for leg, why in self.REFUSED
        ]
        for label, check, workflow in cases:
            with (
                self.subTest(case=label, copy=workflow.name),
                self.assertRaises(AssertionError),
            ):
                check(workflow)


if __name__ == '__main__':
    unittest.main()
