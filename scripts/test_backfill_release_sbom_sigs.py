"""backfill-release-sbom-sigs.yaml's signing step, run against stub gh and cosign."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'backfill-release-sbom-sigs.yaml'
API = 'https://api.github.com/'

# REST answers from STUB_RELEASES ({repo: [release]}); an asset is its JSON metadata
# unless the read asks for application/octet-stream, as GitHub answers. A listing
# read with `api -i <absolute URL>` gets a raw head whose Link field spells the next
# page unquoted (`rel=next`), at an opaque cursor; STUB_SHORT_PAGE is GitHub
# answering fewer than per_page rows, and STUB_FAIL_PAGE the 1-based page that
# answers 502.
GH_STUB = r"""#!/usr/bin/env python3
import json, os, sys, urllib.parse
API = 'https://api.github.com/'
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\n')
releases = json.load(open(os.environ['STUB_RELEASES']))
if args[:2] == ['release', 'upload']:
    sys.exit(0)
if args[0] != 'api':
    sys.exit(f'gh stub: unexpected {args}')
if args[1] == '-i':
    url = args[2]
    if not url.startswith(API):
        sys.exit(64)
    where, _, query = url[len(API):].partition('?')
    q = dict(urllib.parse.parse_qsl(query))
    repo = where.split('/')[2]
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


def resolve(repos, fleet='app other'):
    """Runs the resolve step; returns the process and its `repos` output, or None."""
    with tempfile.TemporaryDirectory() as name:
        out = pathlib.Path(name) / 'output'
        out.write_text('')
        (pathlib.Path(name) / '_ci').symlink_to(ROOT)
        proc = subprocess.run(
            ['bash', '-e', '-c', step_named('Resolve')['run']],
            capture_output=True,
            text=True,
            cwd=name,
            env={
                **os.environ,
                'FLEET': fleet,
                'INPUT_REPOS': repos,
                'GITHUB_OUTPUT': str(out),
                'GITHUB_WORKSPACE': name,
            },
            check=False,
        )
        lines = out.read_text().splitlines()
    assert len(lines) <= 1, lines
    return proc, lines[0].removeprefix('repos=') if lines else None


class ResolveStep(unittest.TestCase):
    def test_all_is_the_frozen_list_and_names_are_trimmed_and_joined(self):
        for given, want in (
            ('all', 'app,other'),
            ('app', 'app'),
            (' app , docker-x.y_z ', 'app,docker-x.y_z'),
        ):
            with self.subTest(given=given):
                proc, repos = resolve(given)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(repos, want)

    def test_an_empty_list_fails_rather_than_minting_for_every_repo(self):
        for given in ('', ' , ', ','):
            with self.subTest(given=given):
                proc, repos = resolve(given)
                self.assertEqual(proc.returncode, 1)
                self.assertIn('::error::no repository to backfill', proc.stdout)
                self.assertIsNone(repos)

    def test_a_name_github_would_not_allow_fails_before_the_mint(self):
        for given in ('app,../x', 'other/app', 'a;b', '*', '$(id)', '.', 'app,..'):
            with self.subTest(given=given):
                proc, repos = resolve(given)
                self.assertEqual(proc.returncode, 1)
                self.assertIn('::error::not a repository name', proc.stdout)
                self.assertIsNone(repos)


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
                'owner': 'cplieger',
                'repositories': '${{ steps.targets.outputs.repos }}',
                'permission-contents': 'write',
                'permission-metadata': 'read',
            },
        )
        self.assertEqual(steps[mint_at - 1]['id'], 'targets')
        tokens = {s['name']: s['env']['GH_TOKEN'] for s in steps if 'GH_TOKEN' in s.get('env', {})}
        self.assertEqual(
            tokens,
            {'Sign and upload missing SBOM signatures': '${{ steps.app-token.outputs.token }}'},
        )
        self.assertEqual(steps[mint_at + 1]['env']['REPOS'], '${{ steps.targets.outputs.repos }}')


class Checkout(unittest.TestCase):
    def test_the_listing_helper_is_checked_out_and_run_on_the_pinned_python(self):
        """Every listing read goes through ghrest.py walk, which the sparse
        checkout has to carry and the runner's own python3 cannot run."""
        steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['backfill']['steps']
        (checkout,) = [s for s in steps if s.get('uses', '').startswith('actions/checkout@')]
        self.assertEqual(
            checkout['with']['sparse-checkout'].split(), ['scripts/gha-log.sh', 'scripts/ghrest.py']
        )
        names = [s.get('name') for s in steps]
        setup = steps[names.index('Setup Python')]
        self.assertEqual(setup['with']['python-version'], '3.15')
        self.assertEqual(names.index('Setup Python'), steps.index(checkout) + 1)
        self.assertNotIn('--paginate', WORKFLOW.read_text())


class SignStep(unittest.TestCase):
    def run_step(
        self, releases, repos='app', limit='10', dry_run='true', short_page=None, fail_page=None
    ):
        resolved, targets = resolve(repos)
        self.assertEqual(resolved.returncode, 0, resolved.stdout)
        step = step_named('Sign')
        with tempfile.TemporaryDirectory() as name:
            tmp = pathlib.Path(name)
            for tool, body in (('gh', GH_STUB), ('cosign', COSIGN_STUB)):
                (tmp / tool).write_text(body)
                (tmp / tool).chmod(0o755)
            (tmp / 'releases.json').write_text(json.dumps(releases))
            (tmp / '_ci').symlink_to(ROOT)
            env = {
                **os.environ,
                'GITHUB_WORKSPACE': str(tmp),
                'PATH': f'{tmp}{os.pathsep}{os.environ["PATH"]}',
                'STUB_LOG': str(tmp / 'log'),
                'STUB_RELEASES': str(tmp / 'releases.json'),
                'REPOS': targets,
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

    def test_unsigned_sboms_are_signed_and_every_other_release_is_skipped(self):
        releases = {
            'app': [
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
        proc, log = self.run_step({'app': [release('v1.2.0', 'sbom.spdx.json')]}, dry_run='false')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        (sign,) = [c for c in log if c.startswith('cosign ')]
        self.assertTrue(sign.split()[3].endswith('/app/v1.2.0/sbom.spdx.json'), sign)
        self.assertIn('signed sbom bytes of v1.2.0-0', log)

    def test_a_dry_run_signs_and_uploads_nothing(self):
        proc, log = self.run_step({'app': [release('v1.2.0', 'sbom.spdx.json')]})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('v1.2.0: WOULD sign + upload', proc.stdout)
        self.assertFalse([c for c in log if c.startswith('cosign ') or '"upload"' in c])

    def test_the_limit_bounds_the_releases_scanned_and_pages_past_it_are_never_read(self):
        rows = [release(f'v1.0.{n}', 'notes.txt') for n in range(250, 0, -1)]
        for limit, scanned, reads in (('3', 3, 1), ('100', 100, 1), ('150', 150, 2)):
            with self.subTest(limit=limit):
                proc, log = self.run_step({'app': rows}, limit=limit)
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
        proc, log = self.run_step({'app': rows}, limit='5', short_page=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('skipped=5 ', proc.stdout)
        self.assertEqual(len([c for c in log if c.startswith('["api", "-i"')]), 3)

    def test_a_failure_after_the_limit_was_met_is_never_reached(self):
        """A limit of one met on page one needs no page two, so page two's
        failure cannot fail the repository; a limit of two needs it and fails."""
        rows = [release('v1.0.2', 'notes.txt'), release('v1.0.1', 'notes.txt')]
        proc, _ = self.run_step({'app': rows}, limit='1', short_page=1, fail_page=2)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('skipped=1 ', proc.stdout)
        proc, log = self.run_step({'app': rows}, limit='2', short_page=1, fail_page=2)
        self.assertEqual(proc.returncode, 1)
        self.assertIn('::error::cplieger/app: could not list the releases', proc.stdout)
        self.assertFalse([c for c in log if c.startswith('cosign ')])

    def test_a_failed_listing_read_stops_the_run_rather_than_reading_as_no_releases(self):
        """A repository the token cannot list answers an error, not an empty
        listing, and signing fewer releases than asked at exit 0 is the failure
        an operator cannot see."""
        proc, log = self.run_step({'other': [release('v2.0.0', 'sbom.spdx.json')]}, repos='app')
        self.assertEqual(proc.returncode, 1)
        self.assertIn('::error::cplieger/app: could not list the releases', proc.stdout)
        self.assertNotIn('no releases found', proc.stdout)
        self.assertFalse([c for c in log if c.startswith('cosign ')])

    def test_a_limit_that_is_not_a_positive_integer_reads_nothing(self):
        for limit in ('', '0', 'ten', '-1'):
            with self.subTest(limit=limit):
                proc, log = self.run_step({'app': []}, limit=limit)
                self.assertEqual(proc.returncode, 1)
                self.assertIn('limit must be a positive integer', proc.stdout)
                self.assertEqual(log, [])

    def test_an_immutable_release_is_skipped_before_anything_is_read_or_signed(self):
        releases = {
            'app': [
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
        proc, _ = self.run_step({'app': [rel]}, dry_run='false')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('v1.2.0: signed + uploaded', proc.stdout)

    def test_a_repo_without_releases_is_reported_and_the_run_goes_on(self):
        releases = {'app': [], 'other': [release('v2.0.0', 'notes.txt')]}
        proc, _ = self.run_step(releases, repos='all')
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn('no releases found', proc.stdout)
        self.assertIn('v2.0.0: no sbom.spdx.json asset, skip', proc.stdout)


if __name__ == '__main__':
    unittest.main()
