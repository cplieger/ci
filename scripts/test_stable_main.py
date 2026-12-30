"""On main beside a dev branch CI runs only the checks whose failure a user would meet.
Every linter and check of form is dev's."""

from __future__ import annotations

import unittest

import workflow_replay as wr
import yaml
from test_deadset_steps import META, WORKFLOWS, Harness, run_detect, workflow_step
from test_meta_detect import pr_detect, pull_request

# One repository with every surface the meta workflow has a job for.
FILES = {
    'README.md': 'x\n',
    'go.mod': 'module x\n',
    'main.go': 'package main\n\n// copy-of: x\n',
    'sub/go.mod': 'module x/sub\n',
    'sub/m.go': 'package sub\n',
    'jsr.json': '{}',
    'package.json': '{}',
    'package-lock.json': '{}',
    'mod.ts': '',
    'static-src/package.json': '{}',
    'static-src/package-lock.json': '{}',
    'Dockerfile': 'FROM scratch\n',
    'run.sh': '#!/bin/sh\n',
    'x.py': '',
    'alerts/promql.yaml': 'groups: []\n',
    'renovate.json': '{}',
    'tests/perf/plan.json': '{}',
}
BUILD_AND_TEST = {
    'detect',
    'repo',
    'go',
    'go-nested',
    'ts',
    'web',
    'shell',
    'docker',
    'docker-arm64',
}
GITHUB = {
    'event_name': 'pull_request',
    'repository': 'cplieger/x',
    'repository_owner': 'cplieger',
    'event': {
        'repository': {'name': 'x', 'default_branch': 'dev', 'private': False, 'fork': False}
    },
    'base_ref': 'main',
    'ref_name': '7/merge',
}


def jobs_run(outputs: dict[str, str], github: dict | None = None) -> set[str]:
    workflow = yaml.safe_load(META.read_text())
    contexts = {
        'needs': {'detect': {'result': 'success', 'outputs': outputs}},
        'github': github or GITHUB,
    }
    names = set(workflow['jobs']) - {'validate'}
    return {n for n in names if wr.job_condition(workflow, n, contexts, [])}


def steps_run(steps: list[dict], contexts: dict) -> set[str]:
    """The named steps whose condition holds, each file a condition looks for present."""
    out = set()
    for step in steps:
        scope = wr.Scope(contexts, {}, [])
        functions = scope.functions
        scope.functions = lambda functions=functions: {**functions(), 'hashFiles': lambda *_: 'x'}
        if step.get('name') and scope.condition(step.get('if')):
            out.add(step['name'])
    return out


class StableMain(Harness):
    def detect(self, stable: str) -> dict[str, str]:
        return run_detect(self, FILES, 'pull_request', stable)

    def test_only_what_a_user_would_meet_and_the_intake_run(self):
        self.assertEqual(jobs_run(self.detect('true')), BUILD_AND_TEST | {'pr-policy'})

    def test_alert_rules_and_dashboards_are_read_only_where_a_repair_edits_them(self):
        files = {**FILES, 'grafana-dashboard.json': '{}', 'docs/monitoring.md': 'x\n'}
        for n, (path, stable, want) in enumerate(
            (
                ('go.mod', 'true', ('false', 'false')),
                ('alerts/promql.yaml', 'true', ('true', 'false')),
                ('docs/monitoring.md', 'true', ('true', 'false')),
                ('grafana-dashboard.json', 'true', ('false', 'true')),
                ('grafana-dashboard-errors.json', 'true', ('false', 'true')),
                ('testdata/grafana-dashboard.json', 'true', ('false', 'false')),
                ('go.mod', 'false', ('true', 'true')),
            )
        ):
            with self.subTest(path=path, stable=stable):
                repo = self.tmp / f'edits-{n}'
                opened = pull_request(repo, files, {path: 'changed\n'})
                out = pr_detect(self, repo, opened, {'STABLE': stable})
                self.assertEqual((out['run_alerts'], out['run_dashboards']), want)

    def test_a_repository_of_scripts_keeps_its_shell_tests(self):
        files = {'README.md': 'x\n', 'run.sh': '#!/bin/sh\n', 'tests/shell/run.sh': '#!/bin/sh\n'}
        ran = {s: jobs_run(run_detect(self, files, 'pull_request', s)) for s in ('true', 'false')}
        self.assertEqual({j for j in ran['true'] if j in ('shell', 'scripts')}, {'shell'})
        self.assertEqual({j for j in ran['false'] if j in ('shell', 'scripts')}, {'scripts'})

    def test_dev_runs_every_job(self):
        more = {'deadset', 'python', 'alerts', 'copy-of', 'perf', 'renovate', 'markdown'}
        self.assertEqual(
            jobs_run(self.detect('false')), BUILD_AND_TEST | {'pr-policy', 'synced-paths'} | more
        )

    def test_go_cycle_runs_on_dev_only(self):
        event = {'repository': {**GITHUB['event']['repository'], 'name': 'go'}}
        for stable in ('true', 'false'):
            with self.subTest(stable=stable):
                ran = jobs_run(self.detect(stable), {**GITHUB, 'event': event})
                self.assertEqual('go-cycle' in ran, stable == 'false')

    def test_a_stable_main_is_main_beside_a_dev_branch(self):
        expr = workflow_step(META, 'Detect repo surfaces', 'detect')['env']['STABLE']
        for default, base, ref, want in (
            ('dev', 'main', '7/merge', 'true'),
            ('dev', '', 'main', 'true'),
            ('dev', 'dev', '7/merge', 'false'),
            ('dev', '', 'dev', 'false'),
            ('main', 'main', '7/merge', 'false'),
            ('main', '', 'main', 'false'),
        ):
            with self.subTest(default=default, base=base, ref=ref):
                github = {
                    'event': {'repository': {'default_branch': default}},
                    'base_ref': base,
                    'ref_name': ref,
                }
                self.assertEqual(wr.Scope({'github': github}, {}, []).render(expr), want)

    def test_repo_runs_the_secret_scan_and_the_dashboard_check(self):
        steps = yaml.safe_load(META.read_text())['jobs']['repo']['steps']
        outputs = {'stable': 'true', 'pr_base': 'x', 'run_dashboards': 'true'}
        needs = {'detect': {'outputs': outputs}}
        contexts = {
            'needs': needs,
            'github': GITHUB,
            'steps': {'dashboards': {'outputs': {'files': 'grafana-dashboard.json'}}},
        }
        self.assertEqual(
            steps_run(steps, contexts),
            {
                'Check out the ci source',
                'Move the ci source out of the workspace',
                'Scan for secrets (gitleaks)',
                'List the dashboards',
                'Dashboard check',
                'Check results',
            },
        )

    def test_the_language_jobs_get_no_lint(self):
        jobs = yaml.safe_load(META.read_text())['jobs']
        for name in ('go', 'go-nested', 'go-os', 'ts', 'web', 'ts-nested', 'shell'):
            for stable, want in (('true', 'false'), ('false', 'true')):
                with self.subTest(job=name, stable=stable):
                    scope = wr.Scope({'needs': {'detect': {'outputs': {'stable': stable}}}}, {}, [])
                    self.assertEqual(scope.render(jobs[name]['with']['lint']), want)


# Per called workflow, its checks of form; what is not named here runs on every branch.
FORM = {
    'go-ci.yaml': {
        'Install golangci-lint',
        'Vet',
        'Client dependencies',
        'Envx keys',
        'Lint (golangci-lint)',
    },
    'go-os-ci.yaml': {'Install golangci-lint', 'Lint (golangci-lint)'},
    'ts-ci.yaml': {
        'Lint (eslint)',
        'Import cycles and undeclared dependencies (knip)',
        'Format (prettier)',
        'Version parity (package.json == jsr.json)',
        'Lint web (CSS/HTML)',
    },
    'shell-ci.yaml': {
        'Install shfmt',
        'Install shellcheck',
        'Lint shell scripts',
        'Lint image-smoke config',
        'Format check image-smoke config (shfmt)',
        'Format check shell scripts (shfmt)',
        'Validate Dockerfile',
    },
}


class NoLint(unittest.TestCase):
    def test_lint_false_drops_the_checks_of_form_and_nothing_else(self):
        for name, form in FORM.items():
            with self.subTest(workflow=name):
                jobs = yaml.safe_load((WORKFLOWS / name).read_text())['jobs']
                steps = jobs['first-run' if name == 'go-os-ci.yaml' else 'validate']['steps']

                def ran(lint: bool, steps=steps) -> set[str]:
                    inputs = {'lint': lint, 'web-lint': True, 'dockerfile': './Dockerfile'}
                    inputs |= {'working-directory': '.', 'install-gitleaks': True}
                    contexts = {
                        'inputs': inputs,
                        'github': GITHUB,
                        'matrix': {'shard': 1},
                        'runner': {'environment': 'github-hosted'},
                        'env': {'CPLIEGER_BROWSERS': 'chromium'},
                        'needs': {'package': {'outputs': {'sse-fixture': ''}}},
                        'steps': {
                            'dependency-review-attempt': {'outcome': 'success'},
                            'debs': {'outputs': {}},
                            'browsers': {'outputs': {'key': ''}},
                        },
                    }
                    return steps_run(steps, contexts)

                self.assertEqual(ran(lint=True) - ran(lint=False), form)

    def test_a_direct_caller_gets_every_check(self):
        for name in FORM:
            with self.subTest(workflow=name):
                # YAML 1.1 reads the key `on` as true; go-os-ci.yaml's anchors rule out workflow_yaml.
                call = yaml.safe_load((WORKFLOWS / name).read_text())[True]['workflow_call']
                self.assertTrue(call['inputs']['lint']['default'])


if __name__ == '__main__':
    unittest.main()
