"""crash-suite.yaml runs the caller's crash suite as root and hands its result to the job.

Each case replays the `suite` job with scripts/workflow_replay.py and stub `sudo`,
`modprobe` and `go` binaries: the modules it loads, the environment it hands root,
the directory and `-work` it runs the suite with, and that the suite's annotations
and exit code reach the job unchanged. test_schedule_token_scope.py holds the job
to no secret and no checkout credential.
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

    def replay(self, work_dir: str, go_rc: int) -> tuple[int, dict, list[list[str]], str]:
        """Replays `suite` on module v2; its rc, result, stub calls and suite step log."""
        context = {
            'github': {'repository': 'cplieger/x', 'sha': 'f00d'},
            'inputs': {'working-directory': 'v2', 'work-dir': work_dir, 'timeout-minutes': 60},
        }
        (self.tmp / 'ctx.json').write_text(json.dumps(context))
        argv = ['--workflow', str(WORKFLOW), '--job', 'suite']
        argv += ['--context', str(self.tmp / 'ctx.json'), '--cwd', str(self.cwd)]
        argv += ['--out', str(self.tmp / 'out.json'), '--runner-temp', str(self.temp)]
        argv += ['--skip', 'Set up Go']
        log = self.tmp / 'stub.log'
        env = {
            'STUB_LOG': str(log),
            'GO_RC': str(go_rc),
            'PATH': self.path,
        }
        with unittest.mock.patch.dict(os.environ, env), redirect_stderr(io.StringIO()):
            rc = workflow_replay.main(argv)
        result = json.loads((self.tmp / 'out.json').read_text())
        calls = [line.split('\t') for line in log.read_text().splitlines()]
        step = result['ran'].index('Run the crash suite')
        return rc, result, calls, (self.temp / f'log-{step}.txt').read_text()

    def assert_suite_ran(self, calls: list[list[str]], work: str) -> None:
        modules = ['modprobe', '-a', 'dm-log-writes', 'dm-mod', 'loop']
        suite = ['go', 'run', './internal/crashload', 'suite', '-work', work]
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


if __name__ == '__main__':
    unittest.main()
