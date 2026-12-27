"""The copy-of check's wiring: detect's routing through copy-of-files.sh, the
copy-of job's steps, its place in validate, and self-tests.yaml's test job. The
checker itself is tested by its own Go suite in scripts/copy-of-check."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_deadset_steps import META, Harness, git_repo, load, run_detect, workflow_step

ROOT = Path(__file__).resolve().parent.parent
LISTER = ROOT / 'scripts' / 'copy-of-files.sh'
SELF_TESTS = ROOT / '.github' / 'workflows' / 'self-tests.yaml'
GIT_ENV = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
TS_PIN = re.compile(
    r'# renovate: datasource=npm depName=@typescript/typescript6\n\s*VERSION=(\S+)\n'
)
GO_MARKER = '// copy-of: a/a.go\n\npackage b\n'
TS_MARKER = '  // copy-of: @cplieger/ui@1.0.0 debounce\nconst x = 1\n'
STUB = """#!/usr/bin/env bash
cat > "$STUB_LOG/stdin"
printf '%s' "$STUB_OUT"
exit "${STUB_RC:-0}"
"""


def listed(repo: Path) -> list[str]:
    out = subprocess.run(
        ['bash', str(LISTER)], cwd=repo, check=True, env=GIT_ENV, capture_output=True
    ).stdout
    return sorted(p.decode() for p in out.split(b'\0') if p)


def check_step() -> dict:
    return workflow_step(META, 'Check copy-of markers', 'copy-of')


class Lister(Harness):
    def test_it_lists_each_marked_go_and_typescript_file_once(self):
        repo = git_repo(
            self.tmp / 'r',
            {
                'b.go': GO_MARKER,
                'web/src/x.ts': TS_MARKER,
                'web/src/y.tsx': '//copy-of: x.ts\n',
                'web/src/two.mts': '// copy-of: x.ts a\n// copy-of: x.ts b\n',
                'dir with space/c.cts': '// copy-of: x.ts\n',
            },
        )
        self.assertEqual(
            listed(repo),
            ['b.go', 'dir with space/c.cts', 'web/src/two.mts', 'web/src/x.ts', 'web/src/y.tsx'],
        )

    def test_it_skips_fixtures_installs_other_languages_and_other_comments(self):
        repo = git_repo(
            self.tmp / 'r',
            {
                'a.go': 'package a\n',
                'testdata/b.go': GO_MARKER,
                'x/testdata/c.go': GO_MARKER,
                'vendor/m/d.go': GO_MARKER,
                'web/node_modules/p/e.ts': TS_MARKER,
                'f.js': '// copy-of: a.js\n',
                'g.py': '# copy-of: a.py\n',
                'h.go': 'var x = 1 // copy-of: a.go\n',
                'i.go': '/* copy-of: a.go */\npackage i\n',
            },
        )
        self.assertEqual(listed(repo), [])

    def test_an_untracked_marked_file_is_not_listed(self):
        repo = git_repo(self.tmp / 'r', {'a.go': 'package a\n'})
        (repo / 'b.go').write_text(GO_MARKER)
        self.assertEqual(listed(repo), [])

    def test_it_fails_outside_a_repository(self):
        (self.tmp / 'plain').mkdir()
        proc = subprocess.run(
            ['bash', str(LISTER)], cwd=self.tmp / 'plain', env=GIT_ENV, capture_output=True
        )
        self.assertNotEqual(proc.returncode, 0)


class Detect(Harness):
    def test_a_marker_routes_the_job(self):
        for files in ({'b.go': GO_MARKER}, {'web/src/x.ts': TS_MARKER}):
            with self.subTest(files=sorted(files)):
                out = run_detect(self, {'README.md': 'x\n', **files})
                self.assertEqual(out['run_copy_of'], 'true')

    def test_no_marker_skips_the_job(self):
        cases = {
            'no code': {'README.md': 'x\n'},
            'code with no marker': {'a.go': 'package a\n'},
            'a fixture marker': {'testdata/b.go': GO_MARKER},
        }
        for name, files in cases.items():
            with self.subTest(case=name):
                self.assertEqual(run_detect(self, files)['run_copy_of'], 'false')

    def test_a_docs_only_change_still_routes_the_job(self):
        repo = git_repo(self.tmp / 'pr', {'README.md': 'x\n', 'b.go': GO_MARKER})
        git = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com']
        subprocess.run([*git, 'commit', '-qm', 'base'], cwd=repo, check=True, env=GIT_ENV)
        base = subprocess.run(
            ['git', 'rev-parse', 'HEAD'],
            cwd=repo,
            check=True,
            env=GIT_ENV,
            capture_output=True,
            text=True,
        ).stdout.strip()
        (repo / 'README.md').write_text('y\n')
        subprocess.run([*git, 'commit', '-qam', 'docs'], cwd=repo, check=True, env=GIT_ENV)
        body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
        body = body.replace('${{ github.event_name }}', 'pull_request')
        body = body.replace('${{ github.event.pull_request.base.sha }}', base)
        body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
        run = self.run_body(body, repo)
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(run.outputs['code_changed'], 'false')
        self.assertEqual(run.outputs['run_copy_of'], 'true')

    def test_a_failing_lister_fails_detect(self):
        tools = self.tmp / 'tools'
        tools.mkdir()
        for name in ('gha-log.sh', 'go-modules.sh', 'go-opt-in-files.sh'):
            (tools / name).write_text((ROOT / 'scripts' / name).read_text())
        (tools / 'copy-of-files.sh').write_text('printf "b.go\\0"\nexit 128\n')
        body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
        body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
        repo = git_repo(self.tmp / 'r', {'README.md': 'x\n'})
        run = self.run_body(body, repo, {'CI_TOOLS': str(tools)})
        self.assertEqual(run.rc, 128, run.out)
        self.assertNotIn('run_copy_of', run.outputs)


class CheckStep(Harness):
    def run_check(self, out: str, rc: int):
        repo = git_repo(self.tmp / 'r', {'b.go': GO_MARKER, 'a/a.go': 'package a\n'})
        checker = self.runner_temp / 'bin' / 'copy-of-check'
        checker.parent.mkdir(exist_ok=True)
        checker.write_text(STUB)
        checker.chmod(0o755)
        return self.run_body(check_step()['run'], repo, {'STUB_OUT': out, 'STUB_RC': str(rc)})

    def test_each_refusal_becomes_an_error_annotation_and_the_status_is_kept(self):
        run = self.run_check('b.go\t1\tthe copy differs: x, y; fix it\nc d.ts\t7\t100%\n', 1)
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error file=b.go,line=1::the copy differs: x, y; fix it\n', run.out)
        self.assertIn('::error file=c d.ts,line=7::100%25\n', run.out)
        self.assertEqual((self.log / 'stdin').read_bytes(), b'b.go\0')

    def test_a_clean_run_passes_and_a_setup_error_fails(self):
        run = self.run_check('', 0)
        self.assertEqual(run.rc, 0, run.out)
        self.assertNotIn('::error', run.out)
        self.assertEqual(self.run_check('', 2).rc, 2)

    def test_the_step_passes_the_typescript_package_the_job_installs(self):
        step = check_step()
        self.assertIn(
            '-typescript "$RUNNER_TEMP/lib/node_modules/@typescript/typescript6"', step['run']
        )
        self.assertIn('set -uo pipefail', step['run'])


class Wiring(unittest.TestCase):
    jobs = load(META)['jobs']

    def test_the_job_builds_the_checker_of_this_workflow_commit(self):
        job = self.jobs['copy-of']
        self.assertEqual(job['needs'], 'detect')
        self.assertEqual(job['if'], "${{ needs.detect.outputs.run_copy_of == 'true' }}")
        self.assertEqual(
            self.jobs['detect']['outputs']['run_copy_of'], '${{ steps.detect.outputs.run_copy_of }}'
        )
        source = next(s for s in job['steps'] if s.get('name') == 'Check out the ci source')
        self.assertEqual(source['with']['ref'], '${{ job.workflow_sha }}')
        self.assertEqual(source['with']['path'], '.cplieger-ci')
        go = next(s for s in job['steps'] if s.get('name') == 'Setup Go')
        self.assertEqual(go['with']['go-version-file'], '.cplieger-ci/scripts/copy-of-check/go.mod')
        build = next(s for s in job['steps'] if s.get('name') == 'Build the copy-of checker')
        self.assertEqual(build['env'], {'GOWORK': 'off', 'GOFLAGS': ''})
        self.assertIn('-C .cplieger-ci/scripts/copy-of-check', build['run'])
        self.assertNotIn('continue-on-error', check_step())

    def test_validate_fails_on_a_failed_copy_of_job(self):
        validate = self.jobs['validate']
        self.assertIn('copy-of', validate['needs'])
        step = next(
            s for s in validate['steps'] if s.get('name') == 'Aggregate CI dispatch results'
        )
        self.assertEqual(step['env']['COPY_OF'], '${{ needs.copy-of.result }}')
        self.assertIn('"copy-of=$COPY_OF"', step['run'])

    def test_the_self_test_uses_the_job_s_compiler(self):
        pins = [TS_PIN.findall(p.read_text()) for p in (META, SELF_TESTS)]
        self.assertEqual(len(pins[0]), 1)
        self.assertEqual(pins[0], pins[1])
        job = load(SELF_TESTS)['jobs']['copy-of-check']
        test = next(s for s in job['steps'] if s.get('name') == 'Test the copy-of checker')
        self.assertEqual(test['working-directory'], 'scripts/copy-of-check')
        self.assertEqual(test['env']['COPY_OF_REQUIRE'], '1')
        self.assertEqual(test['env']['COPY_OF_NETWORK'], '1')
        self.assertIn('COPY_OF_TYPESCRIPT=', test['run'])


if __name__ == '__main__':
    unittest.main()
