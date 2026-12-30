from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS = ROOT / '.github' / 'workflows'
DEADSET_CI = WORKFLOWS / 'deadset-ci.yaml'
META = WORKFLOWS / 'ci.yaml'
GO_CI = WORKFLOWS / 'go-ci.yaml'
TS_CI = WORKFLOWS / 'ts-ci.yaml'
SELF_CI = WORKFLOWS / 'self-ci.yaml'
SELF_TESTS = WORKFLOWS / 'self-tests.yaml'
TEMPLATE = ROOT / '.github' / 'workflow-templates' / 'ci.yml'
STEP = 'Dead code (deadset)'
KNIP_STEP = 'Import cycles and undeclared dependencies (knip)'
MARKER = '/tmp/_ci_failures'
SHA = re.compile(r'^[0-9a-f]{40}$')
DEADSET = 'github.com/cplieger/deadset/v2'

# The generic workflow pin manager of the shared Renovate preset
# (cplieger/.github default.json), which is what bumps the deadset pin.
RENOVATE_PIN = re.compile(
    r'#\s*renovate:\s*datasource=(?P<datasource>[a-z-]+)\s+depName=(?P<dep>[^\s]+)'
    r'(\s+versioning=[a-z-]+)?\s*\n\s*(?P<var>[A-Z_]*VERSION)[=:]\s*[\'"]?(?P<ver>[^\'"\s]+)'
)

DEADSET_STUB = """#!/usr/bin/env bash
if [ "$1" = print-languages ]; then
  printf '%s\\n' "$@" > "$STUB_LOG/print-languages"
  printf '%s %s\\n' "$(basename "$PWD")" "$*" >> "$STUB_LOG/print-languages.all"
  if [ -n "${CENSUS_ERR:-}" ]; then printf '%s\\n' "$CENSUS_ERR" >&2; fi
  out="${CENSUS_OUT:-}"
  if [ -n "${CENSUS_DIR:-}" ] && [ -f "$CENSUS_DIR/$(basename "$PWD").json" ]; then
    out=$(cat "$CENSUS_DIR/$(basename "$PWD").json")
  fi
  for a in "$@"; do case "$a" in --central=*) central="${a#--central=}" ;; esac; done
  if langs=$(jq -ce '.analysis.languages // empty' "${central:-/dev/null}" 2> /dev/null); then
    out=$(printf '%s' "$out" | jq --argjson l "$langs" '.languages |= map(select(.language as $x | $l | index($x)))')
  fi
  printf '%s' "$out"
  exit "${CENSUS_RC:-0}"
fi
if [ "$1" = print-config ]; then
  printf '%s\\n' "$@" > "$STUB_LOG/print-config"
  echo '{"target":{"kind":"library"},"analysis":{"languages":["go"]},'\\
'"provenance":{"target.kind":"central","analysis.languages":"central"}}'
  exit 0
fi
printf '%s\\n' "$@" > "$STUB_LOG/argv"
printf '%s %s\\n' "$(basename "$PWD")" "$*" >> "$STUB_LOG/argv.all"
if [ -n "${ANALYZE_ERR:-}" ]; then printf '%s\\n' "$ANALYZE_ERR" >&2; fi
for a in "$@"; do
  case "$a" in
    --central=*) cp "${a#--central=}" "$STUB_LOG/central.json" ;;
    --sarif=*) sarif="${a#--sarif=}" ;;
  esac
done
rc_name="DEADSET_RC_$(basename "$PWD" | tr -c 'A-Za-z0-9\\n' _)"
rc="${!rc_name:-${DEADSET_RC:-0}}"
if [ "${DEADSET_SARIF:-1}" = always ] || { [ "${DEADSET_SARIF:-1}" = 1 ] && [ "$rc" -le 1 ]; }; then
  results='[]'
  if [ "${DEADSET_RESULTS:-0}" = 1 ]; then results='[{"ruleId":"DS1"}]'; fi
  printf '{"version":"2.1.0","runs":[{"tool":{"driver":{"name":"deadset"}},"results":%s}]}\\n' "$results" > "$sarif"
fi
exit "$rc"
"""

GO_STUB = """#!/usr/bin/env bash
printf '%s GOTOOLCHAIN=%s\\n' "$*" "${GOTOOLCHAIN:-}" >> "$STUB_LOG/go"
printf '%s %s\\n' "$(basename "$PWD")" "$1" >> "$STUB_LOG/go-dir"
if [ -n "${GO_FAIL_ONCE:-}" ] && [[ "$*" == "$GO_FAIL_ONCE"* ]] && [ ! -e "$STUB_LOG/go-failed" ]; then
  : > "$STUB_LOG/go-failed"
  exit 1
fi
if [ -n "${GO_FAIL:-}" ] && [[ "$*" == "$GO_FAIL"* ]]; then exit 1; fi
exit 0
"""

# NPM_FAIL_ONCE and NPM_FAIL hold the first words of the call that fails; pack leaves a tarball, as npm's does.
NPM_STUB = """#!/usr/bin/env bash
printf '%s %s\\n' "$(basename "$PWD")" "$*" >> "$STUB_LOG/npm"
if [ -n "${NPM_FAIL_ONCE:-}" ] && [[ "$*" == "$NPM_FAIL_ONCE"* ]] && [ ! -e "$STUB_LOG/npm-failed" ]; then
  : > "$STUB_LOG/npm-failed"
  exit 1
fi
if [ -n "${NPM_FAIL:-}" ] && [[ "$*" == "$NPM_FAIL"* ]]; then exit 1; fi
if [ "$1" = pack ]; then : > "${!#}/worker.tgz"; fi
"""

# A clone writes its folder before it fails, and refuses one that exists.
GIT_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$STUB_LOG/git"
for dest in "$@"; do :; done
if [ -e "$dest" ]; then exit 128; fi
mkdir -p "$dest/internal/frontends/js/npm"
if [ -n "${GIT_FAIL_ONCE:-}" ] && [ ! -e "$STUB_LOG/git-failed" ]; then
  : > "$STUB_LOG/git-failed"
  exit 1
fi
exit "${GIT_RC:-0}"
"""


def load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def job_steps(path: Path, job: str) -> list[dict]:
    return load(path)['jobs'][job]['steps']


def workflow_step(path: Path, name: str, job: str = 'validate') -> dict:
    for step in job_steps(path, job):
        if step.get('name') == name:
            return step
    raise AssertionError(f'{path.name} {job} has no step named {name!r}')


WORKFLOW_ENV = {k: str(v) for k, v in yaml.safe_load(DEADSET_CI.read_text())['env'].items()}


def analyze_step(name: str) -> dict:
    return workflow_step(DEADSET_CI, name, 'analyze')


def step_names(path: Path, job: str = 'validate') -> list[str]:
    return [step.get('name', '') for step in job_steps(path, job)]


def write_exec(path: Path, text: str) -> None:
    path.write_text(text)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class Link(str):
    """A fixture entry written as a symlink to this relative path."""

    __slots__ = ()


def git_repo(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(text, Link):
            path.symlink_to(text)
        else:
            path.write_text(text)
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
    for argv in (['init', '-q'], ['add', '-A', '-f']):
        subprocess.run(['git', *argv], cwd=root, check=True, env=env, capture_output=True)
    return root


def committed_repo(root: Path, files: dict[str, str]) -> Path:
    """git_repo with its files committed, as a checkout has them at HEAD."""
    git_repo(root, files)
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
    subprocess.run(
        [
            'git',
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@example.com',
            'commit',
            '-qm',
            'x',
            '--allow-empty',
        ],
        cwd=root,
        check=True,
        env=env,
        capture_output=True,
    )
    return root


def read_outputs(path: Path) -> dict[str, str]:
    outputs, lines, i = {}, path.read_text().splitlines() if path.exists() else [], 0
    while i < len(lines):
        line = lines[i]
        i += 1
        opener = re.fullmatch(r'([^=<]+)<<(\S+)', line)
        if opener:
            body = []
            while lines[i] != opener.group(2):
                body.append(lines[i])
                i += 1
            i += 1
            outputs[opener.group(1)] = '\n'.join(body)
        elif '=' in line:
            key, value = line.split('=', 1)
            outputs[key] = value
    return outputs


class StepRun:
    def __init__(self, proc: subprocess.CompletedProcess, log: Path, tmp: Path):
        self.rc = proc.returncode
        self.out = proc.stdout + proc.stderr
        self.log = log
        self.outputs = read_outputs(tmp / 'github_output')
        env = tmp / 'github_env'
        self.github_env = env.read_text() if env.exists() else ''
        path = tmp / 'github_path'
        self.github_path = path.read_text() if path.exists() else ''
        marker = tmp / 'ci_failures'
        self.recorded = marker.read_text() if marker.exists() else ''

    def logged(self, name: str) -> str:
        path = self.log / name
        return path.read_text() if path.exists() else ''


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='deadset-step-'))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bin = self.tmp / 'bin'
        self.log = self.tmp / 'log'
        self.runner_temp = self.tmp / 'runner'
        for d in (self.bin, self.log, self.runner_temp):
            d.mkdir()

    def stub(self, deadset: bool = True) -> None:
        (self.bin / 'deadset').unlink(missing_ok=True)
        if deadset:
            write_exec(self.bin / 'deadset', DEADSET_STUB)
        write_exec(self.bin / 'go', GO_STUB)
        write_exec(self.bin / 'npm', NPM_STUB)

    def run_body(
        self, body: str, cwd: Path, env: dict[str, str] | None = None, deadset: bool = True
    ) -> StepRun:
        self.stub(deadset)
        for old in (*self.log.iterdir(), *self.tmp.glob('github_*'), self.tmp / 'ci_failures'):
            old.unlink(missing_ok=True)
        script = self.tmp / 'step.sh'
        script.write_text(body.replace(MARKER, str(self.tmp / 'ci_failures')))
        # The real node and python3, which a detect body runs; every
        # other command on PATH is a stub above.
        for name, tool in (('node', shutil.which('node')), ('python3', sys.executable)):
            if tool and not (self.bin / name).exists():
                (self.bin / name).symlink_to(tool)
        full_env = {
            'PATH': os.pathsep.join([str(self.bin), '/usr/bin', '/bin']),
            'HOME': str(self.tmp),
            'TMPDIR': str(self.tmp),
            'RUNNER_TEMP': str(self.runner_temp),
            'GITHUB_OUTPUT': str(self.tmp / 'github_output'),
            'GITHUB_ENV': str(self.tmp / 'github_env'),
            'GITHUB_PATH': str(self.tmp / 'github_path'),
            'GITHUB_STEP_SUMMARY': str(self.tmp / 'github_summary'),
            'GIT_CONFIG_GLOBAL': '/dev/null',
            'STUB_LOG': str(self.log),
            'CI_TOOLS': str(ROOT / 'scripts'),
            **(env or {}),
        }
        proc = subprocess.run(
            ['bash', '-e', str(script)],
            cwd=cwd,
            env=full_env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        return StepRun(proc, self.log, self.tmp)

    def make_work(self, targets: list[str], central: str = '{"target":{"kind":"library"}}') -> Path:
        """The work folder Resolve targets leaves, each target analyzed and reading no npm project."""
        work = Path(tempfile.mkdtemp(dir=self.runner_temp))
        for i, target in enumerate(targets):
            folder = work / str(i)
            folder.mkdir()
            (folder / 'target').write_text(f'{target}\n')
            (folder / 'central.json').write_text(central)
            (folder / 'analyze').write_text('true\n')
            (folder / 'npm_dirs').write_text('')
        (work / 'count').write_text(f'{len(targets)}\n')
        return work

    def run_step(self, name: str, cwd: Path, env: dict[str, str] | None = None, **kw) -> StepRun:
        return self.run_body(analyze_step(name)['run'], cwd, {**WORKFLOW_ENV, **(env or {})}, **kw)


def run_detect(
    harness: Harness, files: dict[str, str], event: str = '', stable: str = 'false'
) -> dict[str, str]:
    """Run the meta detect body in a fixture on its fail-safe full-battery path, as event."""
    body = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
    body = body.replace('${{ github.event_name }}', event)
    body = re.sub(r'\$\{\{[^}]*\}\}', '', body)
    repo = git_repo(harness.tmp / f'detect-{len(list(harness.tmp.glob("detect-*")))}', files)
    run = harness.run_body(body, repo, {'STABLE': stable})
    harness.assertEqual(run.rc, 0, run.out)
    return run.outputs


GO_ONLY = {'go.mod': 'module x\n', 'main.go': 'package main\n'}
MIXED_WEB = {**GO_ONLY, 'static-src/package.json': '{}', 'static-src/package-lock.json': '{}'}
NESTED = {
    **GO_ONLY,
    'yamlenv/go.mod': 'module x/yamlenv\n',
    'yamlenv/x.go': 'package yamlenv\n',
    'web/go.mod': 'module web-ignore\n',
    'web/package.json': '{}',
}
TS_ONLY = {
    'jsr.json': '{}',
    'package.json': '{}',
    'package-lock.json': '{}',
    'tsconfig.json': '{}',
    'mod.ts': '',
}
IMAGE_ONLY = {'Dockerfile': 'FROM scratch\n', 'run.sh': '#!/bin/sh\n'}
CENSUS_STEP = 'Languages in scope (deadset)'
INSTALL_STEP = 'Install worker and dependencies'
# The class line deadset v2.0.0-dev.81 prints for a tree with no program, one
# holding only Protocol Buffers included.
NO_PROGRAM = (
    'setup failure: no-program: no file under /w puts a language in scope, so it holds no '
    'program; run from the directory that holds a program (go reads one from go.mod or a .go '
    'file; ts reads one from tsconfig*.json or jsconfig*.json or a .js or .jsx or .mjs or .cjs '
    'file), or name the languages to analyze in analysis.languages'
)
# What it prints when analysis.languages names ts and a lone tsconfig.json has no inputs.
TS_NO_PROGRAM = (
    'setup failure: no-program: no configuration discovery derived could be built; '
    "tsconfig.json: TS18003: No inputs were found in config file 'tsconfig.json'. "
    "Specified 'include' paths were '[\"**/*\"]' and 'exclude' paths were '[]'."
)


def census(*languages: str, provenance: str = 'detected') -> str:
    """A census document, deadset's contract/census.schema.json."""
    return json.dumps(
        {'languages': [{'language': lang, 'provenance': provenance} for lang in languages]},
        indent=2,
    )


class Detect(Harness):
    def test_every_code_change_targets_the_root_and_each_nested_module(self):
        cases = (
            (MIXED_WEB, ['.']),
            (TS_ONLY, ['.']),
            (IMAGE_ONLY, ['.']),
            ({'README.md': 'x\n'}, ['.']),
            (NESTED, ['.', 'yamlenv']),
        )
        for files, want in cases:
            with self.subTest(files=sorted(files)):
                out = run_detect(self, files)
                self.assertEqual(json.loads(out['deadset_targets']), want)
                self.assertEqual(out['code_changed'], 'true')
                self.assertEqual(out['run_deadset'], 'true')

    def test_no_workflow_keeps_a_copy_of_deadset_detection(self):
        detect = workflow_step(META, 'Detect repo surfaces', 'detect')['run']
        self.assertNotIn('deadset.json', detect)
        for path in (META, DEADSET_CI):
            with self.subTest(workflow=path.name):
                text = path.read_text()
                for marker in ('jsconfig', '*.mjs', '*.min.js', 'analysis.languages //'):
                    self.assertNotIn(marker, text)


class MetaJobs(unittest.TestCase):
    jobs = load(META)['jobs']

    def test_one_deadset_job_analyzes_every_target(self):
        job = self.jobs['deadset']
        self.assertEqual(job['uses'], './.github/workflows/deadset-ci.yaml')
        self.assertEqual(job['needs'], 'detect')
        self.assertEqual(job['if'], "${{ needs.detect.outputs.run_deadset == 'true' }}")
        self.assertNotIn('strategy', job)
        self.assertEqual(set(job['with']), {'targets', 'runner'})
        self.assertEqual(job['with']['targets'], '${{ needs.detect.outputs.deadset_targets }}')
        self.assertEqual(job['with']['runner'], '${{ inputs.runner }}')

    def test_no_language_workflow_runs_deadset(self):
        for path in (GO_CI, TS_CI):
            with self.subTest(workflow=path.name):
                text = path.read_text()
                self.assertNotIn('cplieger/deadset', text)
                self.assertNotIn('DEADSET', text)
                self.assertFalse([n for n in step_names(path) if 'deadset' in n.lower()])
        self.assertNotIn('Resolve profile', step_names(GO_CI))
        self.assertNotIn('steps.profile', GO_CI.read_text())

    def test_the_canary_runs_the_same_check_over_every_repository_shape(self):
        job = self.jobs['deadset-canary']
        self.assertEqual(job['uses'], './.github/workflows/deadset-ci.yaml')
        self.assertIn("github.repository == 'cplieger/ci'", job['if'])
        self.assertEqual(job['with']['exit-code'], 'off')
        self.assertIs(job['strategy']['fail-fast'], expr2=False)
        include = job['strategy']['matrix']['include']
        for entry in include:
            self.assertRegex(entry['ref'], SHA)
            self.assertTrue(entry['repository'].startswith('cplieger/'), entry)
        shapes = {(e['repository'], tuple(json.loads(e['targets']))) for e in include}
        self.assertEqual(
            shapes,
            {
                ('cplieger/toolbelt', ('.',)),  # Go only, a library shipping a tool
                ('cplieger/actions', ('.',)),  # TypeScript only
                ('cplieger/keyenc', ('.',)),  # Go and TypeScript
                ('cplieger/envx', ('yamlenv',)),  # a nested module
                ('cplieger/docker-renovate-scheduler', ('.',)),  # JavaScript, no npm project
                ('cplieger/docs', ('.',)),  # no program
                ('cplieger/go', ('.', 'textsafe')),  # Go modules and no root go.mod
            },
        )
        for key in ('repository', 'ref', 'targets'):
            self.assertEqual(job['with'][key], f'${{{{ matrix.{key} }}}}')

    def test_the_go_os_canary_runs_each_os_leg_over_a_real_module(self):
        job = self.jobs['go-os-canary']
        self.assertEqual(job['uses'], './.github/workflows/go-os-ci.yaml')
        self.assertIn("github.repository == 'cplieger/ci'", job['if'])
        self.assertIs(job['strategy']['fail-fast'], expr2=False)
        include = job['strategy']['matrix']['include']
        for entry in include:
            self.assertRegex(entry['ref'], SHA)
            self.assertTrue(entry['repository'].startswith('cplieger/'), entry)
            self.assertTrue(entry['dir'], entry)
        self.assertEqual(
            {(e['repository'], e['dir'], e['runner'], e['goos']) for e in include},
            {
                ('cplieger/bolttable', '.', 'macos-latest', 'darwin'),
                ('cplieger/grelot', '.', 'windows-latest', 'darwin,windows'),
                ('cplieger/grelot', '.', 'macos-latest', 'darwin,windows'),
                ('cplieger/go', 'filesafe', 'windows-latest', 'windows'),
            },
        )
        os_runner = {'windows': 'windows-latest', 'darwin': 'macos-latest'}
        legs = {(e['repository'], e['ref'], e['dir'], e['goos'], e['runner']) for e in include}
        for entry in include:
            declared = entry['goos'].split(',')
            self.assertEqual(declared, sorted(set(declared)), entry)
            self.assertLessEqual(set(declared), set(os_runner), entry)
            self.assertIn(entry['runner'], {os_runner[g] for g in declared}, entry)
            key = (entry['repository'], entry['ref'], entry['dir'], entry['goos'])
            for g in declared:
                self.assertIn((*key, os_runner[g]), legs, f'{entry}: no {g} row')
        for key in ('repository', 'ref', 'runner', 'goos'):
            self.assertEqual(job['with'][key], f'${{{{ matrix.{key} }}}}')
        # setup-go reads go-version-file from the repository root, not the
        # module's working directory, so a nested module needs both inputs.
        self.assertEqual(job['with']['working-directory'], '${{ matrix.dir }}')
        self.assertEqual(job['with']['go-version-file'], '${{ matrix.dir }}/go.mod')

    def test_every_caller_grants_what_the_analyze_job_requests(self):
        grant = {'contents': 'read', 'security-events': 'write'}
        self.assertEqual(load(DEADSET_CI)['jobs']['analyze']['permissions'], grant)
        callers = [
            (META.name, job)
            for job in self.jobs.values()
            if job.get('uses') == './.github/workflows/deadset-ci.yaml'
        ]
        self.assertEqual(len(callers), 2)
        callers += [(TEMPLATE.name, load(TEMPLATE)['jobs']['ci'])]
        callers += [(SELF_CI.name, load(SELF_CI)['jobs']['ci'])]
        for name, job in callers:
            with self.subTest(caller=name):
                self.assertLessEqual(grant.items(), job.get('permissions', {}).items())


VALIDATE_JOBS = [
    'DETECT',
    'REPO',
    'GO',
    'GO_NESTED',
    'GO_CYCLE',
    'GO_WORK',
    'GO_OS',
    'GO_OS_CANARY',
    'TS',
    'WEB',
    'TS_NESTED',
    'SHELL',
    'DEADSET',
    'DEADSET_CANARY',
    'PERF',
    'DOCKER',
    'DOCKER_ARM64',
    'MARKDOWN',
    'PYTHON',
    'SCRIPTS',
    'ALERTS',
    'COPY_OF',
    'RENOVATE',
    'PR_POLICY',
    'SELF_TESTS',
]
VALIDATE_ENV = dict.fromkeys(VALIDATE_JOBS, 'success')


class Validate(Harness):
    def run_validate(self, **env: str) -> StepRun:
        body = workflow_step(META, 'Aggregate CI dispatch results', 'validate')['run']
        merged = {
            **VALIDATE_ENV,
            'TWO_BRANCH': 'false',
            'SYNC_TARGET': 'false',
            'CI_REPO': 'false',
            'GO_REPO': 'false',
            **env,
        }
        return self.run_body(body, self.tmp, merged)

    def test_validate_waits_for_both_jobs_and_maps_their_results(self):
        job = load(META)['jobs']['validate']
        self.assertLessEqual({'deadset', 'deadset-canary'}, set(job['needs']))
        env = next(s for s in job['steps'] if s.get('name') == 'Aggregate CI dispatch results')[
            'env'
        ]
        self.assertEqual(env['DEADSET'], '${{ needs.deadset.result }}')
        self.assertEqual(env['DEADSET_CANARY'], '${{ needs.deadset-canary.result }}')
        self.assertEqual(env['CI_REPO'], "${{ github.repository == 'cplieger/ci' }}")

    def test_a_failed_check_fails_validate_everywhere(self):
        run = self.run_validate(DEADSET='failure')
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::deadset job: failure', run.out)
        self.assertEqual(self.run_validate(DEADSET='skipped').rc, 0)

    def test_the_canary_counts_in_cplieger_ci_only(self):
        self.assertEqual(self.run_validate(DEADSET_CANARY='failure').rc, 0)
        self.assertNotIn('deadset-canary', self.run_validate().out)
        run = self.run_validate(DEADSET_CANARY='failure', CI_REPO='true')
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::deadset-canary job: failure', run.out)

    def test_the_go_cycle_check_runs_and_counts_in_the_go_repository_only(self):
        jobs = load(META)['jobs']
        self.assertEqual(jobs['go-cycle']['needs'], 'detect')
        self.assertEqual(
            jobs['go-cycle']['if'],
            "${{ github.event.repository.name == 'go' && needs.detect.outputs.stable != 'true' }}",
        )
        self.assertIn('go-cycle', jobs['validate']['needs'])
        env = workflow_step(META, 'Aggregate CI dispatch results', 'validate')['env']
        self.assertEqual(env['GO_CYCLE'], '${{ needs.go-cycle.result }}')
        self.assertEqual(env['GO_REPO'], "${{ github.event.repository.name == 'go' }}")
        self.assertEqual(self.run_validate(GO_CYCLE='skipped').rc, 0)
        self.assertNotIn('go-cycle', self.run_validate(GO_CYCLE='skipped').out)
        run = self.run_validate(GO_CYCLE='failure', GO_REPO='true')
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::go-cycle job: failure', run.out)

    def test_the_go_os_canary_counts_in_cplieger_ci_only(self):
        self.assertEqual(self.run_validate(GO_OS_CANARY='failure').rc, 0)
        run = self.run_validate(GO_OS_CANARY='failure', CI_REPO='true')
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::go-os-canary job: failure', run.out)

    def test_ci_s_own_tests_run_and_count_in_cplieger_ci_only(self):
        jobs = load(META)['jobs']
        self.assertEqual(jobs['self-tests']['if'], "${{ github.repository == 'cplieger/ci' }}")
        self.assertEqual(jobs['self-tests']['uses'], './.github/workflows/self-tests.yaml')
        self.assertNotIn('needs', jobs['self-tests'])
        self.assertIn('self-tests', jobs['validate']['needs'])
        env = workflow_step(META, 'Aggregate CI dispatch results', 'validate')['env']
        self.assertEqual(env['SELF_TESTS'], '${{ needs.self-tests.result }}')
        elsewhere = self.run_validate(SELF_TESTS='skipped')
        self.assertEqual(elsewhere.rc, 0, elsewhere.out)
        self.assertNotIn('self-tests', elsewhere.out)
        for result in ('failure', 'skipped', 'cancelled', ''):
            with self.subTest(result=result):
                run = self.run_validate(SELF_TESTS=result, CI_REPO='true')
                self.assertEqual(run.rc, 1, run.out)
                self.assertIn(f'::error::self-tests job: {result}', run.out)
        self.assertEqual(self.run_validate(CI_REPO='true').rc, 0)

    def test_a_failed_os_leg_fails_validate_everywhere(self):
        run = self.run_validate(GO_OS='failure')
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::go-os job: failure', run.out)


class ResolveTarget(Harness):
    def resolve_all(self, files: dict[str, str], targets: str, report_only: str = '[]') -> StepRun:
        shutil.rmtree(self.tmp / 'repo', ignore_errors=True)
        repo = git_repo(self.tmp / 'repo', files)
        return self.run_step(
            'Resolve targets', repo, {'TARGETS': targets, 'REPORT_ONLY': report_only}
        )

    def resolve(self, files: dict[str, str], target: str = '.') -> StepRun:
        run = self.resolve_all(files, json.dumps([target]))
        self.assertEqual(run.rc, 0, run.out)
        return run

    def central(self, run: StepRun, index: int = 0) -> dict:
        return json.loads((Path(run.outputs['work']) / str(index) / 'central.json').read_text())

    def test_the_step_writes_the_central_file_and_names_no_language(self):
        run = self.resolve({'go.mod': 'module x\n', 'cmd/tool/main.go': 'package main\n'})
        self.assertEqual(self.central(run), {'target': {'kind': 'library'}})
        self.assertEqual(set(run.outputs), {'work', 'go_mod'})
        self.assertEqual((Path(run.outputs['work']) / 'count').read_text(), '1\n')

    def test_each_target_gets_a_numbered_folder_in_list_order(self):
        files = {
            'go.mod': 'module x\n',
            'yamlenv/go.mod': 'module x/yamlenv\n',
            'yamlenv/Dockerfile': '',
        }
        run = self.resolve_all(files, '[".", "yamlenv"]')
        self.assertEqual(run.rc, 0, run.out)
        work = Path(run.outputs['work'])
        self.assertEqual(sorted(p.name for p in work.iterdir()), ['0', '1', 'count'])
        self.assertEqual((work / 'count').read_text(), '2\n')
        self.assertEqual((work / '0' / 'target').read_text(), '.\n')
        self.assertEqual((work / '1' / 'target').read_text(), 'yamlenv\n')
        self.assertEqual(self.central(run, 0), {'target': {'kind': 'library'}})
        self.assertEqual(
            self.central(run, 1),
            {'target': {'kind': 'application'}, 'analysis': {'languages': ['go']}},
        )

    def test_a_list_of_anything_but_distinct_relative_folders_fails(self):
        files = {'go.mod': 'module x\n', 'a/b/go.mod': 'module x/a/b\n'}
        for targets in (
            '[]',
            '"."',
            '[1]',
            '[""]',
            '["/a"]',
            '["a/../a"]',
            '[".", "."]',
            '["a\\nb"]',
            '["missing"]',
            'not json',
        ):
            with self.subTest(targets=targets):
                run = self.resolve_all(files, targets)
                self.assertEqual(run.rc, 1, run.out)
                self.assertIn('::error::', run.out)
        for report_only in ('"a"', '["/a"]', '["a", "a"]'):
            with self.subTest(report_only=report_only):
                run = self.resolve_all(files, '["."]', report_only)
                self.assertEqual(run.rc, 1, run.out)
                self.assertIn('::error::report-only is', run.out)
        self.assertEqual(self.resolve_all(files, '[".", "a/b"]', '["a/b", "c"]').rc, 0)

    def test_a_dockerfile_makes_an_application(self):
        run = self.resolve({'go.mod': 'module x\n', 'Dockerfile': 'FROM scratch\n'})
        self.assertEqual(self.central(run), {'target': {'kind': 'application'}})

    def test_a_repository_file_is_left_to_deadset(self):
        files = {'go.mod': 'module x\n', 'deadset.json': '{"analysis":{"languages":["ts"]}}'}
        self.assertEqual(self.central(self.resolve(files)), {'target': {'kind': 'library'}})

    def test_a_nested_target_hands_deadset_go_alone(self):
        files = {
            'go.mod': 'module x\n',
            'Dockerfile': 'FROM scratch\n',
            'yamlenv/go.mod': 'module x/yamlenv\n',
            'yamlenv/go.sum': '',
            'yamlenv/deadset.json': '{"analysis":{"languages":["go","ts"]}}',
        }
        run = self.resolve(files, target='yamlenv')
        self.assertEqual(
            self.central(run), {'target': {'kind': 'library'}, 'analysis': {'languages': ['go']}}
        )

    def test_go_comes_from_the_root_go_mod_and_no_module_cache(self):
        for files, go_mod in (
            ({'go.mod': 'module x\n', 'go.sum': ''}, 'true'),
            ({'alpha/go.mod': 'module x/alpha\n'}, 'false'),
            ({'package-lock.json': '{}', 'tsconfig.json': '{}', 'go.sum': ''}, 'false'),
        ):
            with self.subTest(files=sorted(files)):
                self.assertEqual(self.resolve(files).outputs['go_mod'], go_mod)
        setup = analyze_step('Setup Go')
        self.assertEqual(setup['if'], "${{ steps.target.outputs.go_mod == 'true' }}")
        self.assertEqual(setup['with']['go-version-file'], 'go.mod')
        stable = analyze_step('Setup Go (deadset only)')
        self.assertEqual(stable['if'], "${{ steps.target.outputs.go_mod != 'true' }}")
        self.assertEqual(stable['with']['go-version'], 'stable')
        self.assertEqual(stable['env'], {'GOTOOLCHAIN': 'auto'})
        # The job holds a write token, so it restores no Actions cache.
        for step in (setup, stable):
            self.assertIs(step['with']['cache'], False)  # noqa: FBT003
            self.assertNotIn('cache-dependency-path', step['with'])

    def test_the_job_runs_at_the_repository_root(self):
        job = load(DEADSET_CI)['jobs']['analyze']
        self.assertNotIn('defaults', job)
        for step in job['steps']:
            self.assertNotIn('working-directory', step)
        node = analyze_step('Setup Node.js')
        self.assertEqual(node['if'], "${{ steps.census.outputs.ts == 'true' }}")
        self.assertIs(node['with']['package-manager-cache'], False)  # noqa: FBT003
        self.assertFalse({'cache', 'cache-dependency-path'} & set(node['with']))


class Census(Harness):
    def ask(
        self, files: dict[str, str], document: str = '', target: str = '.', **env: str
    ) -> StepRun:
        shutil.rmtree(self.tmp / 'repo', ignore_errors=True)
        repo = git_repo(self.tmp / 'repo', files)
        self.work = self.make_work([target], env.pop('CENTRAL', '{"target":{"kind":"library"}}'))
        merged = {'WORK': str(self.work), 'CENSUS_OUT': document, **env}
        deadset = merged.pop('DEADSET', '1') == '1'
        return self.run_step(CENSUS_STEP, repo, merged, deadset=deadset)

    def installs(self, run: StepRun) -> tuple[str, str, str]:
        self.assertEqual(run.rc, 0, run.out)
        return run.outputs['analyze'], run.outputs['go'], run.outputs['ts']

    def assert_unknown(self, run: StepRun, message: str) -> None:
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn(message, run.out)
        self.assertNotIn('analyze', run.outputs)

    def test_deadset_is_asked_about_the_target_with_the_central_file(self):
        run = self.ask(GO_ONLY, census('go'))
        self.assertEqual(
            run.logged('print-languages').splitlines(),
            ['print-languages', '--target=.', f'--central={self.work}/0/central.json'],
        )
        self.assertEqual(run.logged('argv'), '')

    def test_the_languages_deadset_names_decide_what_is_installed(self):
        cases = (
            (census('go'), ('true', 'true', 'false')),
            (census('ts'), ('true', 'false', 'true')),
            (census('go', 'ts'), ('true', 'true', 'true')),
        )
        lock = {'package-lock.json': '{}'}
        for document, want in cases:
            with self.subTest(census=document):
                self.assertEqual(self.installs(self.ask({**GO_ONLY, **lock}, document)), want)

    def test_the_census_is_printed(self):
        run = self.ask({**GO_ONLY, 'package-lock.json': '{}'}, census('go', 'ts'))
        self.assertIn('.: analysis.languages go (detected), ts (detected)\n', run.out)
        run = self.ask(GO_ONLY, census('go', provenance='repository: deadset.json'))
        self.assertIn('analysis.languages go (repository: deadset.json)', run.out)

    def test_no_program_is_the_one_answer_that_skips_the_check(self):
        run = self.ask({'README.md': 'x\n'}, CENSUS_RC='3', CENSUS_ERR=NO_PROGRAM)
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            run.outputs,
            {'analyze': 'false', 'go': 'false', 'ts': 'false', 'go_dirs': '', 'npm_dirs': ''},
        )
        self.assertEqual((self.work / '0' / 'analyze').read_text(), 'false\n')
        self.assertIn(
            '::notice::deadset finds no program at ., so there is nothing to check.', run.out
        )
        self.assertIn(NO_PROGRAM, run.out)

    def test_every_other_census_failure_fails_the_job(self):
        cases = (
            ('3', 'run failure: product-fault: gomod: go.mod: the file holds no module directive'),
            ('3', f'deadset: {NO_PROGRAM}'),
            ('3', ''),
            ('2', 'deadset: deadset.json: the document is not one strict JSON value'),
            ('1', NO_PROGRAM),
        )
        for rc, err in cases:
            with self.subTest(rc=rc, err=err):
                run = self.ask({'README.md': 'x\n'}, census('go'), CENSUS_RC=rc, CENSUS_ERR=err)
                self.assert_unknown(run, f'::error::deadset print-languages exited {rc}')
                self.assertIn('nothing was checked. Its error is above.', run.out)

    def test_a_missing_deadset_fails(self):
        run = self.ask(GO_ONLY, DEADSET='0')
        self.assert_unknown(run, '::error::deadset print-languages exited 127')

    def test_a_census_that_names_no_language_fails(self):
        for document in ('', 'not json', '{}', '{"languages": []}', '{"languages": "go"}'):
            with self.subTest(census=document):
                run = self.ask(GO_ONLY, document)
                self.assert_unknown(run, 'wrote no census naming the languages in scope')

    def test_a_language_whose_setup_cannot_be_derived_fails(self):
        run = self.ask(
            {'go.mod': 'module x\n', 'web/tsconfig.json': '{}', 'web/package.json': '{}'},
            census('go', 'ts'),
        )
        self.assert_unknown(run, '::error::TypeScript is in scope at . (detected)')
        self.assertIn('no package-lock.json is tracked', run.out)
        run = self.ask(
            {'go.mod': 'module x\n', 'package.json': '{}'},
            census('ts', provenance='repository: deadset.json'),
        )
        self.assert_unknown(run, 'TypeScript is in scope at . (repository: deadset.json)')

    def test_go_is_set_up_in_every_module_deadset_loads(self):
        run = self.ask(NESTED, census('go'))
        self.assertEqual(run.outputs['go_dirs'], '.\nweb\nyamlenv')
        rootless = {
            'alpha/go.mod': 'module a\n',
            'beta/x/go.mod': 'module b\n',
            'node_modules/n/go.mod': 'module n\n',
            'testdata/t/go.mod': 'module t\n',
            'vendor/v/go.mod': 'module v\n',
            '.cache/c/go.mod': 'module c\n',
            '_old/o/go.mod': 'module o\n',
        }
        below = {'sub/go.mod': 'module s\n', **{f'sub/{k}': v for k, v in rootless.items()}}
        run = self.ask(below, census('go'), target='sub')
        self.assertEqual(self.installs(run), ('true', 'true', 'false'))
        self.assertEqual(run.outputs['go_dirs'], 'sub\nsub/alpha\nsub/beta/x')
        run = self.ask({**GO_ONLY, **rootless}, census('go'))
        self.assertEqual(run.outputs['go_dirs'], '.\nalpha\nbeta/x')
        run = self.ask({**rootless, 'package-lock.json': '{}'}, census('ts'))
        self.assertEqual(run.outputs['go_dirs'], '')

    def test_javascript_without_an_npm_project_installs_nothing(self):
        run = self.ask({'go.mod': 'module x\n', 'tests/stub.mjs': ''}, census('go', 'ts'))
        self.assertEqual(self.installs(run), ('true', 'true', 'true'))
        self.assertEqual(run.outputs['npm_dirs'], '')
        vendored = {
            'tsconfig.json': '{}',
            'node_modules/x/package.json': '{}',
            'testdata/y/package.json': '{}',
            'vendor/z/package.json': '{}',
            '.cache/w/package.json': '{}',
        }
        run = self.ask(vendored, census('ts'))
        self.assertEqual(self.installs(run)[2], 'true')
        self.assertEqual(run.outputs['npm_dirs'], '')

    def test_one_tracked_lockfile_lets_a_project_without_one_through(self):
        files = {
            'tsconfig.json': '{}',
            'package.json': '{}',
            'package-lock.json': '{}',
            'fixtures/a/target/package.json': '{}',
        }
        run = self.ask(files, census('ts'))
        self.assertEqual(self.installs(run)[2], 'true')
        self.assertEqual(run.outputs['npm_dirs'], '.')

    def test_only_tracked_lockfiles_outside_vendored_trees_count(self):
        files = {
            'go.mod': 'module x\n',
            'web/tsconfig.json': '{}',
            'web/package-lock.json': '{}',
            'node_modules/x/package-lock.json': '{}',
            'web/node_modules/y/package-lock.json': '{}',
            'testdata/y/package-lock.json': '{}',
            'vendor/z/package-lock.json': '{}',
            '.cache/w/package-lock.json': '{}',
        }
        run = self.ask(files, census('go', 'ts'))
        self.assertEqual(run.outputs['npm_dirs'], 'web')
        untracked = self.tmp / 'repo' / 'ui' / 'package-lock.json'
        untracked.parent.mkdir()
        untracked.write_text('{}')
        run = self.run_step(
            CENSUS_STEP,
            self.tmp / 'repo',
            {'TARGET': '.', 'WORK': str(self.work), 'CENSUS_OUT': census('go', 'ts')},
        )
        self.assertEqual(run.outputs['npm_dirs'], 'web')

    def test_a_root_project_installs_at_the_root(self):
        run = self.ask({'package-lock.json': '{}', 'tsconfig.json': '{}'}, census('ts'))
        self.assertEqual(run.outputs['npm_dirs'], '.')
        self.assertNotIn('lockfiles', run.outputs)

    def test_no_npm_project_is_installed_with_typescript_out_of_scope(self):
        files = {'go.mod': 'module x\n', 'web/tsconfig.json': '{}', 'web/package-lock.json': '{}'}
        run = self.ask(files, census('go', provenance='repository: deadset.json'))
        self.assertEqual(self.installs(run), ('true', 'true', 'false'))
        self.assertEqual(run.outputs['npm_dirs'], '')

    def test_a_nested_target_names_its_npm_projects_from_the_target(self):
        files = {
            'go.mod': 'module x\n',
            'yamlenv/go.mod': 'module x/yamlenv\n',
            'yamlenv/web/tsconfig.json': '{}',
            'yamlenv/web/package-lock.json': '{}',
        }
        run = self.ask(files, census('go', 'ts'), target='yamlenv')
        # The install step runs at the repository root; the misplaced-file check reads from the target.
        self.assertEqual(run.outputs['npm_dirs'], 'yamlenv/web')
        self.assertEqual((self.work / '0' / 'npm_dirs').read_text(), 'web\n')

    def test_a_root_with_no_go_mod_leaves_go_to_its_modules(self):
        files = {
            'alpha/go.mod': 'module x/alpha\n',
            'alpha/a.go': 'package alpha\n',
            'web/package.json': '{}',
            'web/package-lock.json': '{}',
        }
        run = self.ask(files, census('go', 'ts'))
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            json.loads((self.work / '0' / 'central.json').read_text()),
            {'target': {'kind': 'library'}, 'analysis': {'languages': ['ts']}},
        )
        self.assertEqual(len(run.logged('print-languages.all').splitlines()), 2)
        self.assertIn('.: analysis.languages ts (detected)\n', run.out)
        self.assertEqual(
            (run.outputs['go'], run.outputs['ts'], run.outputs['go_dirs'], run.outputs['npm_dirs']),
            ('false', 'true', '', 'web'),
        )

    def test_a_root_of_go_modules_alone_has_nothing_to_check(self):
        files = {'alpha/go.mod': 'module x/alpha\n', 'alpha/a.go': 'package alpha\n'}
        run = self.ask(files, census('go'))
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(run.outputs['analyze'], 'false')
        self.assertIn(
            '::notice::deadset finds only the Go modules below ., which are their own targets',
            run.out,
        )

    def test_go_named_at_a_root_with_no_go_mod_fails(self):
        files = {'alpha/go.mod': 'module x/alpha\n', 'deadset.json': '{}'}
        run = self.ask(files, census('go', 'ts', provenance='repository: deadset.json'))
        self.assert_unknown(
            run, '::error::. has no go.mod, so each Go module below it is its own target'
        )
        self.assertIn('(repository: deadset.json)', run.out)

    def test_go_with_no_module_below_stays_at_the_target(self):
        run = self.ask({'main.go': 'package main\n'}, census('go'))
        self.assertEqual(self.installs(run), ('true', 'true', 'false'))
        self.assertEqual(len(run.logged('print-languages.all').splitlines()), 1)

    def test_several_targets_add_up_to_one_install_plan(self):
        files = {
            'web/package.json': '{}',
            'web/package-lock.json': '{}',
            'alpha/go.mod': 'module x/alpha\n',
            'beta/go.mod': 'module x/beta\n',
            'beta/sub/go.mod': 'module x/beta/sub\n',
        }
        shutil.rmtree(self.tmp / 'repo', ignore_errors=True)
        repo = git_repo(self.tmp / 'repo', files)
        self.work = self.make_work(['.', 'alpha', 'beta', 'beta/sub'])
        docs = self.tmp / 'census'
        docs.mkdir()
        (docs / 'repo.json').write_text(census('go', 'ts'))
        (docs / 'alpha.json').write_text(census('go'))
        (docs / 'beta.json').write_text(census('go'))
        (docs / 'sub.json').write_text(census('go'))
        run = self.run_step(CENSUS_STEP, repo, {'WORK': str(self.work), 'CENSUS_DIR': str(docs)})
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            [line.split()[0] for line in run.logged('print-languages.all').splitlines()],
            ['repo', 'repo', 'alpha', 'beta', 'sub'],
        )
        self.assertEqual(
            (run.outputs['analyze'], run.outputs['go'], run.outputs['ts']), ('true', 'true', 'true')
        )
        self.assertEqual(run.outputs['go_dirs'], 'alpha\nbeta\nbeta/sub')
        self.assertEqual(run.outputs['npm_dirs'], 'web')
        for i in range(4):
            self.assertEqual((self.work / str(i) / 'analyze').read_text(), 'true\n')
        self.assertEqual((self.work / '0' / 'npm_dirs').read_text(), 'web\n')
        self.assertEqual((self.work / '1' / 'npm_dirs').read_text(), '')

    def test_every_later_step_waits_for_the_census(self):
        names = step_names(DEADSET_CI, 'analyze')
        gated = {
            'Setup Node.js': "${{ steps.census.outputs.ts == 'true' }}",
            INSTALL_STEP: "${{ steps.census.outputs.analyze == 'true' }}",
            STEP: "${{ steps.census.outputs.analyze == 'true' }}",
        }
        for name in names[names.index(CENSUS_STEP) + 1 :]:
            with self.subTest(step=name):
                if name in gated:
                    self.assertEqual(analyze_step(name)['if'], gated[name])
                else:
                    self.assertIs(analyze_step(name).get('continue-on-error'), expr2=True)
        self.assertNotIn('continue-on-error', analyze_step(CENSUS_STEP))


class Analyze(Harness):
    def setUp(self):
        super().setUp()
        self.repo = committed_repo(self.tmp / 'repo', {'go.mod': 'module x\n'})
        self.work = self.make_work(['.'])
        self.sarif = self.work / '0' / 'report.sarif'

    def analyze(self, deadset: bool = True, **env: str) -> StepRun:
        """The step over the work folder's one target, TARGET, reading the npm projects NPM_DIRS."""
        (self.work / '0' / 'target').write_text(env.pop('TARGET', '.') + '\n')
        npm = env.pop('NPM_DIRS', '')
        (self.work / '0' / 'npm_dirs').write_text(npm + '\n' if npm else '')
        merged = {'EXIT_CODE': 'on', 'WORK': str(self.work), 'REPORT_ONLY': '[]', **env}
        return self.run_step(STEP, self.repo, merged, deadset=deadset)

    def assert_failed(self, run: StepRun, message: str) -> None:
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn(f'::error::deadset {message}', run.out)

    def test_the_step_is_the_job_gate(self):
        step = analyze_step(STEP)
        self.assertNotIn('continue-on-error', step)
        self.assertNotIn(MARKER, step['run'])
        names = step_names(DEADSET_CI, 'analyze')
        after_setup = names[names.index(INSTALL_STEP) + 1 :]
        hard = [n for n in after_setup if analyze_step(n).get('continue-on-error') is not True]
        self.assertEqual(hard, [STEP])

    def test_no_run_block_inlines_an_expression(self):
        for step in job_steps(DEADSET_CI, 'analyze'):
            with self.subTest(step=step.get('name')):
                self.assertNotIn('${{', step.get('run', ''))

    def test_one_run_covers_every_language_and_flags_only_the_report_formats(self):
        run = self.analyze()
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            run.logged('argv').splitlines(),
            [
                'analyze',
                '--target=.',
                f'--central={self.work}/0/central.json',
                '--formats=text,sarif',
                f'--sarif={self.sarif}',
                '--exit-code=on',
            ],
        )

    def test_the_exit_code_input_reaches_deadset(self):
        run = self.analyze(EXIT_CODE='off')
        self.assertIn('--exit-code=off', run.logged('argv').splitlines())

    def test_the_resolved_kind_is_printed(self):
        run = self.analyze()
        self.assertIn('target.kind library (central)\n', run.out)
        self.assertEqual(
            run.logged('print-config').splitlines(),
            ['print-config', '--target=.', f'--central={self.work}/0/central.json'],
        )

    def test_every_nonzero_exit_fails_with_its_own_message(self):
        cases = {
            '1': 'reported dead code at .',
            '2': 'refused the run at . (exit 2)',
            '3': 'produced no answer at . (exit 3)',
            '4': 'exited 4 at ., which is no verdict',
        }
        for rc, message in cases.items():
            with self.subTest(rc=rc):
                self.assert_failed(self.analyze(DEADSET_RC=rc), message)

    def test_only_a_run_that_reached_a_verdict_is_recorded_for_the_upload(self):
        verdict = self.work / '0' / 'verdict'
        for rc, recorded in (('0', True), ('1', True), ('2', False), ('3', False), ('4', False)):
            with self.subTest(rc=rc):
                verdict.unlink(missing_ok=True)
                self.sarif.unlink(missing_ok=True)
                self.analyze(DEADSET_RC=rc, DEADSET_SARIF='always')
                self.assertTrue(self.sarif.is_file())
                self.assertEqual(verdict.is_file() and verdict.read_text() == 'true\n', recorded)

    def test_an_analysis_that_finds_no_program_fails(self):
        run = self.analyze(DEADSET_RC='3', ANALYZE_ERR=TS_NO_PROGRAM)
        self.assert_failed(run, 'produced no answer at . (exit 3)')
        self.assertIn(TS_NO_PROGRAM, run.out)
        self.assertNotIn('::notice::', run.out)

    def test_a_complete_run_without_its_sarif_report_fails(self):
        for rc in ('0', '1'):
            with self.subTest(rc=rc):
                run = self.analyze(DEADSET_RC=rc, DEADSET_SARIF='0')
                self.assert_failed(run, f'exited {rc} at . but wrote no SARIF report')
                self.assertIn('cannot reach code scanning', run.out)
        self.sarif.write_text('')
        self.assert_failed(
            self.analyze(DEADSET_SARIF='0'), 'exited 0 at . but wrote no SARIF report'
        )

    def test_a_missing_deadset_fails_and_names_the_install_step(self):
        run = self.analyze(deadset=False)
        self.assert_failed(run, 'is not on PATH')
        self.assertIn('Check the Install deadset step above', run.out)

    def test_the_analysis_never_calls_go(self):
        run = self.analyze()
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(run.logged('go'), '')

    def test_a_configuration_file_below_the_root_fails_and_the_analysis_still_runs(self):
        for name in (
            'deadset.json',
            'deadset-ignore.json',
            'deadset-baseline.json',
            'deadset-edges.json',
        ):
            with self.subTest(name=name):
                shutil.rmtree(self.tmp / 'repo')
                self.repo = committed_repo(
                    self.tmp / 'repo',
                    {'go.mod': 'module x\n', 'deadset.json': '{}', f'web/{name}': '{}'},
                )
                run = self.analyze(NPM_DIRS='.\nweb')
                self.assertEqual(run.rc, 1, run.out)
                self.assertIn(f'::error file=web/{name}::web/{name} is never read', run.out)
                self.assertNotIn('file=deadset.json', run.out)
                self.assertNotEqual(run.logged('argv'), '')

    def test_a_misplaced_file_is_named_from_the_repository_root(self):
        self.repo = committed_repo(self.tmp / 'repo', {'yamlenv/web/deadset.json': '{}'})
        run = self.analyze(TARGET='yamlenv', NPM_DIRS='web')
        self.assertIn('::error file=yamlenv/web/deadset.json::', run.out)
        self.assertIn('at the target root, yamlenv, only', run.out)

    def targets(self, *targets: str, **env: str) -> StepRun:
        """The step over the given targets, each a folder of the repository."""
        self.repo = committed_repo(
            self.tmp / 'many', {f'{t}/go.mod': 'module x\n' for t in targets}
        )
        self.work = self.make_work(list(targets))
        merged = {'EXIT_CODE': 'on', 'WORK': str(self.work), 'REPORT_ONLY': '[]', **env}
        return self.run_step(STEP, self.repo, merged)

    def test_every_target_runs_and_the_step_fails_after_the_last_when_one_failed(self):
        run = self.targets('alpha', 'beta', 'gamma', DEADSET_RC_beta='2')
        self.assertEqual(run.rc, 1, run.out)
        self.assertEqual(
            [line.split()[0] for line in run.logged('argv.all').splitlines()],
            ['alpha', 'beta', 'gamma'],
        )
        self.assertIn('::error::deadset refused the run at beta (exit 2)', run.out)
        for target in ('alpha', 'beta', 'gamma'):
            self.assertIn(f'::group::deadset at {target}\n', run.out)
        self.assertEqual(self.targets('alpha', 'beta').rc, 0)

    def test_a_target_not_analyzed_is_skipped(self):
        self.repo = committed_repo(self.tmp / 'skip', {'alpha/go.mod': '', 'beta/go.mod': ''})
        self.work = self.make_work(['alpha', 'beta'])
        (self.work / '0' / 'analyze').write_text('false\n')
        run = self.run_step(
            STEP, self.repo, {'EXIT_CODE': 'on', 'WORK': str(self.work), 'REPORT_ONLY': '[]'}
        )
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            [line.split()[0] for line in run.logged('argv.all').splitlines()], ['beta']
        )

    def test_a_report_only_target_reports_its_findings_without_failing(self):
        run = self.targets('alpha', 'beta', DEADSET_RC_beta='1', REPORT_ONLY='["beta", "delta"]')
        self.assertEqual(run.rc, 0, run.out)
        self.assertIn(
            '::warning::deadset reported dead code at beta, listed above. The target is report-only',
            run.out,
        )
        run = self.targets('alpha', 'beta', DEADSET_RC_alpha='1', REPORT_ONLY='["beta"]')
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::deadset reported dead code at alpha', run.out)

    def test_a_report_only_target_still_fails_without_an_answer(self):
        for rc in ('2', '3', '4'):
            with self.subTest(rc=rc):
                run = self.targets('beta', DEADSET_RC_beta=rc, REPORT_ONLY='["beta"]')
                self.assertEqual(run.rc, 1, run.out)
                self.assertNotIn('::warning::', run.out)

    def test_the_upload_takes_only_the_targets_whose_run_reached_a_verdict(self):
        self.repo = committed_repo(
            self.tmp / 'shared', {f'{t}/go.mod': 'module x\n' for t in ('alpha', 'beta', 'gamma')}
        )
        self.work = self.make_work(['alpha', 'beta', 'gamma'])
        (self.work / '2' / 'analyze').write_text('false\n')
        env = {'EXIT_CODE': 'on', 'WORK': str(self.work), 'REPORT_ONLY': '[]'}
        analyzed = self.run_step(
            STEP, self.repo, {**env, 'DEADSET_RC_beta': '3', 'DEADSET_SARIF': 'always'}
        )
        self.assertEqual(analyzed.rc, 1, analyzed.out)
        self.assertTrue((self.work / '1' / 'report.sarif').is_file())
        run = self.run_step('Prepare SARIF', self.tmp, {'WORK': str(self.work)})
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            sorted(p.name for p in Path(run.outputs['batch-1']).iterdir()), ['0.sarif']
        )
        self.assertIn('::notice::No verdict was recorded for deadset at beta', run.out)
        self.assertNotIn('gamma', run.out)

    def test_a_report_only_target_with_nothing_to_report_is_named(self):
        run = self.targets('beta', REPORT_ONLY='["beta"]')
        self.assertEqual(run.rc, 0, run.out)
        self.assertIn(
            '::notice::deadset reports nothing at beta, so it can leave the report-only list.',
            run.out,
        )
        # A finding below the failing severity exits 0 too, and keeps the target on the list.
        run = self.targets('beta', REPORT_ONLY='["beta"]', DEADSET_RESULTS='1')
        self.assertEqual(run.rc, 0, run.out)
        self.assertNotIn('::notice::', run.out)
        run = self.targets('beta', DEADSET_RESULTS='1')
        self.assertNotIn('::notice::', run.out)

    def test_a_module_folder_keeps_its_own_deadset_files(self):
        self.repo = committed_repo(
            self.tmp / 'mods',
            {
                'mod/go.mod': 'module x/mod\n',
                'mod/x.go': 'package mod\n',
                'mod/deadset.json': '{}',
                'half/go.mod': 'module web-ignore\n',
                'half/deadset.json': '{}',
            },
        )
        run = self.analyze(NPM_DIRS='mod\nhalf')
        self.assertEqual(run.rc, 1, run.out)
        self.assertNotIn('file=mod/deadset.json', run.out)
        self.assertIn('::error file=half/deadset.json::half/deadset.json is never read', run.out)

    def test_a_state_other_than_true_or_false_fails(self):
        (self.work / '0' / 'analyze').write_text('maybe\n')
        run = self.analyze()
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::the census left maybe, not true or false, for target 0', run.out)
        self.assertEqual(run.logged('argv'), '')

    def test_a_count_that_is_not_positive_fails(self):
        for count in ('0', '', 'x'):
            with self.subTest(count=count):
                (self.work / 'count').write_text(count + '\n')
                run = self.analyze()
                self.assertEqual(run.rc, 1, run.out)
                self.assertIn('not a positive number', run.out)

    def test_a_target_whose_state_cannot_be_read_fails(self):
        (self.work / '0' / 'analyze').unlink()
        self.assertNotEqual(self.analyze().rc, 0)
        self.work = self.make_work(['.'])
        (self.work / '0' / 'npm_dirs').unlink()
        run = self.run_step(
            STEP, self.repo, {'EXIT_CODE': 'on', 'WORK': str(self.work), 'REPORT_ONLY': '[]'}
        )
        self.assertEqual(run.rc, 1, run.out)
        self.assertIn('::error::the npm projects at . are unknown', run.out)


def pinned_install(package: str, version: str, toolchain: str) -> list[str]:
    """The go calls install_pinned makes, as GO_STUB logs them."""
    return [
        f'mod init install GOTOOLCHAIN={toolchain}',
        f'get {package}@{version} GOTOOLCHAIN={toolchain}',
        f'install {package} GOTOOLCHAIN={toolchain}',
    ]


class InstallSteps(Harness):
    version = WORKFLOW_ENV['DEADSET_VERSION']

    def stub(self, deadset: bool = True) -> None:
        super().stub(deadset)
        write_exec(self.bin / 'git', GIT_STUB)

    def install(self, **env: str) -> StepRun:
        """The install step with nothing in scope but what env names."""
        defaults = {'GO': 'false', 'TS': 'false', 'GO_DIRS': '', 'NPM_DIRS': '', 'RETRY_SLEEP': '0'}
        return self.run_step(INSTALL_STEP, self.tmp, {**defaults, **env})

    def test_deadset_installs_alone_at_its_pin_before_the_census(self):
        run = self.run_step('Install deadset', self.tmp, {'GO': 'true', 'TS': 'true'})
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            run.logged('go').splitlines(),
            pinned_install(f'{DEADSET}/cmd/deadset', self.version, 'auto'),
        )
        self.assertEqual(run.logged('npm'), '')
        self.assertIn('GOTOOLCHAIN=auto', run.github_env.splitlines())

    def test_go_installs_land_in_the_job_temp_bin_on_the_path(self):
        run = self.run_step('Install deadset', self.tmp, {'GOBIN': '/usr/local/bin'})
        self.assertEqual(run.rc, 0, run.out)
        gobin = str(self.runner_temp / 'bin')
        self.assertIn(f'GOBIN={gobin}', run.github_env.splitlines())
        self.assertEqual(run.github_path.splitlines(), [gobin])

    def test_the_worker_is_packed_from_deadset_s_own_tag_outside_the_workspace(self):
        run = self.install(TS='true')
        self.assertEqual(run.rc, 0, run.out)
        (work,) = self.runner_temp.iterdir()
        self.assertEqual(
            run.logged('git').splitlines(),
            [
                f'clone --quiet --depth 1 --branch {self.version} https://github.com/cplieger/deadset.git {work}/deadset'
            ],
        )
        self.assertEqual(
            run.logged('npm').splitlines(),
            [
                'npm ci --ignore-scripts --no-audit --no-fund',
                f'npm version --no-git-tag-version {self.version.removeprefix("v")}',
                f'npm pack --loglevel=warn --pack-destination {work}',
                f'npm install --global --ignore-scripts --no-audit --no-fund {work}/worker.tgz',
            ],
        )
        self.assertEqual(run.logged('go'), '')

    def test_only_what_is_in_scope_is_installed(self):
        for name in ('alpha', 'beta', 'web', 'ui'):
            (self.tmp / name).mkdir()
        run = self.install(GO='true', GO_DIRS='alpha\nbeta')
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(run.logged('go-dir').splitlines(), ['alpha mod', 'beta mod'])
        self.assertEqual((run.logged('npm'), run.logged('git')), ('', ''))
        run = self.install(TS='true', NPM_DIRS='web\nui')
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(
            run.logged('npm').splitlines()[4:],
            [
                f'{d} ci --ignore-scripts --allow-git=none --no-audit --no-fund'
                for d in ('web', 'ui')
            ],
        )

    def test_a_transient_go_failure_is_retried(self):
        env = {'GO': 'true', 'TS': 'false', 'GO_DIRS': '.', 'NPM_DIRS': '', 'RETRY_SLEEP': '0'}
        for step, call in (('Install deadset', 'get '), (INSTALL_STEP, 'mod download')):
            with self.subTest(step=step, call=call):
                run = self.run_step(step, self.tmp, {**env, 'GO_FAIL_ONCE': call})
                self.assertEqual(run.rc, 0, run.out)
                self.assertIn('attempt 1/4 failed', run.out)
                calls = [c for c in run.logged('go').splitlines() if c.startswith(call)]
                self.assertEqual(len(calls), 2, calls)
                self.assertEqual(calls[0], calls[1])
                run = self.run_step(step, self.tmp, {**env, 'GO_FAIL': call})
                self.assertNotEqual(run.rc, 0)
                calls = [c for c in run.logged('go').splitlines() if c.startswith(call)]
                self.assertEqual(len(calls), 4, calls)
                self.assertIn('failed after 4 attempts', run.out)

    def test_a_transient_failure_of_a_worker_download_is_retried(self):
        for env, log, call in (
            ({'GIT_FAIL_ONCE': '1'}, 'git', 'clone'),
            ({'NPM_FAIL_ONCE': 'ci '}, 'npm', 'npm ci '),
            ({'NPM_FAIL_ONCE': 'install '}, 'npm', 'npm install '),
        ):
            with self.subTest(call=call):
                run = self.install(TS='true', **env)
                self.assertEqual(run.rc, 0, run.out)
                self.assertIn('attempt 1/4 failed', run.out)
                calls = [c for c in run.logged(log).splitlines() if c.startswith(call)]
                self.assertEqual(len(calls), 2, calls)

    def test_a_failed_build_stops_the_job_without_a_retry(self):
        for call, calls in (('mod init', 1), ('install ', 3)):
            with self.subTest(step='Install deadset', call=call):
                run = self.run_step(
                    'Install deadset', self.tmp, {'GO_FAIL': call, 'RETRY_SLEEP': '0'}
                )
                self.assertNotEqual(run.rc, 0)
                self.assertEqual(len(run.logged('go').splitlines()), calls, run.logged('go'))
                self.assertNotIn('attempt', run.out)
        for call, calls in (('version ', 2), ('pack ', 3)):
            with self.subTest(step=INSTALL_STEP, call=call):
                run = self.install(TS='true', NPM_FAIL=call)
                self.assertNotEqual(run.rc, 0)
                self.assertEqual(len(run.logged('npm').splitlines()), calls, run.logged('npm'))
                self.assertNotIn('attempt', run.out)

    def test_a_failed_install_stops_the_job(self):
        (self.tmp / 'web').mkdir()
        for env in (
            {'NPM_DIRS': 'web', 'NPM_FAIL': 'ci '},
            {'TS': 'true', 'GIT_RC': '1'},
            {'TS': 'true', 'NPM_FAIL': 'ci '},
            {'TS': 'true', 'NPM_FAIL': 'install '},
        ):
            with self.subTest(env=env):
                self.assertNotEqual(self.install(**env).rc, 0)

    def test_deadset_is_installed_before_it_is_asked_and_its_worker_after(self):
        names = step_names(DEADSET_CI, 'analyze')
        order = [
            'Resolve targets',
            'Setup Go',
            'Setup Go (deadset only)',
            'Install deadset',
            CENSUS_STEP,
            'Setup Node.js',
            INSTALL_STEP,
            STEP,
        ]
        self.assertEqual([n for n in names if n in order], order)
        env = analyze_step(INSTALL_STEP)['env']
        self.assertEqual(
            env,
            {
                'CI_TOOLS': '${{ runner.temp }}/cplieger-ci/scripts',
                'GO': '${{ steps.census.outputs.go }}',
                'TS': '${{ steps.census.outputs.ts }}',
                'GO_DIRS': '${{ steps.census.outputs.go_dirs }}',
                'NPM_DIRS': '${{ steps.census.outputs.npm_dirs }}',
            },
        )
        # The analysis reads each target's npm projects from its work folder.
        self.assertFalse({'GO_DIRS', 'NPM_DIRS'} & set(analyze_step(STEP)['env']))

    def test_both_steps_share_one_retry(self):
        found = [
            re.search(
                r'^ *retry\(\) \{\n.*?^ *\}$', analyze_step(s)['run'], re.MULTILINE | re.DOTALL
            )
            for s in ('Install deadset', INSTALL_STEP)
        ]
        self.assertTrue(all(found))
        self.assertEqual(found[0].group(0), found[1].group(0))


NEWER = 'v2.999.0'
PINNED_MAIN = """package main

import (
\t"fmt"
\t"runtime/debug"
)

func main() {
\tinfo, _ := debug.ReadBuildInfo()
\tfmt.Println(info.Main.Path, info.Main.Version)
}
"""


class StaleProxy(ThreadingHTTPServer):
    """A GOPROXY that names NEWER as the module's latest and serves no go.mod for it.

    The go command fails reading that go.mod as it fails when sum.golang.org
    has no record of a fresh tag yet: either way NEWER's go.mod is unverifiable.
    """

    def __init__(self, root: Path, module: str, version: str):
        self.root, self.requests = root.resolve(), []
        base = root / module / '@v'
        base.mkdir(parents=True)
        gomod = f'module {module}\n\ngo 1.21\n'
        (base / f'{version}.info').write_text(json.dumps({'Version': version}))
        (base / f'{version}.mod').write_text(gomod)
        with zipfile.ZipFile(base / f'{version}.zip', 'w') as z:
            prefix = f'{module}@{version}/'
            z.writestr(prefix + 'go.mod', gomod)
            z.writestr(f'{prefix}cmd/deadset/main.go', PINNED_MAIN)
        (base / 'list').write_text(f'{version}\n{NEWER}\n')
        (base / f'{NEWER}.info').write_text(json.dumps({'Version': NEWER}))
        (root / module / '@latest').write_text(json.dumps({'Version': NEWER}))
        super().__init__(('127.0.0.1', 0), StaleProxyHandler)

    @property
    def url(self) -> str:
        return f'http://127.0.0.1:{self.server_address[1]}'


class StaleProxyHandler(BaseHTTPRequestHandler):
    server: StaleProxy

    def do_GET(self):
        self.server.requests.append(self.path)
        path = (self.server.root / self.path.lstrip('/')).resolve()
        if not path.is_relative_to(self.server.root) or not path.is_file():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


GO = shutil.which('go')


# CI must run these, so a runner without Go fails them instead of skipping.
@unittest.skipUnless(GO or os.environ.get('CI'), 'go is not installed')
class PinnedInstallWhileANewerTagIsUnserved(Harness):
    """Install deadset against a proxy that lists a newer version it cannot serve."""

    def setUp(self):
        self.assertTrue(GO, 'go is not on PATH')
        super().setUp()
        self.version = WORKFLOW_ENV['DEADSET_VERSION']
        self.proxy = StaleProxy(self.tmp / 'proxy', DEADSET, self.version)
        threading.Thread(target=self.proxy.serve_forever, daemon=True).start()
        self.addCleanup(self.proxy.server_close)
        self.addCleanup(self.proxy.shutdown)
        self.gobin = self.runner_temp / 'bin'
        gocache = subprocess.run([GO, 'env', 'GOCACHE'], capture_output=True, text=True)
        self.go_env = {
            'PATH': os.pathsep.join([str(Path(GO).resolve().parent), '/usr/bin', '/bin']),
            'GOPATH': str(self.tmp / 'gopath'),
            'GOBIN': str(self.gobin),
            'GOCACHE': gocache.stdout.strip() or str(self.tmp / 'gocache'),
            'GOFLAGS': '-modcacherw',
            'GOPROXY': self.proxy.url,
            'GOSUMDB': 'off',
            'GOTOOLCHAIN': 'local',
            'GOENV': 'off',
            'RETRY_SLEEP': '0',
        }

    def test_the_old_go_install_at_the_pin_fails_on_this_proxy(self):
        run = self.run_body(
            f'go install {DEADSET}/cmd/deadset@{self.version}\n', self.tmp, self.go_env
        )
        self.assertNotEqual(run.rc, 0, run.out)
        self.assertIn('loading deprecation', run.out)

    def test_deadset_installs_at_its_pin(self):
        env = {**self.go_env, 'GOBIN': str(self.tmp / 'gobin')}
        run = self.run_step('Install deadset', self.tmp, env)
        self.assertEqual(run.rc, 0, run.out)
        stamped = subprocess.run([self.gobin / 'deadset'], capture_output=True, text=True)
        self.assertEqual(stamped.stdout.split(), [DEADSET, self.version])
        newer = [p for p in self.proxy.requests if NEWER in p]
        self.assertTrue(newer, 'the step never asked for the newer version')


class Pins(unittest.TestCase):
    def test_the_one_pin_has_one_home_renovate_reads(self):
        found = [m.groupdict() for m in RENOVATE_PIN.finditer(DEADSET_CI.read_text())]
        env = load(DEADSET_CI)['env']
        self.assertEqual(list(env), ['DEADSET_VERSION'])
        self.assertEqual(
            found,
            [
                {
                    'datasource': 'go',
                    'dep': DEADSET,
                    'var': 'DEADSET_VERSION',
                    'ver': env['DEADSET_VERSION'],
                }
            ],
        )
        for path in WORKFLOWS.glob('*.y*ml'):
            if path == DEADSET_CI:
                continue
            with self.subTest(workflow=path.name):
                self.assertNotIn('cplieger/deadset', path.read_text())


def sarif_run(*uris: str) -> dict:
    """A run as deadset writes one: every language's results together, under an id that names the languages."""

    def location(uri: str) -> dict:
        return {'physicalLocation': {'artifactLocation': {'uri': uri, 'uriBaseId': '%SRCROOT%'}}}

    return {
        'tool': {'driver': {'name': 'deadset', 'version': '1.0.0', 'semanticVersion': '1.0.0'}},
        'automationDetails': {'id': 'deadset/go+ts/'},
        'originalUriBaseIds': {'%SRCROOT%': {'description': {'text': 'The target root.'}}},
        'results': [
            {
                'ruleId': 'DS1002',
                'locations': [location(u)],
                'relatedLocations': [location(f'sub/{u}')],
            }
            for u in uris
        ],
    }


SARIF = {'version': '2.1.0', 'runs': [sarif_run('x.go', 'web/a.ts')]}


def run_key(sarif_run: dict) -> str:
    """Two runs with one key in one upload are refused: https://github.com/github/codeql-action/blob/v4.38.3/src/sarif/index.ts (createRunKey)."""
    driver = sarif_run['tool']['driver']
    keys = ('name', 'fullName', 'version', 'semanticVersion', 'guid')
    automation = (sarif_run.get('automationDetails') or {}).get('id')
    return json.dumps([*(driver.get(k) for k in keys), automation])


def uris(sarif_run: dict) -> list[str]:
    return [
        place['physicalLocation']['artifactLocation']['uri']
        for result in sarif_run['results']
        for place in (*result['locations'], *result['relatedLocations'])
    ]


class Sarif(Harness):
    def prepare_all(
        self, reports: dict[str, dict | None], no_verdict: tuple[str, ...] = ()
    ) -> StepRun:
        """Prepare SARIF over one target per entry, with that SARIF report or none; each report is
        from a run that reached a verdict, except those of the targets in no_verdict."""
        work = self.make_work(list(reports))
        for i, (target, sarif) in enumerate(reports.items()):
            if sarif is not None:
                (work / str(i) / 'report.sarif').write_text(json.dumps(sarif))
                if target not in no_verdict:
                    (work / str(i) / 'verdict').write_text('true\n')
        run = self.run_step('Prepare SARIF', self.tmp, {'WORK': str(work)})
        self.assertEqual(run.rc, 0, run.out)
        return run

    def prepare(self, target: str, sarif: dict | None = SARIF) -> StepRun:
        return self.prepare_all({target: sarif})

    def uploaded(self, run: StepRun) -> list[dict]:
        folder = Path(run.outputs['batch-1'])
        self.assertNotIn('batch-2', run.outputs)
        return [json.loads(p.read_text()) for p in sorted(folder.iterdir())]

    def test_a_root_report_is_uploaded_under_one_category(self):
        (doc,) = self.uploaded(self.prepare('.'))
        (got,) = doc['runs']
        self.assertEqual(got, {**SARIF['runs'][0], 'automationDetails': {'id': 'deadset/'}})

    def test_a_nested_report_gets_its_own_category_and_repository_paths(self):
        (doc,) = self.uploaded(self.prepare('yamlenv'))
        (got,) = doc['runs']
        self.assertEqual(got['automationDetails'], {'id': 'deadset/yamlenv/'})
        self.assertEqual(
            uris(got),
            ['yamlenv/x.go', 'yamlenv/sub/x.go', 'yamlenv/web/a.ts', 'yamlenv/sub/web/a.ts'],
        )

    def test_every_target_report_goes_in_one_upload_with_no_run_key_twice(self):
        run = self.prepare_all({'.': SARIF, 'alpha': None, 'beta': SARIF, 'beta/web': SARIF})
        docs = self.uploaded(run)
        self.assertEqual(len(docs), 3)
        ids = [r['automationDetails']['id'] for d in docs for r in d['runs']]
        self.assertEqual(sorted(set(ids)), ['deadset/', 'deadset/beta/', 'deadset/beta/web/'])
        keys = [run_key(r) for d in docs for r in d['runs']]
        self.assertEqual(len(set(keys)), len(keys))

    def test_categories_the_uploader_reads_as_one_in_two_uploads_are_named(self):
        for first, second in (('a-b', 'a_b'), ('Foo', 'foo')):
            with self.subTest(first=first, second=second):
                fill = {f'm{i:02}': SARIF for i in range(19)}
                run = self.prepare_all({first: SARIF, **fill, second: SARIF})
                self.assertEqual(sorted(run.outputs), ['batch-1', 'batch-2'])
                self.assertEqual(
                    [p.name for p in Path(run.outputs['batch-2']).iterdir()], ['20.sarif']
                )
                self.assertIn(
                    f'::error::the upload action refuses the batch that holds {second}, since {first}, in an earlier upload',
                    run.out,
                )

    def test_alike_categories_in_one_upload_are_not_named(self):
        run = self.prepare_all({'a-b': SARIF, 'Foo': SARIF, 'a_b': SARIF, 'foo': SARIF})
        self.assertEqual(len(self.uploaded(run)), 4)
        self.assertNotIn('::error::', run.out)

    def test_a_run_that_ended_without_a_report_uploads_nothing(self):
        self.assertNotIn('batch-1', self.prepare('.', sarif=None).outputs)

    def test_a_report_from_a_run_with_no_verdict_stays_out_of_the_upload(self):
        run = self.prepare_all({'.': SARIF, 'm1': SARIF}, no_verdict=('m1',))
        (doc,) = self.uploaded(run)
        self.assertEqual({r['automationDetails']['id'] for r in doc['runs']}, {'deadset/'})
        self.assertIn(
            '::notice::No verdict was recorded for deadset at m1, so its SARIF report is skipped and its code scanning alerts stay as they were.',
            run.out,
        )
        run = self.prepare_all({'.': SARIF}, no_verdict=('.',))
        self.assertNotIn('batch-1', run.outputs)
        self.assertIn(
            'No run that reached a verdict wrote a SARIF report, so there is nothing to upload.',
            run.out,
        )

    def test_the_reports_go_up_in_batches_of_at_most_twenty_runs(self):
        run = self.prepare_all({'.': SARIF, **{f'm{i:02}': SARIF for i in range(44)}})
        self.assertEqual(sorted(run.outputs), ['batch-1', 'batch-2', 'batch-3'])
        sizes = [
            sum(len(json.loads(f.read_text())['runs']) for f in Path(run.outputs[b]).iterdir())
            for b in ('batch-1', 'batch-2', 'batch-3')
        ]
        self.assertEqual(sizes, [20, 20, 5])

    def test_more_batches_than_upload_steps_fail_the_step_naming_them(self):
        work = self.make_work([f'm{i:02}' for i in range(81)])
        for i in range(81):
            (work / str(i) / 'report.sarif').write_text(json.dumps(SARIF))
            (work / str(i) / 'verdict').write_text('true\n')
        run = self.run_step('Prepare SARIF', self.tmp, {'WORK': str(work)})
        self.assertEqual(run.rc, 1, run.out)
        self.assertEqual(sorted(run.outputs), ['batch-1', 'batch-2', 'batch-3', 'batch-4'])
        self.assertIn('need 5 uploads of at most 20 runs', run.out)

    def test_each_batch_has_its_upload_step(self):
        names = step_names(DEADSET_CI, 'analyze')
        uploads = [n for n in names if n.startswith('Upload SARIF')]
        self.assertEqual(
            uploads,
            ['Upload SARIF (deadset)', *(f'Upload SARIF (deadset, batch {n})' for n in (2, 3, 4))],
        )
        steps = analyze_step('Prepare SARIF')['run']
        self.assertIn(f'steps={len(uploads)}', steps)
        for n, name in enumerate(uploads, start=1):
            upload = analyze_step(name)
            self.assertIn(f"steps.sarif.outputs.batch-{n} != ''", upload['if'])
            self.assertEqual(
                upload['with'], {'sarif_file': f'${{{{ steps.sarif.outputs.batch-{n} }}}}'}
            )

    def test_the_upload_never_gates_and_skips_where_it_cannot_land(self):
        prepare = analyze_step('Prepare SARIF')
        self.assertIs(prepare['continue-on-error'], expr2=True)
        self.assertIn('!cancelled()', prepare['if'])
        upload = analyze_step('Upload SARIF (deadset)')
        self.assertIs(upload['continue-on-error'], expr2=True)
        action, _, pin = upload['uses'].partition('@')
        self.assertEqual(action, 'github/codeql-action/upload-sarif')
        self.assertRegex(pin, SHA)
        for clause in (
            '!cancelled()',
            "steps.sarif.outputs.batch-1 != ''",
            "inputs.repository == ''",
            '!github.event.repository.private',
        ):
            self.assertIn(clause, upload['if'])
        # Each run names its category as its automationDetails id, so no category input.
        self.assertEqual(upload['with'], {'sarif_file': '${{ steps.sarif.outputs.batch-1 }}'})

    def test_the_report_is_requested(self):
        self.assertIn('--formats=text,sarif', analyze_step(STEP)['run'])


NPX_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$@" > "$STUB_LOG/npx"
exit "${NPX_RC:-0}"
"""

KNIP_CONFIGS = (
    'knip.json',
    'knip.jsonc',
    '.knip.json',
    '.knip.jsonc',
    'knip.ts',
    'knip.js',
    'knip.config.ts',
    'knip.config.js',
)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class KnipStep(Harness):
    def run_knip(self, files: dict[str, str], rc: str = '0') -> StepRun:
        work = self.tmp / 'work'
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir()
        for name, text in files.items():
            (work / name).write_text(text)
        write_exec(self.bin / 'npx', NPX_STUB)
        return self.run_body(workflow_step(TS_CI, KNIP_STEP)['run'], work, {'NPX_RC': rc})

    def test_the_step_is_soft_gated_and_runs_after_the_install(self):
        self.assertIs(workflow_step(TS_CI, KNIP_STEP).get('continue-on-error'), expr2=True)
        names = step_names(TS_CI)
        self.assertLess(names.index('Install deps'), names.index(KNIP_STEP))

    def test_every_config_location_enrolls_and_runs_only_the_four_checks(self):
        argv = ['--no-install', 'knip', '--include', 'cycles,unlisted,binaries,duplicates']
        argv.append('--no-config-hints')
        for name in KNIP_CONFIGS:
            with self.subTest(config=name):
                run = self.run_knip({'package.json': '{"name": "x"}', name: '{}'})
                self.assertEqual(run.rc, 0, run.out)
                self.assertEqual(run.logged('npx').splitlines(), argv)
        run = self.run_knip({'package.json': '{"name": "x", "knip": {}}'})
        self.assertEqual(run.logged('npx').splitlines(), argv)

    def test_a_package_without_a_config_skips(self):
        run = self.run_knip({'package.json': '{"name": "x"}'})
        self.assertEqual(run.rc, 0, run.out)
        self.assertEqual(run.logged('npx'), '')
        self.assertIn('no knip config; skipping', run.out)

    def test_a_finding_fails_and_records_the_step(self):
        run = self.run_knip({'package.json': '{"name": "x"}', 'knip.json': '{}'}, rc='1')
        self.assertEqual(run.rc, 1, run.out)
        self.assertEqual(run.recorded, 'knip\n')


class Replaced(unittest.TestCase):
    def test_no_language_workflow_runs_a_retired_tool(self):
        retired = re.compile(r'punused|deadcode|gopls|knip|XTOOLS_VERSION', re.IGNORECASE)
        self.assertEqual(retired.findall(GO_CI.read_text()), [])
        for step in load(TS_CI)['jobs']['validate']['steps']:
            if step.get('name') == KNIP_STEP:
                continue
            with self.subTest(step=step.get('name')):
                self.assertEqual(retired.findall(yaml.safe_dump(step)), [])

    def test_golangci_drops_only_the_linters_deadset_gates(self):
        linters = load(ROOT / '.golangci.yaml')['linters']
        self.assertEqual(linters['default'], 'standard')
        self.assertEqual(sorted(linters['disable']), ['ineffassign', 'unused'])
        self.assertNotIn('wastedassign', linters['enable'])
        self.assertIn('unparam', linters['enable'])

    def test_eslint_keeps_no_unused_vars(self):
        base = (ROOT / 'configs' / 'eslint.config.base.mjs').read_text()
        self.assertIn('"@typescript-eslint/no-unused-vars": [\n        "error"', base)


if __name__ == '__main__':
    unittest.main()
