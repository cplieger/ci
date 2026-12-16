"""Any run on a branch can write an Actions cache entry its later runs restore, so a
restore is untrusted input: a job holding a write token or a secret restores none, and
a restored Go module cache is checked against go.sum before any step builds from it."""

from __future__ import annotations

import pathlib
import re
import sys
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
LOCAL_ACTION = re.compile(r'^\./(?:\.cplieger-ci/)?(actions/[^@]+)$')
GO_COMMAND = re.compile(r'\bgo\s+(?!mod verify\b|work\b)[a-z]+')
SCRIPT_CALL = re.compile(r'\b(?:bash|sh|python3)\s+"?([^"\s]+)')
ALWAYS = re.compile(r'always\(\)|!\s*cancelled\(\)')


def off(value) -> bool:
    return value is False or value in ('false', '')


def after(setup: dict, verify: dict) -> bool:
    """Whether the verify step runs whenever its setup step does, or whenever it
    succeeded."""
    cond = verify.get('if')
    if cond == setup.get('if'):
        return True
    ok = f"steps.{setup.get('id')}.outcome == 'success'"
    return bool(setup.get('id')) and cond in (
        f'${{{{ {ok} }}}}',
        f'${{{{ !cancelled() && {ok} }}}}',
    )


def restores(step: dict) -> str | None:
    """What Actions cache the step restores, or None."""
    uses = step.get('uses', '').split('@')[0]
    w = step.get('with') or {}
    if uses == 'actions/setup-go' and not off(w.get('cache', True)):
        return 'the Go module and build caches'
    if uses in ('actions/cache', 'actions/cache/restore'):
        return 'an actions/cache entry'
    if uses == 'actions/setup-node' and not (
        off(w.get('cache', '')) and off(w.get('package-manager-cache', True))
    ):
        return 'the npm cache'
    if uses in ('actions/setup-python', 'actions/setup-java') and not off(w.get('cache', '')):
        return 'a package cache'
    if 'gha' in str(w.get('cache-from', '')):
        return 'BuildKit layers from the Actions cache'
    return None


def privileged(job: dict, workflow_permissions) -> str | None:
    """Why the job's token or environment is worth stealing, or None."""
    permissions = job.get('permissions', workflow_permissions)
    if permissions is None:
        return 'it sets no permissions, so its token gets the default ones'
    if permissions == 'write-all' or (
        isinstance(permissions, dict) and 'write' in permissions.values()
    ):
        return f'its token has {permissions}'
    secrets = sorted(set(re.findall(r'secrets\.(\w+)', yaml.safe_dump(job))) - {'GITHUB_TOKEN'})
    if secrets:
        return f'it reads {", ".join(secrets)}'
    return None


def steps_of(job: dict, root: pathlib.Path) -> list[dict]:
    """The job's steps, with each local composite action's steps in its place."""
    out = []
    for step in job.get('steps') or []:
        out.append(step)
        m = LOCAL_ACTION.match(step.get('uses', ''))
        if m:
            action = yaml.safe_load((root / m.group(1) / 'action.yml').read_text())
            out.extend(steps_of({'steps': action['runs'].get('steps', [])}, root))
    return out


def jobs(root: pathlib.Path):
    """(where, job, workflow permissions) for every job and composite action."""
    for path in sorted((root / '.github' / 'workflows').glob('*.y*ml')):
        doc = yaml.safe_load(path.read_text())
        for name, job in (doc.get('jobs') or {}).items():
            yield f'{path.name} {name}', job, doc.get('permissions', None)
    for path in sorted((root / 'actions').glob('*/action.yml')):
        doc = yaml.safe_load(path.read_text())
        if doc['runs'].get('using') == 'composite':
            yield f'{path.parent.name}/action.yml', {'steps': doc['runs']['steps']}, {}


def privileged_restores(root: pathlib.Path) -> list[str]:
    found = []
    for where, job, permissions in jobs(root):
        if 'uses' in job:
            continue
        why = privileged(job, permissions)
        if not why:
            continue
        for step in steps_of(job, root):
            what = restores(step)
            if what:
                found.append(f'{where}: {step.get("name")!r} restores {what}, and {why}')
    return found


def unverified_go_caches(root: pathlib.Path) -> list[str]:
    found = []
    for where, job, _ in jobs(root):
        steps = job.get('steps') or []
        for i, setup in enumerate(steps):
            if setup.get('uses', '').split('@')[0] != 'actions/setup-go' or not restores(setup):
                continue
            label = f'{where}: {setup.get("name")!r}'
            verify = steps[i + 1] if i + 1 < len(steps) else {}
            run = verify.get('run') or ''
            if 'go mod verify' not in run:
                found.append(f'{label}: the next step does not run go mod verify')
                continue
            problems = []
            if verify.get('continue-on-error'):
                problems.append('its verify step is soft')
            if not after(setup, verify):
                problems.append('its verify step runs under another condition')
            if GO_COMMAND.search(run):
                problems.append('its verify step builds code')
            if any(not s.endswith('go-workspace.sh') for s in SCRIPT_CALL.findall(run)):
                problems.append('its verify step runs a script')
            ref = f'steps.{verify.get("id")}.outcome' if verify.get('id') else None
            for later in steps[i + 2 :]:
                guarded = ALWAYS.search(str(later.get('if', '')))
                if guarded and re.search(r'\bgo\s', later.get('run') or ''):
                    if not ref or ref not in later['if']:
                        problems.append(
                            f'{later.get("name")!r} runs go even when the verify step failed'
                        )
            found.extend(f'{label}: {p}' for p in problems)
    return found


def tree(tmp: pathlib.Path, workflow: dict, action: dict | None = None) -> pathlib.Path:
    (tmp / '.github' / 'workflows').mkdir(parents=True)
    (tmp / '.github' / 'workflows' / 'w.yaml').write_text(yaml.safe_dump(workflow))
    (tmp / 'actions' / 'a').mkdir(parents=True)
    (tmp / 'actions' / 'a' / 'action.yml').write_text(
        yaml.safe_dump(action or {'runs': {'using': 'composite', 'steps': []}})
    )
    return tmp


SETUP_GO = {'name': 'Setup Go', 'uses': 'actions/setup-go@x'}
VERIFY = {'name': 'Verify modules', 'run': 'go mod verify'}
READ = {'contents': 'read'}


class CacheTrust(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_no_job_with_a_write_token_or_a_secret_restores_a_cache(self):
        self.assertEqual(privileged_restores(ROOT), [])

    def test_every_restored_go_module_cache_is_verified_before_a_build(self):
        self.assertEqual(unverified_go_caches(ROOT), [])

    def test_each_kind_of_restore_in_a_privileged_job_is_found(self):
        restoring = [
            SETUP_GO,
            {'name': 'node', 'uses': 'actions/setup-node@x'},
            {
                'name': 'npm',
                'uses': 'actions/setup-node@x',
                'with': {'package-manager-cache': False, 'cache': 'npm'},
            },
            {'name': 'pip', 'uses': 'actions/setup-python@x', 'with': {'cache': 'pip'}},
            {'name': 'restore', 'uses': 'actions/cache/restore@x'},
            {'name': 'cache', 'uses': 'actions/cache@x'},
            {
                'name': 'layers',
                'uses': 'docker/build-push-action@x',
                'with': {'cache-from': 'type=gha'},
            },
            {'name': 'composite', 'uses': './.cplieger-ci/actions/a'},
        ]
        clean = [
            {'name': 'go', 'uses': 'actions/setup-go@x', 'with': {'cache': False}},
            {
                'name': 'node',
                'uses': 'actions/setup-node@x',
                'with': {'package-manager-cache': False},
            },
            {'name': 'save', 'uses': 'actions/cache/save@x'},
            {
                'name': 'export',
                'uses': 'docker/build-push-action@x',
                'with': {'cache-to': 'type=gha'},
            },
        ]
        action = {
            'runs': {
                'using': 'composite',
                'steps': [{'name': 'inner', 'uses': 'actions/cache/restore@x'}],
            }
        }
        flow = {
            'permissions': READ,
            'jobs': {
                'write': {'permissions': {'id-token': 'write'}, 'steps': restoring + clean},
                'secret': {'steps': [{**SETUP_GO, 'env': {'T': '${{ secrets.PAT }}'}}]},
                'read': {'steps': [SETUP_GO, {'run': 'echo ${{ secrets.GITHUB_TOKEN }}'}]},
                'call': {'uses': './.github/workflows/x.yaml', 'secrets': 'inherit'},
            },
        }
        flow_unset = {'jobs': {'unset': {'steps': [SETUP_GO]}}}
        found = privileged_restores(tree(self.tmp / 'a', flow, action))
        by_job = {}
        for line in found:
            by_job.setdefault(line.split(' ')[1].rstrip(':'), []).append(line.split("'")[1])
        self.assertEqual(
            by_job,
            {
                'secret': ['Setup Go'],
                'write': ['Setup Go', 'node', 'npm', 'pip', 'restore', 'cache', 'layers', 'inner'],
            },
        )
        self.assertIn('it reads PAT', next(line for line in found if ' secret: ' in line))
        unset = privileged_restores(tree(self.tmp / 'b', flow_unset))
        self.assertEqual(len(unset), 1)
        self.assertIn('default ones', unset[0])

    def test_each_way_a_go_cache_escapes_its_verify_is_found(self):
        cond = '${{ inputs.go }}'
        flow = {
            'permissions': READ,
            'jobs': {
                'ok': {'steps': [SETUP_GO, VERIFY, {'run': 'go test ./...'}]},
                'cold': {
                    'steps': [{**SETUP_GO, 'with': {'cache': False}}, {'run': 'go test ./...'}]
                },
                'workspace': {
                    'steps': [SETUP_GO, {'run': 'bash "$T/go-workspace.sh" a b\ngo mod verify'}]
                },
                'missing': {'steps': [SETUP_GO, {'run': 'go test ./...'}]},
                'soft': {'steps': [SETUP_GO, {**VERIFY, 'continue-on-error': True}]},
                'condition': {'steps': [{**SETUP_GO, 'if': cond}, VERIFY]},
                'success': {
                    'steps': [
                        {**SETUP_GO, 'id': 'go', 'if': cond},
                        {**VERIFY, 'if': "${{ !cancelled() && steps.go.outcome == 'success' }}"},
                    ]
                },
                'other': {
                    'steps': [
                        {**SETUP_GO, 'id': 'go', 'if': cond},
                        {**VERIFY, 'if': "${{ steps.go.outcome == 'failure' }}"},
                    ]
                },
                'builds': {'steps': [SETUP_GO, {'run': 'go build ./...\ngo mod verify'}]},
                'script': {'steps': [SETUP_GO, {'run': 'bash ./build.sh\ngo mod verify'}]},
                'always': {
                    'steps': [
                        SETUP_GO,
                        VERIFY,
                        {'if': '${{ !cancelled() }}', 'run': 'go test ./...'},
                    ]
                },
                'guarded': {
                    'steps': [
                        SETUP_GO,
                        {**VERIFY, 'id': 'v'},
                        {
                            'if': "${{ !cancelled() && steps.v.outcome == 'success' }}",
                            'run': 'go test ./...',
                        },
                        {'if': 'always()', 'run': 'test ! -f marker'},
                    ]
                },
            },
        }
        found = unverified_go_caches(tree(self.tmp / 'c', flow))
        self.assertEqual(
            sorted({line.split(' ')[1].rstrip(':') for line in found}),
            sorted(['missing', 'soft', 'condition', 'other', 'builds', 'script', 'always']),
        )


if __name__ == '__main__':
    sys.exit(unittest.main())
