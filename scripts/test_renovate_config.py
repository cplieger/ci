"""The meta ci.yaml's Renovate config check: which files detect counts as Renovate
configs, when the `renovate` job runs, its wiring into validate, and its two steps
run as the job runs them.

The cases that install and run the pinned Renovate run only when RENOVATE_TOOLS
names a directory the job's install step may fill, as self-tests.yaml's
renovate-config job sets it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_deadset_steps import (
    META,
    RENOVATE_PIN,
    ROOT,
    SELF_TESTS,
    Harness,
    load,
    run_detect,
    workflow_step,
    write_exec,
)
from test_meta_detect import git, pr_detect, pull_request

TOOLS = os.environ.get('RENOVATE_TOOLS', '')
SCHEMA = 'https://docs.renovatebot.com/renovate-schema.json'
INSTALL = 'Install Renovate'
VALIDATE = 'Validate Renovate configs (renovate-config-validator)'
CONFIG = '{ "extends": ["config:recommended"] }\n'
PRESET = json.dumps({'$schema': SCHEMA, 'description': ['a preset']}) + '\n'
README = {'README.md': 'x\n'}


def job() -> dict:
    return load(META)['jobs']['renovate']


def step(name: str) -> dict:
    return workflow_step(META, name, 'renovate')


def configs(out: dict[str, str]) -> list[str]:
    return json.loads(out['renovate_configs'])


class Detect(Harness):
    """With no diff in hand, as on a dispatch, every detected config is checked."""

    def test_each_route_detects_a_config(self):
        routes = {
            'the renovate name prefix': {'renovate.json': CONFIG},
            'the prefix in a subfolder': {'configs/renovate-two-branch.json': CONFIG},
            'the prefix on json5': {'.github/renovate.json5': '{ extends: [] }\n'},
            'the .renovaterc prefix': {'.renovaterc.json': CONFIG},
            'the .renovaterc prefix on json5': {'.renovaterc.json5': '{}\n'},
            "Renovate's top-level $schema": {'default.json': PRESET},
            'that $schema in a file that is not JSON': {
                'two-branch.json5': f"{{ $schema: '{SCHEMA}', extends: [] }}\n"
            },
            'that $schema in JSON with a syntax error': {
                'default.json': f'{{ "$schema": "{SCHEMA}", "extends": [ }}\n'
            },
        }
        for name, files in routes.items():
            with self.subTest(name):
                out = run_detect(self, {**README, **files})
                self.assertEqual(configs(out), list(files))
                self.assertEqual(out['run_renovate'], 'true')

    def test_a_json_file_on_no_route_is_not_a_config(self):
        cases = {
            'a package and a TypeScript config': {
                'package.json': '{"name": "x"}\n',
                'tsconfig.json': '{}\n',
            },
            'another $schema': {'x.json': '{"$schema": "https://json.schemastore.org/x.json"}\n'},
            "Renovate's $schema below the top level": {
                'x.json': json.dumps({'nested': {'$schema': SCHEMA}}) + '\n'
            },
            'the prefix on a file that is not JSON': {'renovate.yaml': 'x: 1\n'},
            'the prefix inside a pruned folder': {
                'testdata/renovate.json': '{',
                'node_modules/x/renovate.json': '{',
                'a/vendor/renovate.json': '{',
            },
        }
        for name, files in cases.items():
            with self.subTest(name):
                out = run_detect(self, {**README, **files})
                self.assertEqual(configs(out), [])
                self.assertEqual(out['run_renovate'], 'false')


TREE = {
    **README,
    'main.go': 'package main\n',
    'renovate.json': CONFIG,
    'presets/default.json': PRESET,
}


def push_detect(harness: Harness, repo: Path, before: str) -> dict[str, str]:
    body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
    body = body.replace('${{ github.event_name }}', 'push')
    body = body.replace('${{ github.event.before }}', before)
    body = body.replace('${{ github.sha }}', 'HEAD')
    body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
    run = harness.run_body(body, repo, {})
    harness.assertEqual(run.rc, 0, run.out)
    return run.outputs


class OnlyWhenChanged(Harness):
    """A pull request runs the job only when it changes a config, and the job then
    checks every config, the unchanged ones too."""

    def detect(self, changes: dict[str, str]) -> dict[str, str]:
        repo = self.tmp / f'pr-{len(list(self.tmp.glob("pr-*")))}'
        return pr_detect(self, repo, pull_request(repo, TREE, changes))

    def test_a_change_to_one_config_checks_every_config(self):
        for changed in ('renovate.json', 'presets/default.json'):
            with self.subTest(changed=changed):
                out = self.detect({changed: TREE[changed].replace('\n', ' \n')})
                self.assertEqual(out['run_renovate'], 'true')
                self.assertEqual(configs(out), ['presets/default.json', 'renovate.json'])

    def test_a_change_that_touches_no_config_installs_nothing(self):
        out = self.detect({'main.go': 'package main\n\nvar X = 1\n'})
        self.assertEqual(out['code_changed'], 'true')
        self.assertEqual(out['run_renovate'], 'false')

    def test_a_config_the_change_adds_counts_as_changed(self):
        out = self.detect({'.renovaterc.json': CONFIG})
        self.assertEqual(out['run_renovate'], 'true')
        self.assertIn('.renovaterc.json', configs(out))

    def test_a_config_whose_name_is_not_ascii_counts_as_changed(self):
        out = self.detect({'presets/renovate-é.json': CONFIG})
        self.assertEqual(out['run_renovate'], 'true')
        self.assertIn('presets/renovate-é.json', configs(out))


class EveryPush(Harness):
    """A push run checks every config, whatever the push changed: a newer push replaces
    a pending run, so the run left may stand for a push that changed a config."""

    def test_a_push_that_touches_no_config_checks_every_config(self):
        repo = self.tmp / 'push'
        changes = {'main.go': 'package main\n\nvar X = 1\n'}
        out = push_detect(self, repo, pull_request(repo, TREE, changes))
        self.assertEqual(out['run_renovate'], 'true')
        self.assertEqual(configs(out), ['presets/default.json', 'renovate.json'])

    def test_a_docs_only_push_checks_the_config_a_replaced_run_never_saw(self):
        # Push A changes code and a config, and push B, docs only, replaces A's pending run.
        repo = self.tmp / 'replaced'
        a_changes = {
            'main.go': 'package main\n\nvar X = 1\n',
            'renovate.json': CONFIG.replace('\n', ' \n'),
        }
        pull_request(repo, TREE, a_changes)
        a = git(repo, 'rev-parse', 'HEAD')
        (repo / 'README.md').write_text('y\n')
        git(repo, 'commit', '-qam', 'docs only')
        out = push_detect(self, repo, a)
        self.assertEqual(out['code_changed'], 'true')
        self.assertEqual(out['run_renovate'], 'true')
        self.assertEqual(configs(out), ['presets/default.json', 'renovate.json'])


class Wiring(unittest.TestCase):
    jobs = load(META)['jobs']

    def test_the_job_runs_on_detect_s_flag_over_detect_s_list(self):
        renovate = job()
        self.assertEqual(renovate['needs'], 'detect')
        self.assertEqual(renovate['if'], "${{ needs.detect.outputs.run_renovate == 'true' }}")
        outputs = self.jobs['detect']['outputs']
        self.assertEqual(outputs['run_renovate'], '${{ steps.detect.outputs.run_renovate }}')
        self.assertEqual(
            outputs['renovate_configs'], '${{ steps.detect.outputs.renovate_configs }}'
        )
        self.assertEqual(
            step(VALIDATE)['env']['CONFIGS'], '${{ needs.detect.outputs.renovate_configs }}'
        )
        self.assertNotIn('continue-on-error', step(VALIDATE))

    def test_validate_fails_on_a_failed_renovate_job(self):
        validate = self.jobs['validate']
        self.assertIn('renovate', validate['needs'])
        agg = next(s for s in validate['steps'] if s.get('name') == 'Aggregate CI dispatch results')
        self.assertEqual(agg['env']['RENOVATE'], '${{ needs.renovate.result }}')
        self.assertIn('"renovate=$RENOVATE"', agg['run'])

    def test_the_version_is_pinned_where_renovate_reads_it(self):
        pins = list(RENOVATE_PIN.finditer(step(INSTALL)['run']))
        self.assertEqual(len(pins), 1)
        self.assertEqual((pins[0]['datasource'], pins[0]['dep']), ('npm', 'renovate'))
        self.assertRegex(pins[0]['ver'], r'^\d+\.\d+\.\d+$')
        self.assertIn('"renovate@${VERSION}"', step(INSTALL)['run'])

    def test_self_tests_runs_the_tool_cases_on_the_job_s_node(self):
        probe = load(SELF_TESTS)['jobs']['renovate-config']
        run = '\n'.join(s.get('run', '') for s in probe['steps'])
        self.assertIn('RENOVATE_TOOLS=', run)
        self.assertIn('scripts.test_renovate_config', run)

        def node(steps: list[dict]) -> str:
            setup = [s for s in steps if s.get('uses', '').startswith('actions/setup-node@')]
            self.assertEqual(len(setup), 1)
            return setup[0]['with']['node-version']

        self.assertEqual(node(probe['steps']), node(job()['steps']))


VALIDATOR_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$STUB_LOG/validator"
if [ -n "${VALIDATOR_SAY:-}" ]; then printf '%s\\n' "$VALIDATOR_SAY"; fi
exit "${VALIDATOR_RC:-0}"
"""


class ValidateStep(Harness):
    """The validate step's own verdict, against a stub validator."""

    def run_validate(self, env: dict[str, str]):
        write_exec(self.bin / 'renovate-config-validator', VALIDATOR_STUB)
        files = ['renovate.json', 'presets/default.json']
        return self.run_body(step(VALIDATE)['run'], self.tmp, {'CONFIGS': json.dumps(files), **env})

    def test_it_passes_each_config_to_the_strict_repository_validator(self):
        run = self.run_validate({})
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            run.logged('validator').splitlines(),
            ['--strict', '--no-global', 'renovate.json', 'presets/default.json'],
        )

    def test_a_validator_failure_fails_the_step(self):
        run = self.run_validate({'VALIDATOR_RC': '1', 'VALIDATOR_SAY': 'ERROR: bad'})
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('ERROR: bad', run.out)

    def test_a_validator_that_fell_back_from_re2_fails_the_step(self):
        say = ' WARN: RE2 not usable, falling back to RegExp: regex validation may be inaccurate'
        run = self.run_validate({'VALIDATOR_SAY': say})
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::re2 did not load', run.out)


# Each broken config, and a line of the validator's report that names its fault.
BROKEN = {
    'an unknown option': ('{ "notAnOption": true }\n', 'Invalid configuration option: notAnOption'),
    'invalid JSON': ('{ "extends": [\n', 'File could not be parsed'),
    'an option --strict flags for migration': (
        '{ "baseBranches": ["main"] }\n',
        'Config migration necessary',
    ),
    'an option only a global config may set': (
        '{ "allowedCommands": ["^true$"] }\n',
        'is a global option reserved only for',
    ),
    'a regex only re2 refuses': (
        json.dumps({'packageRules': [{'matchPackageNames': ['/(?<=a)b/'], 'enabled': False}]}),
        'Invalid regExp for packageRules[0].matchPackageNames',
    ),
}


@unittest.skipUnless(TOOLS, 'RENOVATE_TOOLS is not set')
class Validator(unittest.TestCase):
    """The job's install and validate steps with the pinned Renovate: each broken
    config fails, beside a valid one too, and this repository's own config passes."""

    @classmethod
    def setUpClass(cls):
        tools = Path(TOOLS)
        tools.mkdir(parents=True, exist_ok=True)
        github_path = tools / 'github_path'
        proc = subprocess.run(
            ['bash', '-e', '-c', step(INSTALL)['run']],
            env={**os.environ, 'RUNNER_TEMP': str(tools), 'GITHUB_PATH': str(github_path)},
            capture_output=True,
            text=True,
            timeout=600,
        )
        if proc.returncode != 0:
            raise AssertionError(proc.stdout + proc.stderr)
        cls.path = os.pathsep.join([*github_path.read_text().split(), os.environ['PATH']])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='renovate-config-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def validate(self, files: list[str], cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            ['bash', '-e', '-c', step(VALIDATE)['run']],
            cwd=cwd,
            env={
                **os.environ,
                'PATH': self.path,
                'RUNNER_TEMP': str(self.tmp),
                'CONFIGS': json.dumps(files),
            },
            capture_output=True,
            text=True,
            timeout=300,
        )

    def test_each_broken_config_fails_alone_and_beside_a_valid_one(self):
        (self.tmp / 'valid.json').write_text(PRESET)
        proc = self.validate(['valid.json'], self.tmp)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        for name, (text, fault) in BROKEN.items():
            with self.subTest(name):
                (self.tmp / 'broken.json').write_text(text)
                for files in (['broken.json'], ['valid.json', 'broken.json']):
                    proc = self.validate(files, self.tmp)
                    self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                    self.assertIn(fault, proc.stdout)

    def test_this_repository_s_config_passes(self):
        proc = self.validate(['configs/renovate-two-branch.json'], ROOT)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('Config validated successfully', proc.stdout)
        self.assertNotIn('RE2 not usable', proc.stdout)


if __name__ == '__main__':
    unittest.main()
