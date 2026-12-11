"""The workspace map scripts/go_sibling_heads.py computes, and what go-ci.yaml's leg does
with it: a module the pull request leaves alone whose required sibling it changes builds
against that sibling's checked-out source, and a module with no workspace builds against
the version its go.mod names, where the sibling's new API does not exist, unless its go.mod
replaces the sibling by a path."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from test_deadset_steps import GO_CI, MARKER, ROOT, git_repo, workflow_step

SCRIPT = ROOT / 'scripts' / 'go_sibling_heads.py'
ALPHA = 'example.com/r/alpha'
PUBLISHED = 'v1.0.0'
ALPHA_GOMOD = f'module {ALPHA}\n\ngo 1.22\n'
BETA_GOMOD = f'module example.com/r/beta\n\ngo 1.22\n\nrequire {ALPHA} {PUBLISHED}\n'
# The published alpha carries Hi; only its checked-out source carries Hello.
PUBLISHED_API = 'package alpha\n\nfunc Hi() string { return "hi" }\n'
HEAD_API = f'{PUBLISHED_API}\nfunc Hello() string {{ return "hello" }}\n'
BETA = f'package beta\n\nimport "{ALPHA}"\n\nfunc B() string {{ return alpha.Hello() }}\n'
BETA_TEST = (
    'package beta\n\nimport "testing"\n\n'
    'func TestB(t *testing.T) {\n\tif B() != "hello" {\n\t\tt.Fatal(B())\n\t}\n}\n'
)


def heads(edges: str, mods: str, changed: str) -> dict[str, str]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=edges,
        env={**os.environ, 'MOD_DIRS': mods, 'CHANGED_MODS': changed},
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(proc.stdout)


def publish(proxy: Path, path: str, version: str, files: dict[str, str]) -> None:
    """files as `path@version` in a module proxy GOPROXY can read as a file:// URL."""
    at = proxy / path / '@v'
    at.mkdir(parents=True)
    (at / 'list').write_text(f'{version}\n')
    (at / f'{version}.info').write_text(
        json.dumps({'Version': version, 'Time': '2024-01-01T00:00:00Z'})
    )
    (at / f'{version}.mod').write_text(files['go.mod'])
    with zipfile.ZipFile(at / f'{version}.zip', 'w') as zf:
        for name, text in files.items():
            zf.writestr(f'{path}@{version}/{name}', text)


class WorkspaceMap(unittest.TestCase):
    def test_an_unchanged_module_requiring_a_changed_sibling_builds_the_pair(self):
        self.assertEqual(heads('beta\talpha', 'alpha\nbeta', 'alpha'), {'beta': 'beta alpha'})

    def test_a_changed_module_builds_on_its_pins_though_its_sibling_changed_too(self):
        self.assertEqual(heads('beta\talpha', 'alpha\nbeta', 'alpha\nbeta'), {})

    def test_a_module_whose_siblings_the_pull_request_leaves_alone_is_absent(self):
        self.assertEqual(heads('beta\talpha', 'alpha\nbeta', 'beta'), {})

    def test_a_changed_sibling_reached_through_another_module_is_in_the_workspace(self):
        self.assertEqual(
            heads('gamma\tbeta\nbeta\talpha', 'alpha\nbeta\ngamma', 'alpha'),
            {'beta': 'beta alpha', 'gamma': 'gamma alpha'},
        )
        self.assertEqual(
            heads('gamma\tbeta\nbeta\talpha', 'alpha\nbeta\ngamma', 'alpha\ngamma'),
            {'beta': 'beta alpha'},
        )

    def test_a_cycle_terminates_and_leaves_each_module_out_of_its_own_workspace(self):
        self.assertEqual(
            heads('beta\talpha\nalpha\tbeta', 'alpha\nbeta', 'alpha'), {'beta': 'beta alpha'}
        )

    def test_a_changed_module_no_module_requires_is_in_no_workspace(self):
        self.assertEqual(heads('beta\talpha', 'alpha\nbeta\ngamma', 'gamma'), {})

    def test_a_module_changed_alone_with_no_in_repo_require_gets_no_workspace(self):
        self.assertEqual(heads('', 'alpha', 'alpha'), {})

    def test_a_pull_request_that_changes_no_module_gives_the_empty_map(self):
        self.assertEqual(heads('beta\talpha', 'alpha\nbeta', ''), {})

    def test_a_workspace_names_the_module_first_then_its_changed_siblings_sorted(self):
        self.assertEqual(
            heads('gamma\talpha\ngamma\tbeta', 'alpha\nbeta\ngamma', 'beta\nalpha'),
            {'gamma': 'gamma alpha beta'},
        )


# CI must run these, so a runner without Go fails them instead of skipping.
@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'go is not installed')
class LegBuild(unittest.TestCase):
    """go-ci.yaml's own step bodies over two modules whose dependent calls an API the
    sibling's published version does not have."""

    def setUp(self):
        self.assertTrue(shutil.which('go'), 'go is not on PATH')
        self.tmp = Path(tempfile.mkdtemp(prefix='sibling-heads-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = git_repo(
            self.tmp / 'repo',
            {
                'alpha/go.mod': ALPHA_GOMOD,
                'alpha/a.go': HEAD_API,
                'beta/go.mod': BETA_GOMOD,
                'beta/b.go': BETA,
                'beta/b_test.go': BETA_TEST,
            },
        )
        publish(
            self.tmp / 'proxy', ALPHA, PUBLISHED, {'go.mod': ALPHA_GOMOD, 'a.go': PUBLISHED_API}
        )
        self.env = {k: v for k, v in os.environ.items() if k not in ('GOWORK', 'GOFLAGS')}
        self.env |= {
            'GOPROXY': (self.tmp / 'proxy').as_uri(),
            'GOMODCACHE': str(self.tmp / 'modcache'),
            'GOSUMDB': 'off',
            'GOTOOLCHAIN': 'local',
            'GIT_CONFIG_GLOBAL': '/dev/null',
        }
        subprocess.run(
            ['go', 'mod', 'tidy'],
            cwd=self.repo / 'beta',
            env={**self.env, 'GOWORK': 'off'},
            check=True,
            capture_output=True,
            text=True,
        )

    def step(self, name: str, cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
        body = workflow_step(GO_CI, name)['run'].replace(MARKER, str(self.tmp / 'ci_failures'))
        return subprocess.run(
            ['bash', '-e', '-c', body],
            cwd=cwd,
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=900,
        )

    def test_the_committed_pin_does_not_carry_the_sibling_s_new_api(self):
        proc = self.step('Test (race)', self.repo / 'beta', {'GOWORK': 'off'})
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('undefined: alpha.Hello', proc.stdout + proc.stderr)

    def test_the_sibling_workspace_builds_the_same_module_against_that_api(self):
        build = self.step(
            'Build the sibling workspace',
            self.repo,
            {
                'WORKSPACE_DIRS': 'beta alpha',
                'CI_TOOLS': str(ROOT / 'scripts'),
                'GOTOOLCHAIN': 'auto',
                'GITHUB_ENV': str(self.tmp / 'github_env'),
            },
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertIn('GOTOOLCHAIN=auto', (self.tmp / 'github_env').read_text())
        self.assertTrue((self.repo / 'go.work').exists())
        proc = self.step(
            'Test (race)', self.repo / 'beta', {'GOWORK': 'auto', 'GOTOOLCHAIN': 'auto'}
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('example.com/r/beta', proc.stdout)

    def test_a_path_replace_builds_the_sibling_s_head_on_its_pins(self):
        gomod = self.repo / 'beta' / 'go.mod'
        gomod.write_text(f'{gomod.read_text()}\nreplace {ALPHA} => ../alpha\n')
        proc = self.step('Test (race)', self.repo / 'beta', {'GOWORK': 'off'})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('example.com/r/beta', proc.stdout)

    def test_a_committed_go_work_does_not_stop_the_workspace_being_written(self):
        (self.repo / 'go.work').write_text('go 1.22\n\nuse ./alpha\n')
        build = self.step(
            'Build the sibling workspace',
            self.repo,
            {
                'WORKSPACE_DIRS': 'beta alpha',
                'CI_TOOLS': str(ROOT / 'scripts'),
                'GOTOOLCHAIN': 'auto',
                'GITHUB_ENV': str(self.tmp / 'github_env'),
            },
        )
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)
        self.assertIn('./beta', (self.repo / 'go.work').read_text())


if __name__ == '__main__':
    unittest.main()
