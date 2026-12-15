"""trigger-renovate.yaml's redelivery step, run against a stub gh."""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import tempfile
import unittest

import gh_stub
import yaml

ROOT = pathlib.Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'trigger-renovate.yaml'
API = 'https://api.github.com/'
HOOK = 'https://hooks.example/listener/github/procedure/renovate'

# A listing read with `api -i <absolute URL>` answers the pages in STUB_FIXTURE
# ({path: [page rows, ...]}), each page but the last advertising the next one
# unquoted (`rel=next`) at an opaque cursor; a page that is the string "502"
# fails. A delivery detail answers its payload ref from the same fixture.
GH_STUB = r"""#!/usr/bin/env python3
import json, os, subprocess, sys
API = 'https://api.github.com/'
args = sys.argv[1:]
with open(os.environ['STUB_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\n')
fx = json.load(open(os.environ['STUB_FIXTURE']))
if args[:2] == ['api', '-i']:
    path, _, query = args[2][len(API):].partition('?')
    pages = fx.get(path)
    at = int(dict(p.split('=') for p in query.split('&')).get('cursor', 0))
    if pages is None or pages[at] == '502':
        sys.stdout.write('HTTP/2.0 502 R\n\r\n{"message": "Bad Gateway"}')
        sys.exit(1)
    head = 'HTTP/2.0 200 R\n'
    if at + 1 < len(pages):
        head += f'Link: <{API}{path}?cursor={at + 1}>; rel=next\r\n'
    sys.stdout.write(head + '\r\n' + json.dumps(pages[at]))
    sys.exit(0)
if args[:3] == ['api', '--method', 'POST']:
    sys.exit(0)
path = args[1]
ref = fx['refs'][path.rsplit('/', 1)[1]]
jq = args[args.index('--jq') + 1]
out = subprocess.run(['jq', '-r', jq], input=json.dumps({'request': {'payload': {'ref': ref}}}),
                     capture_output=True, text=True, check=True).stdout
sys.stdout.write(out)
"""


def hook(hid, url=HOOK, active=True, events=('push',)):
    return {'id': hid, 'active': active, 'events': list(events), 'config': {'url': url}}


def step():
    steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['trigger']['steps']
    (found,) = [s for s in steps if s.get('name', '').startswith('Redeliver')]
    return found


class Checkout(unittest.TestCase):
    def test_the_listing_helper_is_checked_out_and_run_on_the_pinned_python(self):
        """Every listing read goes through ghrest.py walk, which the sparse
        checkout has to carry and the runner's own python3 cannot run."""
        steps = yaml.safe_load(WORKFLOW.read_text())['jobs']['trigger']['steps']
        (checkout,) = [s for s in steps if s.get('uses', '').startswith('actions/checkout@')]
        self.assertEqual(
            checkout['with']['sparse-checkout'].split(),
            [
                'scripts/gh-api.sh',
                'scripts/gha-log.sh',
                'scripts/ghrest.py',
                'scripts/workflow_commands.py',
            ],
        )
        names = [s.get('name') for s in steps]
        setup = steps[names.index('Setup Python')]
        self.assertEqual(setup['with']['python-version'], '3.15')
        self.assertEqual(names.index('Setup Python'), steps.index(checkout) + 1)
        self.assertNotIn('--paginate', WORKFLOW.read_text())


class Redeliver(unittest.TestCase):
    def run_step(self, hooks, deliveries=None, refs=None, repo='cplieger/ci', token='token'):
        fx = {f'repos/{repo}/hooks': hooks, 'refs': refs or {}}
        if deliveries is not None:
            fx[f'repos/{repo}/hooks/7/deliveries'] = deliveries
        with tempfile.TemporaryDirectory() as name:
            tmp = pathlib.Path(name)
            gh_stub.install(tmp, GH_STUB, walks=True)
            (tmp / 'fx.json').write_text(json.dumps(fx))
            (tmp / '_ci').symlink_to(ROOT)
            env = {
                **os.environ,
                'GITHUB_WORKSPACE': str(tmp),
                'PATH': f'{tmp}{os.pathsep}{os.environ["PATH"]}',
                'STUB_LOG': str(tmp / 'log'),
                'STUB_FIXTURE': str(tmp / 'fx.json'),
                'GH_TOKEN': token,
                'REPO': repo,
                'REASON': 'test',
                'GITHUB_API_URL': 'https://api.github.com',
            }
            proc = subprocess.run(
                ['bash', '-e', '-c', step()['run']],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            log = (tmp / 'log').read_text().splitlines() if (tmp / 'log').exists() else []
            return proc, [json.loads(c) for c in log]

    @staticmethod
    def posts(calls):
        return [c[3] for c in calls if c[:3] == ['api', '--method', 'POST']]

    def test_a_hook_on_page_two_is_found_through_an_unquoted_next_link(self):
        proc, calls = self.run_step(
            [[hook(3, url='https://other.example/x')], [hook(7)]],
            [[{'id': 1, 'event': 'push'}]],
            {'1': 'refs/heads/main'},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('hook_id=7', proc.stdout)
        self.assertIn(['api', '-i', f'{API}repos/cplieger/ci/hooks?cursor=1'], calls)
        self.assertEqual(self.posts(calls), ['repos/cplieger/ci/hooks/7/deliveries/1/attempts'])

    def test_two_owners_each_redeliver_their_own_ci_s_hook(self):
        for repo in ('cplieger/ci', 'escarcelle/ci'):
            with self.subTest(repo=repo):
                proc, calls = self.run_step(
                    [[hook(7)]], [[{'id': 1, 'event': 'push'}]], {'1': 'refs/heads/main'}, repo=repo
                )
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertEqual(
                    calls[0], ['api', '-i', f'{API}repos/{repo}/hooks?per_page=100&page=1']
                )
                self.assertEqual(self.posts(calls), [f'repos/{repo}/hooks/7/deliveries/1/attempts'])

    def test_a_missing_token_names_the_running_repository_as_the_pat_s_scope(self):
        for repo, other in (('cplieger/ci', 'escarcelle'), ('escarcelle/ci', 'cplieger')):
            with self.subTest(repo=repo):
                proc, calls = self.run_step([[hook(7)]], repo=repo, token='')
                self.assertEqual(proc.returncode, 1)
                self.assertIn(
                    f'::error::RENOVATE_HOOK_PAT secret is missing or empty on {repo}. '
                    f'Set it to a fine-grained PAT scoped to {repo} with',
                    proc.stdout,
                )
                self.assertNotIn(other, proc.stdout)
                self.assertEqual(calls, [])

    def test_two_matching_hooks_redeliver_nothing(self):
        proc, calls = self.run_step([[hook(7)], [hook(8)]])
        self.assertEqual(proc.returncode, 1)
        self.assertIn('More than one active push webhook', proc.stdout)
        self.assertEqual(self.posts(calls), [])

    def test_a_hook_listing_that_fails_past_page_one_redelivers_nothing(self):
        proc, calls = self.run_step([[hook(7)], '502'])
        self.assertEqual(proc.returncode, 1)
        self.assertIn('Could not list the webhooks', proc.stdout)
        self.assertEqual(self.posts(calls), [])

    def test_the_main_push_on_a_page_after_a_short_first_page_is_redelivered(self):
        """GitHub chooses its page size, so a first page of two deliveries is
        not the 30 newest: the main push behind it is still in the window."""
        proc, calls = self.run_step(
            [[hook(7)]],
            [
                [{'id': 1, 'event': 'push'}, {'id': 2, 'event': 'ping'}],
                [{'id': 3, 'event': 'push'}],
            ],
            {'1': 'refs/tags/v1', '3': 'refs/heads/main'},
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(self.posts(calls), ['repos/cplieger/ci/hooks/7/deliveries/3/attempts'])
        self.assertEqual(
            calls[1], ['api', '-i', f'{API}repos/cplieger/ci/hooks/7/deliveries?per_page=30&page=1']
        )

    def test_the_window_is_thirty_deliveries_whatever_the_page_size(self):
        tags = [{'id': n, 'event': 'push'} for n in range(1, 31)]
        proc, calls = self.run_step(
            [[hook(7)]],
            [tags[:20], tags[20:], [{'id': 99, 'event': 'push'}], '502'],
            {**{str(n): 'refs/tags/v1' for n in range(1, 31)}, '99': 'refs/heads/main'},
        )
        self.assertEqual(proc.returncode, 1)
        self.assertIn('No recent main-branch push delivery', proc.stdout)
        self.assertEqual(self.posts(calls), [])
        listing = [c for c in calls if c[:2] == ['api', '-i'] and 'deliveries' in c[2]]
        self.assertEqual(len(listing), 2)


if __name__ == '__main__':
    unittest.main()
