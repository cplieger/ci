"""security-scan.yaml: a repository whose default branch is main runs HEAD's steps and
calls (testdata/security-scan/head.json, generated from HEAD before the published mode
existed, and carrying a later deliberate edit to a job it holds, so the comparison still
proves the published mode left that job alone), and a two-branch repository's main scans
its published image.
daily-security.yaml: the workflow dispatches through scripts/dispatch_scans.py.
Every code scanning upload in ci's workflows and actions sends only the report of a step
that finished."""

from __future__ import annotations

import fnmatch
import importlib.util
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
WORKFLOWS = ROOT / '.github' / 'workflows'
TESTDATA = SCRIPTS / 'testdata'
HEAD = json.loads((TESTDATA / 'security-scan' / 'head.json').read_text())

_spec = importlib.util.spec_from_file_location('workflow_replay', SCRIPTS / 'workflow_replay.py')
workflow_replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow_replay)

PUBLISHED_JOBS = ('published-image', 'trivy-published', 'govulncheck', 'summary')
BUILD_STEPS = (
    'Set up Docker Buildx',
    'Build image (no push)',
    'Trivy image scan (advisory)',
)
PUBLISHED_STEPS = (
    'Trivy filesystem scan for the main summary',
    'Upload the filesystem report',
)
# (default branch, event, ref) of every run a repository can start today, then
# the one the published mode exists for.
TODAY = [
    ('main', 'pull_request', 'refs/pull/7/merge'),
    ('main', 'workflow_dispatch', 'refs/heads/main'),
    ('dev', 'pull_request', 'refs/pull/7/merge'),
    ('dev', 'workflow_dispatch', 'refs/heads/dev'),
]
PUBLISHED = ('dev', 'workflow_dispatch', 'refs/heads/main')
# HEAD's trivy steps that changed on purpose: the profile moved to the profile
# job, and cosign-installer, which a pool runner cannot run, became a download.
MOVED = 'Resolve profile'
RENAMED = {'Install Cosign': 'Install cosign'}
# HEAD's scan build read the Actions cache, which any run on the branch can
# write; this one reads none, so the package refresh key that busted that cache
# went with it.
UNCACHED = 'Build image (no push)'
DROPPED = 'Resolve OS package refresh key'
UPLOAD_SARIF = 'github/codeql-action/upload-sarif@'
STEP_OUTPUT = re.compile(r'\$\{\{\s*steps\.([\w-]+)\.outputs\.([\w-]+)\s*\}\}')
SARIF = '{"version":"2.1.0","runs":[{"tool":{"driver":{"name":"gitleaks"}},"results":[]}]}'


class Scope(workflow_replay.Scope):
    def functions(self):
        return {**super().functions(), 'hashFiles': lambda *_: 'h'}


def scope(**contexts) -> Scope:
    return Scope(contexts, {}, [])


def workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())


def unpinned(node):
    """The node with every `uses:` digest dropped: an action bump changes no step."""
    if isinstance(node, dict):
        return {
            k: v.split('@', 1)[0] if k == 'uses' and isinstance(v, str) else unpinned(v)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [unpinned(v) for v in node]
    return node


def github(default: str, event: str, ref: str, *, private=False, fork=False) -> dict:
    return {
        'event_name': event,
        'ref': ref,
        'event': {'repository': {'default_branch': default, 'private': private, 'fork': fork}},
    }


def bash(body: str, env: dict, cwd: pathlib.Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['bash', '-e', '-c', body],
        cwd=cwd,
        env={**os.environ, **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )


def profile(
    job: dict, ctx: tuple[str, str, str], *, dockerfile: bool, **repo: bool
) -> dict[str, str]:
    """The Resolve profile step's outputs, run in a tree with or without a Dockerfile."""
    step = next(s for s in job['steps'] if s.get('id') == 'profile')
    ref = ctx[2]
    sc = scope(github=github(*ctx, **repo))
    env = {k: sc.render(v) for k, v in (step.get('env') or {}).items()}
    with tempfile.TemporaryDirectory() as tmp:
        tree = pathlib.Path(tmp)
        if dockerfile:
            (tree / 'Dockerfile').write_text('FROM scratch\n')
        out = tree / 'out'
        out.touch()
        proc = bash(step['run'], {**env, 'GITHUB_OUTPUT': str(out), 'GITHUB_REF': ref}, tree)
        assert proc.returncode == 0, proc.stderr
        return workflow_replay.read_kv_file(out)


def running(job: dict, ctx: tuple[str, str, str], outputs: dict[str, str]) -> list[str]:
    """The steps that run, given the profile as HEAD's step or the new job outputs it. A step
    that runs succeeds and one that does not is skipped, as its `steps` outcome then reads."""
    steps = {'profile': {'outputs': outputs}}
    sc = scope(
        github=github(*ctx),
        steps=steps,
        needs={'profile': {'outputs': outputs, 'result': 'success'}},
        inputs={'severity': 'HIGH,CRITICAL', 'dockerfile': './Dockerfile'},
        env={},
    )
    ran = []
    for step in job['steps']:
        runs = sc.condition(step.get('if'))
        if runs:
            ran.append(step['name'])
        if step.get('id'):
            outcome = 'success' if runs else 'skipped'
            steps.setdefault(step['id'], {'outputs': {}})['outcome'] = outcome
    return ran


def operands(text: str, op: str) -> list[str]:
    """The operands of `op` at the top level of an expression, outside quotes and parentheses."""
    parts, depth, quoted, start = [], 0, False, 0
    for i, c in enumerate(text):
        if c == "'":
            quoted = not quoted
        elif not quoted and c in '()':
            depth += 1 if c == '(' else -1
        elif not quoted and not depth and text.startswith(op, i):
            parts.append(text[start:i])
            start = i + len(op)
    parts.append(text[start:])
    return [p.strip() for p in parts]


def conjuncts(cond: str) -> list[str]:
    """The top-level `&&` operands of an `if:` expression; none when a top-level `||` gives the
    step another way to run."""
    text = cond.strip().removeprefix('${{').removesuffix('}}')
    return operands(text, '&&') if len(operands(text, '||')) == 1 else []


def step_files() -> list[pathlib.Path]:
    """Every YAML file of the repository that names the code scanning upload action, in any
    casing (GitHub resolves an action's owner and name case-insensitively)."""
    found = []
    for top, dirs, files in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in ('.git', 'node_modules')]
        found += [pathlib.Path(top, f) for f in files if f.endswith(('.yaml', '.yml'))]
    return sorted(p for p in found if UPLOAD_SARIF in p.read_text().lower())


def sarif_uploads():
    """(file, job, upload step, the steps before it) for every code scanning upload, in a
    workflow's jobs or a composite action's steps."""
    for path in step_files():
        doc = yaml.safe_load(path.read_text()) or {}
        jobs = doc.get('jobs') or {'runs': doc.get('runs') or {}}
        for name, job in jobs.items():
            steps = job.get('steps') or []
            for i, step in enumerate(steps):
                if str(step.get('uses', '')).lower().startswith(UPLOAD_SARIF):
                    yield path.relative_to(ROOT), name, step, steps[:i]


def needs(published: str, image: str = 'true', platforms: str = '') -> dict:
    build = 'true' if image == 'true' and published == 'false' else 'false'
    outputs = {'published': published, 'image': image, 'build': build}
    return {
        'profile': {'outputs': outputs, 'result': 'success'},
        'published-image': {'outputs': {'platforms': platforms}, 'result': 'success'},
    }


class SecurityScanForMainDefaultRepos(unittest.TestCase):
    def setUp(self):
        self.wf = unpinned(workflow('security-scan.yaml'))
        self.head = unpinned(HEAD['security-scan.yaml'])

    def test_every_run_today_resolves_head_s_profile_and_runs_head_s_steps(self):
        new, old = self.wf['jobs'], self.head['trivy']
        for ctx in TODAY:
            for dockerfile in (True, False):
                with self.subTest(ctx=ctx, dockerfile=dockerfile):
                    got = profile(new['profile'], ctx, dockerfile=dockerfile)
                    want = profile(old, ctx, dockerfile=dockerfile)
                    self.assertEqual(got, {**want, 'published': 'false', 'build': want['image']})
                    ran = running(old, ctx, want)
                    head = [RENAMED.get(n, n) for n in ran if n not in (MOVED, DROPPED)]
                    self.assertEqual(running(new['trivy'], ctx, got), head)

    def test_every_head_step_is_unchanged_but_for_its_condition(self):
        new = {s['name']: s for s in self.wf['jobs']['trivy']['steps']}
        moved = {s['name']: s for s in self.wf['jobs']['profile']['steps']}
        for step in self.head['trivy']['steps']:
            if step['name'] in RENAMED or step['name'] == DROPPED:
                continue
            with self.subTest(step=step['name']):
                got = dict((moved if step['name'] == MOVED else new)[step['name']])
                if step.get('id') == 'profile':
                    self.assertTrue(got.pop('run').startswith(step['run']))
                    got.pop('env')
                    step = {k: v for k, v in step.items() if k != 'run'}
                if step['name'] == UNCACHED:
                    self.assertNotIn('cache-from', got['with'])
                    self.assertNotIn('build-args', got['with'])
                    gone = ('cache-from', 'build-args')
                    with_ = {k: v for k, v in step['with'].items() if k not in gone}
                    step = {**step, 'with': with_}
                self.assertEqual(
                    {k: v for k, v in got.items() if k != 'if'},
                    {k: v for k, v in step.items() if k != 'if'},
                )
        names = [s['name'] for s in self.wf['jobs']['trivy']['steps']]
        self.assertEqual(
            [n for n in names if n not in PUBLISHED_STEPS],
            [
                RENAMED.get(s['name'], s['name'])
                for s in self.head['trivy']['steps']
                if s['name'] not in (MOVED, DROPPED)
            ],
        )
        self.assertEqual(list(moved), ['Checkout', MOVED])

    def test_the_trivy_job_only_gains_its_runner_choice_and_the_history_scan_is_untouched(self):
        job = {k: v for k, v in self.wf['jobs']['trivy'].items() if k != 'steps'}
        self.assertEqual(job.pop('needs'), 'profile')
        self.assertEqual(job.pop('cache-mode'), 'none')
        runs_on = job.pop('runs-on')
        for image in ('true', 'false'):
            with self.subTest(image=image):
                sc = scope(needs=needs('false', image=image), inputs={'runner': ''})
                self.assertEqual(sc.render(runs_on), 'ubuntu-26.04')
        head = {k: v for k, v in self.head['trivy'].items() if k != 'steps'}
        self.assertEqual(head.pop('runs-on'), 'ubuntu-26.04')
        self.assertEqual(job, head)
        history, head = (
            dict(self.wf['jobs']['gitleaks-history']),
            dict(self.head['gitleaks-history']),
        )
        self.assertEqual(history.pop('runs-on'), "${{ inputs.runner || 'ubuntu-26.04' }}")
        condition = history.pop('if')
        for private in (True, False):
            with self.subTest(private=private):
                sc = scope(github={'event': {'repository': {'private': private}}})
                self.assertEqual(sc.condition(condition), not private)
        self.assertEqual(history.pop('cache-mode'), 'none')
        self.assertEqual(head.pop('runs-on'), 'ubuntu-26.04')
        self.assertEqual(history, head)
        self.assertEqual(
            sorted(self.wf['jobs']), sorted([*self.head['jobs'], 'profile', *PUBLISHED_JOBS])
        )

    def test_no_published_job_runs_outside_the_published_mode(self):
        for ctx in TODAY:
            sc = scope(github=github(*ctx), needs=needs('false', platforms='[]'))
            for name in PUBLISHED_JOBS:
                with self.subTest(ctx=ctx, job=name):
                    self.assertFalse(sc.condition(self.wf['jobs'][name]['if']))


class SecurityScanPublishedMode(unittest.TestCase):
    def setUp(self):
        self.wf = workflow('security-scan.yaml')
        self.jobs = self.wf['jobs']

    def test_main_of_a_two_branch_repo_scans_instead_of_building(self):
        out = profile(self.jobs['profile'], PUBLISHED, dockerfile=True)
        self.assertEqual(out, {'image': 'true', 'published': 'true', 'build': 'false'})
        steps = running(self.jobs['trivy'], PUBLISHED, out)
        self.assertLessEqual(set(PUBLISHED_STEPS), set(steps))
        self.assertFalse(set(BUILD_STEPS) & set(steps))
        self.assertIn('Trivy filesystem scan (advisory)', steps)
        # No image scan ran, so a trivy-image.sarif in the checkout is not this run's report.
        self.assertNotIn('Upload SARIF — image', steps)

    def test_the_profile_builds_only_a_dockerfile_outside_the_published_mode(self):
        for dockerfile, ctx, want in (
            (True, TODAY[1], {'image': 'true', 'published': 'false', 'build': 'true'}),
            (False, TODAY[1], {'image': 'false', 'published': 'false', 'build': 'false'}),
            (True, PUBLISHED, {'image': 'true', 'published': 'true', 'build': 'false'}),
            (False, PUBLISHED, {'image': 'false', 'published': 'true', 'build': 'false'}),
        ):
            with self.subTest(dockerfile=dockerfile, ctx=ctx):
                self.assertEqual(profile(self.jobs['profile'], ctx, dockerfile=dockerfile), want)
        self.assertEqual(
            self.jobs['profile']['outputs'],
            {k: f'${{{{ steps.profile.outputs.{k} }}}}' for k in ('image', 'published', 'build')},
        )

    def test_a_pull_request_into_main_or_a_main_default_main_is_not_published(self):
        for ctx in (
            ('dev', 'pull_request', 'refs/heads/main'),
            ('main', 'workflow_dispatch', 'refs/heads/main'),
            ('dev', 'push', 'refs/heads/dev'),
        ):
            with self.subTest(ctx=ctx):
                out = profile(self.jobs['profile'], ctx, dockerfile=True)
                self.assertEqual(out['published'], 'false')

    def test_main_of_a_private_or_forked_dev_default_repo_is_not_published(self):
        for repo in ({'private': True}, {'fork': True}):
            with self.subTest(**repo):
                out = profile(self.jobs['profile'], PUBLISHED, dockerfile=True, **repo)
                self.assertEqual(out, {'image': 'true', 'published': 'false', 'build': 'true'})

    def test_the_jobs_chain_on_the_profile_and_the_resolved_platforms(self):
        rows = json.dumps([{'platform': 'linux/amd64', 'slug': 'linux-amd64', 'ref': 'r'}])
        sc = scope(github=github(*PUBLISHED), needs=needs('true', platforms=rows))
        for name in PUBLISHED_JOBS:
            with self.subTest(job=name):
                self.assertTrue(sc.condition(self.jobs[name]['if']))
        no_image = scope(github=github(*PUBLISHED), needs=needs('true', image='false'))
        self.assertFalse(no_image.condition(self.jobs['published-image']['if']))
        self.assertTrue(no_image.condition(self.jobs['summary']['if']))
        for platforms in ('', '[]'):
            sc = scope(github=github(*PUBLISHED), needs=needs('true', platforms=platforms))
            self.assertFalse(sc.condition(self.jobs['trivy-published']['if']))
        self.assertEqual(self.jobs['summary']['needs'], ['profile', 'trivy', *PUBLISHED_JOBS[:-1]])

    def test_each_platform_uploads_its_own_sarif_category_and_report(self):
        steps = {s['name']: s for s in self.jobs['trivy-published']['steps']}
        sarif = steps['Upload SARIF — published image']['with']['category']
        self.assertEqual(sarif, 'trivy-image-published-${{ matrix.slug }}')
        json_scan = steps['Trivy published image scan for the main summary']['with']
        self.assertEqual(json_scan['output'], 'trivy-image-${{ matrix.slug }}.json')
        self.assertEqual(json_scan['image-ref'], '${{ matrix.ref }}')
        upload = steps['Upload the image report']['with']
        self.assertEqual(upload['name'], 'security-scan-image-${{ matrix.slug }}')

    def test_the_resolve_step_names_the_repository_without_its_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            tools = pathlib.Path(tmp)
            (tools / 'scan_coverage.py').write_text(
                'import sys\nprint("argv=" + " ".join(sys.argv[1:]))\n'
            )
            out = tools / 'out'
            out.touch()
            step = next(
                s
                for s in self.jobs['published-image']['steps']
                if s.get('name') == 'Resolve the published stable image'
            )
            env = {
                'CI_TOOLS': str(tools),
                'GITHUB_OUTPUT': str(out),
                'GITHUB_REPOSITORY': 'cplieger/demo',
            }
            proc = bash(step['run'], env, tools)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(out.read_text(), 'argv=platforms demo\n')

    def test_the_signed_sbom_of_the_resolved_index_reaches_the_summary(self):
        steps = {s['name']: s for s in self.jobs['published-image']['steps']}
        read = steps['Read the signed SBOM of the published image']
        for index, want in (('sha256:i', True), ('', False)):
            sc = scope(steps={'resolve': {'outputs': {'index': index}}})
            for name in ('Install cosign', read['name']):
                with self.subTest(index=index, step=name):
                    self.assertEqual(sc.condition(steps[name]['if']), want)
        with tempfile.TemporaryDirectory() as tmp:
            tools = pathlib.Path(tmp)
            (tools / 'scan_coverage.py').write_text(
                'import sys\nprint("argv=" + " ".join(sys.argv[1:]))\n'
            )
            env = {
                'CI_TOOLS': str(tools),
                'INDEX': 'sha256:i',
                'GITHUB_REPOSITORY': 'cplieger/demo',
            }
            proc = bash(read['run'], env, tools)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, 'argv=sbom demo sha256:i --out sbom.json\n')
        self.assertEqual(
            read['env']['INDEX'],
            '${{ steps.resolve.outputs.index }}',
        )
        upload = steps['Upload the SBOM report']['with']
        self.assertEqual((upload['name'], upload['path']), ('security-scan-sbom', 'sbom.json'))
        download = next(
            s for s in self.jobs['summary']['steps'] if s['name'] == 'Download the scan reports'
        )['with']
        self.assertTrue(fnmatch.fnmatchcase(upload['name'], download['pattern']))
        self.assertEqual(download['merge-multiple'], 1)

    def test_govulncheck_then_summary_produce_one_complete_record(self):
        """The govulncheck and summary run bodies, end to end, with stub go and
        govulncheck binaries and the real scan_coverage.py."""
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            tree, temp, stubs = base / 'checkout', base / 'runner', base / 'bin'
            for d in (tree, temp, stubs):
                d.mkdir()
            git_env = {'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
            for name, body in {
                'go.mod': 'module x\n',
                'main.go': 'package main\n',
                'lane/go.mod': 'module x/lane\n',
                'lane/l.go': 'package lane\n',
                'Dockerfile': 'FROM scratch\n',
            }.items():
                (tree / name).parent.mkdir(exist_ok=True)
                (tree / name).write_text(body)
            subprocess.run(
                ['git', 'init', '-q'], cwd=tree, check=True, env={**os.environ, **git_env}
            )
            subprocess.run(
                ['git', 'add', '-A'], cwd=tree, check=True, env={**os.environ, **git_env}
            )
            report = (TESTDATA / 'scan-coverage' / 'govulncheck-root.json').read_text()
            (base / 'report.json').write_text(report)
            (stubs / 'go').write_text('#!/bin/sh\nexit 0\n')
            (stubs / 'govulncheck').write_text(
                '#!/bin/sh\n'
                'echo "$@" >> "$STUB_LOG"\n'
                'if [ "$2" = lane ]; then echo "lane: no packages" >&2; exit 1; fi\n'
                f'cat {base / "report.json"}\n'
            )
            for stub in ('go', 'govulncheck'):
                (stubs / stub).chmod(0o755)
            env = {
                **git_env,
                'PATH': f'{stubs}:{os.environ["PATH"]}',
                'RUNNER_TEMP': str(temp),
                'GITHUB_REPOSITORY_OWNER': 'cplieger',
                'STUB_LOG': str(base / 'calls'),
                'CI_TOOLS': str(SCRIPTS),
                'GITHUB_OUTPUT': str(base / 'out'),
            }
            steps = {s['name']: s for s in self.jobs['govulncheck']['steps']}
            listed = bash(steps['List the Go modules']['run'], env, tree)
            self.assertEqual(listed.returncode, 0, listed.stderr)
            self.assertEqual((base / 'out').read_text(), 'any=true\n')
            ran = bash(
                steps['Run govulncheck per module (advisory)']['run'],
                {**env, 'GOTOOLCHAIN': 'auto'},
                tree,
            )
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertEqual(
                (base / 'calls').read_text(),
                '-C . -format json ./...\n-C lane -format json ./...\n',
            )
            reports = temp / 'scan-reports'
            shutil.copytree(tree / 'govulncheck-reports', reports)
            shutil.copy(TESTDATA / 'scan-coverage' / 'trivy-fs.json', reports / 'trivy-fs.json')
            summarize = next(
                s
                for s in self.jobs['summary']['steps']
                if s['name'] == 'Summarize the scan of main'
            )
            proc = bash(
                summarize['run'],
                {
                    **env,
                    'GITHUB_REPOSITORY': 'cplieger/demo',
                    'GITHUB_SHA': 'f' * 40,
                    'GITHUB_STEP_SUMMARY': str(base / 'summary.md'),
                    'DOCKERFILE': './Dockerfile',
                    'IMAGE': 'false',
                    'PLATFORMS': '',
                    'INDEX': '',
                    'IMAGE_ERROR': '',
                    'IMAGE_JOB': 'skipped',
                },
                tree,
            )
            self.assertEqual(proc.returncode, 1)
            doc = json.loads((tree / 'security-main.json').read_text())
            self.assertEqual(doc['repo'], 'cplieger/demo')
            self.assertEqual(doc['commit'], 'f' * 40)
            self.assertEqual(doc['errors'], ['govulncheck of lane: failed: lane: no packages'])
            self.assertIn('govulncheck', {s for f in doc['findings'] for s in f['sources']})


class CodeScanningUploads(unittest.TestCase):
    """An upload replaces its category's alerts, so each one sends only the report of a step that
    finished: the report file being there says nothing about how its scan ended."""

    def test_every_upload_waits_for_the_step_that_wrote_its_report(self):
        seen = set()
        for path, job, upload, before in sarif_uploads():
            seen.add(path)
            with self.subTest(file=str(path), job=job, step=upload.get('name')):
                gate = conjuncts(str(upload.get('if', '')))
                self.assertFalse([c for c in gate if 'hashFiles' in c], gate)
                # A later step's failure must not drop a finished scan's report.
                self.assertTrue({'always()', '!cancelled()'} & set(gate), gate)
                report = str(upload['with']['sarif_file']).strip()
                staged = STEP_OUTPUT.fullmatch(report)
                if staged:
                    # A folder the named step stages only from runs that reached a verdict.
                    self.assertIn(staged[1], [s.get('id') for s in before])
                    self.assertIn(f"steps.{staged[1]}.outputs.{staged[2]} != ''", gate)
                    continue
                names = {report, os.path.normpath(report)}
                writers = [
                    s
                    for s in before
                    if os.path.normpath(str((s.get('with') or {}).get('output', ''))) in names
                    or any(n in str(s.get('run', '')) for n in names)
                ]
                self.assertEqual(len(writers), 1, [s.get('name') for s in writers])
                self.assertIn(f"steps.{writers[0].get('id')}.outcome == 'success'", gate)
        self.assertEqual(seen, {p.relative_to(ROOT) for p in step_files()})
        self.assertTrue(seen)

    def test_a_history_scan_that_fails_after_writing_its_report_uploads_nothing(self):
        job = workflow('security-scan.yaml')['jobs']['gitleaks-history']
        steps = {s['name']: s for s in job['steps']}
        scan = steps['Scan full git history (gitleaks, advisory)']
        upload = steps['Upload SARIF — gitleaks history']
        for rc, uploads in ((1, False), (0, True)):
            with self.subTest(rc=rc), tempfile.TemporaryDirectory() as tmp:
                base = pathlib.Path(tmp)
                tools, stub = base / 'tools', base / 'gitleaks'
                tools.mkdir()
                # gitleaks writes the report of what it read even when a scan error fails it.
                stub.write_text(
                    '#!/bin/sh\n'
                    'while [ "$1" != --report-path ]; do shift; done\n'
                    f"printf '%s' '{SARIF}' > \"$2\"\n"
                    f'exit {rc}\n'
                )
                stub.chmod(0o755)
                (tools / 'install-tool.sh').write_text(f'echo {stub}\n')
                env = {'CI_TOOLS': str(tools), 'RUNNER_TEMP': str(base)}
                proc = bash(scan['run'], env, base)
                self.assertEqual(proc.returncode, rc, proc.stderr)
                report = json.loads((base / 'gitleaks-history.sarif').read_text())
                self.assertEqual(report['version'], '2.1.0')
                outcome = 'success' if rc == 0 else 'failure'
                sc = scope(
                    steps={scan.get('id'): {'outputs': {}, 'outcome': outcome}},
                    github=github('main', 'schedule', 'refs/heads/main'),
                )
                self.assertEqual(sc.condition(upload['if']), uploads)


class DailySecurity(unittest.TestCase):
    """The fanout's own behaviour is scripts/test_dispatch_scans.py; here, that the
    workflow runs it and makes no API call of its own."""

    def setUp(self):
        self.wf = workflow('daily-security.yaml')

    def test_one_job_dispatches_through_the_script_with_the_schedule_s_token(self):
        self.assertEqual(sorted(self.wf['jobs']), ['dispatch', 'notify'])
        steps = self.wf['jobs']['dispatch']['steps']
        self.assertEqual(steps[0]['with'], {'persist-credentials': False})
        (step,) = [s for s in steps if 'run' in s]
        self.assertIn('python3 scripts/dispatch_scans.py --only "$ONLY"', step['run'])
        self.assertEqual(step['env']['GH_TOKEN'], '${{ secrets.CI_SCHEDULE }}')
        self.assertEqual(step['env']['ONLY'], '${{ inputs.only }}')

    def test_no_step_dispatches_a_workflow_itself(self):
        # A bare `gh workflow run` has no retry, and a job per row makes the dispatch
        # a runner and a checkout: both cost a repository its scan (ci #1259).
        for name, job in self.wf['jobs'].items():
            self.assertNotIn('strategy', job, name)
            for step in job.get('steps') or []:
                self.assertNotIn('gh workflow run', step.get('run') or '', step.get('name'))

    def test_a_scoped_run_cannot_close_the_tracker(self):
        self.assertEqual(self.wf['jobs']['notify']['with']['scope'], '${{ inputs.only }}')


if __name__ == '__main__':
    sys.exit(unittest.main())
