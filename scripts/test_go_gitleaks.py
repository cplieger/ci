"""The `install-gitleaks` input puts the gitleaks CLI on a Go module's PATH.

A module whose tests run gitleaks skips them without one on PATH, so a caller
asks for the binary and the job downloads the one gitleaks version this
repository pins, the version its own working-tree secret scan runs. A caller
that does not ask renders the step's condition false, so the job downloads
nothing and spends no time on it.

scripts/test_root_free_installs.py runs the step's body: the binary lands in
the job's temp bin on $GITHUB_PATH.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import workflow_replay
import yaml
from test_root_free_installs import GITLEAKS_PIN

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / '.github' / 'workflows'
ACTIONS = ROOT / 'actions'
INPUT = 'install-gitleaks'
FORWARD = '${{ inputs.install-gitleaks }}'
GO_CALLEE = './.github/workflows/go-ci.yaml'
STEP = 'Install gitleaks'
# A gitleaks release download, pinned or not, so one added without the pair
# fails rather than escaping the one-version scan.
DOWNLOAD = re.compile(r'gitleaks/gitleaks/releases/download/')
# The org Renovate config's gitleaks-action manager rewrites this name with a
# bare-version extract, which would fight a v-prefixed pin of the CLI.
ACTION_PIN = re.compile(r'^\s*GITLEAKS_VERSION[=:]', re.MULTILINE)


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def declared(doc: dict) -> dict:
    # PyYAML reads the bare `on` key as True.
    return (doc[True]['workflow_call'] or {}).get('inputs') or {}


class Declaration(unittest.TestCase):
    def test_each_workflow_declares_it_false_by_default(self):
        for name in ('ci.yaml', 'go-ci.yaml'):
            with self.subTest(workflow=name):
                spec = declared(load(name)).get(INPUT)
                self.assertIsNotNone(spec, f'{name} declares no {INPUT} input')
                self.assertEqual((spec.get('type'), spec.get('default')), ('boolean', False))

    def test_the_synced_caller_sets_it_from_the_repository_variable(self):
        job = yaml.safe_load((ROOT / '.github' / 'workflow-templates' / 'ci.yml').read_text())
        self.assertEqual(
            job['jobs']['ci']['with'].get(INPUT), "${{ vars.CI_INSTALL_GITLEAKS == 'true' }}"
        )

    def test_ci_forwards_it_to_every_job_that_calls_the_go_workflow(self):
        jobs = {k: j for k, j in load('ci.yaml')['jobs'].items() if j.get('uses') == GO_CALLEE}
        self.assertEqual(set(jobs), {'go', 'go-nested'})
        for key, job in jobs.items():
            with self.subTest(job=key):
                self.assertEqual((job.get('with') or {}).get(INPUT), FORWARD)


class InstallStep(unittest.TestCase):
    def setUp(self):
        self.steps = load('go-ci.yaml')['jobs']['validate']['steps']
        named = [s for s in self.steps if s.get('name') == STEP]
        self.assertEqual(len(named), 1, f'go-ci.yaml holds {len(named)} {STEP!r} steps')
        self.step = named[0]

    def test_it_is_the_only_gitleaks_step_and_runs_before_the_tests(self):
        names = [s.get('name') for s in self.steps]
        ids = [s.get('id') for s in self.steps]
        self.assertLess(names.index(STEP), ids.index('test-race'))
        self.assertEqual(
            [
                s.get('name')
                for s in self.steps
                if 'gitleaks' in (s.get('run') or '') and s.get('name') != STEP
            ],
            [],
        )

    def test_the_condition_is_true_only_for_a_caller_that_asks(self):
        self.assertEqual(self.step['if'], FORWARD)
        for value in (False, True):
            with self.subTest(**{INPUT: value}):
                scope = workflow_replay.Scope({'inputs': {INPUT: value}}, {}, [])
                self.assertIs(scope.condition(self.step['if']), value)

    def test_it_is_a_hard_step_so_a_failed_download_fails_the_job(self):
        self.assertNotIn('continue-on-error', self.step)

    def test_it_downloads_the_one_gitleaks_version_this_repository_pins(self):
        pins = {}
        for path in sorted([*WORKFLOWS.glob('*.y*ml'), *ACTIONS.rglob('action.y*ml')]):
            text = path.read_text()
            found = GITLEAKS_PIN.findall(text)
            downloads = len(DOWNLOAD.findall(text))
            if not found and not downloads:
                continue
            rel = str(path.relative_to(ROOT))
            with self.subTest(file=rel):
                self.assertEqual(len(found), downloads, 'every gitleaks download pins its digest')
                self.assertNotRegex(text, ACTION_PIN, 'a CLI pin is spelled LEAKS_VERSION')
            pins[rel] = set(found)
        self.assertEqual(
            set().union(*pins.values()),
            set(GITLEAKS_PIN.findall(self.step['run'])),
            f'gitleaks pins differ: {pins}',
        )
        # The working-tree secret scan's pin is the one reused here.
        self.assertIn('.github/workflows/ci.yaml', pins)


if __name__ == '__main__':
    unittest.main()
