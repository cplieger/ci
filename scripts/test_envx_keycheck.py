"""go-ci.yaml's "Envx keys" step: envx's K and KeyOf only as a direct call with a constant first argument,
in every build the job vets.

The step body is read from the workflow and run with a real `go`, which builds scripts/envx-keycheck and runs
it through `go vet -vettool` over scratch modules beside a stub envx module; the job's Check results step then
reads the step's outcome. The analyzer's own cases are its Go suite in scripts/envx-keycheck.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import tempfile
import textwrap
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'go-ci.yaml'
MARKER = '/tmp/_ci_failures'
FINDING = 'envx.K must be called directly, with a constant first argument'

STUB = """\
package envx

type Key struct{ name string }

type keyName string

func K(name keyName) Key { return Key{name: string(name)} }
"""


def step(sid: str) -> dict:
    steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['validate']['steps']
    (found,) = [s for s in steps if s.get('id') == sid]
    return found


def value_use(build: str) -> str:
    """A file that only `build` compiles (none: every build), holding one value use of envx.K."""
    head = f'//go:build {build}\n\n' if build else ''
    return f'{head}package app\n\nimport envx "github.com/cplieger/go/envx/v3"\n\nvar f = envx.K\n'


@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'needs a go toolchain on PATH')
class EnvxKeysStepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.shared = pathlib.Path(tempfile.mkdtemp())
        (cls.shared / 'runner').mkdir()

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.shared)

    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        envx = self.tmp / 'envx'
        envx.mkdir()
        (envx / 'go.mod').write_text('module github.com/cplieger/go/envx/v3\n\ngo 1.27\n')
        (envx / 'key.go').write_text(STUB)
        self.mod = self.tmp / 'mod'
        self.mod.mkdir()
        self.write(
            'go.mod',
            """\
            module example.com/app

            go 1.27

            require github.com/cplieger/go/envx/v3 v3.0.0

            replace github.com/cplieger/go/envx/v3 => ../envx
            """,
        )
        self.write(
            'app.go',
            'package app\n\nimport envx "github.com/cplieger/go/envx/v3"\n\nvar Listen = envx.K("APP_LISTEN")\n',
        )
        self.marker = self.tmp / 'failures'
        self.env = {
            **os.environ,
            'CI_TOOLS': str(ROOT / 'scripts'),
            'RUNNER_TEMP': str(self.shared / 'runner'),
            'GOCACHE': str(self.shared / 'cache'),
            'GOFLAGS': '',
            'GOWORK': 'off',
            'GOTOOLCHAIN': 'local',
        }

    def write(self, rel: str, text: str) -> None:
        path = self.mod / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))

    def run_body(self, sid: str, **env: str) -> subprocess.CompletedProcess[str]:
        body = step(sid)['run'].replace(MARKER, str(self.marker))
        # go-ci.yaml sets no `shell:`, so the runner runs each block as `bash -e {0}`.
        return subprocess.run(
            ['bash', '-e', '-c', body],
            cwd=self.mod,
            env={**self.env, **env},
            capture_output=True,
            text=True,
        )

    def check_results(self, outcome: str) -> subprocess.CompletedProcess[str]:
        """Check results with every soft step a success but this one."""
        steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['validate']['steps']
        (check,) = [s for s in steps if s.get('name') == 'Check results']
        lines = check['env']['STEP_OUTCOMES'].strip().splitlines()
        rendered = ''.join(
            f'{line.split()[0]} {outcome if line.split()[0] == "envx-keys" else "success"}\n'
            for line in lines
        )
        body = check['run'].replace(MARKER, str(self.marker))
        return subprocess.run(
            ['bash', '-e', '-c', body],
            cwd=self.mod,
            env={**self.env, 'STEP_OUTCOMES': rendered},
            capture_output=True,
            text=True,
        )

    def position(self, rel: str) -> str:
        """The `file:line:col` go vet prints for the K in the file's one value use."""
        for n, line in enumerate((self.mod / rel).read_text().splitlines(), 1):
            if 'envx.K' in line and 'envx.K(' not in line:
                return f'{rel}:{n}:{line.index("envx.K") + len("envx.") + 1}'
        raise AssertionError(f'no value use in {rel}')

    def test_direct_calls_pass_in_every_build(self) -> None:
        proc = self.run_body('envx-keys')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for build in ('go vet ./...', 'go vet -race ./...', 'go vet -tags=noui ./...'):
            self.assertIn(f'envx keys: {build}', proc.stdout)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.check_results('success').returncode, 0)

    def test_a_value_use_in_each_build_fails_the_job(self) -> None:
        self.write('plain.go', value_use(''))
        self.write('plain_test.go', value_use('').replace('var f', 'var g'))
        self.write('race.go', value_use('race').replace('var f', 'var r'))
        self.write('noui.go', value_use('noui').replace('var f', 'var n'))
        self.write('live.go', value_use('live').replace('var f', 'var l'))
        self.write('.go-test-tags', 'live\n')
        proc = self.run_body('envx-keys')
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        self.assertIn('envx keys: go vet -tags=live ./...', proc.stdout)
        for rel in ('plain.go', 'plain_test.go', 'race.go', 'noui.go', 'live.go'):
            with self.subTest(file=rel):
                self.assertIn(f'{self.position(rel)}: {FINDING}', out)
        self.assertEqual(self.marker.read_text(), 'envx keys\n')
        check = self.check_results('failure')
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn('envx keys', check.stderr)

    def test_a_refused_go_test_tags_file_fails(self) -> None:
        self.write('.go-test-tags', 'noui\n')
        proc = self.run_body('envx-keys')
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn('envx keys: remove noui from .go-test-tags', proc.stdout)
        self.assertEqual(self.marker.read_text(), 'envx keys\n')

    def test_an_analyzer_that_does_not_build_fails(self) -> None:
        tools = self.tmp / 'tools'
        tools.mkdir()
        shutil.copy(ROOT / 'scripts' / 'go-opt-in-files.sh', tools)
        proc = self.run_body('envx-keys', CI_TOOLS=str(tools), RUNNER_TEMP=str(self.tmp))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn('envx keys: go vet', proc.stdout)
        self.assertEqual(self.marker.read_text(), 'envx keys\n')


if __name__ == '__main__':
    unittest.main()
