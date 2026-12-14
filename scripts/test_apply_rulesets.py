"""apply-rulesets.sh against a stub `gh` that answers from a fixture and logs every call."""

from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import gh_stub

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
SCRIPT = SCRIPTS / 'apply-rulesets.sh'
RULESETS = ROOT / 'configs' / 'rulesets'
META_CI = ROOT / '.github' / 'workflows' / 'ci.yaml'

GH_STUB = r"""#!/usr/bin/env python3
import json, os, re, subprocess, sys
API = 'https://api.github.com/'
fx = json.load(open(os.environ['STUB_FIXTURE']))
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\n')
if args[0] != 'api':
    sys.exit(64)
method, path, jq, body, i, paginate, head = 'GET', None, None, None, 1, False, False
while i < len(args):
    if args[i] == '-X':
        method = args[i + 1]
    elif args[i] == '--jq':
        jq = args[i + 1]
    elif args[i] == '--input':
        body = json.load(open(args[i + 1]))
    elif args[i] == '-H':
        pass
    else:
        if args[i] == '--paginate':
            paginate = True
        elif args[i] == '-i':
            head = True
        else:
            path = args[i]
        i += 1
        continue
    i += 2


def alias(key):
    # GitHub's continuation spelling of repos/<owner>/<name>/<rest>.
    parts = key.split('/')
    rid = fx.get('/'.join(parts[:3]), {}).get('id')
    return '/'.join(['repositories', str(rid), *parts[3:]]) + '?page=2'


def link(key):
    # Unquoted `rel=next`, as RFC 8288 allows.
    return f'<{API}{alias(key)}>; rel=next' if f'{key}#p2' in fx else None


if head:
    # `gh api -i <absolute URL>`: the raw response, head and body, exit 1 on a non-2xx.
    if not path.startswith(API):
        sys.exit(64)
    key, _, query = path[len(API):].partition('?')
    links = {f'{alias(k[:-3])}': k for k in fx if k.endswith('#p2')}
    rest = f'{key}?{query}'
    entry, nxt = (fx[links[rest]], None) if rest in links else (fx.get(key), link(key))
    if 'per_page=' in query and rest not in links and not query.startswith('per_page='):
        sys.exit(64)
    status = 404 if entry is None else entry.get('status', 200) if isinstance(entry, dict) else 200
    out = f'HTTP/2.0 {status} R\n' + (f'Link: {nxt}\r\n' if nxt else '') + '\r\n'
    if status != 200:
        entry = {'message': 'refused'}
    sys.stdout.write(out + json.dumps(entry))
    sys.exit(0 if status == 200 else 1)
if method == 'POST':
    out = {'id': 900 + len(body['name'])}
elif method == 'PUT':
    out = {}
else:
    entry = fx.get(path)
    if entry is None:
        sys.stderr.write('gh: Not Found (HTTP 404)\n')
        sys.exit(1)
    if entry == {'status': 500}:
        sys.stderr.write('gh: Server Error (HTTP 500)\n')
        sys.exit(1)
    if isinstance(entry, str):
        sys.stdout.write(entry)
        sys.exit(0)
    out = entry
pages = [out]
# --paginate follows a next page only where gh's own pattern finds one:
# https://github.com/cli/cli/blob/trunk/pkg/cmd/api/pagination.go (linkRE).
nxt = link(path) if paginate else None
if nxt and re.search(r'<([^>]+)>;\s*rel="next"', nxt):
    pages.append(fx[f'{path}#p2'])
for page in pages:
    text = json.dumps(page)
    if jq:
        rc = subprocess.run(['jq', '-r', jq], input=text, text=True).returncode
        if rc:
            sys.exit(rc)
    else:
        sys.stdout.write(text + '\n')
"""

PIN_OK = 'a' * 40
TREND_CALLER = '.github/workflows/perf-trend.yaml'
PIN_OLD = 'b' * 40


def consumer_ci(*pins: str, owner: str = 'cplieger') -> str:
    jobs = ''.join(
        f'  ci{n}:\n    uses: {owner}/ci/.github/workflows/ci.yaml@{pin} # v3\n'
        for n, pin in enumerate(pins)
    )
    return f'name: CI\non:\n  pull_request:\njobs:\n{jobs}'


# A meta workflow that predates the pull-request policy job.
META_CI_WITHOUT_POLICY = (
    'jobs:\n  detect:\n    runs-on: ubuntu-26.04\n  validate:\n    needs: [detect]\n'
)


# A real pr-policy job that validate, the ruleset's required context, does not need.
META_CI_ORPHAN_POLICY = (
    'jobs:\n  detect:\n    runs-on: ubuntu-26.04\n  pr-policy:\n    runs-on: ubuntu-26.04\n'
    '  validate:\n    needs: [detect]\n'
)


class ApplyRulesets(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = pathlib.Path(tmp.name)
        (self.tmp / 'bin').mkdir()
        gh_stub.install(self.tmp / 'bin', GH_STUB, walks=True)
        self.log = self.tmp / 'log'
        self.fixture = self.tmp / 'fixture.json'

    def fx(
        self,
        repo='httpx',
        owner='cplieger',
        default='dev',
        dev_ci=None,
        main_ci=None,
        pinned=None,
        rulesets=(),
        trend=None,
        **meta,
    ):
        if pinned is None:
            pinned = {PIN_OK: META_CI.read_text(), PIN_OLD: META_CI_WITHOUT_POLICY}
        fx = {
            f'repos/{owner}/{repo}': {
                'id': 77,
                'name': repo,
                'full_name': f'{owner}/{repo}',
                'default_branch': default,
                'visibility': 'public',
                'fork': False,
                'archived': False,
                **meta,
            },
            f'repos/{owner}/{repo}/rulesets': list(rulesets),
        }
        for base, body in (('dev', dev_ci), ('main', main_ci)):
            if body is not None:
                fx[f'repos/{owner}/{repo}/contents/.github/workflows/ci.yaml?ref={base}'] = body
        for pin, body in pinned.items():
            fx[f'repos/{owner}/ci/contents/.github/workflows/ci.yaml?ref={pin}'] = body
        if trend is not None:
            fx[f'repos/{owner}/{repo}/contents/{TREND_CALLER}?ref={default}'] = trend
        self.fixture.write_text(json.dumps(fx))

    def devonly_script(self) -> pathlib.Path:
        """A copy of the script's tree whose DEV_ONLY_REPOS is {'devonly-app'}."""
        root = self.tmp / 'ci'
        (root / 'scripts').mkdir(parents=True)
        for name in (
            'apply-rulesets.sh',
            'gh-api.sh',
            'ghrest.py',
            'gha-log.sh',
            'owner.sh',
            'workflow_commands.py',
        ):
            shutil.copy(SCRIPTS / name, root / 'scripts' / name)
        text, n = re.subn(
            r'^DEV_ONLY_REPOS = frozenset\(\{[^}]*\}\)$',
            "DEV_ONLY_REPOS = frozenset({'devonly-app'})",
            (SCRIPTS / 'release_channels.py').read_text(),
            flags=re.MULTILINE,
        )
        self.assertEqual(n, 1)
        (root / 'scripts' / 'release_channels.py').write_text(text)
        shutil.copytree(RULESETS, root / 'configs' / 'rulesets')
        return root / 'scripts' / 'apply-rulesets.sh'

    def run_script(self, *args, context='cplieger', script=SCRIPT):
        """`context` is the owner the runner would export; None exports none."""
        self.log.write_text('')
        env = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        env.update(
            PATH=f'{self.tmp / "bin"}:{os.environ["PATH"]}',
            STUB_FIXTURE=str(self.fixture),
            STUB_LOG=str(self.log),
            GITHUB_API_URL='https://api.github.com',
        )
        if context is not None:
            env.update(GITHUB_REPOSITORY_OWNER=context, GITHUB_REPOSITORY=f'{context}/ci')
        proc = subprocess.run(['bash', str(script), *args], env=env, capture_output=True, text=True)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        return proc, calls

    @staticmethod
    def writes(calls):
        out = []
        for call in calls:
            if '-X' in call:
                body = json.loads(pathlib.Path(call[call.index('--input') + 1]).read_text())
                out.append((call[call.index('-X') + 1], call[call.index('-X') + 2], body['name']))
        return out

    def test_both_pins_with_pr_policy_create_both_rulesets_then_update_them_by_name(self):
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK))
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self.writes(calls),
            [
                ('POST', 'repos/cplieger/httpx/rulesets', 'dev'),
                ('POST', 'repos/cplieger/httpx/rulesets', 'main'),
                ('POST', 'repos/cplieger/httpx/rulesets', 'legacy-tags'),
            ],
        )
        for call in calls:
            if '--input' in call:
                sent = json.loads(pathlib.Path(call[call.index('--input') + 1]).read_text())
                self.assertEqual(sent, json.loads((RULESETS / f'{sent["name"]}.json').read_text()))

        self.fx(
            dev_ci=consumer_ci(PIN_OK),
            main_ci=consumer_ci(PIN_OK),
            rulesets=[{'id': 11, 'name': 'dev'}, {'id': 12, 'name': 'main'}],
        )
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self.writes(calls),
            [
                ('PUT', 'repos/cplieger/httpx/rulesets/11', 'dev'),
                ('PUT', 'repos/cplieger/httpx/rulesets/12', 'main'),
                ('POST', 'repos/cplieger/httpx/rulesets', 'legacy-tags'),
            ],
        )

    def test_a_ruleset_on_a_later_page_is_updated_and_not_created_again(self):
        """The whole listing decides create or update. Page one's Link field
        spells its next page unquoted, which gh's own --paginate does not follow,
        so a reader relying on it would create `main` a second time."""
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK))
        fx = json.loads(self.fixture.read_text())
        fx['repos/cplieger/httpx/rulesets'] = [{'id': 11, 'name': 'dev'}]
        fx['repos/cplieger/httpx/rulesets#p2'] = [{'id': 12, 'name': 'main'}]
        self.fixture.write_text(json.dumps(fx))
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self.writes(calls),
            [
                ('PUT', 'repos/cplieger/httpx/rulesets/11', 'dev'),
                ('PUT', 'repos/cplieger/httpx/rulesets/12', 'main'),
                ('POST', 'repos/cplieger/httpx/rulesets', 'legacy-tags'),
            ],
        )
        self.assertIn(
            ['api', '-i', 'https://api.github.com/repositories/77/rulesets?page=2'], calls
        )

    def test_a_ruleset_listing_that_fails_past_page_one_writes_nothing(self):
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK))
        fx = json.loads(self.fixture.read_text())
        fx['repos/cplieger/httpx/rulesets'] = [{'id': 11, 'name': 'dev'}]
        fx['repos/cplieger/httpx/rulesets#p2'] = {'status': 403}
        self.fixture.write_text(json.dumps(fx))
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('could not be read whole; nothing written', proc.stderr)
        self.assertEqual(self.writes(calls), [])

    def test_two_rulesets_of_one_name_write_nothing(self):
        self.fx(
            dev_ci=consumer_ci(PIN_OK),
            main_ci=consumer_ci(PIN_OK),
            rulesets=[{'id': 11, 'name': 'dev'}, {'id': 13, 'name': 'dev'}],
        )
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('more than one ruleset is named dev (ids 11, 13)', proc.stderr)
        self.assertEqual(self.writes(calls), [])

    def test_a_pin_without_pr_policy_refuses_main_and_still_applies_dev(self):
        for dev_pin, main_pin, base in ((PIN_OK, PIN_OLD, 'main'), (PIN_OLD, PIN_OK, 'dev')):
            with self.subTest(dev=dev_pin[0], main=main_pin[0]):
                self.fx(dev_ci=consumer_ci(dev_pin), main_ci=consumer_ci(main_pin))
                proc, calls = self.run_script('httpx')
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(
                    self.writes(calls),
                    [
                        ('POST', 'repos/cplieger/httpx/rulesets', 'dev'),
                        ('POST', 'repos/cplieger/httpx/rulesets', 'legacy-tags'),
                    ],
                )
                self.assertIn(
                    f'main ruleset refused: {base}: pinned cplieger/ci {PIN_OLD} has no pr-policy job that validate needs',
                    proc.stderr,
                )

    def test_an_unreadable_or_ambiguous_pin_refuses_main(self):
        cases = {
            'consumer ci.yaml missing': (
                {'dev_ci': consumer_ci(PIN_OK)},
                'main: .github/workflows/ci.yaml unreadable',
            ),
            'no pin': (
                {'dev_ci': 'name: CI\n', 'main_ci': consumer_ci(PIN_OK)},
                "dev: want exactly one cplieger/ci ci.yaml pin, found ''",
            ),
            'two pins': (
                {'dev_ci': consumer_ci(PIN_OK, PIN_OLD), 'main_ci': consumer_ci(PIN_OK)},
                f"dev: want exactly one cplieger/ci ci.yaml pin, found '{PIN_OK} {PIN_OLD}'",
            ),
            'pin only in a comment or a run body': (
                {
                    'dev_ci': (
                        f'# cplieger/ci/.github/workflows/ci.yaml@{PIN_OK}\njobs:\n  ci:\n'
                        '    runs-on: ubuntu-26.04\n    steps:\n      - run: |\n'
                        f'          echo uses: cplieger/ci/.github/workflows/ci.yaml@{PIN_OK}\n'
                    ),
                    'main_ci': consumer_ci(PIN_OK),
                },
                "dev: want exactly one cplieger/ci ci.yaml pin, found ''",
            ),
            'not a workflow': (
                {'dev_ci': 'jobs: [\n', 'main_ci': consumer_ci(PIN_OK)},
                'dev: .github/workflows/ci.yaml does not parse as a workflow',
            ),
            'pinned meta unreadable': (
                {'dev_ci': consumer_ci(PIN_OK), 'main_ci': consumer_ci(PIN_OK), 'pinned': {}},
                f'dev: cplieger/ci ci.yaml at {PIN_OK} unreadable',
            ),
            'pr-policy only mentioned': (
                {
                    'dev_ci': consumer_ci(PIN_OK),
                    'main_ci': consumer_ci(PIN_OK),
                    'pinned': {
                        PIN_OK: 'jobs:\n  validate:\n    needs: [pr-policy]\n    # pr-policy:\n'
                    },
                },
                f'dev: pinned cplieger/ci {PIN_OK} has no pr-policy job that validate needs',
            ),
            'pr-policy only inside a multiline scalar': (
                {
                    'dev_ci': consumer_ci(PIN_OK),
                    'main_ci': consumer_ci(PIN_OK),
                    'pinned': {
                        PIN_OK: (
                            'name: |\n  pr-policy:\non:\n  workflow_call:\njobs:\n'
                            '  validate:\n    runs-on: ubuntu-26.04\n'
                        )
                    },
                },
                f'dev: pinned cplieger/ci {PIN_OK} has no pr-policy job that validate needs',
            ),
            'pr-policy a scalar, not a job': (
                {
                    'dev_ci': consumer_ci(PIN_OK),
                    'main_ci': consumer_ci(PIN_OK),
                    'pinned': {PIN_OK: 'jobs:\n  pr-policy: x\n'},
                },
                f'dev: pinned cplieger/ci {PIN_OK} has no pr-policy job that validate needs',
            ),
            'pr-policy a job that validate does not need': (
                {
                    'dev_ci': consumer_ci(PIN_OK),
                    'main_ci': consumer_ci(PIN_OK),
                    'pinned': {PIN_OK: META_CI_ORPHAN_POLICY},
                },
                f'dev: pinned cplieger/ci {PIN_OK} has no pr-policy job that validate needs',
            ),
            'validate not a job': (
                {
                    'dev_ci': consumer_ci(PIN_OK),
                    'main_ci': consumer_ci(PIN_OK),
                    'pinned': {
                        PIN_OK: 'jobs:\n  pr-policy:\n    runs-on: ubuntu-26.04\n  validate: pr-policy\n'
                    },
                },
                f'dev: pinned cplieger/ci {PIN_OK} has no pr-policy job that validate needs',
            ),
            'pinned meta not a workflow': (
                {
                    'dev_ci': consumer_ci(PIN_OK),
                    'main_ci': consumer_ci(PIN_OK),
                    'pinned': {PIN_OK: 'jobs: [\n  pr-policy:\n'},
                },
                f'dev: pinned cplieger/ci {PIN_OK} ci.yaml does not parse as a workflow',
            ),
        }
        for name, (kw, reason) in cases.items():
            with self.subTest(name):
                self.fx(**kw)
                proc, calls = self.run_script('httpx')
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(
                    self.writes(calls),
                    [
                        ('POST', 'repos/cplieger/httpx/rulesets', 'dev'),
                        ('POST', 'repos/cplieger/httpx/rulesets', 'legacy-tags'),
                    ],
                )
                self.assertIn(f'main ruleset refused: {reason}', proc.stderr)

    def test_an_archived_repo_or_a_fork_is_refused_before_any_other_read(self):
        for meta in ({'fork': True}, {'archived': True}):
            with self.subTest(meta=meta):
                self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK), **meta)
                proc, calls = self.run_script('httpx')
                self.assertEqual(proc.returncode, 2)
                self.assertEqual([c[-1] for c in calls], ['repos/cplieger/httpx'])
                self.assertIn(
                    'refusing cplieger/httpx: an archived repository or a fork takes no ruleset',
                    proc.stderr,
                )

    def test_any_other_repo_gets_the_legacy_tags_ruleset_alone(self):
        for repo, default, meta in (
            ('tool-catalog', 'main', {}),
            ('httpx', 'main', {}),
            ('tool-catalog', 'dev', {}),
            ('ci', 'dev', {}),
            ('httpx', 'dev', {'visibility': 'private'}),
            ('httpx', 'dev', {'visibility': None}),
        ):
            with self.subTest(repo=repo, default=default, meta=meta):
                self.fx(
                    repo=repo,
                    default=default,
                    dev_ci=consumer_ci(PIN_OK),
                    main_ci=consumer_ci(PIN_OK),
                    **meta,
                )
                proc, calls = self.run_script(repo)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    self.writes(calls),
                    [('POST', f'repos/cplieger/{repo}/rulesets', 'legacy-tags')],
                )

    def test_a_repo_running_the_trend_gets_the_perf_trend_ruleset(self):
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK), trend='name: T\n')
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            [name for _, _, name in self.writes(calls)],
            ['dev', 'main', 'legacy-tags', 'perf-trend'],
        )
        sent = [
            json.loads(pathlib.Path(c[c.index('--input') + 1]).read_text())
            for c in calls
            if '--input' in c
        ]
        self.assertEqual(sent[-1], json.loads((RULESETS / 'perf-trend.json').read_text()))
        self.fx(repo='tool-catalog', default='main', trend='name: T\n')
        proc, calls = self.run_script('tool-catalog')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self.writes(calls),
            [
                ('POST', 'repos/cplieger/tool-catalog/rulesets', 'legacy-tags'),
                ('POST', 'repos/cplieger/tool-catalog/rulesets', 'perf-trend'),
            ],
        )
        self.assertFalse([c for c in calls if 'ci.yaml' in c[-1]])

    def test_a_dev_only_repo_gets_the_dev_ruleset_alone_and_its_main_is_never_read(self):
        script = self.devonly_script()
        api = 'repos/cplieger/devonly-app/rulesets'
        for rulesets, trend, want in (
            ((), None, [('POST', api, 'dev'), ('POST', api, 'legacy-tags')]),
            (
                [{'id': 11, 'name': 'dev'}, {'id': 12, 'name': 'main'}],
                None,
                [('PUT', f'{api}/11', 'dev'), ('POST', api, 'legacy-tags')],
            ),
            (
                (),
                'name: T\n',
                [('POST', api, 'dev'), ('POST', api, 'legacy-tags'), ('POST', api, 'perf-trend')],
            ),
        ):
            with self.subTest(rulesets=rulesets, trend=trend):
                self.fx(
                    repo='devonly-app', dev_ci=consumer_ci(PIN_OLD), rulesets=rulesets, trend=trend
                )
                proc, calls = self.run_script('devonly-app', script=script)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(self.writes(calls), want)
                self.assertFalse([c for c in calls if 'ci.yaml' in c[-1]])
                self.assertIn(
                    'main ruleset skipped: cplieger/devonly-app is dev-only and has no main',
                    proc.stdout,
                )
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK))
        proc, calls = self.run_script('httpx', script=script)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            [name for _, _, name in self.writes(calls)], ['dev', 'main', 'legacy-tags']
        )

    def test_an_unreadable_trend_caller_applies_nothing(self):
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK), trend={'status': 500})
        proc, calls = self.run_script('httpx')
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.writes(calls), [])
        self.assertIn(f'cplieger/httpx: {TREND_CALLER} unreadable', proc.stderr)

    def test_dry_run_prints_the_bodies_and_writes_nothing(self):
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK))
        proc, calls = self.run_script('--dry-run', 'httpx')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(self.writes(calls), [])
        self.assertFalse(any(c[1].endswith('/rulesets') for c in calls))
        for name in ('dev', 'main', 'legacy-tags'):
            body = json.dumps(
                json.loads((RULESETS / f'{name}.json').read_text()), separators=(',', ':')
            )
            self.assertIn(f'would apply cplieger/httpx ruleset {name}: {body}', proc.stdout)

        self.fx(dev_ci=consumer_ci(PIN_OLD), main_ci=consumer_ci(PIN_OLD))
        proc, calls = self.run_script('--dry-run', 'httpx')
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(self.writes(calls), [])
        self.assertNotIn('ruleset main:', proc.stdout)

    def test_usage_errors_make_no_call(self):
        self.fx()
        for args in ((), ('bad/name',), ('httpx', 'extra'), ('--dry-run',)):
            with self.subTest(args=args):
                proc, calls = self.run_script(*args)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(calls, [])
        for name in ('bad/name', '..', '.', 'x' * 101):
            with self.subTest(name=name):
                proc, calls = self.run_script(name)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(calls, [])
                self.assertIn(
                    f'::error::the <repo> argument is {name}, not one repository name',
                    proc.stderr,
                )


class Owner(ApplyRulesets):
    """The script serves the owner the Actions context names, through owner.sh."""

    def test_an_organization_owner_applies_its_rulesets_behind_its_own_ci_pin(self):
        ci = consumer_ci(PIN_OK, owner='escarcelle')
        self.fx(owner='escarcelle', dev_ci=ci, main_ci=ci)
        proc, calls = self.run_script('httpx', context='escarcelle')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(
            self.writes(calls),
            [
                ('POST', 'repos/escarcelle/httpx/rulesets', 'dev'),
                ('POST', 'repos/escarcelle/httpx/rulesets', 'main'),
                ('POST', 'repos/escarcelle/httpx/rulesets', 'legacy-tags'),
            ],
        )
        self.assertIn(
            [
                'api',
                '-H',
                'Accept: application/vnd.github.raw+json',
                f'repos/escarcelle/ci/contents/.github/workflows/ci.yaml?ref={PIN_OK}',
            ],
            calls,
        )
        self.assertFalse([c for c in calls if 'cplieger' in ' '.join(c)])
        self.assertIn('pin a meta workflow of escarcelle/ci whose validate', proc.stdout)

    def test_a_pin_of_the_other_owners_ci_refuses_main_and_still_applies_dev(self):
        for owner, other in (('cplieger', 'escarcelle'), ('escarcelle', 'cplieger')):
            with self.subTest(owner=owner):
                ci = consumer_ci(PIN_OK, owner=other)
                self.fx(owner=owner, dev_ci=ci, main_ci=ci)
                proc, calls = self.run_script('httpx', context=owner)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(
                    self.writes(calls),
                    [
                        ('POST', f'repos/{owner}/httpx/rulesets', 'dev'),
                        ('POST', f'repos/{owner}/httpx/rulesets', 'legacy-tags'),
                    ],
                )
                self.assertIn(
                    f"main ruleset refused: dev: want exactly one {owner}/ci ci.yaml pin, found ''",
                    proc.stderr,
                )

    def test_a_repository_github_answers_under_another_name_is_refused_before_any_write(self):
        for full in ('escarcelle/httpx', 'cplieger/httpx-renamed', 'evil/httpx', None):
            with self.subTest(full=full):
                self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK), full_name=full)
                proc, calls = self.run_script('httpx')
                self.assertEqual(proc.returncode, 2)
                self.assertEqual([c[-1] for c in calls], ['repos/cplieger/httpx'])
                self.assertIn(
                    f'refusing cplieger/httpx: GitHub answers it as {full or "null"}, '
                    'not a repository of cplieger',
                    proc.stderr,
                )

    def test_a_third_owner_or_none_is_refused_before_any_call(self):
        self.fx(dev_ci=consumer_ci(PIN_OK), main_ci=consumer_ci(PIN_OK))
        for context, named in (
            ('evil', 'names evil, which is not one of the known owners cplieger, escarcelle'),
            (None, 'is empty'),
        ):
            with self.subTest(context=context):
                proc, calls = self.run_script('httpx', context=context)
                self.assertEqual(proc.returncode, 2)
                self.assertEqual(calls, [])
                self.assertIn(
                    f'::error::GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY) {named}', proc.stderr
                )


if __name__ == '__main__':
    unittest.main()
