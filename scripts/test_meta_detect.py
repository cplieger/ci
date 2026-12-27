"""The meta ci.yaml's detect routing for nested modules: which TS halves get
ts-ci, when the modules are tested together under a generated go.work, how the
jobs they feed are wired into validate, and which dead-code targets a root-less
repository gets."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import workflow_replay as wr
import yaml
from test_deadset_steps import GO_CI, META, ROOT, Harness, git_repo, run_detect, workflow_step

GO_OS_CI = GO_CI.with_name('go-os-ci.yaml')
GO_FILE = 'package m\n'
SENTINEL = 'module web-ignore\n'
HALF = {'package.json': '{}', 'package-lock.json': '{}', 'jsr.json': '{}', 'mod.ts': ''}


def module(d: str, path: str, extra: str = '') -> dict[str, str]:
    return {f'{d}/go.mod': f'module {path}\n\ngo 1.26\n{extra}', f'{d}/m.go': GO_FILE}


def half(d: str) -> dict[str, str]:
    return {f'{d}/web/go.mod': SENTINEL, **{f'{d}/web/{k}': v for k, v in HALF.items()}}


ROOTLESS = {
    'README.md': 'x\n',
    **module('alpha', 'example.com/r/alpha'),
    **half('alpha'),
    **module('beta', 'example.com/r/beta'),
    **module('gamma', 'example.com/r/gamma'),
    **half('gamma'),
}


def workflow() -> dict:
    return yaml.safe_load(META.read_text())


def job_runs(name: str, outputs: dict[str, str]) -> bool:
    contexts = {'needs': {'detect': {'result': 'success', 'outputs': outputs}}}
    return wr.job_condition(workflow(), name, contexts, [])


class TsNested(Harness):
    def test_every_module_half_is_listed_and_none_is_a_go_module(self):
        out = run_detect(self, ROOTLESS)
        self.assertEqual(json.loads(out['ts_nested_dirs']), ['alpha/web', 'gamma/web'])
        self.assertEqual(out['run_ts_nested'], 'true')
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta', 'gamma'])
        self.assertEqual(out['run_web'], 'false')
        self.assertTrue(job_runs('ts-nested', out))

    def test_a_root_web_package_stays_the_web_job(self):
        files = {
            'go.mod': 'module example.com/r\n',
            'main.go': 'package main\n',
            'web/go.mod': SENTINEL,
            **{f'web/{k}': v for k, v in HALF.items()},
        }
        out = run_detect(self, files)
        self.assertEqual(out['ts_nested_dirs'], '[]')
        self.assertEqual(out['run_ts_nested'], 'false')
        self.assertEqual((out['run_web'], out['web_dir']), ('true', 'web'))
        self.assertFalse(job_runs('ts-nested', out))

    def test_a_web_package_beside_no_go_module_is_not_a_half(self):
        files = {
            'go.mod': 'module example.com/r\n',
            'main.go': 'package main\n',
            **{f'tools/web/{k}': v for k, v in HALF.items()},
            'docs/go.mod': 'module example.com/r/docs\n',
            **{f'docs/web/{k}': v for k, v in HALF.items()},
        }
        out = run_detect(self, files)
        self.assertEqual(out['ts_nested_dirs'], '[]')

    def test_a_half_runs_ts_ci_at_its_own_directory_as_a_library(self):
        job = workflow()['jobs']['ts-nested']
        self.assertEqual(job['uses'], './.github/workflows/ts-ci.yaml')
        self.assertEqual(job['needs'], 'detect')
        self.assertEqual(
            job['strategy']['matrix']['dir'], '${{ fromJSON(needs.detect.outputs.ts_nested_dirs) }}'
        )
        self.assertFalse(job['strategy']['fail-fast'])
        self.assertEqual(
            job['with'],
            {
                'working-directory': '${{ matrix.dir }}',
                'runner': '${{ inputs.runner }}',
                'lint': "${{ needs.detect.outputs.stable != 'true' }}",
            },
        )

    def test_validate_fails_on_a_failed_half(self):
        validate = workflow()['jobs']['validate']
        self.assertIn('ts-nested', validate['needs'])
        step = next(
            s for s in validate['steps'] if s.get('name') == 'Aggregate CI dispatch results'
        )
        self.assertEqual(step['env']['TS_NESTED'], '${{ needs.ts-nested.result }}')
        self.assertIn('"ts-nested=$TS_NESTED"', step['run'])


ALPHA = 'example.com/r/alpha'
REQUIRES_ALPHA = f'\nrequire {ALPHA} v1.9.9\n'


class GoWorkDetect(Harness):
    def test_a_sibling_required_by_version_tests_every_module_together(self):
        files = {**ROOTLESS, **module('beta', 'example.com/r/beta', REQUIRES_ALPHA)}
        out = run_detect(self, files, 'push')
        self.assertEqual(out['run_go_work'], 'true')
        self.assertEqual(json.loads(out['go_work_dirs']), ['alpha', 'beta', 'gamma'])
        self.assertTrue(job_runs('go-work', out))

    def test_only_a_push_selects_the_workspace_job(self):
        files = {**ROOTLESS, **module('beta', 'example.com/r/beta', REQUIRES_ALPHA)}
        for event in ('pull_request', 'workflow_dispatch', 'merge_group', ''):
            with self.subTest(event=event):
                out = run_detect(self, files, event)
                self.assertEqual(
                    (out['run_go_work'], out['go_work_dirs'], out['go_work_heads']),
                    ('false', '[]', '{}'),
                )
                self.assertFalse(job_runs('go-work', out))

    def test_a_require_block_and_a_root_module_count(self):
        block = '\nrequire (\n\t"example.com/x/other" v1.0.0 // indirect\n\texample.com/r/sub v0.1.0\n)\n'
        files = {
            'go.mod': f'module example.com/r\n\ngo 1.26\n{block}',
            'main.go': 'package main\n',
            **module('sub', 'example.com/r/sub'),
        }
        out = run_detect(self, files, 'push')
        self.assertEqual(out['run_go_work'], 'true')
        self.assertEqual(json.loads(out['go_work_dirs']), ['.', 'sub'])

    def test_no_sibling_require_or_a_replaced_one_runs_no_workspace_job(self):
        replaced = 'require example.com/r/sub v0.0.0\n\nreplace example.com/r/sub => ./sub\n'
        cases = {
            'no sibling require': ROOTLESS,
            'a replaced sibling': {
                'go.mod': f'module example.com/r\n\ngo 1.26\n\n{replaced}',
                'main.go': 'package main\n',
                **module('sub', 'example.com/r/sub'),
            },
            'a replace block': {
                **ROOTLESS,
                **module(
                    'beta',
                    'example.com/r/beta',
                    f'{REQUIRES_ALPHA}\nreplace (\n\t{ALPHA} => ../alpha\n)\n',
                ),
            },
            'a require of a module outside the repo': {
                **ROOTLESS,
                **module('beta', 'example.com/r/beta', '\nrequire example.com/x/alpha v1.0.0\n'),
            },
            'a sentinel go.mod requiring a sibling': {
                **ROOTLESS,
                'alpha/web/go.mod': f'module web-ignore\n{REQUIRES_ALPHA}',
            },
        }
        for name, files in cases.items():
            with self.subTest(case=name):
                out = run_detect(self, files, 'push')
                self.assertEqual(out['run_go_work'], 'false')
                self.assertEqual(out['go_work_dirs'], '[]')
                self.assertFalse(job_runs('go-work', out))


class GoOsDetect(Harness):
    def test_a_declared_module_gets_its_legs_and_an_undeclared_one_none(self):
        declared = run_detect(self, {**module('.', 'example.com/r'), '.go-os': 'windows,darwin\n'})
        self.assertEqual(declared['run_go_os'], 'true')
        self.assertEqual(
            json.loads(declared['go_os_matrix']),
            [
                {'dir': '.', 'runner': 'macos-latest', 'goos': 'darwin,windows'},
                {'dir': '.', 'runner': 'windows-latest', 'goos': 'darwin,windows'},
            ],
        )
        self.assertTrue(job_runs('go-os', declared))
        undeclared = run_detect(self, module('.', 'example.com/r'))
        self.assertEqual(undeclared['run_go_os'], 'false')
        self.assertEqual(undeclared['go_os_matrix'], '[]')
        self.assertFalse(job_runs('go-os', undeclared))


def module_tree(alpha_out: str, golden: str = 'v1') -> dict[str, str]:
    """alpha at its head writing alpha_out, and beta, pinning an untagged alpha, whose
    committed golden file holds what it last built."""
    alpha = f'module {ALPHA}\n\ngo 1.22\n'
    beta = f'module example.com/r/beta\n\ngo 1.22\n{REQUIRES_ALPHA}'
    call = (
        'package beta\n\nimport "example.com/r/alpha"\n\nfunc B() string { return alpha.Out() }\n'
    )
    test = (
        'package beta\n\nimport (\n\t"os"\n\t"testing"\n)\n\n'
        'func TestB(t *testing.T) {\n\twant, _ := os.ReadFile("testdata/golden.txt")\n'
        '\tif B() != string(want) {\n\t\tt.Fatal(B())\n\t}\n}\n'
    )
    return {
        'alpha/go.mod': alpha,
        'alpha/a.go': f'package alpha\n\nfunc Out() string {{ return "{alpha_out}" }}\n',
        'beta/go.mod': beta,
        'beta/b.go': call,
        'beta/b_test.go': test,
        'beta/testdata/golden.txt': golden,
    }


GIT_ENV = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}


def git(repo: Path, *args: str) -> str:
    argv = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com', *args]
    return subprocess.run(
        argv, cwd=repo, check=True, env=GIT_ENV, capture_output=True, text=True
    ).stdout.strip()


def pr_detect(
    harness: Harness, repo: Path, opened: str, env: dict[str, str] | None = None
) -> dict[str, str]:
    """The detect body on a pull request checkout of repo, whose event base SHA is opened."""
    body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
    body = body.replace('${{ github.event_name }}', 'pull_request')
    body = body.replace('${{ github.event.pull_request.base.sha }}', opened)
    body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
    run = harness.run_body(body, repo, env or {})
    harness.assertEqual(run.rc, 0, run.out)
    return run.outputs


def pull_request(
    repo: Path, files: dict[str, str], changes: dict[str, str], removed: tuple[str, ...] = ()
) -> str:
    """A merge-ref checkout of repo whose head removes those paths and writes those
    files; the event base SHA."""
    git_repo(repo, files)
    git(repo, 'checkout', '-qb', 'dev')
    git(repo, 'commit', '-qm', 'the modules as the base has them')
    opened = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'checkout', '-qb', 'topic')
    for name in removed:
        git(repo, 'rm', '-rq', name)
    for name, text in changes.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git(repo, 'add', '-A')
    git(repo, 'commit', '-qm', 'the pull request changes them')
    git(repo, 'checkout', '-q', '--detach', 'dev')
    git(repo, 'merge', '-q', '--no-ff', '-m', 'merge ref', 'topic')
    return opened


CANARY_FILES = {
    'README.md': 'x\n',
    '.github/workflows/ci.yaml': 'a\n',
    '.github/workflows/go-os-ci.yaml': 'run: bash "$CI_TOOLS/install-tool.sh"\n',
    '.github/workflows/deadset-ci.yaml': 'run: bash "$CI_TOOLS/go-modules.sh"\n',
    'scripts/install-tool.sh': 'a\n',
    'scripts/go-modules.sh': 'a\n',
    'scripts/tool.sh': 'a\n',
}


class Canaries(Harness):
    """When a pull request of cplieger/ci tries its workflows over other repositories."""

    def test_a_pull_request_runs_only_the_trials_its_files_can_break(self):
        for path, deadset, go_os in (
            ('.github/workflows/ci.yaml', 'true', 'true'),
            ('.github/workflows/go-os-ci.yaml', 'false', 'true'),
            ('.github/workflows/deadset-ci.yaml', 'true', 'false'),
            ('scripts/install-tool.sh', 'false', 'true'),
            ('scripts/go-modules.sh', 'true', 'false'),
            ('scripts/tool.sh', 'false', 'false'),
            ('README.md', 'false', 'false'),
        ):
            with self.subTest(path=path):
                repo = self.tmp / path.replace('/', '-')
                out = pr_detect(self, repo, pull_request(repo, CANARY_FILES, {path: 'changed\n'}))
                # The changed workflow no longer names its scripts, so only its own path counts.
                self.assertEqual(
                    (out['run_deadset_canary'], out['run_go_os_canary']), (deadset, go_os)
                )

    def test_a_push_runs_both(self):
        out = run_detect(self, CANARY_FILES)
        self.assertEqual((out['run_deadset_canary'], out['run_go_os_canary']), ('true', 'true'))

    def test_each_job_waits_for_its_own_answer(self):
        jobs = workflow()['jobs']
        for job, output in (
            ('deadset-canary', 'run_deadset_canary'),
            ('go-os-canary', 'run_go_os_canary'),
        ):
            with self.subTest(job=job):
                self.assertEqual(
                    jobs[job]['if'],
                    "${{ github.repository == 'cplieger/ci' "
                    f"&& needs.detect.outputs.{output} == 'true' }}}}",
                )
                self.assertEqual(
                    jobs['detect']['outputs'][output], f'${{{{ steps.detect.outputs.{output} }}}}'
                )


class PullRequestBase(Harness):
    """A pull request's diff starts at its merge ref's first parent, not at the
    event's base SHA, which GitHub leaves at the base branch's tip when the
    pull request opened."""

    def setUp(self):
        super().setUp()
        repo = git_repo(
            self.tmp / 'pr',
            {**module('alpha', 'example.com/r/alpha'), **module('beta', 'example.com/r/beta')},
        )
        self.repo = repo
        git(repo, 'checkout', '-qb', 'dev')
        git(repo, 'commit', '-qm', 'opened on')
        self.opened = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'checkout', '-qb', 'topic')
        (repo / 'alpha' / 'm.go').write_text('package m\n\nvar A = 1\n')
        git(repo, 'commit', '-qam', 'the pull request changes alpha')
        git(repo, 'checkout', '-q', 'dev')
        (repo / 'beta' / 'm.go').write_text('package m\n\nvar B = 1\n')
        git(repo, 'commit', '-qam', 'dev changes beta after the pull request opened')
        self.built_on = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'checkout', '-q', '--detach')
        git(repo, 'merge', '-q', '--no-ff', '-m', 'merge ref', 'topic')
        self.merge_ref = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'update-ref', 'refs/remotes/origin/dev', self.built_on)

    def detect(self, env: dict[str, str]) -> dict[str, str]:
        return pr_detect(self, self.repo, self.opened, env)

    def test_a_base_that_moved_after_the_pull_request_opened_adds_no_module(self):
        out = self.detect({'GITHUB_BASE_REF': 'dev'})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha'])
        self.assertEqual(out['pr_base'], self.built_on)

    def test_the_merge_ref_alone_names_the_base(self):
        git(self.repo, 'update-ref', '-d', 'refs/remotes/origin/dev')
        out = self.detect({})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha'])
        self.assertEqual(out['pr_base'], self.built_on)

    def test_a_base_that_took_in_head_commits_still_diffs_the_whole_head(self):
        # A stacked pull request merged into the base first: the base now holds
        # the head's commit, and a merge-base with it would drop alpha.
        git(
            self.repo, 'update-ref', 'refs/remotes/origin/dev', git(self.repo, 'rev-parse', 'topic')
        )
        out = self.detect({'GITHUB_BASE_REF': 'dev'})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha'])
        self.assertEqual(out['pr_base'], self.built_on)

    def test_a_base_that_moved_after_the_merge_ref_was_built_changes_nothing(self):
        git(self.repo, 'checkout', '-q', 'dev')
        (self.repo / 'beta' / 'm.go').write_text('package m\n\nvar B = 2\n')
        git(self.repo, 'commit', '-qam', 'dev moves again')
        git(self.repo, 'update-ref', 'refs/remotes/origin/dev', 'HEAD')
        git(self.repo, 'checkout', '-q', self.merge_ref)
        out = self.detect({'GITHUB_BASE_REF': 'dev'})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha'])
        self.assertEqual(out['pr_base'], self.built_on)

    def test_a_checkout_that_is_no_merge_falls_back_to_the_event_base(self):
        git(self.repo, 'checkout', '-q', 'topic')
        # A second head commit, so HEAD^1 is not the event base: a check that
        # took any first parent would diff from it.
        (self.repo / 'alpha' / 'n.go').write_text('package m\n')
        git(self.repo, 'add', '-A')
        git(self.repo, 'commit', '-qm', 'a second head commit')
        out = self.detect({'GITHUB_BASE_REF': 'dev'})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha'])
        self.assertEqual(out['pr_base'], self.opened)

    def test_the_main_intake_reads_pr_base(self):
        jobs = workflow()['jobs']
        self.assertEqual(
            jobs['detect']['outputs']['pr_base'], '${{ steps.detect.outputs.pr_base }}'
        )
        self.assertEqual(jobs['pr-policy']['needs'], 'detect')
        intake = next(s for s in jobs['pr-policy']['steps'] if s.get('id') == 'intake')
        self.assertEqual(intake['with']['base-sha'], '${{ needs.detect.outputs.pr_base }}')


EDIT = 'package m\n\nvar Edited = 1\n'
USES_LIB = '\nrequire example.com/r/lib v0.1.0\nreplace example.com/r/lib => ../lib\n'
PAIR = {**module('alpha', ALPHA), **module('beta', 'example.com/r/beta', REQUIRES_ALPHA)}
CHAIN = {**PAIR, **module('gamma', 'example.com/r/gamma', '\nrequire example.com/r/beta v1.9.9\n')}


class ModuleGraphDetect(Harness):
    """Every Go leg builds on the module's own pins on every event, and go-work's report
    names the siblings whose heads it builds each module with."""

    def detect(
        self, files: dict[str, str], changes: dict[str, str], removed: tuple[str, ...] = ()
    ) -> dict[str, str]:
        repo = self.tmp / f'graph-{len(list(self.tmp.glob("graph-*")))}'
        return pr_detect(self, repo, pull_request(repo, files, changes, removed))

    def test_a_pull_request_analyzes_the_changed_module_and_those_that_reach_it(self):
        files = {**PAIR, **module('delta', 'example.com/r/delta')}
        out = self.detect(files, {'alpha/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])
        self.assertEqual(json.loads(out['deadset_targets']), ['.', 'alpha', 'beta'])

    def push(self, files: dict[str, str], changes: dict[str, str]) -> dict[str, str]:
        """The detect outputs of the push that merges the same change."""
        repo = self.tmp / f'graph-{len(list(self.tmp.glob("graph-*")))}'
        run = self.run_detect_event(repo, 'push', pull_request(repo, files, changes))
        self.assertEqual(run.rc, 0, run.out)
        return run.outputs

    def test_a_moved_file_counts_for_the_module_it_left_and_the_one_it_entered(self):
        files = {**module('alpha', 'example.com/r/alpha'), 'alpha/x.go': 'package m\n\nvar X = 1\n'}
        files |= {**module('beta', 'example.com/r/beta'), **module('delta', 'example.com/r/delta')}
        out = self.detect(files, {'beta/x.go': files['alpha/x.go']}, removed=('alpha/x.go',))
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])

    def test_a_docs_only_push_validates_the_modules_a_replaced_run_never_saw(self):
        # Push A changes alpha, and push B, docs only, replaces A's pending run.
        files = {'README.md': 'x\n', **PAIR, **module('delta', 'example.com/r/delta')}
        repo = self.tmp / 'replaced'
        pull_request(repo, files, {'alpha/m.go': EDIT})
        a = git(repo, 'rev-parse', 'HEAD')
        (repo / 'README.md').write_text('y\n')
        git(repo, 'commit', '-qam', 'docs only')
        run = self.run_detect_event(repo, 'push', a)
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(run.outputs['code_changed'], 'true')
        self.assertEqual(json.loads(run.outputs['go_nested_dirs']), ['alpha', 'beta', 'delta'])
        self.assertEqual(
            json.loads(run.outputs['deadset_targets']), ['.', 'alpha', 'beta', 'delta']
        )

    def test_a_go744_shaped_change_runs_both_legs_on_its_pull_request_and_the_report_on_its_push(
        self,
    ):
        # A sibling's change and the dependent's regenerated golden file in one pull request.
        change = {'alpha/m.go': EDIT, 'beta/testdata/golden.json': '{}\n'}
        out = self.detect(PAIR, change)
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])
        out = self.push(PAIR, change)
        self.assertEqual(out['run_go_work'], 'true')
        self.assertEqual(json.loads(out['go_work_heads']), {'beta': ['alpha']})

    def test_a_pull_request_runs_no_workspace_job(self):
        out = self.detect(PAIR, {'alpha/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])
        self.assertEqual(
            (out['run_go_work'], out['go_work_dirs'], out['go_work_heads']), ('false', '[]', '{}')
        )
        self.assertFalse(job_runs('go-work', out))
        self.assertTrue(job_runs('go-work', self.push(PAIR, {'alpha/m.go': EDIT})))

    def test_a_sibling_only_change_keeps_its_dependent_s_leg(self):
        out = self.detect(PAIR, {'alpha/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])

    def test_the_report_lists_a_sibling_reached_through_another_module(self):
        out = self.detect(CHAIN, {'gamma/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['gamma'])
        self.assertEqual(
            json.loads(self.push(CHAIN, {'gamma/m.go': EDIT})['go_work_heads']),
            {'beta': ['alpha'], 'gamma': ['alpha', 'beta']},
        )

    def test_a_changed_module_set_keeps_every_module(self):
        # lib/sub's files leave lib, which user builds from by its replace, so an
        # edge read at the head misses user: the set of modules moved.
        sub = 'module example.com/r/lib/sub\n'
        lib = {
            **module('lib', 'example.com/r/lib'),
            'lib/sub/s.go': GO_FILE,
            **module('user', 'example.com/r/user', USES_LIB),
            **module('other', 'example.com/r/other'),
        }
        both = ['lib', 'lib/sub', 'other', 'user']
        cases = (
            ('a go.mod added under a module', lib, {'lib/sub/go.mod': sub}, (), both),
            (
                'a go.mod given its first Go file',
                {**{k: v for k, v in lib.items() if k != 'lib/sub/s.go'}, 'lib/sub/go.mod': sub},
                {'lib/sub/s.go': GO_FILE},
                (),
                both,
            ),
            (
                'a go.mod removed under a module',
                {**lib, 'lib/sub/go.mod': sub},
                {},
                ('lib/sub/go.mod',),
                ['lib', 'other', 'user'],
            ),
            (
                'the last Go file of a module removed',
                {**lib, 'lib/sub/go.mod': sub},
                {},
                ('lib/sub/s.go',),
                ['lib', 'other', 'user'],
            ),
            (
                'a go.mod folder swapped for a file',
                {**lib, 'lib/sub/go.mod/notes.txt': 'x\n'},
                {'lib/sub/go.mod': sub},
                ('lib/sub/go.mod',),
                both,
            ),
            (
                'a module moved, as many modules as before',
                {**lib, 'lib/sub/go.mod': sub},
                {'lib/sub2/go.mod': 'module example.com/r/lib/sub2\n', 'lib/sub2/s.go': GO_FILE},
                ('lib/sub',),
                ['lib', 'lib/sub2', 'other', 'user'],
            ),
        )
        for label, files, changes, removed, kept in cases:
            with self.subTest(label):
                out = self.detect(files, changes, removed)
                self.assertEqual(json.loads(out['go_nested_dirs']), kept)
        out = self.detect(lib, {'other/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['other'], 'an unchanged set scopes')
        # A go.mod with no Go file below it moves no module folder: its path counts for lib.
        out = self.detect({**lib, 'lib/web/app.js': 'x\n'}, {'lib/web/go.mod': SENTINEL})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['lib', 'user'])

    def test_a_module_the_base_gained_after_the_pull_request_opened_moves_no_set(self):
        repo = git_repo(self.tmp / 'gained', PAIR)
        git(repo, 'checkout', '-qb', 'dev')
        git(repo, 'commit', '-qm', 'opened on')
        opened = git(repo, 'rev-parse', 'HEAD')
        git(repo, 'checkout', '-qb', 'topic')
        (repo / 'alpha' / 'm.go').write_text(EDIT)
        git(repo, 'commit', '-qam', 'the pull request changes alpha')
        git(repo, 'checkout', '-q', 'dev')
        for name, text in module('gamma', 'example.com/r/gamma').items():
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text(text)
        git(repo, 'add', '-A')
        git(repo, 'commit', '-qm', 'dev gains gamma after the pull request opened')
        git(repo, 'checkout', '-q', '--detach')
        git(repo, 'merge', '-q', '--no-ff', '-m', 'merge ref', 'topic')
        out = pr_detect(self, repo, opened)
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])

    def test_names_git_quotes_read_the_same_at_the_base_and_the_head(self):
        files = {
            'lib/go.mod': 'module example.com/r/lib\n',
            'lib/café.go': GO_FILE,
            **module('other', 'example.com/r/other'),
            'testdata/café/go.mod': 'module fixture\n',
            'testdata/café/f.go': GO_FILE,
        }
        out = self.detect(files, {'other/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['other'])

    def test_a_module_dir_outside_the_name_rule_fails_detect(self):
        body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
        body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
        for d in ('a b', 'a\\b', 'café'):
            with self.subTest(d=d):
                files = {**module(d, 'example.com/r/x'), **module('other', 'example.com/r/other')}
                repo = git_repo(self.tmp / f'name-{len(list(self.tmp.glob("name-*")))}', files)
                run = self.run_body(body, repo, {})
                self.assertNotEqual(run.rc, 0, run.out)
                self.assertIn('contains characters outside [A-Za-z0-9._/-]', run.out)

    def run_detect_event(self, repo: Path, event: str, base: str) -> object:
        body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
        body = body.replace('${{ github.event_name }}', event)
        body = body.replace('${{ github.event.pull_request.base.sha }}', base)
        body = body.replace('${{ github.event.before }}', base)
        body = body.replace('${{ github.sha }}', 'HEAD')
        return self.run_body(re.sub(r'\$\{\{[^}]*\}\}', '', body), repo, {})

    def test_a_module_whose_tests_read_another_s_files_runs_when_they_change(self):
        # reader's tests read lib's fixture by path; nothing in reader's go.mod says so.
        files = {**module('lib', 'example.com/r/lib'), **module('reader', 'example.com/r/reader')}
        change = {'lib/testdata/table.json': '{}\n'}
        self.assertEqual(json.loads(self.detect(files, change)['go_nested_dirs']), ['lib'])
        declared = {**files, 'reader/.go-test-reads': 'lib\n', 'reader/.go-os': 'windows\n'}
        out = self.detect(declared, change)
        self.assertEqual(json.loads(out['go_nested_dirs']), ['lib', 'reader'])
        self.assertEqual([r['dir'] for r in json.loads(out['go_os_matrix'])], ['reader'])
        pushed = self.push(declared, change)
        self.assertEqual(
            (pushed['run_go_work'], pushed['go_work_dirs'], pushed['go_work_heads']),
            ('false', '[]', '{}'),
        )
        out = self.detect(declared, {'reader/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['reader'])

    def test_a_reader_feeds_no_go_work_head(self):
        files = {
            **PAIR,
            **module('reader', 'example.com/r/reader'),
            'reader/.go-test-reads': 'alpha\n',
        }
        out = self.detect(files, {'alpha/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta', 'reader'])
        out = self.push(files, {'alpha/m.go': EDIT})
        self.assertEqual(json.loads(out['go_work_heads']), {'beta': ['alpha']})

    def test_a_declaration_alone_is_a_change_to_its_module(self):
        files = {**module('lib', 'example.com/r/lib'), **module('reader', 'example.com/r/reader')}
        out = self.detect(files, {'reader/.go-test-reads': 'lib\n'})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['reader'])

    def test_a_generator_module_reading_its_parent_runs_with_it(self):
        files = {
            **module('lib', 'example.com/r/lib'),
            **module('lib/gen', 'example.com/r/lib/gen'),
            'lib/gen/.go-test-reads': 'lib\n',
        }
        out = self.detect(files, {'lib/rules_gen.go': EDIT})
        self.assertEqual(sorted(json.loads(out['go_nested_dirs'])), ['lib', 'lib/gen'])

    READS_REFUSALS = (
        'reader/.go-test-reads names a dir that is not another module of this repository',
        (
            'reader/.go-test-reads must hold one line of comma-separated module dirs, each named'
            ' once, such as httpclient or httpclient,secretscan'
        ),
    )

    def test_a_declaration_that_names_no_other_module_fails_detect(self):
        files = {**module('lib', 'example.com/r/lib'), **module('reader', 'example.com/r/reader')}
        for text in ('nope\n', 'reader\n', 'lib,lib\n'):
            with self.subTest(text=text):
                repo = self.tmp / f'bad-{len(list(self.tmp.glob("bad-*")))}'
                opened = pull_request(
                    repo, {**files, 'reader/.go-test-reads': text}, {'lib/m.go': EDIT}
                )
                run = self.run_detect_event(repo, 'pull_request', opened)
                self.assertNotEqual(run.rc, 0, run.out)
                [line] = [
                    x
                    for x in run.out.splitlines()
                    if x.startswith('::error file=reader/.go-test-reads::')
                ]
                self.assertIn(
                    line.split('::', 2)[2],
                    self.READS_REFUSALS,
                    'a fixed sentence, the file not echoed',
                )

    def test_a_provider_the_pull_request_deletes_fails_its_reader_s_declaration(self):
        files = {
            **module('lib', 'example.com/r/lib'),
            **module('reader', 'example.com/r/reader'),
            'reader/.go-test-reads': 'lib\n',
        }
        repo = self.tmp / 'deleted'
        opened = pull_request(repo, files, {'reader/m.go': EDIT}, ('lib/go.mod', 'lib/m.go'))
        run = self.run_detect_event(repo, 'pull_request', opened)
        self.assertNotEqual(run.rc, 0, run.out)
        self.assertIn(
            '::error file=reader/.go-test-reads::reader/.go-test-reads names a dir that is not'
            ' another module of this repository',
            run.out,
        )

    def test_a_bad_declaration_fails_a_push_too(self):
        files = {**module('lib', 'example.com/r/lib'), **module('reader', 'example.com/r/reader')}
        repo = self.tmp / 'push-bad'
        before = pull_request(repo, files, {'reader/.go-test-reads': 'nope\n'})
        run = self.run_detect_event(repo, 'push', before)
        self.assertNotEqual(run.rc, 0, run.out)
        self.assertIn('::error file=reader/.go-test-reads::', run.out)

    def test_a_replaced_sibling_runs_no_report(self):
        replace = f'{REQUIRES_ALPHA}\nreplace {ALPHA} => ../alpha\n'
        files = {**module('alpha', ALPHA), **module('beta', 'example.com/r/beta', replace)}
        out = self.detect(files, {'alpha/m.go': EDIT})
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])
        out = self.push(files, {'alpha/m.go': EDIT})
        self.assertEqual((out['run_go_work'], out['go_work_heads']), ('false', '{}'))

    def test_a_push_reports_the_siblings_each_module_builds_with(self):
        repo = self.tmp / 'push'
        before = pull_request(repo, PAIR, {'alpha/m.go': EDIT, 'beta/m.go': EDIT})
        body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
        body = body.replace('${{ github.event_name }}', 'push')
        body = body.replace('${{ github.event.before }}', before)
        body = body.replace('${{ github.sha }}', 'HEAD')
        body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
        run = self.run_body(body, repo, {})
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(json.loads(run.outputs['go_work_heads']), {'beta': ['alpha']})
        self.assertEqual(json.loads(run.outputs['go_nested_dirs']), ['alpha', 'beta'])

    def test_no_go_leg_builds_under_a_workspace(self):
        jobs = workflow()['jobs']
        self.assertEqual(
            jobs['detect']['outputs']['go_work_heads'], '${{ steps.detect.outputs.go_work_heads }}'
        )
        for name in ('go', 'go-nested', 'go-os', 'go-os-canary'):
            with self.subTest(job=name):
                self.assertNotIn('workspace-dirs', jobs[name]['with'])
        python = next(
            s
            for s in jobs['detect']['steps']
            if s.get('name') == 'Setup Python for the module graph walk'
        )
        self.assertEqual(python['if'], "${{ steps.go.outputs.found == 'true' }}")

    def test_each_go_os_leg_passes_its_row_s_declared_oses(self):
        jobs = workflow()['jobs']
        for name in ('go-os', 'go-os-canary'):
            with self.subTest(job=name):
                self.assertEqual(jobs[name]['with']['goos'], '${{ matrix.goos }}')


# CI must run these, so a runner without Go fails them instead of skipping.
@unittest.skipUnless(shutil.which('go') or os.environ.get('CI'), 'go is not installed')
class GoWorkStep(Harness):
    def setUp(self):
        self.assertTrue(shutil.which('go'), 'go is not on PATH')
        super().setUp()

    def run_go_work(
        self,
        files: dict[str, str],
        heads: str = '{"beta":["alpha"]}',
        dirs: str = '["alpha","beta"]',
    ) -> tuple[subprocess.CompletedProcess, str]:
        repo = git_repo(self.tmp / f'work-{len(list(self.tmp.glob("work-*")))}', files)
        step = workflow_step(META, 'Build and test every module under one go.work', 'go-work')
        summary = self.tmp / f'summary-{repo.name}'
        env = {k: v for k, v in os.environ.items() if k not in ('GOWORK', 'GOFLAGS')}
        env |= {
            'DIRS': dirs,
            'HEADS': heads,
            'GOTOOLCHAIN': 'local',
            'GOPROXY': 'off',
            'GIT_CONFIG_GLOBAL': '/dev/null',
            'CI_TOOLS': str(ROOT / 'scripts'),
            'GITHUB_STEP_SUMMARY': str(summary),
        }
        proc = subprocess.run(
            ['bash', '-e', '-c', step['run']],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            timeout=600,
        )
        return proc, summary.read_text() if summary.exists() else ''

    def test_an_unrelated_module_change_leaves_the_report_green(self):
        files = {**module_tree('v1'), **module('gamma', 'example.com/r/gamma', '')}
        files['gamma/m.go'] = EDIT
        proc, summary = self.run_go_work(files, dirs='["alpha","beta","gamma"]')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn('::warning::', proc.stdout)
        self.assertEqual(
            summary,
            "## go-work\n\nEvery module builds and passes its tests against its siblings' heads.\n",
        )

    def test_a_sibling_only_change_reports_the_dependent_without_failing(self):
        proc, summary = self.run_go_work(module_tree('v2'))
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        line = (
            'beta does not build or pass its tests against the heads of alpha, '
            'so its next pin bump of them needs this work'
        )
        self.assertIn(f'::warning::{line}\n', proc.stdout)
        self.assertNotIn('::warning::alpha ', proc.stdout)
        self.assertNotIn('::error::', proc.stdout)
        self.assertEqual(summary, f'## go-work\n\n- {line}\n')

    def test_a_failing_module_with_no_sibling_it_requires_names_the_workspace(self):
        proc, _ = self.run_go_work(module_tree('v2'), heads='{}')
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn(
            '::warning::beta does not build or pass its tests under the go.work of every module\n',
            proc.stdout,
        )

    def test_a_committed_go_work_does_not_stop_the_workspace_being_written(self):
        files = {**module_tree('v1'), 'go.work': 'go 1.22\n\nuse ./alpha\n'}
        proc, _ = self.run_go_work(files)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('go.work: alpha beta', proc.stdout)
        self.assertNotIn('::warning::', proc.stdout)


class GoWorkWiring(unittest.TestCase):
    def test_each_module_job_builds_on_its_own_pins_on_every_event(self):
        for path, names in ((GO_CI, ('validate',)), (GO_OS_CI, ('first-run', 'fresh-runner'))):
            flow = yaml.safe_load(path.read_text())
            for name in names:
                with self.subTest(workflow=path.name, job=name):
                    self.assertEqual(flow['jobs'][name]['env'], {'GOWORK': 'off'})
            self.assertNotIn('workspace-dirs', flow[True]['workflow_call']['inputs'])
        self.assertNotIn('if', workflow_step(GO_CI, 'Verify modules'))

    def test_modules_are_verified_hard_before_any_step_builds_code(self):
        steps = yaml.safe_load(GO_CI.read_text())['jobs']['validate']['steps']
        names = [s.get('name') for s in steps]
        verify = workflow_step(GO_CI, 'Verify modules')
        self.assertEqual(names.index('Verify modules'), names.index('Setup Go') + 1)
        self.assertEqual(verify['run'].strip(), 'go mod verify')
        self.assertNotIn('continue-on-error', verify)

    def test_the_workspace_job_lets_the_toolchain_follow_go_work(self):
        job = workflow()['jobs']['go-work']
        self.assertEqual(job['needs'], 'detect')
        setup = next(s for s in job['steps'] if s.get('name') == 'Setup Go')
        self.assertEqual(
            setup['with']['go-version-file'],
            '${{ fromJSON(needs.detect.outputs.go_work_dirs)[0] }}/go.mod',
        )
        step = workflow_step(META, 'Build and test every module under one go.work', 'go-work')
        self.assertEqual(step['env']['GOTOOLCHAIN'], 'auto')
        self.assertEqual(step['env']['DIRS'], '${{ needs.detect.outputs.go_work_dirs }}')
        self.assertEqual(step['env']['HEADS'], '${{ needs.detect.outputs.go_work_heads }}')
        self.assertNotIn('GOWORK', json.dumps(job))

    def test_validate_does_not_wait_for_the_workspace_report(self):
        validate = workflow()['jobs']['validate']
        self.assertNotIn('go-work', validate['needs'])
        step = next(
            s for s in validate['steps'] if s.get('name') == 'Aggregate CI dispatch results'
        )
        self.assertNotIn('go-work', json.dumps(step))


GO_MODULES_ONLY = {
    'README.md': 'x\n',
    **module('alpha', 'example.com/r/alpha'),
    **module('beta', 'example.com/r/beta'),
}


class RootLessDeadset(Harness):
    """With no root go.mod, the root and each module are deadset targets."""

    def resolve_root(self, files: dict[str, str]):
        repo = git_repo(self.tmp / f'resolve-{len(list(self.tmp.glob("resolve-*")))}', files)
        return self.run_step('Resolve targets', repo, {'TARGETS': '["."]', 'REPORT_ONLY': '[]'})

    def test_each_module_is_a_target_beside_the_root_and_keeps_its_go_jobs(self):
        out = run_detect(self, GO_MODULES_ONLY)
        self.assertEqual(json.loads(out['deadset_targets']), ['.', 'alpha', 'beta'])
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])

    def test_the_root_of_module_halves_names_no_language(self):
        out = run_detect(self, ROOTLESS)
        self.assertEqual(json.loads(out['deadset_targets']), ['.', 'alpha', 'beta', 'gamma'])
        self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta', 'gamma'])
        run = self.resolve_root(ROOTLESS)
        self.assertEqual(run.rc, 0, run.out)
        central = json.loads(Path(run.outputs['work'], '0', 'central.json').read_text())
        self.assertEqual(central, {'target': {'kind': 'library'}})

    def test_a_module_under_static_or_dist_adds_no_target(self):
        for d in ('dist/x', 'static/x', 'alpha/dist/x'):
            with self.subTest(d=d):
                files = {**GO_MODULES_ONLY, **module(d, f'example.com/r/{d}')}
                out = run_detect(self, files)
                self.assertEqual(json.loads(out['deadset_targets']), ['.', 'alpha', 'beta'])
                self.assertEqual(json.loads(out['go_nested_dirs']), ['alpha', 'beta'])


if __name__ == '__main__':
    unittest.main()
