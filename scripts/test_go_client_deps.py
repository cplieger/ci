"""go-ci.yaml's "Client dependencies" step: a client builds off Linux with no first-party package.

A module whose .go-os names Windows or macOS is a client app: each build go
list reads for those systems imports no package of another module of the
repository's owner, while files built for Linux only may import anything. The
step body is read from the workflow and run with a real `go` and git over
scratch modules that local replaces resolve offline, so what is tested is what
ships.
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
LINUX = 'client dependencies: no .go-os, so this module runs on Linux only'
FORMAT = 'must hold one line of comma-separated GOOS names'
LIB = 'github.com/cplieger/go/errcode'
CLIENT = 'github.com/cplieger/client'
# Sorts after CLIENT, yet go list lists it first: the order test tells its order from a sort.
THIRD = 'zz.example/third'
GO_MOD = f"""\
module {CLIENT}

go 1.24

require (
\t{LIB} v1.2.0
\t{THIRD} v0.1.0
\texample.com/plain v0.1.0
\tgithub.com/cplieger-labs/x v0.1.0
\tgithub.com/escarcelle/y v1.0.0
)

replace (
\t{LIB} => ../errcode
\t{THIRD} => ../third
\texample.com/plain => ../plain
\tgithub.com/cplieger-labs/x => ../labs
\tgithub.com/escarcelle/y => ../y
)
"""


def steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())['jobs']['validate']['steps']


def step() -> dict:
    (found,) = [s for s in steps() if s.get('id') == 'client-deps']
    return found


def imports(owner: str, importer: str, imported: str, seen: str, decl: str = '.go-os') -> str:
    """The step's whole sentence for one import."""
    return (
        f'{importer} imports {imported}, a package of another module of github.com/{owner}/, '
        f'in {seen}; {decl} makes this module a client, which builds off Linux from the standard '
        'library, its own packages and third-party modules. Build that import for Linux only or '
        f'drop it; a module that ships nothing for Windows or macOS drops {decl} instead'
    )


def builds(goos: str, arch: str = '', cgo: str = '', race: str = '') -> str:
    """The builds of one OS in the step's order, kept where the constraint holds."""
    names = [
        f'{goos}/{a} cgo={c}{t}'
        for a in ('amd64', 'arm64')
        for c, t in (('0', ''), ('1', ''), ('1', ' race'))
        if arch in ('', a) and cgo in ('', c) and race in ('', t.strip() or 'off')
    ]
    return 'the builds ' + ', '.join(names)


@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'needs a go toolchain on PATH')
class ClientDepsStepTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.mod = self.tmp / 'mod'
        self.mod.mkdir()
        self.write('errcode/go.mod', f'module {LIB}\n\ngo 1.24\n', root=self.tmp)
        self.write(
            'errcode/errcode.go',
            f'package errcode\n\nimport _ "{LIB}/internal/sub"\n\nfunc X() {{}}\n',
            root=self.tmp,
        )
        self.write('errcode/internal/sub/sub.go', 'package sub\n', root=self.tmp)
        self.write(
            'third/go.mod',
            f'module {THIRD}\n\ngo 1.24\n\nrequire {LIB} v1.2.0\n',
            root=self.tmp,
        )
        self.write(
            'third/third.go',
            f'package third\n\nimport "{LIB}"\n\nfunc X() {{ errcode.X() }}\n',
            root=self.tmp,
        )
        for rel, path in (('plain', 'example.com/plain'), ('labs', 'github.com/cplieger-labs/x')):
            self.write(f'{rel}/go.mod', f'module {path}\n\ngo 1.24\n', root=self.tmp)
            self.write(f'{rel}/{rel}.go', f'package {rel}\n', root=self.tmp)
        self.write('y/go.mod', 'module github.com/escarcelle/y\n\ngo 1.24\n', root=self.tmp)
        self.write('y/y.go', 'package y\n\nfunc X() {}\n', root=self.tmp)
        self.write('go.mod', GO_MOD)
        self.write('main.go', 'package main\n\nfunc main() {}\n')
        self.marker = self.tmp / 'failures'

    def write(self, rel: str, text: str, root: pathlib.Path | None = None) -> None:
        path = (root or self.mod) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))

    def use(self, name: str, path: str, constraint: str = '') -> None:
        """A file of package main that imports PATH, under CONSTRAINT when one is given."""
        head = f'//go:build {constraint}\n\n' if constraint else ''
        self.write(name, f'{head}package main\n\nimport _ "{path}"\n')

    def run_step(
        self,
        default: str = 'dev',
        event: str = 'pull_request',
        base: str = 'dev',
        ref: str = 'refs/pull/1/merge',
        module_dir: str = '.',
        owner: str = 'cplieger',
    ) -> subprocess.CompletedProcess[str]:
        subprocess.run(['git', 'init', '-q'], cwd=self.mod, check=True)
        subprocess.run(['git', 'add', '--', '.'], cwd=self.mod, check=True)
        body = step()['run'].replace(MARKER, str(self.marker))
        env = {
            **os.environ,
            'CI_TOOLS': str(ROOT / 'scripts'),
            'DEFAULT_BRANCH': default,
            'GITHUB_EVENT_NAME': event,
            'GITHUB_BASE_REF': base,
            'GITHUB_REF': ref,
            'GITHUB_REPOSITORY_OWNER': owner,
            'MODULE_DIR': module_dir,
            'GOFLAGS': '-mod=mod',
            'GOPROXY': 'off',
            'GOWORK': 'off',
            'GOTOOLCHAIN': 'local',
            'GOCACHE': str(self.tmp / 'cache'),
            'LC_ALL': 'C.UTF-8',  # the runner's locale
        }
        # go-ci.yaml sets no `shell:`, so the runner runs each block as `bash -e {0}`.
        return subprocess.run(
            ['bash', '-e', '-c', body], cwd=self.mod, env=env, capture_output=True, text=True
        )

    def assert_passes(self, proc: subprocess.CompletedProcess[str], message: str) -> None:
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(message, proc.stdout)
        self.assertNotIn('::error', proc.stdout)
        self.assertFalse(self.marker.exists())

    def assert_fails(self, proc: subprocess.CompletedProcess[str], *messages: str) -> None:
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        for message in messages:
            self.assertIn(message, proc.stdout + proc.stderr)
        self.assertEqual(self.marker.read_text(), 'client-deps\n')

    def test_a_module_with_no_declaration_runs_on_linux_and_may_import_anything(self) -> None:
        self.use('lib.go', LIB)
        self.assert_passes(self.run_step(), LINUX)

    def test_a_client_whose_linux_files_import_first_party_packages_passes(self) -> None:
        self.write('.go-os', 'darwin,windows\n')
        self.write('internal/own/own.go', 'package own\n')
        self.write(
            'main.go', f'package main\n\nimport _ "{CLIENT}/internal/own"\n\nfunc main() {{}}\n'
        )
        self.use('server.go', LIB, 'linux')
        self.use('server_test.go', THIRD, 'linux')
        self.assert_passes(
            self.run_step(),
            'client dependencies: no darwin,windows build imports a package of another module '
            'of github.com/cplieger/',
        )

    def test_a_client_may_import_third_party_modules(self) -> None:
        self.write('.go-os', 'windows\n')
        self.use('plain.go', 'example.com/plain')
        self.use('labs.go', 'github.com/cplieger-labs/x')
        self.assert_passes(
            self.run_step(),
            'client dependencies: no windows build imports a package of another module '
            'of github.com/cplieger/',
        )

    def test_a_declared_system_with_no_package_fails(self) -> None:
        self.write('.go-os', 'darwin,windows\n')
        self.write('main.go', '//go:build linux || darwin\n\npackage main\n\nfunc main() {}\n')
        proc = self.run_step(event='push', base='', ref='refs/heads/main')
        self.assert_fails(
            proc,
            '::error file=.go-os::client dependencies: no package of this module builds for '
            'windows, which .go-os declares\n',
        )

    def test_a_build_that_holds_no_package_is_skipped(self) -> None:
        self.write('.go-os', 'darwin\n')
        self.write('main.go', '//go:build cgo\n\npackage main\n\nfunc main() {}\n')
        self.assert_passes(
            self.run_step(),
            'client dependencies: no darwin build imports a package of another module '
            'of github.com/cplieger/',
        )
        self.use('lib.go', LIB, 'cgo')
        self.marker.unlink(missing_ok=True)
        self.assert_fails(self.run_step(), imports('cplieger', CLIENT, LIB, 'every build (4)'))

    def test_an_import_in_every_build_is_named_once_and_alone(self) -> None:
        # errcode's own import of its internal/sub is errcode's, so it is not named.
        self.write('.go-os', 'windows\n')
        self.use('lib.go', LIB)
        self.write('main_test.go', 'package main\n')
        proc = self.run_step()
        message = imports('cplieger', CLIENT, LIB, 'every build (6)')
        self.assert_fails(proc, f'::error file=.go-os::{message}')
        self.assertEqual(proc.stdout.count('::error'), 1, proc.stdout)

    def test_each_build_go_list_reads_is_read(self) -> None:
        for constraint, seen in (
            ('amd64', builds('windows', arch='amd64')),
            ('arm64', builds('windows', arch='arm64')),
            ('!cgo', builds('windows', cgo='0')),
            ('cgo', builds('windows', cgo='1')),
            ('!race', builds('windows', race='off')),
            ('race', builds('windows', race='race')),
        ):
            with self.subTest(constraint=constraint):
                self.setUp()
                self.write('.go-os', 'windows\n')
                self.use('lib.go', LIB, constraint)
                self.assert_fails(self.run_step(), imports('cplieger', CLIENT, LIB, seen))

    def test_each_declared_system_is_read(self) -> None:
        for goos in ('darwin', 'windows'):
            with self.subTest(goos=goos):
                self.setUp()
                self.write('.go-os', 'darwin,windows\n')
                self.use('lib.go', LIB, goos)
                self.assert_fails(self.run_step(), imports('cplieger', CLIENT, LIB, builds(goos)))

    def test_an_import_in_a_test_file_counts(self) -> None:
        self.write('.go-os', 'windows\n')
        self.write('main_test.go', f'package main\n\nimport _ "{LIB}"\n')
        self.assert_fails(
            self.run_step(),
            f'::error file=.go-os::{imports("cplieger", CLIENT, LIB, "every build (6)")}',
        )

    def test_imports_are_named_in_go_list_order_with_their_importer(self) -> None:
        self.write('.go-os', 'windows\n')
        self.use('lib.go', LIB)
        self.use('third.go', THIRD)
        proc = self.run_step()
        self.assert_fails(proc)
        lines = [line for line in proc.stdout.splitlines() if line.startswith('::error')]
        self.assertEqual(
            lines,
            [
                f'::error file=.go-os::{imports("cplieger", THIRD, LIB, "every build (6)")}',
                f'::error file=.go-os::{imports("cplieger", CLIENT, LIB, "every build (6)")}',
            ],
        )

    def test_the_owner_is_the_repository_owner(self) -> None:
        self.write('.go-os', 'windows\n')
        self.use('lib.go', LIB)
        self.use('y.go', 'github.com/escarcelle/y')
        proc = self.run_step(owner='escarcelle')
        self.assert_fails(
            proc, imports('escarcelle', CLIENT, 'github.com/escarcelle/y', 'every build (6)')
        )
        self.assertNotIn(LIB, proc.stdout)

    def test_a_main_line_run_of_a_two_branch_repository_only_warns(self) -> None:
        for event, base, ref in (
            ('pull_request', 'main', 'refs/pull/7/merge'),
            ('push', '', 'refs/heads/main'),
            ('workflow_dispatch', '', 'refs/heads/main'),
        ):
            with self.subTest(event=event):
                self.setUp()
                self.write('.go-os', 'windows\n')
                self.use('lib.go', LIB)
                proc = self.run_step(event=event, base=base, ref=ref)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(
                    f'::warning file=.go-os::{imports("cplieger", CLIENT, LIB, "every build (6)")}',
                    proc.stdout,
                )
                self.assertFalse(self.marker.exists())

    def test_every_other_run_fails(self) -> None:
        for default, event, base, ref in (
            ('dev', 'push', '', 'refs/heads/dev'),
            ('main', 'pull_request', 'main', 'refs/pull/7/merge'),
            ('main', 'push', '', 'refs/heads/main'),
            ('dev', 'push', '', 'refs/tags/main'),
            ('dev', 'pull_request_target', 'main', 'refs/heads/dev'),
            ('dev', 'workflow_dispatch', '', 'refs/heads/dev'),
            ('dev', 'schedule', '', 'refs/heads/dev'),
            ('', '', '', ''),
        ):
            with self.subTest(default=default, event=event, ref=ref):
                self.setUp()
                self.write('.go-os', 'windows\n')
                self.use('lib.go', LIB)
                self.assert_fails(
                    self.run_step(default=default, event=event, base=base, ref=ref),
                    f'::error file=.go-os::{CLIENT} imports {LIB}',
                )

    def test_a_nested_module_is_named_by_its_repository_path(self) -> None:
        self.write('.go-os', 'windows\n')
        self.use('lib.go', LIB)
        self.assert_fails(
            self.run_step(module_dir='cmd/client'),
            '::error file=cmd/client/.go-os::'
            + imports('cplieger', CLIENT, LIB, 'every build (6)', decl='cmd/client/.go-os'),
        )

    def test_a_build_go_list_cannot_read_fails_closed(self) -> None:
        for name, text, want in (
            (
                'go.mod',
                f'module {CLIENT}\n\nrequire (\n',
                (
                    '::error file=.go-os::client dependencies: cannot check the '
                    'windows/amd64 cgo=0 build: go list failed\n'
                ),
            ),
            (
                'lib.go',
                'package main\n\nimport _ "github.com/cplieger/missing"\n',
                (
                    '::error file=.go-os::client dependencies: cannot check the '
                    'windows/amd64 cgo=0 build: '
                ),
            ),
            (
                'lib.go',
                '//go:build race\n\npackage main\n\nimport _ "github.com/cplieger/missing"\n',
                (
                    '::error file=.go-os::client dependencies: cannot check the '
                    'windows/amd64 cgo=1 race build: '
                ),
            ),
        ):
            with self.subTest(name=name, text=text):
                self.setUp()
                self.write('.go-os', 'windows\n')
                self.write(name, text)
                proc = self.run_step()
                self.assert_fails(proc, want)
                self.assertNotIn('client dependencies: no windows build', proc.stdout)
                if name == 'lib.go':
                    # The annotation carries go list's own reason, not only stderr.
                    (line,) = [x for x in proc.stdout.splitlines() if x.startswith(want)]
                    self.assertIn(
                        'cannot find module providing package github.com/cplieger/missing', line
                    )

    def test_a_malformed_declaration_fails_without_echoing_it(self) -> None:
        for text in ('linux\n', 'darwin darwin\n', '::warning::injected\n', 'darwin\nwindows\n'):
            with self.subTest(text=text):
                self.setUp()
                self.write('.go-os', text)
                proc = self.run_step(module_dir='lib')
                self.assert_fails(proc, f'::error file=lib/.go-os::.go-os {FORMAT}')
                self.assertNotIn('injected', proc.stdout + proc.stderr)


class ClientDepsWiringTest(unittest.TestCase):
    def test_the_step_follows_vet(self) -> None:
        ids = [s.get('id') for s in steps()]
        self.assertEqual(ids.index('client-deps'), ids.index('vet') + 1)

    def test_the_inputs_reach_the_shell_through_env_only(self) -> None:
        s = step()
        self.assertEqual(
            s['env']['DEFAULT_BRANCH'], '${{ github.event.repository.default_branch }}'
        )
        self.assertEqual(s['env']['MODULE_DIR'], '${{ inputs.working-directory }}')
        self.assertNotIn('${{', s['run'])

    def test_check_results_reads_the_step(self) -> None:
        (check,) = [s for s in steps() if s.get('name') == 'Check results']
        self.assertIn('client-deps ${{ steps.client-deps.outcome }}', check['env']['STEP_OUTCOMES'])


if __name__ == '__main__':
    unittest.main()
