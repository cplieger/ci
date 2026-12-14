"""backfill-release-sbom-sigs.yaml's signing step, run against stub gh and cosign."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

import gh_stub
import owner_fixture
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'backfill-release-sbom-sigs.yaml'
API = 'https://api.github.com/'

# The account type of each owner (STUB_TYPES) and its repository listing (STUB_LISTING)
# at the listing path owner.sh reads for that type. REST answers from STUB_RELEASES
# ({full_name: [release]}); an asset is its JSON metadata unless the read asks for
# application/octet-stream, as GitHub answers. A release listing read with
# `api -i <absolute URL>` gets a raw head whose Link field spells the next page
# unquoted (`rel=next`), at an opaque cursor; STUB_SHORT_PAGE is GitHub answering
# fewer than per_page rows, and STUB_FAIL_PAGE the 1-based page that answers 502.
GH_STUB = r"""#!/usr/bin/env python3
import json, os, sys, urllib.parse
API = 'https://api.github.com/'
LISTINGS = {f'{API}user/repos?affiliation=owner&per_page=100&page=1',
            f'{API}orgs/escarcelle/repos?per_page=100&page=1'}
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\n')
if args[:2] == ['release', 'upload']:
    sys.exit(0)
if args[0] != 'api':
    sys.exit(f'gh stub: unexpected {args}')
if args[1].startswith('users/') and args[2:] == ['--jq', '.type']:
    print(json.loads(os.environ['STUB_TYPES'])[args[1].removeprefix('users/')])
    sys.exit(0)
if args[1] == '-i' and args[2] in LISTINGS:
    sys.stdout.write('HTTP/2.0 200 R\n\r\n' + os.environ['STUB_LISTING'])
    sys.exit(0)
releases = json.load(open(os.environ['STUB_RELEASES']))
if args[1] == '-i':
    url = args[2]
    if not url.startswith(API):
        sys.exit(64)
    where, _, query = url[len(API):].partition('?')
    q = dict(urllib.parse.parse_qsl(query))
    repo = '/'.join(where.split('/')[1:3])
    rows = releases.get(repo)
    if rows is None or not where.endswith('/releases'):
        sys.stdout.write('HTTP/2.0 404 R\n\r\n{"message": "Not Found"}')
        sys.exit(1)
    per = int(q.get('per_page', 30))
    if os.environ.get('STUB_SHORT_PAGE'):
        per = min(per, int(os.environ['STUB_SHORT_PAGE']))
    at = int(q.get('after', 0))
    page = at // per + 1
    if str(page) == os.environ.get('STUB_FAIL_PAGE'):
        sys.stdout.write('HTTP/2.0 502 R\n\r\n{"message": "Bad Gateway"}')
        sys.exit(1)
    head = 'HTTP/2.0 200 R\n'
    if at + per < len(rows):
        head += f'Link: <{API}{where}?per_page={q.get("per_page", 30)}&after={at + per}>; rel=next\r\n'
    sys.stdout.write(head + '\r\n' + json.dumps(rows[at : at + per]))
    sys.exit(0)
path = [a for a in args[1:] if a.startswith('repos/')][0]
where, _, query = path.partition('?')
if '/releases/assets/' in where:
    if 'Accept: application/octet-stream' in args:
        print('sbom bytes of ' + where.rsplit('/', 1)[1])
    else:
        print(json.dumps({'id': where.rsplit('/', 1)[1]}))
else:
    sys.exit(f'gh stub: unexpected {args}')
"""
COSIGN_STUB = """#!/bin/sh
echo "cosign $*" >>"$STUB_LOG"
echo "signed $(cat "$3")" >>"$STUB_LOG"
"""


def release(tag, *assets, immutable=False):
    return {
        'tag_name': tag,
        'immutable': immutable,
        'assets': [{'id': f'{tag}-{i}', 'name': n, 'size': 1} for i, n in enumerate(assets)],
    }


def job_steps():
    return yaml.safe_load(WORKFLOW.read_text())['jobs']['backfill']['steps']


def step_named(name):
    (step,) = [s for s in job_steps() if s.get('name', '').startswith(name)]
    return step


# The other owner's `app` shows a resolve that skipped the owner filter.
LISTING = [
    owner_fixture.repo_row('cplieger', 'app'),
    owner_fixture.repo_row('cplieger', 'other'),
    owner_fixture.repo_row('cplieger', 'docker-x.y_z'),
    owner_fixture.repo_row('escarcelle', 'app'),
]
SHELL_LISTING_URLS = {
    'cplieger': f'{API}user/repos?affiliation=owner&per_page=100&page=1',
    'escarcelle': f'{API}orgs/escarcelle/repos?per_page=100&page=1',
}


def stub_env(tmp: pathlib.Path, listing) -> dict:
    """The environment that puts GH_STUB first on PATH, logging to tmp/log."""
    gh_stub.install(tmp, GH_STUB, walks=True)
    return {
        'PATH': f'{tmp}{os.pathsep}{os.environ["PATH"]}',
        'STUB_LOG': str(tmp / 'log'),
        'STUB_TYPES': json.dumps(owner_fixture.ACCOUNT_TYPES),
        'STUB_LISTING': json.dumps(listing),
    }


def gh_calls(tmp: pathlib.Path) -> list:
    log = tmp / 'log'
    lines = log.read_text().splitlines() if log.exists() else []
    return [json.loads(c) for c in lines if c.startswith('[')]


def resolve(repos, fleet='app other', owner='cplieger', listing=LISTING):
    """Runs the resolve step as `owner`; returns the process, its outputs and its gh calls."""
    with tempfile.TemporaryDirectory() as name:
        tmp = pathlib.Path(name)
        out = tmp / 'output'
        out.write_text('')
        (tmp / '_ci').symlink_to(ROOT)
        proc = subprocess.run(
            ['bash', '-e', '-c', step_named('Resolve')['run']],
            capture_output=True,
            text=True,
            cwd=name,
            env={
                **os.environ,
                **stub_env(tmp, listing),
                'OWNER': owner,
                'FLEET': fleet,
                'INPUT_REPOS': repos,
                'GITHUB_OUTPUT': str(out),
                'GITHUB_WORKSPACE': name,
            },
            check=False,
        )
        outputs = dict(line.split('=', 1) for line in out.read_text().splitlines())
        return proc, outputs, gh_calls(tmp)


class ResolveStep(unittest.TestCase):
    def test_all_is_the_frozen_list_and_names_are_trimmed_and_joined(self):
        for given, want in (
            ('all', 'app,other'),
            ('app', 'app'),
            (' app , docker-x.y_z ', 'app,docker-x.y_z'),
        ):
            with self.subTest(given=given):
                proc, outputs, _ = resolve(given)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(
                    outputs,
                    {
                        'repos': want,
                        'full-names': ','.join(f'cplieger/{n}' for n in want.split(',')),
                    },
                )

    def test_an_empty_list_fails_rather_than_minting_for_every_repo(self):
        for given in ('', ' , ', ','):
            with self.subTest(given=given):
                proc, outputs, _ = resolve(given)
                self.assertEqual(proc.returncode, 1)
                self.assertIn('::error::no repository to backfill', proc.stdout)
                self.assertEqual(outputs, {})

    def test_a_name_github_would_not_allow_fails_before_the_mint(self):
        for given, bad in (
            ('app,../x', '../x'),
            ('other/app', 'other/app'),
            ('a;b', 'a;b'),
            ('*', '*'),
            ('$(id)', '$(id)'),
            ('.', '.'),
            ('app,..', '..'),
            ('x' * 101, 'x' * 101),
        ):
            with self.subTest(given=given):
                proc, outputs, calls = resolve(given)
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(
                    proc.stderr,
                    f'::error::the repos input is {bad}, not one repository name (letters, '
                    'digits, ".", "_" and "-", never "." or "..")\n',
                )
                self.assertEqual(outputs, {})
                self.assertEqual(calls, [], 'refused before the listing')


class Authentication(unittest.TestCase):
    def test_the_sign_step_alone_holds_an_app_token_scoped_to_the_resolved_repos(self):
        self.assertNotIn('SYNC_PAT', WORKFLOW.read_text())
        steps = job_steps()
        names = [s['name'] for s in steps]
        mint_at = names.index('Mint the App token')
        self.assertEqual(names[mint_at - 1], 'Resolve the repositories')
        self.assertEqual(names[mint_at + 1], 'Sign and upload missing SBOM signatures')
        mint = steps[mint_at]
        self.assertEqual(mint['id'], 'app-token')
        self.assertRegex(mint['uses'], r'^actions/create-github-app-token@[0-9a-f]{40}$')
        self.assertNotIn('continue-on-error', mint)
        self.assertNotIn('if', mint)
        self.assertEqual(
            mint['with'],
            {
                'client-id': '${{ secrets.SYNC_APP_ID }}',
                'private-key': '${{ secrets.SYNC_APP_PRIVATE_KEY }}',
                'owner': '${{ github.repository_owner }}',
                'repositories': '${{ steps.targets.outputs.repos }}',
                'permission-contents': 'write',
                'permission-metadata': 'read',
            },
        )
        self.assertEqual(steps[mint_at - 1]['id'], 'targets')
        self.assertEqual(steps[mint_at - 1]['env']['OWNER'], '${{ github.repository_owner }}')
        tokens = {s['name']: s['env']['GH_TOKEN'] for s in steps if 'GH_TOKEN' in s.get('env', {})}
        self.assertEqual(
            tokens,
            {
                'Resolve the repositories': '${{ secrets.CI_SCHEDULE }}',
                'Sign and upload missing SBOM signatures': '${{ steps.app-token.outputs.token }}',
            },
        )
        self.assertEqual(
            steps[mint_at + 1]['env']['FULL_NAMES'], '${{ steps.targets.outputs.full-names }}'
        )


class Checkout(unittest.TestCase):
    def test_the_listing_helper_is_checked_out_and_run_on_the_pinned_python(self):
        """Every listing read goes through ghrest.py walk, which the sparse
        checkout has to carry and the runner's own python3 cannot run."""
        steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['backfill']['steps']
        (checkout,) = [s for s in steps if s.get('uses', '').startswith('actions/checkout@')]
        self.assertEqual(
            checkout['with']['sparse-checkout'].split(),
            [
                'scripts/gh-api.sh',
                'scripts/gha-log.sh',
                'scripts/ghrest.py',
                'scripts/install-tool.sh',
                'scripts/owner-repos.sh',
                'scripts/owner.sh',
                'scripts/workflow_commands.py',
            ],
        )
        names = [s.get('name') for s in steps]
        setup = steps[names.index('Setup Python')]
        self.assertEqual(setup['with']['python-version'], '3.15')
        self.assertEqual(names.index('Setup Python'), steps.index(checkout) + 1)
        self.assertNotIn('--paginate', WORKFLOW.read_text())


class SignHarness(unittest.TestCase):
    def run_step(
        self,
        releases,
        repos='app',
        limit='10',
        dry_run='true',
        short_page=None,
        fail_page=None,
        **resolve_args,
    ):
        resolved, outputs, _ = resolve(repos, **resolve_args)
        self.assertEqual(resolved.returncode, 0, resolved.stdout)
        step = step_named('Sign')
        with tempfile.TemporaryDirectory() as name:
            tmp = pathlib.Path(name)
            (tmp / 'cosign').write_text(COSIGN_STUB)
            (tmp / 'cosign').chmod(0o755)
            (tmp / 'releases.json').write_text(json.dumps(releases))
            (tmp / '_ci').symlink_to(ROOT)
            env = {
                **os.environ,
                **stub_env(tmp, []),
                'GITHUB_WORKSPACE': str(tmp),
                'STUB_RELEASES': str(tmp / 'releases.json'),
                'FULL_NAMES': outputs['full-names'],
                'INPUT_LIMIT': limit,
                'INPUT_DRY_RUN': dry_run,
                'GITHUB_API_URL': 'https://api.github.com',
            }
            if short_page is not None:
                env['STUB_SHORT_PAGE'] = str(short_page)
            if fail_page is not None:
                env['STUB_FAIL_PAGE'] = str(fail_page)
            proc = subprocess.run(
                ['bash', '-e', '-c', step['run']],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            log = (tmp / 'log').read_text().splitlines() if (tmp / 'log').exists() else []
            return proc, log


class SignStep(SignHarness):
    def test_unsigned_sboms_are_signed_and_every_other_release_is_skipped(self):
        releases = {
            'cplieger/app': [
                release('v1.2.0', 'sbom.spdx.json'),
                release('v1.1.0', 'sbom.spdx.json', 'sbom.spdx.json.sigstore.json'),
                release('v1.0.0', 'notes.txt'),
            ]
        }
        proc, log = self.run_step(releases, dry_run='false')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('v1.2.0: signed + uploaded sbom.spdx.json.sigstore.json', proc.stdout)
        self.assertIn('v1.1.0: already has a signature asset, skip', proc.stdout)
        self.assertIn('v1.0.0: no sbom.spdx.json asset, skip', proc.stdout)
        self.assertIn('Done. signed=1 skipped=2 dry_run=false', proc.stdout)
        calls = [json.loads(c) for c in log if c.startswith('[')]
        self.assertEqual(
            calls[0],
            ['api', '-i', 'https://api.github.com/repos/cplieger/app/releases?per_page=100&page=1'],
        )
        self.assertIn(
            [
                'api',
                '-H',
                'Accept: application/octet-stream',
                'repos/cplieger/app/releases/assets/v1.2.0-0',
            ],
            calls,
        )
        self.assertEqual(
            [c[:3] for c in calls if c[0] == 'release'], [['release', 'upload', 'v1.2.0']]
        )
        signed = [c for c in log if c.startswith('cosign ')]
        self.assertEqual(len(signed), 1)
        self.assertFalse([c for c in calls if c[:2] in (['release', 'list'], ['release', 'view'])])

    def test_the_downloaded_bytes_are_the_asset_not_its_metadata(self):
        proc, log = self.run_step(
            {'cplieger/app': [release('v1.2.0', 'sbom.spdx.json')]}, dry_run='false'
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (sign,) = [c for c in log if c.startswith('cosign ')]
        self.assertTrue(sign.split()[3].endswith('/app/v1.2.0/sbom.spdx.json'), sign)
        self.assertIn('signed sbom bytes of v1.2.0-0', log)

    def test_a_dry_run_signs_and_uploads_nothing(self):
        proc, log = self.run_step({'cplieger/app': [release('v1.2.0', 'sbom.spdx.json')]})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('v1.2.0: WOULD sign + upload', proc.stdout)
        self.assertFalse([c for c in log if c.startswith('cosign ') or '"upload"' in c])

    def test_the_limit_bounds_the_releases_scanned_and_pages_past_it_are_never_read(self):
        rows = [release(f'v1.0.{n}', 'notes.txt') for n in range(250, 0, -1)]
        for limit, scanned, reads in (('3', 3, 1), ('100', 100, 1), ('150', 150, 2)):
            with self.subTest(limit=limit):
                proc, log = self.run_step({'cplieger/app': rows}, limit=limit)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn(f'skipped={scanned} ', proc.stdout)
                listing = [json.loads(c) for c in log if c.startswith('["api", "-i"')]
                self.assertEqual(len(listing), reads)
                self.assertEqual(
                    listing[0][2], f'{API}repos/cplieger/app/releases?per_page=100&page=1'
                )

    def test_a_page_shorter_than_the_request_does_not_underfill_the_limit(self):
        """GitHub answers the page size it chooses, so a limit of 5 read from
        pages of 2 follows the advertised next page until five are read."""
        rows = [release(f'v1.0.{n}', 'notes.txt') for n in range(10, 0, -1)]
        proc, log = self.run_step({'cplieger/app': rows}, limit='5', short_page=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('skipped=5 ', proc.stdout)
        self.assertEqual(len([c for c in log if c.startswith('["api", "-i"')]), 3)

    def test_a_failure_after_the_limit_was_met_is_never_reached(self):
        """A limit of one met on page one needs no page two, so page two's
        failure cannot fail the repository; a limit of two needs it and fails."""
        rows = [release('v1.0.2', 'notes.txt'), release('v1.0.1', 'notes.txt')]
        proc, _ = self.run_step({'cplieger/app': rows}, limit='1', short_page=1, fail_page=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('skipped=1 ', proc.stdout)
        proc, log = self.run_step({'cplieger/app': rows}, limit='2', short_page=1, fail_page=2)
        self.assertEqual(proc.returncode, 1)
        self.assertIn('::error::cplieger/app: could not list the releases', proc.stdout)
        self.assertFalse([c for c in log if c.startswith('cosign ')])

    def test_a_failed_listing_read_stops_the_run_rather_than_reading_as_no_releases(self):
        """A repository the token cannot list answers an error, not an empty
        listing, and signing fewer releases than asked at exit 0 is the failure
        an operator cannot see."""
        proc, log = self.run_step(
            {'cplieger/other': [release('v2.0.0', 'sbom.spdx.json')]}, repos='app'
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn('::error::cplieger/app: could not list the releases', proc.stdout)
        self.assertNotIn('no releases found', proc.stdout)
        self.assertFalse([c for c in log if c.startswith('cosign ')])

    def test_a_limit_that_is_not_a_positive_integer_reads_nothing(self):
        for limit in ('', '0', 'ten', '-1'):
            with self.subTest(limit=limit):
                proc, log = self.run_step({'cplieger/app': []}, limit=limit)
                self.assertEqual(proc.returncode, 1)
                self.assertIn('limit must be a positive integer', proc.stdout)
                self.assertEqual(log, [])

    def test_an_immutable_release_is_skipped_before_anything_is_read_or_signed(self):
        releases = {
            'cplieger/app': [
                release('v1.3.0', 'sbom.spdx.json', immutable=True),
                release('v1.2.0', 'sbom.spdx.json'),
            ]
        }
        for dry_run in ('true', 'false'):
            with self.subTest(dry_run=dry_run):
                proc, log = self.run_step(releases, dry_run=dry_run)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('v1.3.0: immutable release, assets cannot be added', proc.stdout)
                self.assertIn(f'Done. signed=1 skipped=1 dry_run={dry_run}', proc.stdout)
                touched = [c for c in log if 'v1.3.0' in c]
                self.assertEqual(touched, [], 'no download, signature or upload for it')

    def test_a_release_without_the_field_is_signed_as_a_mutable_one(self):
        rel = release('v1.2.0', 'sbom.spdx.json')
        del rel['immutable']
        proc, _ = self.run_step({'cplieger/app': [rel]}, dry_run='false')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('v1.2.0: signed + uploaded', proc.stdout)

    def test_a_repo_without_releases_is_reported_and_the_run_goes_on(self):
        releases = {'cplieger/app': [], 'cplieger/other': [release('v2.0.0', 'notes.txt')]}
        proc, _ = self.run_step(releases, repos='all')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('no releases found', proc.stdout)
        self.assertIn('v2.0.0: no sbom.spdx.json asset, skip', proc.stdout)


class Owner(SignHarness):
    def test_two_owners_each_backfill_only_their_own_repository(self):
        listing = owner_fixture.TWO_OWNER_LISTING
        releases = {
            full: [release('v1.0.0', 'sbom.spdx.json')] for full in owner_fixture.OWN_REPO.values()
        }
        for owner, full in owner_fixture.OWN_REPO.items():
            name = full.split('/')[1]
            other = ({'mine', 'theirs'} - {name}).pop()
            with self.subTest(owner=owner):
                proc, outputs, calls = resolve('all', 'mine theirs', owner, listing)
                self.assertEqual(proc.returncode, 0, proc.stdout)
                self.assertEqual(outputs, {'repos': name, 'full-names': full})
                self.assertEqual(
                    calls,
                    [
                        ['api', f'users/{owner}', '--jq', '.type'],
                        ['api', '-i', SHELL_LISTING_URLS[owner]],
                    ],
                )
                self.assertIn(
                    f'::notice::{owner} holds no live, non-fork repository {other}, so it is left out',
                    proc.stdout,
                )
                proc, log = self.run_step(
                    releases,
                    repos='all',
                    dry_run='false',
                    fleet='mine theirs',
                    owner=owner,
                    listing=listing,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn('Done. signed=1 skipped=0 dry_run=false', proc.stdout)
                calls = [json.loads(c) for c in log if c.startswith('[')]
                paths = [a.removeprefix(API) for c in calls for a in c if 'repos/' in a]
                self.assertTrue(paths)
                for path in paths:
                    self.assertTrue(path.startswith(f'repos/{full}/'), path)
                (upload,) = [c for c in calls if c[0] == 'release']
                self.assertEqual(upload[upload.index('-R') + 1], full)

    def test_a_name_the_owner_does_not_hold_is_refused_before_the_mint(self):
        listing = [
            *owner_fixture.TWO_OWNER_LISTING,
            owner_fixture.repo_row('cplieger', 'old', archived=True),
            owner_fixture.repo_row('cplieger', 'copy', fork=True),
        ]
        for owner, given in (
            ('cplieger', 'theirs'),
            ('escarcelle', 'mine'),
            ('cplieger', 'mine,old'),
            ('cplieger', 'copy'),
        ):
            with self.subTest(owner=owner, given=given):
                proc, outputs, _ = resolve(given, owner=owner, listing=listing)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(
                    f'::error::{owner} holds no live, non-fork repository {given.split(",")[-1]}',
                    proc.stdout,
                )
                self.assertEqual(outputs, {})
        proc, outputs, _ = resolve('all', 'mine old copy', 'cplieger', listing)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(outputs, {'repos': 'mine', 'full-names': 'cplieger/mine'})
        for left in ('old', 'copy'):
            self.assertIn(f'cplieger holds no live, non-fork repository {left}, so it', proc.stdout)

    def test_a_fleet_the_owner_holds_none_of_fails_before_the_mint(self):
        proc, outputs, _ = resolve('all', 'theirs', 'cplieger', owner_fixture.TWO_OWNER_LISTING)
        self.assertEqual(proc.returncode, 1)
        self.assertIn('::error::no repository to backfill', proc.stdout)
        self.assertEqual(outputs, {})

    def test_a_listing_name_differing_in_case_resolves_to_the_listed_name(self):
        proc, outputs, _ = resolve('App', listing=LISTING)
        self.assertEqual(proc.returncode, 0, proc.stdout)
        self.assertEqual(outputs, {'repos': 'app', 'full-names': 'cplieger/app'})

    def test_a_third_owner_or_none_is_refused_before_any_call(self):
        for owner, why in (
            ('evil', 'github.repository_owner names evil, which is not one of the known owners'),
            ('', 'github.repository_owner is empty'),
        ):
            with self.subTest(owner=owner):
                proc, outputs, calls = resolve('app', owner=owner)
                self.assertEqual(proc.returncode, 1)
                self.assertIn(f'::error::{why}', proc.stdout + proc.stderr)
                self.assertEqual((outputs, calls), ({}, []))

    def test_a_listing_row_that_cannot_be_attributed_fails_before_the_mint(self):
        row = owner_fixture.repo_row('cplieger', 'app')
        del row['owner']
        proc, outputs, _ = resolve('app', listing=[row])
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn('a repository row names no owner login or full name', proc.stderr)
        self.assertEqual(outputs, {})


if __name__ == '__main__':
    unittest.main()
