"""Actions cache trust (CONTRIBUTING.md "Actions cache").

1. A job whose token can write, or that reads a secret, and every job of a run whose
   event GitHub counts as low-trust, runs with `cache-mode: none`: GitHub then refuses
   the job's token every cache restore and save, whatever action or tool asks.
2. A job that may restore Go modules gets them only from setup-go, and the next step
   is a hard `go mod verify`, which checks the cached source against the hashes
   recorded at download.
"""

from __future__ import annotations

import pathlib
import re
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
OWN = 'cplieger/ci/'
# GitHub's cache scopes (docs.github.com, "Dependency caching reference"): only
# TRUSTED events write the default branch's scope, and a pull_request or merge
# queue run reads its base and writes only its own ref's scope. Every other event,
# one not listed included, is low-trust here.
TRUSTED = {
    'push',
    'workflow_dispatch',
    'repository_dispatch',
    'delete',
    'registry_package',
    'page_build',
    'schedule',
}
OWN_SCOPE = {'pull_request', 'merge_group'}
# What each cache-mode lets the job's token do; an expression may grant anything.
ACCESS = {'none': set(), 'read': {'restore'}, 'write-only': {'save'}, 'write': {'restore', 'save'}}
EXPRESSION = re.compile(r'\$\{\{(.*?)\}\}', re.DOTALL)
# The secrets context, not a step id or name that holds the word.
SECRETS = re.compile(r'(?<![\w.-])secrets\b(?!-)')
GO_RUN = re.compile(r'(?:^|[\s;&|(])go\s')
STATUS = re.compile(r'\b(?:always|cancelled|failure)\(\)')
TEMP_PATH = re.compile(r'^\$\{\{ runner\.temp \}\}/[^$]+$')
GO_DIRS = {'GOPATH', 'GOMODCACHE', 'GOCACHE'}
# The Go settings that change which module graph a go command reads, or from where.
MODULE_ENV = {'GOWORK', 'GOFLAGS', 'GOMODCACHE', 'GOPATH', 'GOENV', 'GO111MODULE'}


def text(value) -> str:
    """A YAML value as the runner reads it."""
    if isinstance(value, bool):
        return str(value).lower()
    return '' if value is None else str(value)


def load(path: pathlib.Path) -> dict:
    return yaml.safe_load(path.read_text()) or {}


def triggers(doc: dict) -> set[str]:
    """The events a workflow runs on. PyYAML reads the key `on` as True."""
    on = doc.get('on', doc.get(True))
    return {on} if isinstance(on, str) else set(on or ())


def workflows(root: pathlib.Path) -> list[pathlib.Path]:
    """This repository's workflows and the templates every consumer runs."""
    return sorted(root.glob('.github/workflow*/*.y*ml'))


def callee(root: pathlib.Path, uses: str) -> pathlib.Path | None:
    """The workflow file in this tree a job's `uses:` calls, or None for another repo."""
    ref = uses.split('@', maxsplit=1)[0]
    ref = ref[len(OWN) :] if ref.startswith(OWN) else ref.removeprefix('./')
    return root / ref if ref.startswith('.github/workflows/') else None


def access(*modes) -> set[str]:
    """The cache access left after each declared cache-mode along a call chain."""
    left = {'restore', 'save'}
    for mode in modes:
        if mode is not None:
            left &= ACCESS.get(text(mode), {'restore', 'save'})
    return left


def writes(permissions) -> bool:
    if permissions is None or permissions == 'write-all':
        return True
    return isinstance(permissions, dict) and 'write' in permissions.values()


def reads_secret(*parts) -> bool:
    """Whether an expression reads the secrets context. GITHUB_TOKEN is judged by
    the permissions instead."""
    dumped = ''.join(yaml.safe_dump(p) for p in parts if p)
    return any(
        SECRETS.search(e.replace('secrets.GITHUB_TOKEN', '')) for e in EXPRESSION.findall(dumped)
    )


def uncapped_jobs(root: pathlib.Path) -> list[str]:
    """Every job reached from a workflow or template that must run with no cache
    access and could get some. A reusable workflow's job is judged under each caller:
    the run's events, the permissions it inherits when it declares none, and the
    cache-modes the callers declare."""
    found, seen = [], set()

    def walk(path, events, ceiling, caps, chain):
        key = (path, events, str(ceiling), caps)
        if key in seen:
            return
        seen.add(key)
        doc = load(path)
        for name, job in (doc.get('jobs') or {}).items():
            perms = job.get('permissions', doc.get('permissions', ceiling))
            # A job's own cache-mode overrides its workflow's; a caller's caps the callee.
            chain_modes = (*caps, job.get('cache-mode', doc.get('cache-mode')))
            where = f'{chain} {name}'
            if 'uses' in job:
                target = callee(root, job['uses'])
                if target:
                    walk(target, events, perms, chain_modes, f'{where} > {target.name}')
                elif access(*chain_modes):
                    found.append(
                        f'{where}: calls a workflow of another repository: set `cache-mode: none` on the job'
                    )
                continue
            low_trust = events - TRUSTED - OWN_SCOPE
            for mode in {
                text(doc.get('cache-mode', 'none')),
                text(job.get('cache-mode', 'none')),
            } - {'none'}:
                if low_trust:
                    found.append(
                        f'{where}: declares cache-mode {mode} on {", ".join(sorted(low_trust))}, which only none may'
                    )
            if low_trust:
                why = f'it runs on {", ".join(sorted(low_trust))}'
            elif writes(perms):
                why = (
                    f'its token has {perms}'
                    if perms
                    else 'it sets no permissions, so its token gets the default ones'
                )
            elif reads_secret(job, doc.get('env')):
                why = 'it reads a secret'
            else:
                continue
            left = access(*chain_modes)
            if left:
                found.append(
                    f'{where}: its token may {" and ".join(sorted(left))} Actions caches, and '
                    f'{why}: set `cache-mode: none` on the job'
                )

    for path in workflows(root):
        events = frozenset(triggers(load(path)) - {'workflow_call'})
        if events:
            walk(path, events, None, (), path.name)
    # A reusable workflow no root here calls can be called from anywhere, on any
    # event, so it is judged as low-trust.
    for path in workflows(root):
        if 'workflow_call' in triggers(load(path)) and not any(k[0] == path for k in seen):
            walk(path, frozenset({'an outside caller'}), None, (), f'{path.name} (no caller here)')
    return found


def go_cache_paths(root: pathlib.Path) -> list[str]:
    """actions/cache paths stay under runner.temp, and no workflow moves Go's own
    caches there, so no actions/cache entry can hold Go modules."""
    found = []
    for path in workflows(root):
        doc = load(path)
        envs = [doc.get('env')]
        for name, job in (doc.get('jobs') or {}).items():
            envs.append(job.get('env'))
            for step in job.get('steps') or []:
                envs.append(step.get('env'))
                if step.get('uses', '').split('@')[0] in ('actions/cache', 'actions/cache/restore'):
                    for line in text((step.get('with') or {}).get('path')).splitlines():
                        if line.strip() and not TEMP_PATH.match(line.strip()):
                            found.append(
                                f'{path.name} {name}: actions/cache path {line.strip()!r} '
                                'is not under ${{ runner.temp }}/'
                            )
        for env in envs:
            for key in sorted(set(env or ()) & GO_DIRS):
                found.append(f'{path.name}: sets {key}; Go caches keep their default directories')
    return found


def restores_go(doc: dict, job: dict, setup: dict) -> bool:
    if not setup.get('uses', '').startswith('actions/setup-go@'):
        return False
    if 'restore' not in access(job.get('cache-mode', doc.get('cache-mode'))):
        return False
    return text((setup.get('with') or {}).get('cache', True)).strip() != 'false'


def verified(setup: dict, verify: dict) -> list[str]:
    problems = []
    if text(verify.get('run')).strip() != 'go mod verify':
        problems.append('the next step is not exactly `go mod verify`')
    if verify.get('continue-on-error') or verify.get('working-directory') or 'shell' in verify:
        problems.append('its verify step is soft or runs somewhere else')
    cond, ok = verify.get('if'), f"steps.{setup.get('id')}.outcome == 'success'"
    if cond != setup.get('if') and not (
        setup.get('id') and cond in (f'${{{{ {ok} }}}}', f'${{{{ !cancelled() && {ok} }}}}')
    ):
        problems.append('its verify step runs under another condition than its setup')
    return problems


def module_env(step: dict) -> dict:
    return {k: v for k, v in (step.get('env') or {}).items() if k in MODULE_ENV}


def unverified_go_caches(root: pathlib.Path) -> list[str]:
    found = []
    for path in sorted(root.glob('.github/workflows/*.y*ml')):
        doc = load(path)
        for name, job in (doc.get('jobs') or {}).items():
            steps = job.get('steps') or []
            for i, setup in enumerate(steps):
                if not restores_go(doc, job, setup):
                    continue
                verify = steps[i + 1] if i + 1 < len(steps) else {}
                problems = verified(setup, verify)
                ok = f"steps.{verify.get('id')}.outcome == 'success'"
                for later in steps[i + 2 :]:
                    builds = GO_RUN.search(text(later.get('run')))
                    if builds and (
                        later.get('working-directory') != verify.get('working-directory')
                        or module_env(later) != module_env(verify)
                    ):
                        problems.append(
                            f'{later.get("name")!r} runs go in another directory or Go '
                            'environment than the verify step'
                        )
                    if (
                        (builds or 'uses' in later)
                        and STATUS.search(text(later.get('if')))
                        and (not verify.get('id') or ok not in text(later.get('if')))
                    ):
                        problems.append(f'{later.get("name")!r} can run after a failed verify step')
                found.extend(f'{path.name} {name}: {setup.get("name")!r}: {p}' for p in problems)
    return found


SETUP_GO = {'name': 'Setup Go', 'uses': 'actions/setup-go@x'}
VERIFY = {'name': 'Verify modules', 'run': 'go mod verify'}
READ = {'contents': 'read'}
WRITE = {'contents': 'read', 'id-token': 'write'}
NONE = {'cache-mode': 'none'}
STEP = {'run': 'true'}


def flow(jobs: dict, on=('pull_request',), **top) -> dict:
    return {'on': list(on), **top, 'jobs': jobs}


def job_names(found: list[str]) -> list[str]:
    return sorted({line.split(':')[0].split(' ')[-1] for line in found})


class CacheTrust(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def found(self, files: dict, check=uncapped_jobs) -> list[str]:
        self.n = getattr(self, 'n', 0) + 1
        root = self.tmp / str(self.n)
        for name, doc in files.items():
            (root / '.github' / name).parent.mkdir(parents=True, exist_ok=True)
            (root / '.github' / name).write_text(yaml.safe_dump(doc))
        return check(root)

    def test_every_job_with_a_write_token_or_a_secret_runs_without_the_cache(self):
        self.assertTrue(workflows(ROOT), 'no workflow to judge: wrong ROOT')
        self.assertEqual(uncapped_jobs(ROOT), [])

    def test_no_actions_cache_entry_can_hold_go_modules(self):
        self.assertEqual(go_cache_paths(ROOT), [])

    def test_every_restored_go_module_cache_is_verified_before_a_build(self):
        self.assertEqual(unverified_go_caches(ROOT), [])

    def test_a_job_is_judged_by_its_token_and_its_secrets(self):
        jobs = {
            'read': {
                'steps': [
                    {'name': 'Scan for secrets', 'id': 'scan-for-secrets', 'run': 'true'},
                    {
                        'run': 'echo ${{ secrets.GITHUB_TOKEN }} ${{ steps.scan-for-secrets.outcome }}'
                    },
                ]
            },
            'dot': {'steps': [{'env': {'T': '${{ secrets.PAT }}'}, 'run': 'true'}]},
            'bracket': {'steps': [{'run': "echo ${{ secrets['PAT'] }}"}]},
            'all': {'steps': [{'run': 'echo ${{ toJSON(secrets) }}'}]},
            'packages': {'permissions': {'packages': 'write'}, 'steps': [STEP]},
            'everything': {'permissions': 'write-all', 'steps': [STEP]},
            'read-mode': {'permissions': WRITE, 'cache-mode': 'read', 'steps': [STEP]},
            'save-mode': {'permissions': WRITE, 'cache-mode': 'write-only', 'steps': [STEP]},
            'expression': {
                'permissions': WRITE,
                'cache-mode': '${{ inputs.mode }}',
                'steps': [STEP],
            },
            'capped': {'permissions': WRITE, **NONE, 'steps': [STEP]},
        }
        found = self.found({'workflows/w.yaml': flow(jobs, permissions=READ)})
        self.assertEqual(
            job_names(found),
            [
                'all',
                'bracket',
                'dot',
                'everything',
                'expression',
                'packages',
                'read-mode',
                'save-mode',
            ],
        )
        self.assertIn('set `cache-mode: none` on the job', found[0])
        unset = self.found({'workflows/w.yaml': flow({'job': {'steps': [STEP]}})})
        self.assertIn('default ones', unset[0])
        env = flow({'job': {'steps': [STEP]}}, permissions=READ, env={'T': '${{ secrets.PAT }}'})
        self.assertIn('it reads a secret', self.found({'workflows/w.yaml': env})[0])
        whole = flow({'job': {'permissions': WRITE, 'steps': [STEP]}}, permissions=READ, **NONE)
        self.assertEqual(self.found({'workflows/w.yaml': whole}), [])

    def test_a_low_trust_event_allows_no_cache_and_no_opt_out(self):
        jobs = {'job': {'permissions': READ, 'steps': [STEP]}}
        for event in ('pull_request_target', 'workflow_run', 'issue_comment', 'some_new_event'):
            with self.subTest(event=event):
                found = self.found({'workflows/w.yaml': flow(jobs, on=(event,))})
                self.assertIn(f'it runs on {event}', found[0])
                self.assertEqual(
                    self.found({'workflows/w.yaml': flow(jobs, on=(event,), **NONE)}), []
                )
                for mode in ('read', 'write', 'write-only'):
                    # The job's value overrides the workflow's none.
                    opted = flow({'job': {**jobs['job'], 'cache-mode': mode}}, on=(event,), **NONE)
                    self.assertEqual(len(self.found({'workflows/w.yaml': opted})), 2)
                    # A workflow-level opt-out is refused even under a job's none.
                    opted = flow(
                        {'job': {**jobs['job'], **NONE}}, on=(event,), **{'cache-mode': mode}
                    )
                    self.assertIn(
                        f'declares cache-mode {mode}', self.found({'workflows/w.yaml': opted})[0]
                    )
        for event in ('push', 'schedule', 'pull_request', 'merge_group', 'workflow_dispatch'):
            with self.subTest(event=event):
                self.assertEqual(self.found({'workflows/w.yaml': flow(jobs, on=(event,))}), [])

    def test_a_reusable_workflow_is_judged_under_each_caller(self):
        callee = {'on': {'workflow_call': None}, 'jobs': {'job': {'steps': [STEP]}}}
        call = {'uses': 'cplieger/ci/.github/workflows/callee.yaml@x'}
        local = {'uses': './.github/workflows/callee.yaml'}
        files = {
            'workflows/callee.yaml': callee,
            'workflow-templates/read.yml': flow({'c': call}, permissions=READ),
            'workflow-templates/write.yml': flow(
                {'c': {**call, 'permissions': {'packages': 'write'}}}, permissions=READ
            ),
            'workflow-templates/capped.yml': flow(
                {'c': {**call, 'permissions': WRITE, **NONE}}, permissions=READ
            ),
            'workflows/target.yaml': flow(
                {'c': local}, on=('pull_request_target',), permissions=READ
            ),
            'workflows/run.yaml': flow(
                {'c': local}, on=('workflow_run',), permissions=READ, **NONE
            ),
        }
        found = self.found(files)
        self.assertEqual(
            sorted(line.split(' ')[0] for line in found), ['target.yaml', 'write.yml'], found
        )
        # A caller's cap holds when the callee asks for more, but a low-trust run
        # refuses the request itself (and GitHub would not start it under a cap).
        files['workflows/callee.yaml'] = {**callee, 'cache-mode': 'write'}
        self.assertEqual(
            sorted(line.split(' ')[0] for line in self.found(files)),
            ['run.yaml', 'target.yaml', 'target.yaml', 'write.yml'],
        )

    def test_a_reusable_workflow_without_a_caller_here_gets_default_permissions(self):
        callee = {'on': {'workflow_call': None}, 'jobs': {'job': {'steps': [STEP]}}}
        found = self.found({'workflows/callee.yaml': callee})
        self.assertEqual(len(found), 1)
        self.assertIn('no caller here', found[0])
        self.assertIn('it runs on an outside caller', found[0])
        other = flow({'c': {'uses': 'other/repo/.github/workflows/x.yaml@x'}}, permissions=READ)
        self.assertIn('another repository', self.found({'workflows/w.yaml': other})[0])
        capped = flow(
            {'c': {'uses': 'other/repo/.github/workflows/x.yaml@x', **NONE}}, permissions=READ
        )
        self.assertEqual(self.found({'workflows/w.yaml': capped}), [])

    def test_an_actions_cache_entry_stays_out_of_go_caches(self):
        def restore(path):
            return {'uses': 'actions/cache/restore@x', 'with': {'path': path, 'key': 'k'}}

        jobs = {
            'temp': {'steps': [restore('${{ runner.temp }}/debs')]},
            'home': {'steps': [restore('~/go/pkg/mod')]},
            'list': {'steps': [restore('${{ runner.temp }}/a\n~/.cache/go-build')]},
            'moved': {'env': {'GOMODCACHE': '${{ runner.temp }}/debs'}, 'steps': []},
        }
        found = self.found({'workflows/w.yaml': flow(jobs)}, check=go_cache_paths)
        self.assertEqual(len(found), 3, found)
        self.assertEqual(sum('GOMODCACHE' in f for f in found), 1)

    def test_each_way_a_go_cache_escapes_its_verify_is_found(self):
        cond = '${{ inputs.go }}'
        ok_if = "${{ !cancelled() && steps.v.outcome == 'success' }}"
        test = {'name': 'test', 'run': 'go test ./...'}
        jobs = {
            'ok': {'steps': [SETUP_GO, VERIFY, test]},
            'cold': {'steps': [{**SETUP_GO, 'with': {'cache': False}}, test]},
            'no-restore': {'cache-mode': 'write-only', 'steps': [SETUP_GO, test]},
            'missing': {'steps': [SETUP_GO, test]},
            'expression': {'steps': [{**SETUP_GO, 'with': {'cache': '${{ inputs.c }}'}}, test]},
            'echo': {'steps': [SETUP_GO, {'run': 'echo "go mod verify"'}]},
            'tolerant': {'steps': [SETUP_GO, {'run': 'go mod verify || true'}]},
            'builds': {'steps': [SETUP_GO, {'run': 'go build ./...\ngo mod verify'}]},
            'soft': {'steps': [SETUP_GO, {**VERIFY, 'continue-on-error': True}]},
            'elsewhere': {'steps': [SETUP_GO, {**VERIFY, 'working-directory': 'sub'}]},
            'condition': {'steps': [{**SETUP_GO, 'if': cond}, VERIFY]},
            'success': {
                'steps': [
                    {**SETUP_GO, 'id': 'go', 'if': cond},
                    {**VERIFY, 'if': "${{ !cancelled() && steps.go.outcome == 'success' }}"},
                ]
            },
            'failure': {
                'steps': [
                    {**SETUP_GO, 'id': 'go', 'if': cond},
                    {**VERIFY, 'if': "${{ steps.go.outcome == 'failure' }}"},
                ]
            },
            'directory': {'steps': [SETUP_GO, VERIFY, {**test, 'working-directory': 'sub'}]},
            'workspace': {'steps': [SETUP_GO, VERIFY, {**test, 'env': {'GOWORK': 'go.work'}}]},
            'same-env': {
                'steps': [
                    SETUP_GO,
                    {**VERIFY, 'env': {'GOWORK': 'off'}},
                    {**test, 'env': {'GOWORK': 'off', 'GO_TEST_TIMEOUT': '1m'}},
                ]
            },
            'always': {'steps': [SETUP_GO, VERIFY, {**test, 'if': '${{ !cancelled() }}'}]},
            'action': {'steps': [SETUP_GO, VERIFY, {'if': 'always()', 'uses': 'some/lint@x'}]},
            'guarded': {
                'steps': [
                    SETUP_GO,
                    {**VERIFY, 'id': 'v'},
                    {**test, 'if': ok_if},
                    {'if': ok_if, 'uses': 'some/lint@x'},
                    {'if': 'always()', 'run': 'test ! -f marker'},
                ]
            },
        }
        found = self.found({'workflows/w.yaml': flow(jobs)}, check=unverified_go_caches)
        self.assertEqual(
            sorted({line.split(' ')[1].rstrip(':') for line in found}),
            sorted(
                [
                    'missing',
                    'expression',
                    'echo',
                    'tolerant',
                    'builds',
                    'soft',
                    'elsewhere',
                    'condition',
                    'failure',
                    'directory',
                    'workspace',
                    'always',
                    'action',
                ]
            ),
        )


if __name__ == '__main__':
    sys.exit(unittest.main())
