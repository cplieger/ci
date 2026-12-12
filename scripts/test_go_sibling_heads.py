"""The module reach scripts/go_sibling_heads.py computes, and what go-ci.yaml's leg builds
on every event: a module against the versions its go.mod names, where a sibling's change
the module has not pinned yet does not exist, unless its go.mod replaces the sibling by a
path."""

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
# The published alpha writes v1; its checked-out source writes v2, as a generator change does.
PUBLISHED_API = 'package alpha\n\nfunc Out() string { return "v1" }\n'
HEAD_API = 'package alpha\n\nfunc Out() string { return "v2" }\n'
BETA = f'package beta\n\nimport "{ALPHA}"\n\nfunc B() string {{ return alpha.Out() }}\n'
# beta's committed golden file, which it regenerates from alpha's output.
BETA_TEST = (
    'package beta\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
    'func TestB(t *testing.T) {\n\twant, _ := os.ReadFile("testdata/golden.txt")\n'
    '\tif B() != string(want) {\n\t\tt.Fatalf("golden %q, built %q", want, B())\n\t}\n}\n'
)


def reach(edges: str, mods: str, targets: str) -> dict[str, list[str]]:
    proc = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=edges,
        env={**os.environ, 'MOD_DIRS': mods, 'TARGET_MODS': targets},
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


class ReachMap(unittest.TestCase):
    def test_a_module_requiring_a_target_maps_to_it(self):
        self.assertEqual(reach('beta\talpha', 'alpha\nbeta', 'alpha'), {'beta': ['alpha']})

    def test_a_module_reaching_no_target_is_absent(self):
        self.assertEqual(reach('beta\talpha', 'alpha\nbeta', 'beta'), {})

    def test_a_target_reached_through_another_module_is_listed(self):
        self.assertEqual(
            reach('gamma\tbeta\nbeta\talpha', 'alpha\nbeta\ngamma', 'alpha'),
            {'beta': ['alpha'], 'gamma': ['alpha']},
        )

    def test_every_module_as_a_target_lists_each_module_s_siblings(self):
        # go-work's report: the siblings whose heads each module is built with.
        self.assertEqual(
            reach('gamma\tbeta\nbeta\talpha', 'alpha\nbeta\ngamma', 'alpha\nbeta\ngamma'),
            {'beta': ['alpha'], 'gamma': ['alpha', 'beta']},
        )

    def test_a_cycle_terminates_and_leaves_each_module_out_of_its_own_list(self):
        self.assertEqual(
            reach('beta\talpha\nalpha\tbeta', 'alpha\nbeta', 'alpha\nbeta'),
            {'alpha': ['beta'], 'beta': ['alpha']},
        )

    def test_a_target_no_module_requires_is_in_no_list(self):
        self.assertEqual(reach('beta\talpha', 'alpha\nbeta\ngamma', 'gamma'), {})

    def test_no_edges_or_no_targets_give_the_empty_map(self):
        self.assertEqual(reach('', 'alpha', 'alpha'), {})
        self.assertEqual(reach('beta\talpha', 'alpha\nbeta', ''), {})

    def test_a_list_is_sorted(self):
        self.assertEqual(
            reach('gamma\talpha\ngamma\tbeta', 'alpha\nbeta\ngamma', 'beta\nalpha'),
            {'gamma': ['alpha', 'beta']},
        )


# CI must run these, so a runner without Go fails them instead of skipping.
@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'go is not installed')
class LegBuild(unittest.TestCase):
    """go-ci.yaml's own step body, with its job's GOWORK=off, over a sibling whose head
    changed its output and a dependent that still pins the published version."""

    def setUp(self):
        self.assertTrue(shutil.which('go'), 'go is not on PATH')
        self.tmp = Path(tempfile.mkdtemp(prefix='sibling-heads-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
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
            'GOWORK': 'off',
        }

    def beta_leg(self, golden: str, gomod_extra: str = '') -> subprocess.CompletedProcess:
        repo = git_repo(
            self.tmp / 'repo',
            {
                'alpha/go.mod': ALPHA_GOMOD,
                'alpha/a.go': HEAD_API,
                'beta/go.mod': BETA_GOMOD + gomod_extra,
                'beta/b.go': BETA,
                'beta/b_test.go': BETA_TEST,
                'beta/testdata/golden.txt': golden,
            },
        )
        subprocess.run(
            ['go', 'mod', 'tidy'],
            cwd=repo / 'beta',
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        )
        body = workflow_step(GO_CI, 'Test (race)')['run'].replace(
            MARKER, str(self.tmp / 'ci_failures')
        )
        return subprocess.run(
            ['bash', '-e', '-c', body],
            cwd=repo / 'beta',
            env=self.env,
            capture_output=True,
            text=True,
            timeout=900,
        )

    def test_a_dependent_regenerated_for_its_sibling_s_head_fails_on_its_pin(self):
        # go#744's shape: the sibling's change and the dependent's regenerated golden
        # file in one pull request, the dependent still pinning the published sibling.
        proc = self.beta_leg('v2')
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('golden "v2", built "v1"', proc.stdout + proc.stderr)

    def test_a_sibling_only_change_leaves_the_dependent_s_leg_green(self):
        proc = self.beta_leg('v1')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('example.com/r/beta', proc.stdout)

    def test_a_path_replace_builds_the_sibling_s_head_on_its_pins(self):
        proc = self.beta_leg('v2', f'\nreplace {ALPHA} => ../alpha\n')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('example.com/r/beta', proc.stdout)


if __name__ == '__main__':
    unittest.main()
