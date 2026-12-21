"""go-ci.yaml's "Client dependencies" step: a client requires no module of the repository's owner.

A module whose .go-os names Windows or macOS is a client app. The step body is
read from the workflow and run with a real `go` and git over scratch modules,
so what is tested is what ships.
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
CLEAN = 'client dependencies: the client requires no module of github.com/cplieger/'
FIRST_PARTY = 'a module of github.com/cplieger/, but .go-os makes this module a client'
FORMAT = 'must hold one line of comma-separated GOOS names'
REQUIRES = """\
    module example.com/client

    go 1.24

    require (
    \tgithub.com/cplieger/go/errcode v1.2.0
    \tgithub.com/stretchr/testify v1.9.0
    \tgithub.com/cplieger-labs/x v0.1.0
    \tgithub.com/cplieger/toolbelt/v3 v3.16.0 // indirect
    )
    """


def steps() -> list[dict]:
    return yaml.safe_load(WORKFLOW.read_text())['jobs']['validate']['steps']


def step() -> dict:
    (found,) = [s for s in steps() if s.get('id') == 'client-deps']
    return found


@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'needs a go toolchain on PATH')
class ClientDepsStepTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.mod = self.tmp / 'mod'
        self.mod.mkdir()
        self.write('go.mod', 'module example.com/client\n\ngo 1.24\n')
        self.write('main.go', 'package main\n\nfunc main() {}\n')
        self.marker = self.tmp / 'failures'

    def write(self, rel: str, text: str) -> None:
        path = self.mod / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text))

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
        self.assertFalse(self.marker.exists())

    def assert_fails(self, proc: subprocess.CompletedProcess[str], *messages: str) -> None:
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        for message in messages:
            self.assertIn(message, proc.stdout + proc.stderr)
        self.assertEqual(self.marker.read_text(), 'client-deps\n')

    def test_a_module_with_no_declaration_runs_on_linux_and_may_require_anything(self) -> None:
        self.write('go.mod', REQUIRES)
        self.assert_passes(self.run_step(), LINUX)

    def test_a_client_with_no_first_party_require_passes(self) -> None:
        self.write('.go-os', 'darwin,windows\n')
        self.write(
            'go.mod',
            'module example.com/client\n\ngo 1.24\n\nrequire github.com/stretchr/testify v1.9.0\n',
        )
        self.assert_passes(self.run_step(), CLEAN)

    def test_each_first_party_require_of_a_client_is_named(self) -> None:
        self.write('.go-os', 'windows\n')
        self.write('go.mod', REQUIRES)
        proc = self.run_step()
        self.assert_fails(
            proc,
            f'::error file=go.mod::go.mod requires github.com/cplieger/go/errcode v1.2.0, {FIRST_PARTY}',
            f'::error file=go.mod::go.mod requires github.com/cplieger/toolbelt/v3 v3.16.0 // indirect, {FIRST_PARTY}',
        )
        self.assertNotIn('testify', proc.stdout)
        self.assertNotIn('cplieger-labs', proc.stdout)

    def test_the_owner_is_the_repository_owner(self) -> None:
        self.write('.go-os', 'darwin\n')
        self.write(
            'go.mod',
            'module example.com/client\n\ngo 1.24\n\nrequire (\n\tgithub.com/cplieger/x v1.0.0\n'
            '\tgithub.com/escarcelle/y v1.0.0\n)\n',
        )
        proc = self.run_step(owner='escarcelle')
        self.assert_fails(
            proc,
            'go.mod requires github.com/escarcelle/y v1.0.0, a module of github.com/escarcelle/',
        )
        self.assertNotIn('cplieger/x', proc.stdout)

    def test_a_main_line_run_of_a_two_branch_repository_only_warns(self) -> None:
        for event, base, ref in (
            ('pull_request', 'main', 'refs/pull/7/merge'),
            ('push', '', 'refs/heads/main'),
        ):
            with self.subTest(event=event):
                self.setUp()
                self.write('.go-os', 'windows\n')
                self.write('go.mod', REQUIRES)
                proc = self.run_step(event=event, base=base, ref=ref)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn(
                    '::warning file=go.mod::go.mod requires github.com/cplieger/go/errcode',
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
            ('dev', 'workflow_dispatch', '', 'refs/heads/main'),
            ('dev', 'schedule', '', 'refs/heads/dev'),
            ('', '', '', ''),
        ):
            with self.subTest(default=default, event=event, ref=ref):
                self.setUp()
                self.write('.go-os', 'windows\n')
                self.write('go.mod', REQUIRES)
                self.assert_fails(
                    self.run_step(default=default, event=event, base=base, ref=ref),
                    '::error file=go.mod::go.mod requires github.com/cplieger/go/errcode',
                )

    def test_a_nested_module_is_named_by_its_repository_path(self) -> None:
        self.write('.go-os', 'windows\n')
        self.write('go.mod', REQUIRES)
        self.assert_fails(
            self.run_step(module_dir='cmd/client'),
            '::error file=cmd/client/go.mod::cmd/client/go.mod requires github.com/cplieger/go/errcode v1.2.0, '
            'a module of github.com/cplieger/, but cmd/client/.go-os makes this module a client',
        )

    def test_an_unreadable_go_mod_fails_closed(self) -> None:
        self.write('.go-os', 'windows\n')
        self.write('go.mod', 'module example.com/client\n\nrequire (\n')
        proc = self.run_step()
        self.assert_fails(
            proc,
            '::error file=go.mod::client dependencies: go mod edit -json could not read go.mod',
        )
        self.assertNotIn(CLEAN, proc.stdout)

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
