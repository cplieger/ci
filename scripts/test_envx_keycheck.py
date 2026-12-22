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
OPT_IN = (ROOT / 'scripts' / 'go-opt-in-files.sh').read_text()

STUB = """\
package envx

type Key struct{ name string }

type keyName string

func K(name keyName) Key { return Key{name: string(name)} }
"""


def steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())['jobs']['validate']['steps']


def use(build: str, call: str = 'envx.K', name: str = '') -> str:
    """A file that only `build` compiles (empty: every build), declaring `name` (default: from the build) as `call`."""
    head = f'//go:build {build}\n\n' if build else ''
    name = name or f'{build or "plain"}Key'
    return f'{head}package app\n\nimport envx "github.com/cplieger/go/envx/v3"\n\nvar {name} = {call}\n'


@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'needs a go toolchain on PATH')
class EnvxKeysStepTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.shared = pathlib.Path(tempfile.mkdtemp())
        (cls.shared / 'runner').mkdir()
        cls.base_env = {
            **os.environ,
            'CI_TOOLS': str(ROOT / 'scripts'),
            'RUNNER_TEMP': str(cls.shared / 'runner'),
            'GOCACHE': str(cls.shared / 'cache'),
            'GOFLAGS': '',
            'GOWORK': 'off',
            'GOTOOLCHAIN': 'local',
        }
        # The analyzer's own requirements come from the proxy once; every step run is offline.
        subprocess.run(
            ['go', 'mod', 'download'],
            cwd=ROOT / 'scripts' / 'envx-keycheck',
            env=cls.base_env,
            check=True,
        )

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
        self.write('app.go', use('', 'envx.K("APP_LISTEN")', 'Listen'))
        self.marker = self.tmp / 'failures'
        self.env = {**self.base_env, 'GOPROXY': 'off'}

    def write(self, rel: str, text: str) -> None:
        path = self.mod / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))

    def run_body(self, **env: str) -> subprocess.CompletedProcess[str]:
        (found,) = [s for s in steps() if s.get('id') == 'envx-keys']
        body = found['run'].replace(MARKER, str(self.marker))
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
        (check,) = [s for s in steps() if s.get('name') == 'Check results']
        ids = [line.split()[0] for line in check['env']['STEP_OUTCOMES'].strip().splitlines()]
        self.assertIn('envx-keys', ids)
        rendered = ''.join(f'{i} {outcome if i == "envx-keys" else "success"}\n' for i in ids)
        return subprocess.run(
            ['bash', '-e', '-c', check['run'].replace(MARKER, str(self.marker))],
            cwd=self.mod,
            env={**self.env, 'STEP_OUTCOMES': rendered},
            capture_output=True,
            text=True,
        )

    def tools(self, opt_in: str | None = OPT_IN, analyzer: bool = True) -> pathlib.Path:
        """A CI_TOOLS dir with `opt_in` as go-opt-in-files.sh (None: no such file) and, if `analyzer`, the analyzer."""
        tools = self.tmp / 'tools'
        tools.mkdir()
        if opt_in is not None:
            (tools / 'go-opt-in-files.sh').write_text(opt_in)
        if analyzer:
            shutil.copytree(ROOT / 'scripts' / 'envx-keycheck', tools / 'envx-keycheck')
        return tools

    def position(self, rel: str) -> str:
        """The `file:line:col` go vet prints for the K in the file's one value use."""
        for n, line in enumerate((self.mod / rel).read_text().splitlines(), 1):
            if 'envx.K' in line and 'envx.K(' not in line:
                return f'{rel}:{n}:{line.index("envx.K") + len("envx.") + 1}'
        raise AssertionError(f'no value use in {rel}')

    def assert_fails_on(self, proc: subprocess.CompletedProcess[str], *rels: str) -> None:
        out = proc.stdout + proc.stderr
        self.assertEqual(proc.returncode, 1, out)
        for rel in rels:
            self.assertIn(f'{self.position(rel)}: {FINDING}', out)
        self.assertEqual(self.marker.read_text(), 'envx keys\n')
        check = self.check_results('failure')
        self.assertEqual(check.returncode, 1, check.stdout + check.stderr)
        self.assertIn('envx keys', check.stderr)

    def test_direct_calls_pass(self) -> None:
        proc = self.run_body()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('envx keys: go vet ./...', proc.stdout)
        self.assertIn('envx keys: go vet -race ./...', proc.stdout)
        # noui changes no file here, so Test (noui) skips and so does its build.
        self.assertNotIn('-tags=noui', proc.stdout)
        self.assertFalse(self.marker.exists())
        self.assertEqual(self.check_results('success').returncode, 0)

    def test_a_value_use_in_each_build_is_reported(self) -> None:
        self.write('plain.go', use(''))
        self.write('plain_test.go', use('', name='testKey'))
        self.write('race.go', use('race'))
        self.write('noui.go', use('noui'))
        self.write('live.go', use('live'))
        self.write('.go-test-tags', 'live\n')
        proc = self.run_body()
        self.assertIn('envx keys: go vet -tags=noui ./...', proc.stdout)
        self.assertIn('envx keys: go vet -tags=live ./...', proc.stdout)
        self.assert_fails_on(proc, 'plain.go', 'plain_test.go', 'race.go', 'noui.go', 'live.go')

    def test_one_failing_build_fails_the_step(self) -> None:
        for rel, build in (('race.go', 'race'), ('noui.go', 'noui'), ('live.go', 'live')):
            with self.subTest(build=build):
                self.setUp()
                self.write(rel, use(build))
                if build == 'live':
                    self.write('.go-test-tags', 'live\n')
                self.assert_fails_on(self.run_body(), rel)

    def test_a_clean_go_test_tags_build_passes(self) -> None:
        self.write('live.go', use('live', 'envx.K("LIVE")'))
        self.write('.go-test-tags', 'live\n')
        proc = self.run_body()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('envx keys: go vet -tags=live ./...', proc.stdout)

    def test_a_use_only_the_default_build_compiles_is_reported(self) -> None:
        self.write('norace.go', use('!race', name='noRaceKey'))
        proc = self.run_body()
        self.assertNotIn('-tags=', proc.stdout)
        self.assert_fails_on(proc, 'norace.go')

    def test_a_refused_go_test_tags_file_fails_on_its_own(self) -> None:
        self.write('.go-test-tags', 'noui\n')
        proc = self.run_body()
        self.assertIn('envx keys: remove noui from .go-test-tags', proc.stdout)
        self.assertNotIn(FINDING, proc.stdout + proc.stderr)
        self.assert_fails_on(proc)

    def test_a_refused_go_test_tags_file_keeps_the_other_builds(self) -> None:
        self.write('noui.go', use('noui'))
        self.write('.go-test-tags', 'noui\n')
        proc = self.run_body()
        self.assertIn('envx keys: remove noui from .go-test-tags', proc.stdout)
        self.assertIn('envx keys: go vet -tags=noui ./...', proc.stdout)
        self.assert_fails_on(proc, 'noui.go')

    def test_a_go_list_failure_fails_the_step(self) -> None:
        go_mod = (self.mod / 'go.mod').read_text()
        self.write('go.mod', go_mod.replace('go 1.27', 'go 1.999'))
        proc = self.run_body()
        self.assertIn("envx keys: go list could not list this module's packages", proc.stdout)
        self.assert_fails_on(proc)

    def test_an_unexpected_selector_status_fails_and_vets_the_rest(self) -> None:
        tools = self.tools(OPT_IN + 'go_tags_change_files() { return 127; }\n')
        proc = self.run_body(CI_TOOLS=str(tools))
        self.assertIn('envx keys: go_tags_change_files exited 127', proc.stdout)
        self.assertIn('envx keys: go vet -race ./...', proc.stdout)
        self.assert_fails_on(proc)

    def test_a_missing_opt_in_helper_fails_before_any_build(self) -> None:
        proc = self.run_body(CI_TOOLS=str(self.tools(None)))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn('go-opt-in-files.sh', proc.stderr)
        self.assertNotIn('envx keys:', proc.stdout)
        self.assertEqual(self.marker.read_text(), 'envx keys\n')

    def test_an_analyzer_that_does_not_build_fails(self) -> None:
        proc = self.run_body(CI_TOOLS=str(self.tools(analyzer=False)), RUNNER_TEMP=str(self.tmp))
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertNotIn('envx keys: go vet', proc.stdout)
        self.assertEqual(self.marker.read_text(), 'envx keys\n')


if __name__ == '__main__':
    unittest.main()
