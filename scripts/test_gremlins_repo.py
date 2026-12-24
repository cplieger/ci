"""mutation-gremlins-repo.yaml measures the calling repository when no name is given.

Each case replays one of its jobs with scripts/workflow_replay.py: the setup job,
which keys the call and refuses a whole-repository call that passed no token, and
the plan job over a caller's own checkout, which prepares the measurement from
that checkout alone, with no clone and no fetch. The shard job's annotation of a
plan priced from probes alone runs as its own step body. The badge and aggregate
jobs, which spend the token the call passed, are replayed in
test_schedule_token_scope.py, and scripts/test-gremlins-scripts.py covers
gremlins-prepare.sh's own arms.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'mutation-gremlins-repo.yaml'

_spec = importlib.util.spec_from_file_location('workflow_replay', SCRIPTS / 'workflow_replay.py')
workflow_replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow_replay)


def job(name: str) -> dict:
    return yaml.safe_load(WORKFLOW.read_text())['jobs'][name]


class GremlinsRepo(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.tmp / 'cwd'
        self.cwd.mkdir()
        # The ci checkout of these jobs names no path, so the replay takes --cwd
        # for it: it holds the scripts and the central config they read.
        (self.cwd / 'scripts').symlink_to(SCRIPTS)
        (self.cwd / 'configs').symlink_to(ROOT / 'configs')

    def caller_checkout(self, files: dict[str, str]) -> str:
        """A caller's own checkout at cwd/source, with no remote to clone or fetch from."""
        source = self.cwd / 'source'
        source.mkdir()
        for rel, body in files.items():
            (source / rel).parent.mkdir(parents=True, exist_ok=True)
            (source / rel).write_text(body)
        git = ['git', '-C', str(source), '-c', 'user.name=t', '-c', 'user.email=t@t']
        subprocess.run(['git', 'init', '-q', str(source)], check=True)
        subprocess.run([*git, 'add', '--', *files], check=True)
        subprocess.run([*git, 'commit', '-qm', 'fixture'], check=True)
        return subprocess.run(
            [*git, 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True
        ).stdout.strip()

    def remotes(self) -> str:
        return subprocess.run(
            ['git', '-C', str(self.cwd / 'source'), 'remote'],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()

    def replay(
        self,
        name: str,
        *,
        inputs: dict | None = None,
        secrets: dict | None = None,
        needs: dict | None = None,
        skip: tuple[str, ...] = (),
        stop_before: str = '',
    ) -> tuple[int, dict]:
        context = {
            'github': {
                'repository': 'cplieger/x',
                'ref_name': 'main',
                'sha': 'f00d',
                'server_url': 'https://github.com',
                'run_id': '7',
            },
            'secrets': {'CI_SCHEDULE': 'tok', **(secrets or {})},
            'inputs': {'repository': '', 'module': '', 'runner': '', **(inputs or {})},
            'needs': needs or {},
            'matrix': {},
        }
        (self.tmp / 'ctx.json').write_text(json.dumps(context))
        argv = ['--workflow', str(WORKFLOW), '--job', name]
        argv += ['--context', str(self.tmp / 'ctx.json'), '--cwd', str(self.cwd)]
        argv += ['--out', str(self.tmp / 'out.json'), '--actions-root', str(ROOT)]
        for step in skip:
            argv += ['--skip', step]
        if stop_before:
            argv += ['--stop-before', stop_before]
        with (
            unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY': 'cplieger/x'}),
            redirect_stderr(io.StringIO()),
        ):
            rc = workflow_replay.main(argv)
        return rc, json.loads((self.tmp / 'out.json').read_text())

    def test_the_setup_job_keys_the_calling_repository_when_no_name_is_given(self):
        rc, result = self.replay('setup')
        self.assertEqual(rc, 0, result.get('failed'))
        # The name every later job reads, resolved once here, and the artifact
        # namespace built from it: a whole-repository call keys by the repo name.
        self.assertEqual(result['outputs']['repo'], 'x')
        self.assertEqual(result['outputs']['full'], 'cplieger/x')
        self.assertEqual(result['outputs']['key'], 'x')
        rc, result = self.replay('setup', inputs={'repository': 'cplieger/other', 'module': 'm'})
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(
            (result['outputs']['repo'], result['outputs']['full'], result['outputs']['key']),
            ('other', 'cplieger/other', 'other~m'),
        )

    def test_the_setup_job_refuses_a_repository_outside_the_caller_s_owner(self):
        for full in (
            'cplieger/../../github/docs',
            'cplieger/../x',
            'cplieger/a/b',
            'cplieger/..',
            'cplieger/.',
            'other',
            'escarcelle/other',
            'evil/other',
        ):
            with self.subTest(full):
                rc, result = self.replay('setup', inputs={'repository': full})
                self.assertEqual(rc, 1)
                self.assertIn('Key this repository and module', result['failed'])
                self.assertIn(
                    f'{full} is not <owner>/<name> under cplieger, the owner this ci serves',
                    result['failed'],
                )
                self.assertNotIn('full', result.get('outputs', {}))

    def test_a_whole_repository_call_with_no_token_is_refused_before_any_measurement(self):
        rc, result = self.replay('setup', secrets={'CI_SCHEDULE': ''})
        self.assertEqual(rc, 1)
        self.assertIn('Require the CI_SCHEDULE secret', result['failed'])
        self.assertIn('must pass CI_SCHEDULE', result['failed'])
        # Every other job needs this one, so the call ends here rather than after
        # the hours of measurement the badge and tracker jobs follow.
        self.assertNotIn('Key this repository and module', result['ran'])
        # A one-target call publishes neither the badge nor the tracker issue.
        rc, result = self.replay('setup', secrets={'CI_SCHEDULE': ''}, inputs={'module': 'm'})
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(result['outputs']['key'], 'x~m')

    def test_the_plan_job_prepares_the_callers_own_checkout_at_its_head(self):
        sha = self.caller_checkout(
            {
                'go.mod': 'module example.com/x\n\ngo 1.26\n',
                'x.go': 'package x\n\nfunc A() int { return 1 }\n',
                'x_test.go': 'package x\n\nimport "testing"\n\nfunc TestA(t *testing.T) {}\n',
            }
        )
        # The checkout a private repository can offer keeps no credential, so a
        # second git call has nothing to reach: there is no remote here either.
        self.assertEqual(self.remotes(), '')
        needs = {
            'setup': {
                'result': 'success',
                'outputs': {
                    'repo': 'x',
                    'full': 'cplieger/x',
                    'key': 'x',
                    'plan_timeout_minutes': '90',
                },
            }
        }
        rc, result = self.replay(
            'plan',
            needs=needs,
            skip=('Install PyYAML', 'Check out the calling repository as the source'),
            stop_before="Size each module's mutation work",
        )
        self.assertEqual(rc, 0, result.get('failed'))
        prepare = result['steps']['prepare']['outputs']
        # The plan job pins no commit, so the one measured is the one the
        # caller's checkout is on, and every attempt follows that commit.
        self.assertEqual(prepare['sha'], sha)
        self.assertEqual(prepare['modules'], '.')
        self.assertEqual(prepare['refused'], '[]')
        # One slot per module, keyed by its index, ready for the sizing runs.
        self.assertEqual((self.cwd / 'prep' / 'images.tsv').read_text(), '0\t1.26\n')
        self.assertTrue((self.cwd / 'prep' / 'config' / '0' / '.gremlins.yaml').is_file())
        self.assertTrue((self.cwd / 'prep' / 'blobs' / '0.json').is_file())

    def test_a_module_the_plan_found_no_mutant_in_is_left_out_of_the_run(self):
        self.caller_checkout(
            {
                'go.mod': 'module example.com/x\n\ngo 1.26\n',
                'x.go': 'package x\n\nfunc A() int { return 1 }\n',
                'tool/go.mod': 'module example.com/x/tool\n\ngo 1.26\n',
                'tool/main.go': 'package main\n\nfunc main() {}\n',
            }
        )
        out = self.tmp / 'output'
        proc = subprocess.run(
            ['bash', 'scripts/gremlins-prepare.sh', 'cplieger/x'],
            cwd=self.cwd,
            env={
                **os.environ,
                'GITHUB_REPOSITORY_OWNER': 'cplieger',
                'GITHUB_OUTPUT': str(out),
                'SOURCE_READY': '1',
                'LEAVE_OUT': ' tool',
            },
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        lines = out.read_text().splitlines()
        self.assertIn('modules=.', lines)
        self.assertIn('untested=tool', lines)
        # The outer module does not take it over either.
        self.assertIn('tool', (self.cwd / 'prep' / 'config' / '0' / '.gremlins.yaml').read_text())

    def no_history_warning(self, *, history: bool) -> str:
        """The shard job's annotation step, run with and without the fetch's file."""
        body = next(
            s['run']
            for s in job('shard')['steps']
            if s['name'] == 'Say that no cost history was read'
        )
        work = self.tmp / ('with-history' if history else 'without-history')
        work.mkdir()
        if history:
            (work / 'history').mkdir()
            (work / 'history' / 'costs.json').write_text('{"modules": {}}')
        proc = subprocess.run(
            ['bash', '--noprofile', '--norc', '-eo', 'pipefail', '-c', body],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return proc.stdout

    def test_a_plan_priced_from_probes_alone_says_so_in_the_run(self):
        step = next(
            s for s in job('shard')['steps'] if s['name'] == 'Say that no cost history was read'
        )
        # mutation-history.sh exits 0 whenever it cannot read a history, so the
        # step keys on the file that fetch was to write and not on its outcome.
        self.assertNotIn('if', step)
        self.assertIn('::warning::no cost history was read', self.no_history_warning(history=False))
        self.assertEqual(self.no_history_warning(history=True), '')

    def test_the_checkout_that_stands_in_for_the_clone_leaves_no_credential(self):
        step = next(
            s
            for s in job('plan')['steps']
            if s['name'] == 'Check out the calling repository as the source'
        )
        self.assertEqual(step['if'], "${{ inputs.repository == '' }}")
        self.assertEqual(step['with']['path'], 'source')
        self.assertEqual(step['with']['persist-credentials'], False)
        # The run job takes the same checkout at the commit the plan job pinned.
        attempt = next(
            s
            for s in job('run')['steps']
            if s['name'] == 'Check out the calling repository as the source'
        )
        self.assertEqual(attempt['with']['ref'], '${{ matrix.sha }}')
        self.assertEqual(attempt['with']['persist-credentials'], False)


if __name__ == '__main__':
    unittest.main()
