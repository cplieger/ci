"""Tests for audit.py's grading of the two branch models, on hand-built settings."""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import importlib.util
import io
import itertools
import json
import os
import stat
import subprocess
import tempfile
import threading
import time
import unittest
import unittest.mock
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import ghrest
import owner_fixture
import test_https_fake as https_fake
import yaml

owner_fixture.set_context()

import audit  # noqa: E402

CI_ID = zlib.crc32(b'ci')
CI_API = f'repositories/{CI_ID}'
audit.RUN['ci_id'] = CI_ID


def repo_id(name: str) -> int:
    return zlib.crc32(name.encode())


def digest(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


# Every grading run proves ci; archived, so it is not graded.
CI_ROW = owner_fixture.repo_row('cplieger', 'ci', id=CI_ID, archived=True)
HOST = 'deploy.example'
MAIN_BRANCH = {'name': 'main'}
DEV_RULESET = audit.expected_ruleset('dev')
MAIN_RULESET = audit.expected_ruleset('main')
LEGACY_TAGS_RULESET = audit.expected_ruleset('legacy-tags')
PERF_TREND_RULESET = audit.expected_ruleset('perf-trend')
MAIN_DEFAULT = Path(__file__).resolve().parent / 'testdata' / 'audit' / 'main-default.json'
RENOVATE_JSON = '{"extends": ["github>cplieger/.github:two-branch"]}\n'


def live(ruleset: dict) -> dict:
    """A ruleset as the API returns it: the committed body plus filled-in fields."""
    rs = copy.deepcopy(ruleset)
    rs.update(
        {
            'id': 42,
            'source': 'cplieger/x',
            'source_type': 'Repository',
            'current_user_can_bypass': 'always',
        }
    )
    for rule in rs['rules']:
        if rule['type'] == 'pull_request':
            rule['parameters']['allowed_merge_methods'] = ['squash', 'rebase']
            rule['parameters']['automatic_copilot_code_review_enabled'] = False
    return rs


def hook(events: list[str]) -> dict:
    return {
        'events': sorted(events),
        'content_type': 'json',
        'insecure_ssl': '0',
        'has_secret': True,
        'bad_delivery': None,
    }


GATE_SHA = '1' * 40
PIN = 'a' * 40
SYNCED_CALLER = (
    Path(__file__).resolve().parent.parent / '.github/workflow-templates/ci.yml'
).read_text()
CALLEE_INPUTS = {
    'runner': {'type': 'string'},
    'go-test-timeout': {'type': 'string'},
    'install-gitleaks': {'type': 'boolean'},
}
# The jobs of a called ci.yaml that keeps gate_contract, and a callee taking
# CALLEE_INPUTS.
CALLEE_JOBS = (
    b'jobs:\n  check:\n    runs-on: x\n    steps:\n      - run: "true"\n'
    b'  validate:\n    needs: [check]\n    if: always()\n    runs-on: x\n    steps:\n'
    b'      - run: test "$CHECK" = success\n        env:\n'
    b'          CHECK: ${{ needs.check.result }}\n'
)
CALLEE_TEXT = (
    b'on:\n  workflow_call:\n    inputs:\n      runner: {}\n      go-test-timeout: {}\n'
    b'      install-gitleaks:\n        type: boolean\n' + CALLEE_JOBS
)


def contents(text: str | bytes) -> dict:
    """A contents-API answer for a file holding `text`."""
    raw = text.encode() if isinstance(text, str) else text
    return {'content': base64.b64encode(raw).decode(), 'encoding': 'base64'}


def gate_row(contexts: dict, caller: list | None = None) -> dict:
    """One protected branch's gate as collect_gates records it."""
    return {'sha': GATE_SHA, 'contexts': contexts, 'caller': caller}


def proven(s: dict, *branches: str) -> dict:
    """`s` with each branch requiring ci / validate from GitHub Actions and its
    committed caller proven by construction."""
    s['gates'] = {b: gate_row({'ci / validate': [15368]}, []) for b in branches}
    s['gate_workflow'] = 'active'
    s['actions_permissions'] = {'enabled': True, 'allowed_actions': 'all'}
    return s


def base_settings(name: str, default_branch: str) -> dict:
    """A private repo (no docs, license or topic checks) that grades clean."""
    s = {
        'name': name,
        'infra': False,
        'errors': [],
        'fatal': False,
        'visibility': 'private',
        'admin_visible': True,
        'default_branch': default_branch,
        'two_channel': False,
        'main_channel': False,
        'license': None,
        'desc_present': True,
        'desc_len': 20,
        'topics': ['a', 'b', 'c', 'd', 'e'],
        'secret_scanning': 'enabled',
        'secret_scanning_push_protection': 'enabled',
        'dependabot_security_updates': 'disabled',
        'vuln_alerts': True,
        'private_vuln_reporting': True,
        'has_protection': False,
        'main_protection': None,
        'gates': {default_branch: gate_row({})},
        'gate_workflow': None,
        'actions_permissions': None,
        'strict': None,
        'enforce_admins': None,
        'allow_force_pushes': None,
        'allow_deletions': None,
        'required_reviews_present': False,
        'required_review_count': 0,
        'required_conversation_resolution': None,
        'required_linear_history': None,
        'required_signatures': None,
        'lock_branch': None,
        'push_restrictions': False,
        'custom_rulesets': [{'name': 'legacy-tags', 'enforcement': 'active'}],
        'ruleset_bypass_actors': [],
        'rulesets_full': {'legacy-tags': live(LEGACY_TAGS_RULESET)},
        'stable_tags_without_release': [],
        'hand_made_stable_tags': [],
        'dev_tags_without_receipt': [],
        'default_workflow_permissions': 'read',
        'workflows_can_approve_prs': False,
        'has_codeql': True,
        'has_security_scan': True,
        'release_caller': True,
        'own_publisher': False,
        'perf_trend': False,
        'has_dockerfile': False,
        'go_module': None,
        'expected_package': None,
        'used_by_package': None,
        'used_by_selectable': [],
        'used_by_attempted': False,
        'used_by_readable': False,
        'has_dependabot_yml': False,
        'dockerhub_secrets': None,
        'synced_drift': [],
        'readme_text': None,
        'compose_example': None,
        'renovate_preset': None,
        'webhook_readable': True,
        'webhooks': [hook(['push'])],
    }
    s.update(audit.GOV_HARD)
    s.update(audit.GOV_SOFT)
    return s


def two_channel(name: str = 'httpx') -> dict:
    """A public dev-default repo, graded clean when the branch model enrols it."""
    s = base_settings(name, 'dev')
    s.update(
        {
            'visibility': 'public',
            'license': audit.LICENSE_OVERRIDES.get(name, audit.LICENSE_DEFAULT),
        }
    )
    repo = {
        'name': name,
        'default_branch': 'dev',
        'visibility': 'public',
        'fork': False,
        'archived': False,
    }
    s['two_channel'] = audit.release_channels.is_two_branch(repo)
    s['main_channel'] = audit.release_channels.has_main_channel(repo)
    s.update(audit.GOV_HARD)
    s['rulesets_full'] = {
        'dev': live(DEV_RULESET),
        'main': live(MAIN_RULESET),
        'legacy-tags': live(LEGACY_TAGS_RULESET),
    }
    s['custom_rulesets'] = [
        {'name': 'dev', 'enforcement': 'active'},
        {'name': 'main', 'enforcement': 'active'},
        {'name': 'legacy-tags', 'enforcement': 'active'},
    ]
    s['ruleset_bypass_actors'] = [('main', 'RepositoryRole', 5, 'always')]
    proven(s, *(('dev', 'main') if s['main_channel'] else ('dev',)))
    s['webhooks'] = []
    s['stable_tags_without_receipt'] = []
    s['renovate_json'] = RENOVATE_JSON
    return s


def main_only(name: str = 'httpx') -> dict:
    s = base_settings(name, 'main')
    s['has_protection'] = True
    proven(s, 'main')
    s['strict'] = False
    s['enforce_admins'] = False
    s['allow_force_pushes'] = False
    s['allow_deletions'] = False
    return s


class TwoChannel(unittest.TestCase):
    def setUp(self):
        self.saved_host = audit.WEBHOOK_HOST
        audit.WEBHOOK_HOST = HOST

    def tearDown(self):
        audit.WEBHOOK_HOST = self.saved_host

    def test_clean_two_channel_repo(self):
        hard, warn, _ = audit.compliance(two_channel())
        self.assertEqual(hard, [])
        self.assertEqual(warn, [])

    def test_api_filled_parameter_keys_are_tolerated(self):
        self.assertEqual(audit.ruleset_matches(DEV_RULESET, live(DEV_RULESET)), [])
        self.assertEqual(audit.ruleset_matches(MAIN_RULESET, live(MAIN_RULESET)), [])

    def test_missing_main_ruleset_is_hard(self):
        s = two_channel()
        del s['rulesets_full']['main']
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any("ruleset 'main' missing" in h for h in hard), hard)

    def collect_rulesets_with(self, answers: dict) -> dict:
        originals = (audit.gh_json, audit.gh_pages)
        audit.gh_json = lambda *args: answers[args[-1]]
        audit.gh_pages = lambda path, **_kw: answers[path]
        s = two_channel()
        try:
            audit.collect_rulesets('httpx', s)
        finally:
            audit.gh_json, audit.gh_pages = originals
        return s

    def test_a_failed_ruleset_list_read_is_one_error_and_no_finding(self):
        s = self.collect_rulesets_with({'repos/cplieger/httpx/rulesets': audit.API_ERROR})
        self.assertEqual(s['errors'], ['rulesets unreadable (API); rulesets not graded'])
        self.assertIsNone(s['rulesets_full'])
        hard, warn, _ = audit.compliance(s)
        self.assertEqual([h for h in hard if 'ruleset' in h], [])
        self.assertEqual([w for w in warn if 'ruleset' in w], [])

    def test_an_unreadable_ruleset_first_page_is_not_an_absence_of_rulesets(self):
        """Through the real gh_pages: a first page that is no JSON list is a
        failed read, and a repository whose rulesets could not be read is not
        one without any."""
        reads = []

        def fake_gh(*args):
            reads.append(gh_path(args))
            return gh_paged({'message': 'Bad credentials'})

        original = audit.gh
        audit.gh = fake_gh
        s = two_channel()
        try:
            audit.collect_rulesets('httpx', s)
        finally:
            audit.gh = original
        self.assertEqual(reads, ['repos/cplieger/httpx/rulesets?per_page=100&page=1'])
        self.assertEqual(s['errors'], ['rulesets unreadable (API); rulesets not graded'])
        self.assertIsNone(s['custom_rulesets'])
        self.assertIsNone(s['rulesets_full'])

    def collect_rulesets_over_gh(self, reply) -> dict:
        original = audit.gh
        audit.gh = lambda *args: reply
        s = two_channel()
        try:
            audit.collect_rulesets('httpx', s)
        finally:
            audit.gh = original
        return s

    def test_a_refused_ruleset_listing_is_not_an_absence_of_rulesets(self):
        """A permission refusal read as "no rulesets" cleared every ruleset
        check of the repository."""
        for status in (403, 422):
            with self.subTest(status=status):
                s = self.collect_rulesets_over_gh(gh_http(status))
                self.assertEqual(s['errors'], ['rulesets unreadable (API); rulesets not graded'])
                self.assertIsNone(s['rulesets_full'])
                self.assertIsNone(s['custom_rulesets'])

    def test_a_ruleset_listing_that_is_not_there_is_no_rulesets(self):
        s = self.collect_rulesets_over_gh(gh_http(404))
        self.assertEqual(s['errors'], [])
        self.assertEqual(s['rulesets_full'], {})
        self.assertEqual(s['custom_rulesets'], [])

    def test_a_failed_full_ruleset_read_grades_no_ruleset(self):
        s = self.collect_rulesets_with(
            {
                'repos/cplieger/httpx/rulesets': [
                    {'id': 1, 'name': 'dev'},
                    {'id': 2, 'name': 'main'},
                ],
                'repos/cplieger/httpx/rulesets/1': live(DEV_RULESET),
                'repos/cplieger/httpx/rulesets/2': audit.API_ERROR,
            }
        )
        self.assertEqual(s['errors'], ["ruleset 'main' unreadable (API); rulesets not graded"])
        self.assertIsNone(s['rulesets_full'])
        self.assertIsNone(s['ruleset_bypass_actors'])
        hard, warn, _ = audit.compliance(s)
        self.assertEqual([h for h in hard if 'ruleset' in h], [])
        self.assertEqual([w for w in warn if 'ruleset' in w], [])

    def test_a_complete_ruleset_read_still_grades(self):
        s = self.collect_rulesets_with(
            {
                'repos/cplieger/httpx/rulesets': [
                    {'id': 1, 'name': 'dev'},
                    {'id': 2, 'name': 'tags'},
                ],
                'repos/cplieger/httpx/rulesets/1': live(DEV_RULESET),
                'repos/cplieger/httpx/rulesets/2': {'enforcement': 'active', 'rules': []},
            }
        )
        self.assertEqual(s['errors'], [])
        hard, warn, _ = audit.compliance(s)
        self.assertTrue(any("ruleset 'main' missing" in h for h in hard), hard)
        self.assertTrue(any("unexpected custom ruleset 'tags'" in w for w in warn), warn)

    def test_extra_rule_is_hard(self):
        s = two_channel()
        s['rulesets_full']['dev']['rules'].append({'type': 'required_signatures'})
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any("ruleset 'dev' differs" in h and 'rule types' in h for h in hard), hard)

    def test_changed_parameter_is_hard(self):
        s = two_channel()
        for rule in s['rulesets_full']['dev']['rules']:
            if rule['type'] == 'pull_request':
                rule['parameters']['required_approving_review_count'] = 1
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any('required_approving_review_count=1' in h for h in hard), hard)

    def test_status_check_integration_id_is_compared(self):
        s = two_channel()
        for rule in s['rulesets_full']['dev']['rules']:
            if rule['type'] == 'required_status_checks':
                rule['parameters']['required_status_checks'][0]['integration_id'] = -1
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any('required_status_checks=' in h for h in hard), hard)

    def test_bypass_actor_drift_is_hard(self):
        s = two_channel()
        s['rulesets_full']['main']['bypass_actors'] = []
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any('bypass actors' in h for h in hard), hard)

    def test_disabled_enforcement_is_hard(self):
        s = two_channel()
        s['rulesets_full']['dev']['enforcement'] = 'disabled'
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any("enforcement='disabled'" in h for h in hard), hard)

    def test_classic_protection_on_dev_is_hard(self):
        s = two_channel()
        s['has_protection'] = True
        hard, _, _ = audit.compliance(s)
        self.assertIn(
            'classic branch protection on dev (two-channel repos use the dev ruleset)', hard
        )

    def test_classic_protection_on_main_is_hard(self):
        s = two_channel()
        s['main_protection'] = True
        hard, _, _ = audit.compliance(s)
        self.assertIn(
            'classic branch protection on main (two-channel repos use the main ruleset)', hard
        )

    def test_deployed_repo_needs_registry_package_hook(self):
        s = two_channel('knell')
        s['webhooks'] = [hook(['release'])]
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any("lack 'registry_package'" in h for h in hard), hard)
        s['webhooks'] = [hook(['registry_package'])]
        hard, warn, _ = audit.compliance(s)
        self.assertEqual(hard, [])
        self.assertEqual(warn, [])

    def test_deployed_repo_without_hook_is_hard(self):
        s = two_channel('knell')
        hard, _, _ = audit.compliance(s)
        self.assertIn("no deploy-trigger webhook (releases won't reach the orchestrator)", hard)

    def test_forge_scout_is_a_deployed_gpl_image(self):
        s = two_channel('forge-scout')
        s['license'] = 'GPL-3.0'
        s['webhooks'] = [hook(['registry_package'])]
        self.assertEqual(audit.compliance(s)[:2], ([], []))
        s['webhooks'] = []
        self.assertIn(
            "no deploy-trigger webhook (releases won't reach the orchestrator)",
            audit.compliance(s)[0],
        )

    def test_manade_wants_gpl(self):
        s = two_channel('manade')
        self.assertEqual(s['license'], 'GPL-3.0')
        self.assertNotIn('license', ' '.join(audit.compliance(s)[1]))
        s['license'] = 'Apache-2.0'
        self.assertIn('license Apache-2.0 (want GPL-3.0)', audit.compliance(s)[1])

    def test_library_release_hook_is_a_stale_warning(self):
        s = two_channel('httpx')
        s['webhooks'] = [hook(['release'])]
        hard, warn, _ = audit.compliance(s)
        self.assertEqual(hard, [])
        self.assertTrue(any(w.startswith('stale hook') for w in warn), warn)

    def test_stable_tag_without_release_is_hard(self):
        s = two_channel()
        s['stable_tags_without_release'] = ['v5.0.4']
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any('stable tag v5.0.4 has no GitHub Release' in h for h in hard), hard)

    def test_hand_made_version_tags_of_either_shape_are_hard(self):
        s = two_channel()
        s['hand_made_stable_tags'] = ['v9.0.0']
        s['dev_tags_without_receipt'] = ['v5.1.0-dev.3']
        hard, _, _ = audit.compliance(s)
        self.assertTrue(
            any(
                'stable tag v9.0.0 and its Release were not created by the release pipeline' in h
                for h in hard
            ),
            hard,
        )
        self.assertTrue(
            any(
                'dev tag v5.1.0-dev.3 carries no release/tag receipt or release/handoff record' in h
                for h in hard
            ),
            hard,
        )

    def test_excluding_the_protected_branch_is_hard(self):
        s = two_channel()
        s['rulesets_full']['dev']['conditions']['ref_name']['exclude'] = ['refs/heads/dev']
        hard, _, _ = audit.compliance(s)
        self.assertTrue(
            any("ruleset 'dev' differs" in h and 'branch exclude' in h for h in hard), hard
        )

    def test_unexpected_condition_keys_are_hard(self):
        actual = live(MAIN_RULESET)
        actual['conditions']['repository_name'] = {'include': ['~ALL']}
        self.assertTrue(
            any('condition keys' in r for r in audit.ruleset_matches(MAIN_RULESET, actual))
        )
        actual = live(MAIN_RULESET)
        actual['conditions']['ref_name']['protected'] = True
        self.assertTrue(
            any(
                'unexpected ref_name keys' in r for r in audit.ruleset_matches(MAIN_RULESET, actual)
            )
        )

    def test_single_main_repo_on_dev_is_hard(self):
        s = two_channel('ci')
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any('single-main repo' in h for h in hard), hard)

    def test_other_custom_ruleset_still_warns(self):
        s = two_channel()
        s['custom_rulesets'].append({'name': 'tags', 'enforcement': 'active'})
        _, warn, _ = audit.compliance(s)
        self.assertTrue(any("unexpected custom ruleset 'tags'" in w for w in warn), warn)

    def test_integration_bypass_stays_hard(self):
        s = two_channel()
        s['ruleset_bypass_actors'].append(('main', 'Integration', 1234, 'always'))
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any('Integration bypass actor' in h for h in hard), hard)


def committed(when: datetime) -> dict:
    """A commit as the API returns it, reduced to the field the audit reads."""
    return {'commit': {'committer': {'date': when.isoformat().replace('+00:00', 'Z')}}}


def listing(*runs: dict) -> dict:
    """A workflow-runs listing as the API returns it, reduced to the two keys
    the audit requires of one."""
    return {'total_count': len(runs), 'workflow_runs': list(runs)}


def release_runs(repo: str) -> str:
    """The first page of the repo's release workflow runs, as the audit reads it."""
    return f'repos/cplieger/{repo}/actions/workflows/release.yaml/runs?per_page=100&page=1'


def run_row(status: str, created: datetime, updated: datetime | None = None) -> dict:
    def iso(when):
        return when.isoformat().replace('+00:00', 'Z')

    return {'status': status, 'created_at': iso(created), 'updated_at': iso(updated or created)}


def gh_ok(body) -> subprocess.CompletedProcess:
    """`gh api -i` on HTTP 200: the status line, a header, a blank line, the body."""
    raw = body if isinstance(body, str) else json.dumps(body)
    return subprocess.CompletedProcess(
        ['gh'], 0, stdout=f'HTTP/2.0 200 OK\nContent-Type: application/json\r\n\r\n{raw}', stderr=''
    )


def gh_paged(body, nxt=None) -> subprocess.CompletedProcess:
    """`gh api -i` on HTTP 200 for a listing page, advertising `nxt` as the page
    after it the way GitHub's `Link` header does."""
    head = 'HTTP/2.0 200 OK\nContent-Type: application/json\r\n'
    if nxt:
        head += f'Link: <https://api.github.com/{nxt}>; rel="next"\r\n'
    raw = body if isinstance(body, str) else json.dumps(body)
    return subprocess.CompletedProcess(['gh'], 0, stdout=f'{head}\r\n{raw}', stderr='')


def gh_http(status: int) -> subprocess.CompletedProcess:
    """`gh api -i` on an HTTP error: exit 1, the response on stdout as on a
    success, and gh's one stderr line."""
    body = json.dumps({'message': 'from the API', 'status': str(status)})
    return subprocess.CompletedProcess(
        ['gh'],
        1,
        stdout=f'HTTP/2.0 {status} Error\nContent-Type: application/json\r\n\r\n{body}',
        stderr=f'gh: from the API (HTTP {status})',
    )


# The walker requests absolute URLs on the configured base; the fakes route by path.
API = 'https://api.github.com/'


def gh_path(args) -> str:
    """The API path of a faked `gh` call: the last word of a REST read (`api -i
    PATH`), the second of the pre-REST form a baseline module makes."""
    return args[-1].removeprefix(API) if '-i' in args else args[1]


def listing_gh(listing: list, login: str = 'cplieger', other=None):
    """A `gh` that answers `login`'s account type and its repository listing with
    `listing`, and every other read with `other` (a 404 when it is None)."""

    def fake_gh(*args):
        path = gh_path(args)
        if path == f'users/{login}':
            return gh_ok({'login': login, 'type': owner_fixture.ACCOUNT_TYPES[login]})
        if path.startswith(owner_fixture.LISTING_PATHS[login]):
            return gh_ok(listing)
        return gh_http(404) if other is None else other(*args)

    return fake_gh


def legacy_reply(answer, args) -> subprocess.CompletedProcess:
    """The pre-REST `gh api PATH [--jq .content]` reply, for a baseline module:
    the bare body on stdout, an HTTP error's status on stderr alone."""
    if answer is None:
        return subprocess.CompletedProcess(
            ['gh'], 1, stdout='{}', stderr='gh: from the API (HTTP 404)'
        )
    out = answer['content'] if '--jq' in args else json.dumps(answer)
    return subprocess.CompletedProcess(['gh'], 0, stdout=out, stderr='')


def collect_over_settings(meta: dict, reply: subprocess.CompletedProcess) -> dict:
    """collect() for the listing row `meta` when its settings read, and any
    read after it, answers `reply`."""
    saved = (audit.gh, audit.REST.sleep)
    audit.gh, audit.REST.sleep = (lambda *_args: reply), (lambda _seconds: None)
    try:
        return audit.collect(meta)
    finally:
        audit.gh, audit.REST.sleep = saved


def audit_over_answers(module, scenario: dict) -> dict:
    """`module`'s collect() and compliance() for one repo whose every API path
    answers from scenario['answers'], or with the HTTP error scenario['statuses']
    gives it (a path in neither is a 404). The module is
    passed in so a baseline copy of audit.py, which made the pre-REST calls, can
    be driven through the same replies."""
    answers, reads = scenario['answers'], []

    def fake_gh(*args):
        path = gh_path(args)
        # The baseline reads a 404 once; the contents recheck re-reads it at once.
        if not reads or reads[-1] != path:
            reads.append(path)
        if '-i' not in args:
            return legacy_reply(answers.get(path), args)
        if path in scenario.get('statuses', {}):
            return gh_http(scenario['statuses'][path])
        if path not in answers:
            return gh_http(404)
        return gh_paged(answers[path], scenario.get('links', {}).get(path))

    saved = (module.gh, module.used_by_package_scrape, module.WEBHOOK_HOST)
    module.gh = fake_gh
    rest = getattr(module, 'REST', None)
    if rest is not None:
        saved_sleep = rest.sleep
        rest.sleep = lambda _seconds: None
    module.used_by_package_scrape = lambda name: tuple(scenario['used_by'])
    module.WEBHOOK_HOST = HOST
    module._canonical_cache.clear()  # noqa: SLF001 (a cached canonical would leak across scenarios)
    getattr(module, '_callee_inputs', {}).clear()  # the baseline module has none
    try:
        s = module.collect(scenario['meta'])
        hard, warn, accepted = module.compliance(s)
    finally:
        module.gh, module.used_by_package_scrape, module.WEBHOOK_HOST = saved
        if rest is not None:
            rest.sleep = saved_sleep
    return {'hard': hard, 'warn': warn, 'accepted': accepted, 'errors': s['errors'], 'reads': reads}


class PagedListings(unittest.TestCase):
    """The listings whose absence arm grades something are read to their end:
    page one is not the set, and a continuation this run could not read is not
    the end of it. A ruleset, secret, hook or required check on page two was
    reported missing before."""

    def pages(self, replies: dict, path='repos/cplieger/httpx/hooks', **kw):
        reads = []

        def fake_gh(*args):
            reads.append(gh_path(args))
            return replies.get(gh_path(args), gh_http(404))

        original = audit.gh
        audit.gh = fake_gh
        try:
            return audit.gh_pages(path, **kw), reads
        finally:
            audit.gh = original

    def test_a_short_page_advertising_a_next_page_is_followed(self):
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        second = 'repos/cplieger/httpx/hooks?per_page=100&after=t2'
        got, reads = self.pages(
            {first: gh_paged([{'id': 1}], nxt=second), second: gh_paged([{'id': 2}])}
        )
        self.assertEqual(got, [{'id': 1}, {'id': 2}])
        self.assertEqual(reads, [first, second])

    def test_a_page_advertising_nothing_is_the_whole_listing(self):
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        got, reads = self.pages({first: gh_paged([{'id': n} for n in range(100)])})
        self.assertEqual(len(got), 100)
        self.assertEqual(reads, [first])

    def test_a_first_page_404_is_absence_only_where_the_caller_allows_it(self):
        got, reads = self.pages({}, missing_ok=True)
        self.assertIsNone(got)
        self.assertEqual(len(reads), 1)
        got, reads = self.pages({})
        self.assertIs(got, audit.API_ERROR)
        self.assertEqual(len(reads), 1)

    def test_a_refused_first_page_is_a_failed_read_and_not_absence(self):
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        for status in (401, 403, 422):
            with self.subTest(status=status):
                got, _ = self.pages({first: gh_http(status)}, missing_ok=True)
                self.assertIs(got, audit.API_ERROR)

    def test_a_404_after_an_empty_first_page_is_not_absence(self):
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        second = 'repos/cplieger/httpx/hooks?per_page=100&after=t2'
        got, reads = self.pages({first: gh_paged([], nxt=second)}, missing_ok=True)
        self.assertIs(got, audit.API_ERROR)
        self.assertEqual(reads, [first, second])

    def test_a_keyed_listing_page_without_its_envelope_is_a_failed_read(self):
        """A bare list where the documented envelope belongs is not an empty
        page of the listing, on page one or any later page."""
        path = 'repos/cplieger/httpx/actions/secrets'
        first = f'{path}?per_page=100&page=1'
        second = f'{path}?per_page=100&after=t2'
        for replies in (
            {first: gh_paged([])},
            {first: gh_paged([{'name': 'DOCKERHUB_TOKEN'}])},
            {first: gh_paged({'secrets': {}})},
            {first: gh_paged({'secrets': [{'name': 'A'}]}, nxt=second), second: gh_paged([])},
        ):
            with self.subTest(replies=replies):
                got, _ = self.pages(replies, path=path, key='secrets')
                self.assertIs(got, audit.API_ERROR)

    def test_a_first_page_that_is_not_a_list_is_a_failed_read(self):
        """None means one thing, a definitive absence, so a caller may grade it.
        A first page answering an object or no JSON is a read that failed, and
        answering None for it let collect_rulesets grade "no custom rulesets"."""
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        for body in ({'message': 'Bad credentials'}, 'not json at all'):
            with self.subTest(body=body):
                got, reads = self.pages({first: gh_paged(body)})
                self.assertIs(got, audit.API_ERROR)
                self.assertEqual(reads, [first])

    def test_a_definitive_failure_of_a_later_page_is_not_absence(self):
        """A non-rate-limit 403 on page two became an empty terminal batch, so a
        prefix graded as the set."""
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        second = 'repos/cplieger/httpx/hooks?per_page=100&after=t2'
        got, _ = self.pages({first: gh_paged([{'id': 1}], nxt=second), second: gh_http(403)})
        self.assertIs(got, audit.API_ERROR)

    def test_a_later_page_that_is_not_a_list_is_not_the_end(self):
        first = 'repos/cplieger/httpx/hooks?per_page=100&page=1'
        second = 'repos/cplieger/httpx/hooks?per_page=100&after=t2'
        got, _ = self.pages(
            {first: gh_paged([{'id': 1}], nxt=second), second: gh_paged({'message': 'x'})}
        )
        self.assertIs(got, audit.API_ERROR)

    def test_a_listing_that_outlasts_the_cap_is_not_the_end(self):
        hooks = 'repos/cplieger/httpx/hooks'
        pages = {f'{hooks}?per_page=100&page=1': gh_paged([{'id': 1}], nxt=f'{hooks}?after=t2')}
        pages.update(
            {
                f'{hooks}?after=t{n}': gh_paged([{'id': n}], nxt=f'{hooks}?after=t{n + 1}')
                for n in (2, 3)
            }
        )
        got, reads = self.pages(pages, cap=2)
        self.assertIs(got, audit.API_ERROR)
        self.assertEqual(len(reads), 2)

    def test_a_keyed_listing_reads_its_key_on_every_page(self):
        first = 'repos/cplieger/httpx/actions/secrets?per_page=100&page=1'
        second = 'repos/cplieger/httpx/actions/secrets?per_page=100&after=t2'
        got, _ = self.pages(
            {
                first: gh_paged({'secrets': [{'name': 'DOCKERHUB_USERNAME'}]}, nxt=second),
                second: gh_paged({'secrets': [{'name': 'DOCKERHUB_TOKEN'}]}),
            },
            path='repos/cplieger/httpx/actions/secrets',
            key='secrets',
        )
        self.assertEqual([s['name'] for s in got], ['DOCKERHUB_USERNAME', 'DOCKERHUB_TOKEN'])

    def test_a_first_page_422_is_absence_only_when_the_caller_allows_it(self):
        path = 'repos/cplieger/httpx/actions/organization-secrets'
        first = f'{path}?per_page=100&page=1'
        second = f'{path}?per_page=100&after=t2'
        got, reads = self.pages({first: gh_http(422)}, path=path, key='secrets')
        self.assertIs(got, audit.API_ERROR)
        got, reads = self.pages(
            {first: gh_http(422)}, path=path, key='secrets', unprocessable_ok=True
        )
        self.assertIsNone(got)
        self.assertEqual(reads, [first])
        for replies in (
            {first: gh_paged({'secrets': [{'name': 'A'}]}, nxt=second), second: gh_http(422)},
            {first: gh_http(404)},
            {first: gh_http(403)},
        ):
            with self.subTest(replies=replies):
                got, _ = self.pages(replies, path=path, key='secrets', unprocessable_ok=True)
                self.assertIs(got, audit.API_ERROR)


class DockerHubSecrets(unittest.TestCase):
    """An image repo's Docker Hub secrets are its own or the organization's shared
    with it; a user's repository has no organization and GitHub answers 422."""

    OWN = 'repos/cplieger/knell/actions/secrets?per_page=100&page=1'
    SHARED = 'repos/cplieger/knell/actions/organization-secrets?per_page=100&page=1'

    @staticmethod
    def secrets(*names: str) -> subprocess.CompletedProcess:
        return gh_paged({'total_count': len(names), 'secrets': [{'name': n} for n in names]})

    def collect(self, own, shared, *, image=True) -> tuple[dict, list]:
        replies, reads = {self.OWN: own, self.SHARED: shared}, []

        def fake_gh(*args):
            reads.append(gh_path(args))
            return replies[gh_path(args)]

        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = fake_gh, lambda _seconds: None
        s = {'errors': [], 'has_dockerfile': image}
        try:
            audit.collect_dockerhub_secrets('knell', s)
        finally:
            audit.gh, audit.REST.sleep = saved
        return s, reads

    def test_either_source_holds_the_pair(self):
        both = ('DOCKERHUB_USERNAME', 'DOCKERHUB_TOKEN')
        for name, own, shared, want in (
            ('user, own pair', self.secrets(*both), gh_http(422), True),
            ('user, own half', self.secrets('DOCKERHUB_USERNAME'), gh_http(422), False),
            ('user, none', self.secrets(), gh_http(422), False),
            ('organization pair', self.secrets(), self.secrets(*both), True),
            (
                'split across both',
                self.secrets('DOCKERHUB_USERNAME'),
                self.secrets('DOCKERHUB_TOKEN'),
                True,
            ),
            ('organization, neither', self.secrets('OTHER'), self.secrets('OTHER'), False),
        ):
            with self.subTest(name):
                s, reads = self.collect(own, shared)
                self.assertEqual((s['dockerhub_secrets'], s['errors']), (want, []))
                self.assertEqual(reads, [self.OWN, self.SHARED])

    def test_a_failed_read_is_an_error_and_decides_only_when_the_other_holds_the_pair(self):
        both = ('DOCKERHUB_USERNAME', 'DOCKERHUB_TOKEN')
        s, _ = self.collect(gh_http(403), self.secrets(*both))
        self.assertEqual(
            (s['dockerhub_secrets'], s['errors']), (True, ['actions secrets unreadable (API)'])
        )
        for shared in (gh_http(403), gh_http(404), gh_paged([])):
            with self.subTest(shared=shared.stdout):
                s, _ = self.collect(self.secrets('DOCKERHUB_USERNAME'), shared)
                self.assertEqual(
                    (s['dockerhub_secrets'], s['errors']),
                    (None, ['organization secrets unreadable (API)']),
                )
        s, _ = self.collect(gh_http(422), gh_http(422))
        self.assertEqual(
            (s['dockerhub_secrets'], s['errors']), (None, ['actions secrets unreadable (API)'])
        )

    def test_a_repo_without_a_dockerfile_reads_nothing(self):
        s, reads = self.collect(gh_http(500), gh_http(500), image=False)
        self.assertEqual((s['dockerhub_secrets'], s['errors'], reads), (None, [], []))


class TagProvenance(unittest.TestCase):
    A, B, C = 'a' * 40, 'b' * 40, 'c' * 40
    BOT: ClassVar[dict] = {'author': {'login': 'github-actions[bot]'}}
    HUMAN: ClassVar[dict] = {'author': {'login': 'cplieger'}}
    NOW = datetime(2026, 9, 20, 12, 0, tzinfo=UTC)
    # Three hours old: past the receipt grace window, so graded.
    OLD: ClassVar[dict] = committed(NOW - timedelta(hours=3))

    def commits(self, repo: str, *shas: str) -> dict:
        return {f'repos/cplieger/{repo}/commits/{sha}': self.OLD for sha in shas}

    def runs(
        self,
        repo: str,
        newest_ended: datetime | None = None,
        live: str = '',
    ) -> dict:
        """The repo's release workflow runs, one page: a run in the `live`
        status first when it names one, then a completed run that ended three
        hours ago unless `newest_ended` says otherwise."""
        ended = newest_ended or self.NOW - timedelta(hours=3)
        rows = [run_row(live, self.NOW - timedelta(minutes=5))] if live else []
        rows.append(run_row('completed', ended - timedelta(minutes=20), ended))
        return {release_runs(repo): listing(*rows)}

    def collect(
        self,
        repo: str,
        answers: dict,
        asked: list | None = None,
        links: dict | None = None,
        *,
        main_channel: bool = True,
    ) -> dict:
        """collect_version_tags over stubbed JSON reads: every path, the runs
        listing included, answers from `answers` (None is a 404, so a runs
        path answering None is a repo without the workflow file); `links`
        gives a path the next page its Link header advertises; `asked` records
        the paths in order."""

        def fake(*args):
            if asked is not None:
                asked.append(args[-1].removeprefix(API))
            return answers[args[-1].removeprefix(API)]

        def fake_page(url):
            url = url.removeprefix(API)
            nxt = (links or {}).get(url)
            body = fake(url)
            if body is None:
                raise ghrest.NotFoundError(404, f'GET {url}: not found')
            if body is audit.API_ERROR:
                raise ghrest.ApiError(503, f'GET {url}: unavailable')
            head = {'link': f'<https://api.github.com/{nxt}>; rel="next"'} if nxt else {}
            return ghrest.Response(200, head, json.dumps(body).encode())

        originals = (audit.gh_json, audit.gh_json_strict, audit.gh_json_page)
        audit.gh_json = audit.gh_json_strict = fake
        audit.gh_json_page = fake_page
        s = {'errors': []}
        try:
            audit.collect_version_tags(repo, s, self.NOW, main_channel=main_channel)
        finally:
            audit.gh_json, audit.gh_json_strict, audit.gh_json_page = originals
        return s

    def collect_over_gh(self, repo: str, replies: dict, asked: list | None = None) -> dict:
        """collect_version_tags with the `gh` process faked: `replies` maps each
        API path to its CompletedProcess, so the REST policy and both JSON readers run
        as they do live; a path with no reply fails the test by name."""

        def fake_gh(*args):
            path = gh_path(args)
            if asked is not None:
                asked.append(path)
            self.assertIn(path, replies, f'unexpected read {path}')
            return replies[path]

        original = audit.gh
        audit.gh = fake_gh
        s = {'errors': []}
        try:
            audit.collect_version_tags(repo, s, self.NOW, main_channel=True)
        finally:
            audit.gh = original
        return s

    def test_a_stable_tag_with_a_pipeline_authored_release_is_clean(self):
        without, hand_made = audit.grade_stable_tags(['v1.3.0'], lambda tag: self.BOT)
        self.assertEqual((without, hand_made), ([], []))

    def test_a_hand_made_stable_tag_at_a_commit_with_a_release_run_is_still_hand_made(self):
        # The witness: v9.0.0 created by hand at a commit whose docs-only
        # release run created no tag; a hand-made Release does not launder it.
        releases = {'v1.3.0': self.BOT, 'v9.0.0': self.HUMAN}
        without, hand_made = audit.grade_stable_tags(['v9.0.0', 'v1.3.0'], releases.get)
        self.assertEqual(without, [])
        self.assertEqual(hand_made, ['v9.0.0'])

    def test_a_stable_tag_without_a_release_is_reported_as_such(self):
        without, hand_made = audit.grade_stable_tags(['v9.0.0'], lambda tag: None)
        self.assertEqual((without, hand_made), (['v9.0.0'], []))

    def test_an_unreadable_release_skips_the_tag_rather_than_flagging_it(self):
        without, hand_made = audit.grade_stable_tags(['v1.3.0'], lambda tag: audit.API_ERROR)
        self.assertEqual((without, hand_made), ([], []))

    def test_a_dev_tag_needs_its_own_receipt_on_its_commit(self):
        statuses = {
            self.A: [{'context': 'release/tag/v1.4.0-dev.1', 'state': 'success'}],
            self.B: [{'context': 'release/tag/v1.4.0-dev.1', 'state': 'success'}],
            self.C: [],
        }
        missing = audit.tags_without_receipt(
            [('v1.4.0-dev.1', self.A), ('v1.4.0-dev.2', self.B), ('v1.4.0-dev.3', self.C)],
            statuses.get,
        )
        self.assertEqual(missing, ['v1.4.0-dev.2', 'v1.4.0-dev.3'])

    def test_unreadable_statuses_skip_the_dev_tag(self):
        missing = audit.tags_without_receipt(
            [('v1.4.0-dev.1', self.A)], lambda sha: audit.API_ERROR
        )
        self.assertEqual(missing, [])

    def test_collect_reads_releases_and_commit_statuses_for_the_newest_tags(self):
        tags = [
            {'name': 'v1.4.0-dev.2', 'commit': {'sha': self.B}},
            {'name': 'v1.4.0-dev.1', 'commit': {'sha': self.A}},
            {'name': 'v9.0.0', 'commit': {'sha': self.C}},
            {'name': 'v1.3.0', 'commit': {'sha': self.A}},
        ]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            'repos/cplieger/httpx/releases/tags/v9.0.0': self.HUMAN,
            'repos/cplieger/httpx/releases/tags/v1.3.0': self.BOT,
            f'repos/cplieger/httpx/commits/{self.A}/status?per_page=100': {
                'statuses': [{'context': 'release/tag/v1.4.0-dev.1', 'state': 'success'}]
            },
            f'repos/cplieger/httpx/commits/{self.B}/status?per_page=100': {'statuses': []},
            **self.commits('httpx', self.A, self.B, self.C),
            **self.runs('httpx'),
        }
        asked = []
        s = self.collect('httpx', answers, asked)
        self.assertEqual(s['stable_tags_without_release'], [])
        self.assertEqual(s['hand_made_stable_tags'], ['v9.0.0'])
        self.assertEqual(s['dev_tags_without_receipt'], ['v1.4.0-dev.2'])
        self.assertEqual(s['tags_in_grace'], 0)
        self.assertEqual(s['errors'], [])
        # No run is read as provenance evidence: the only Actions read is the
        # deferral's, which says whether a receipt is still on its way.
        self.assertEqual([a for a in asked if '/actions/' in a], list(self.runs('httpx')))

    def test_a_handed_off_dev_tag_is_accounted_for(self):
        # dev.1 at A was claimed, then superseded by dev.2 at B, which ships A's
        # changes; the rerun of A's run recorded the handoff instead of a receipt.
        tags = [
            {'name': 'v1.4.0-dev.2', 'commit': {'sha': self.B}},
            {'name': 'v1.4.0-dev.1', 'commit': {'sha': self.A}},
        ]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            f'repos/cplieger/httpx/commits/{self.A}/status?per_page=100': {
                'statuses': [{'context': 'release/handoff/v1.4.0-dev.1', 'state': 'success'}]
            },
            f'repos/cplieger/httpx/commits/{self.B}/status?per_page=100': {
                'statuses': [{'context': 'release/tag/v1.4.0-dev.2', 'state': 'success'}]
            },
            **self.commits('httpx', self.A, self.B),
            **self.runs('httpx'),
        }
        s = self.collect('httpx', answers, [])
        self.assertEqual(s['dev_tags_without_receipt'], [])
        self.assertEqual(s['errors'], [])

    def test_a_handoff_record_of_another_tag_accounts_for_nothing(self):
        statuses = {self.A: [{'context': 'release/handoff/v1.4.0-dev.2', 'state': 'success'}]}
        missing = audit.tags_without_receipt(
            [('v1.4.0-dev.1', self.A)], statuses.get, audit.release_channels.dev_tag_accounted
        )
        self.assertEqual(missing, ['v1.4.0-dev.1'])

    def test_a_tag_on_a_commit_inside_the_grace_window_is_not_graded(self):
        # v1.5.0 was tagged seconds ago and its Release is not there yet; v1.4.0
        # is three hours old with no Release, so only it is a finding.
        tags = [
            {'name': 'v1.5.0', 'commit': {'sha': self.B}},
            {'name': 'v1.4.0', 'commit': {'sha': self.A}},
            {'name': 'v1.5.1-dev.1', 'commit': {'sha': self.C}},
        ]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            **self.runs('httpx'),
            f'repos/cplieger/httpx/commits/{self.B}': committed(self.NOW),
            f'repos/cplieger/httpx/commits/{self.C}': committed(self.NOW - timedelta(minutes=5)),
            f'repos/cplieger/httpx/commits/{self.A}': self.OLD,
            'repos/cplieger/httpx/releases/tags/v1.4.0': None,
        }
        asked = []
        s = self.collect('httpx', answers, asked)
        self.assertEqual(s['stable_tags_without_release'], ['v1.4.0'])
        self.assertEqual(s['dev_tags_without_receipt'], [])
        self.assertEqual(s['tags_in_grace'], 2)
        self.assertEqual(s['errors'], [])
        self.assertNotIn('repos/cplieger/httpx/releases/tags/v1.5.0', asked)
        self.assertNotIn(f'repos/cplieger/httpx/commits/{self.C}/status?per_page=100', asked)

    def test_an_unreadable_commit_skips_its_tag_as_an_error(self):
        tags = [{'name': 'v1.4.0', 'commit': {'sha': self.A}}]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            **self.runs('httpx'),
            f'repos/cplieger/httpx/commits/{self.A}': audit.API_ERROR,
        }
        s = self.collect('httpx', answers)
        self.assertEqual(s['stable_tags_without_release'], [])
        self.assertEqual(s['errors'], ['commit of tag v1.4.0 unreadable (API)'])

    def test_lane_tags_are_graded_with_the_same_two_receipts(self):
        # yamlenv/v9.0.0 has no Release and yamlenv/v9.0.1-dev.1 no status; the
        # root tags are clean, so every finding below names a lane tag.
        tags = [
            {'name': 'yamlenv/v9.0.1-dev.1', 'commit': {'sha': self.B}},
            {'name': 'yamlenv/v9.0.0', 'commit': {'sha': self.A}},
            {'name': 'v1.4.0-dev.1', 'commit': {'sha': self.A}},
            {'name': 'v1.3.0', 'commit': {'sha': self.C}},
        ]
        answers = {
            'repos/cplieger/envx/tags?per_page=100&page=1': tags,
            'repos/cplieger/envx/releases/tags/yamlenv/v9.0.0': None,
            'repos/cplieger/envx/releases/tags/v1.3.0': self.BOT,
            f'repos/cplieger/envx/commits/{self.A}/status?per_page=100': {
                'statuses': [{'context': 'release/tag/v1.4.0-dev.1', 'state': 'success'}]
            },
            f'repos/cplieger/envx/commits/{self.B}/status?per_page=100': {
                'statuses': [{'context': 'release/tag/v9.0.1-dev.1', 'state': 'success'}]
            },
            f'repos/cplieger/envx/commits/{self.C}/status?per_page=100': {
                'statuses': [{'context': 'release/complete/v1.3.0', 'state': 'success'}]
            },
            **self.commits('envx', self.A, self.B, self.C),
            **self.runs('envx'),
        }
        s = self.collect('envx', answers)
        self.assertEqual(s['stable_tags_without_release'], ['yamlenv/v9.0.0'])
        self.assertEqual(s['hand_made_stable_tags'], [])
        self.assertEqual(s['dev_tags_without_receipt'], ['yamlenv/v9.0.1-dev.1'])
        self.assertEqual(s['stable_tags_without_receipt'], [])
        s2 = two_channel('envx')
        s2['stable_tags_without_release'] = s['stable_tags_without_release']
        s2['dev_tags_without_receipt'] = s['dev_tags_without_receipt']
        hard, _, _ = audit.compliance(s2)
        self.assertTrue(
            any('stable tag yamlenv/v9.0.0 has no GitHub Release' in h for h in hard), hard
        )
        self.assertTrue(
            any('dev tag yamlenv/v9.0.1-dev.1 carries no release/tag receipt' in h for h in hard),
            hard,
        )

    def test_a_lane_below_a_root_satisfying_page_is_still_graded(self):
        # Page 1 holds five root stable and five root dev tags plus filler, so
        # the root counts are satisfied there; the lane's only tags, both
        # without their receipt, sit on page 2.
        page1 = [{'name': f'v1.{n}.0', 'commit': {'sha': self.C}} for n in range(5)]
        page1 += [{'name': f'v1.5.0-dev.{n}', 'commit': {'sha': self.A}} for n in range(1, 6)]
        page1 += [{'name': f'other-{n}', 'commit': {'sha': self.C}} for n in range(90)]
        page2 = [
            {'name': 'yamlenv/v9.0.1-dev.1', 'commit': {'sha': self.B}},
            {'name': 'yamlenv/v9.0.0', 'commit': {'sha': self.B}},
        ]
        answers = {
            'repos/cplieger/envx/tags?per_page=100&page=1': page1,
            'repos/cplieger/envx/tags?per_page=100&after=t2': page2,
            'repos/cplieger/envx/releases/tags/yamlenv/v9.0.0': None,
            f'repos/cplieger/envx/commits/{self.A}/status?per_page=100': {
                'statuses': [
                    {'context': f'release/tag/v1.5.0-dev.{n}', 'state': 'success'}
                    for n in range(1, 6)
                ]
            },
            f'repos/cplieger/envx/commits/{self.B}/status?per_page=100': {'statuses': []},
            f'repos/cplieger/envx/commits/{self.C}/status?per_page=100': {
                'statuses': [{'context': 'release/complete/v1.4.0', 'state': 'success'}]
            },
            **self.commits('envx', self.A, self.B, self.C),
            **self.runs('envx'),
        }
        answers.update({f'repos/cplieger/envx/releases/tags/v1.{n}.0': self.BOT for n in range(5)})
        asked = []
        links = {
            'repos/cplieger/envx/tags?per_page=100&page=1': (
                'repos/cplieger/envx/tags?per_page=100&after=t2'
            )
        }
        s = self.collect('envx', answers, asked, links=links)
        self.assertIn('repos/cplieger/envx/tags?per_page=100&after=t2', asked)
        self.assertEqual(s['stable_tags_without_release'], ['yamlenv/v9.0.0'])
        self.assertEqual(s['dev_tags_without_receipt'], ['yamlenv/v9.0.1-dev.1'])
        self.assertEqual(s['errors'], [])

    def test_a_short_tag_page_advertising_a_next_page_is_followed(self):
        # GitHub may answer fewer tags than the page asked for: page 1 holds one
        # clean root tag and advertises page 2, where the lane's stable tag
        # without a Release sits.
        first = 'repos/cplieger/envx/tags?per_page=100&page=1'
        answers = {
            first: [{'name': 'v1.3.0', 'commit': {'sha': self.C}}],
            'repos/cplieger/envx/tags?per_page=100&after=t2': [
                {'name': 'yamlenv/v9.0.0', 'commit': {'sha': self.A}}
            ],
            'repos/cplieger/envx/releases/tags/v1.3.0': self.BOT,
            'repos/cplieger/envx/releases/tags/yamlenv/v9.0.0': None,
            f'repos/cplieger/envx/commits/{self.A}/status?per_page=100': {'statuses': []},
            f'repos/cplieger/envx/commits/{self.C}/status?per_page=100': {
                'statuses': [{'context': 'release/complete/v1.3.0', 'state': 'success'}]
            },
            **self.commits('envx', self.A, self.C),
            **self.runs('envx'),
        }
        links = {first: 'repos/cplieger/envx/tags?per_page=100&after=t2'}
        s = self.collect('envx', answers, links=links)
        self.assertEqual(s['stable_tags_without_release'], ['yamlenv/v9.0.0'])
        self.assertEqual(s['errors'], [])

    def test_an_invalid_tag_continuation_grades_nothing(self):
        """A continuation that is not a list of tags is not an empty terminal
        batch: what was read is a prefix, so the grade is unreadable. A page of
        non-objects used to raise inside the fetcher instead."""
        first = 'repos/cplieger/envx/tags?per_page=100&page=1'
        second = 'repos/cplieger/envx/tags?per_page=100&after=t2'
        for bad in (None, {'message': 'nope'}, ['v1.3.0'], [{'name': 'v1.3.0'}, 'v1.2.0']):
            with self.subTest(repr(bad)):
                answers = {
                    first: [{'name': 'v1.4.0', 'commit': {'sha': self.C}}],
                    second: bad,
                    **self.runs('envx'),
                }
                s = self.collect('envx', answers, links={first: second})
                self.assertEqual(s['errors'], ['tags unreadable (API)'])
                self.assertNotIn('stable_tags_without_release', s)

    def test_a_malformed_tag_row_after_a_good_page_grades_nothing(self):
        """A row with no text name dropped out of lane grading as an empty name,
        and a commit or name of another type raised past the error line."""
        first = 'repos/cplieger/envx/tags?per_page=100&page=1'
        second = 'repos/cplieger/envx/tags?per_page=100&after=t2'
        for bad in (
            [{}],
            [{'name': ''}],
            [{'name': ['v1.2.0'], 'commit': {'sha': self.A}}],
            [{'name': 'v1.2.0', 'commit': [self.A]}],
            [{'name': 'v1.2.0', 'commit': 'sha'}],
            [{'name': 'v1.2.0', 'commit': {'sha': 7}}],
        ):
            with self.subTest(repr(bad)):
                answers = {
                    first: [{'name': 'v1.4.0', 'commit': {'sha': self.C}}],
                    second: bad,
                    **self.runs('envx'),
                }
                s = self.collect('envx', answers, links={first: second})
                self.assertEqual(s['errors'], ['tags unreadable (API)'])
                self.assertNotIn('stable_tags_without_release', s)

    def test_a_tag_naming_no_commit_sha_keeps_its_own_diagnosis(self):
        for row in ({'name': 'v1.4.0'}, {'name': 'v1.4.0', 'commit': None}):
            with self.subTest(row=row):
                answers = {
                    'repos/cplieger/httpx/tags?per_page=100&page=1': [row],
                    **self.runs('httpx'),
                }
                s = self.collect('httpx', answers)
                self.assertEqual(s['errors'], ['tag v1.4.0 carries no commit sha; not graded'])

    def test_a_tag_listing_that_outlasts_the_page_cap_is_an_error_line(self):
        """The walker's cap reaches the tag model as its own truncation, which
        is what lets the model carry no HTTP client."""
        cap = audit.release_channels.TAG_PAGE_CAP
        base = 'repos/cplieger/envx/tags?per_page=100'
        urls = [f'{base}&page=1', *(f'{base}&after=t{n}' for n in range(2, cap + 2))]
        answers = {
            url: [{'name': f'v0.{i}.0-dev.1', 'commit': {'sha': self.C}}]
            for i, url in enumerate(urls)
        }
        answers.update(self.runs('envx'))
        s = self.collect('envx', answers, links=dict(itertools.pairwise(urls)))
        self.assertTrue(any('truncated' in e for e in s['errors']), s)

    def test_a_truncated_tag_listing_is_an_error_line_not_a_grade(self):
        original = audit.release_channels.collect_all_tags

        def truncated(*args, **kwargs):
            raise audit.release_channels.TagListingTruncatedError('20 pages')

        audit.release_channels.collect_all_tags = truncated
        try:
            s = self.collect('httpx', self.runs('httpx'))
        finally:
            audit.release_channels.collect_all_tags = original
        self.assertTrue(any('truncated' in e for e in s['errors']), s)
        self.assertNotIn('hand_made_stable_tags', s)

    def test_a_workflow_run_in_progress_defers_the_repo_s_version_tags(self):
        # v1.5.0 was just created on a commit made a day earlier, so the
        # commit's age says nothing; the live release run is what says the
        # Release is still on its way.
        tags = [{'name': 'v1.5.0', 'commit': {'sha': self.A}}]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            **self.runs('httpx', live='in_progress'),
        }
        asked = []
        s = self.collect('httpx', answers, asked)
        self.assertTrue(s['version_tags_deferred'])
        self.assertNotIn('stable_tags_without_release', s)
        self.assertEqual(s['errors'], [])
        self.assertEqual(asked, [release_runs('httpx')])

    def test_a_queued_run_or_one_that_ended_inside_the_grace_window_defers_too(self):
        for runs in (
            self.runs('httpx', live='queued'),
            self.runs('httpx', newest_ended=self.NOW - timedelta(minutes=30)),
        ):
            s = self.collect('httpx', runs)
            self.assertTrue(s.get('version_tags_deferred'), runs)

    def test_a_run_that_ended_three_hours_ago_does_not_defer_grading(self):
        # The same old commit with its release run over and no Release
        # is the finding the audit exists for.
        tags = [{'name': 'v1.5.0', 'commit': {'sha': self.A}}]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            'repos/cplieger/httpx/releases/tags/v1.5.0': None,
            **self.commits('httpx', self.A),
            **self.runs('httpx', newest_ended=self.NOW - timedelta(hours=3)),
        }
        s = self.collect('httpx', answers)
        self.assertNotIn('version_tags_deferred', s)
        self.assertEqual(s['stable_tags_without_release'], ['v1.5.0'])

    RUNS_NEXT = 'repos/cplieger/httpx/actions/workflows/release.yaml/runs?per_page=100&after=t2'

    def graded_answers(self, **runs) -> dict:
        """The v1.5.0 tag without a Release on an old commit, the finding the
        audit exists for, with the release runs answering `runs`."""
        return {
            'repos/cplieger/httpx/tags?per_page=100&page=1': [
                {'name': 'v1.5.0', 'commit': {'sha': self.A}}
            ],
            'repos/cplieger/httpx/releases/tags/v1.5.0': None,
            **self.commits('httpx', self.A),
            **runs,
        }

    def test_a_run_behind_the_newest_that_ended_inside_the_window_defers(self):
        """The listing is newest created first, and a re-run keeps its run's
        creation time: the newest run had ended hours ago while an older one,
        re-run on page two, ended half an hour ago."""
        ended = self.NOW - timedelta(hours=3)
        for late in (
            run_row('completed', self.NOW - timedelta(days=10), self.NOW - timedelta(minutes=30)),
            run_row('queued', self.NOW - timedelta(days=10)),
        ):
            with self.subTest(late=late):
                answers = {
                    release_runs('httpx'): listing(
                        run_row('completed', ended - timedelta(minutes=20), ended)
                    ),
                    self.RUNS_NEXT: listing(late),
                }
                asked = []
                s = self.collect(
                    'httpx', answers, asked, links={release_runs('httpx'): self.RUNS_NEXT}
                )
                self.assertTrue(s.get('version_tags_deferred'), s)
                self.assertEqual(asked, [release_runs('httpx'), self.RUNS_NEXT])

    def test_the_run_walk_ends_at_a_run_too_old_to_be_running_or_re_run(self):
        old = self.NOW - audit.RUN_SETTLED_AFTER - timedelta(hours=1)
        answers = self.graded_answers(
            **{
                release_runs('httpx'): listing(
                    run_row('completed', self.NOW - timedelta(days=3)), run_row('completed', old)
                )
            }
        )
        asked = []
        s = self.collect('httpx', answers, asked, links={release_runs('httpx'): self.RUNS_NEXT})
        self.assertNotIn('version_tags_deferred', s)
        self.assertEqual(s['stable_tags_without_release'], ['v1.5.0'])
        self.assertNotIn(self.RUNS_NEXT, asked)

    def test_release_runs_past_the_page_cap_grade_nothing(self):
        base = 'repos/cplieger/httpx/actions/workflows/release.yaml/runs?per_page=100'
        cap = audit.RELEASE_RUN_PAGE_CAP
        urls = [release_runs('httpx'), *(f'{base}&after=t{n}' for n in range(2, cap + 2))]
        recent = run_row('completed', self.NOW - timedelta(days=1))
        answers = {url: listing(recent) for url in urls}
        asked = []
        s = self.collect('httpx', answers, asked, links=dict(itertools.pairwise(urls)))
        self.assertEqual(s['errors'], ['workflow runs unreadable (API); version tags not graded'])
        self.assertEqual(len(asked), cap)

    def test_a_failed_or_malformed_later_run_page_grades_nothing(self):
        recent = run_row('completed', self.NOW - timedelta(days=1))
        for later in (None, audit.API_ERROR, [], {'total_count': 1}, listing({'status': 7})):
            with self.subTest(later=later):
                answers = {release_runs('httpx'): listing(recent), self.RUNS_NEXT: later}
                s = self.collect('httpx', answers, links={release_runs('httpx'): self.RUNS_NEXT})
                self.assertEqual(
                    s['errors'], ['workflow runs unreadable (API); version tags not graded']
                )
                self.assertNotIn('version_tags_deferred', s)

    def test_a_completed_run_without_a_usable_creation_time_grades_nothing(self):
        ended = (self.NOW - timedelta(hours=3)).isoformat().replace('+00:00', 'Z')
        for created in ('not-a-date', '2026-09-01T00:00:00', 7, None):
            with self.subTest(created=created):
                row = {'status': 'completed', 'updated_at': ended}
                if created is not None:
                    row['created_at'] = created
                s = self.collect('httpx', {release_runs('httpx'): listing(row)})
                self.assertEqual(
                    s['errors'], ['workflow runs unreadable (API); version tags not graded']
                )

    def test_a_run_of_another_workflow_inside_the_window_does_not_defer(self):
        # The daily security dispatch ends inside the window in every repo at
        # the audit's hour; only the release workflow's runs say whether a
        # receipt is on its way, so the repo-wide listings are never read.
        tags = [{'name': 'v1.5.0', 'commit': {'sha': self.A}}]
        young = (self.NOW - timedelta(minutes=30)).isoformat().replace('+00:00', 'Z')
        repo_wide = 'repos/cplieger/httpx/actions/runs'
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            'repos/cplieger/httpx/releases/tags/v1.5.0': None,
            **self.commits('httpx', self.A),
            **self.runs('httpx'),
            f'{repo_wide}?status=in_progress&per_page=1': listing(),
            f'{repo_wide}?status=queued&per_page=1': listing(),
            f'{repo_wide}?per_page=1': listing(
                {'name': 'Security', 'status': 'completed', 'updated_at': young}
            ),
        }
        asked = []
        s = self.collect('httpx', answers, asked)
        self.assertNotIn('version_tags_deferred', s)
        self.assertEqual(s['stable_tags_without_release'], ['v1.5.0'])
        self.assertFalse(any(a.startswith(f'{repo_wide}?') for a in asked), asked)

    def test_a_repo_without_the_workflow_file_is_graded(self):
        # A definitive 404 on the workflow's runs is no run, not an error.
        tags = [{'name': 'v1.5.0', 'commit': {'sha': self.A}}]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            'repos/cplieger/httpx/releases/tags/v1.5.0': None,
            **self.commits('httpx', self.A),
            release_runs('httpx'): None,
        }
        s = self.collect('httpx', answers)
        self.assertNotIn('version_tags_deferred', s)
        self.assertEqual(s['stable_tags_without_release'], ['v1.5.0'])
        self.assertEqual(s['errors'], [])

    def test_unreadable_workflow_runs_are_an_error_and_no_grade(self):
        answers = {
            release_runs('httpx'): audit.API_ERROR,
        }
        s = self.collect('httpx', answers)
        self.assertEqual(s['errors'], ['workflow runs unreadable (API); version tags not graded'])
        self.assertNotIn('stable_tags_without_release', s)

    RUN_READS: ClassVar[tuple[str, ...]] = (release_runs('httpx'),)

    def test_an_http_404_on_the_workflow_runs_grades_the_old_stable_tag_hard(self):
        # Driven through the real gh process boundary: gh exits 1 with the
        # status on stderr, and only a 404 may read as a missing workflow file.
        tags = [{'name': 'v1.5.0', 'commit': {'sha': self.A}}]
        replies = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': gh_ok(tags),
            f'repos/cplieger/httpx/commits/{self.A}': gh_ok(self.OLD),
            'repos/cplieger/httpx/releases/tags/v1.5.0': gh_http(404),
            **{path: gh_http(404) for path in self.RUN_READS},
        }
        s = self.collect_over_gh('httpx', replies)
        self.assertNotIn('version_tags_deferred', s)
        self.assertEqual(s['stable_tags_without_release'], ['v1.5.0'])
        self.assertEqual(s['errors'], [])
        s2 = two_channel()
        s2['stable_tags_without_release'] = s['stable_tags_without_release']
        hard, _, _ = audit.compliance(s2)
        self.assertTrue(any('stable tag v1.5.0 has no GitHub Release' in h for h in hard), hard)

    def test_an_http_403_or_422_on_the_workflow_runs_is_an_error_that_reads_no_tags(self):
        for status in (403, 422):
            asked = []
            s = self.collect_over_gh('httpx', {self.RUN_READS[0]: gh_http(status)}, asked)
            self.assertEqual(
                s['errors'], ['workflow runs unreadable (API); version tags not graded'], status
            )
            self.assertNotIn('stable_tags_without_release', s)
            self.assertEqual(asked, [self.RUN_READS[0]], status)

    def test_a_workflow_runs_body_that_is_not_json_is_an_error(self):
        reply = gh_ok('<html>maintenance</html>')
        asked = []
        s = self.collect_over_gh('httpx', {self.RUN_READS[0]: reply}, asked)
        self.assertEqual(s['errors'], ['workflow runs unreadable (API); version tags not graded'])
        self.assertNotIn('stable_tags_without_release', s)
        self.assertEqual(asked, [self.RUN_READS[0]])

    def assert_first_runs_read_is_an_error(self, body):
        """The in-progress listing answers HTTP success with `body`: the error
        line is recorded, nothing is graded, and no further read is made."""
        asked = []
        s = self.collect_over_gh('httpx', {self.RUN_READS[0]: gh_ok(body)}, asked)
        self.assertEqual(
            s['errors'], ['workflow runs unreadable (API); version tags not graded'], body
        )
        self.assertNotIn('stable_tags_without_release', s, body)
        self.assertEqual(asked, [self.RUN_READS[0]], body)

    def test_a_null_workflow_runs_body_is_an_error_not_a_missing_workflow(self):
        # JSON null parses to None, the value the 404 arm answers; a success
        # carrying it must not grade the repo as one without the workflow file.
        self.assert_first_runs_read_is_an_error(None)

    def test_an_empty_object_workflow_runs_body_is_an_error(self):
        self.assert_first_runs_read_is_an_error({})

    def test_a_workflow_runs_body_without_the_runs_list_is_an_error(self):
        self.assert_first_runs_read_is_an_error({'total_count': 0})

    def test_a_bare_array_workflow_runs_body_is_an_error(self):
        self.assert_first_runs_read_is_an_error([{'status': 'in_progress'}])

    def test_a_newest_run_whose_updated_at_does_not_parse_is_an_error(self):
        for updated_at in ('not-a-date', 7, None):
            with self.subTest(updated_at=updated_at):
                row = {'status': 'completed'}
                if updated_at is not None:
                    row['updated_at'] = updated_at
                replies = {self.RUN_READS[0]: gh_ok(listing(row))}
                asked = []
                s = self.collect_over_gh('httpx', replies, asked)
                self.assertEqual(
                    s['errors'], ['workflow runs unreadable (API); version tags not graded']
                )
                self.assertNotIn('stable_tags_without_release', s)
                self.assertEqual(asked, list(self.RUN_READS))

    def test_a_commit_dated_in_the_future_is_graded_rather_than_kept_in_grace(self):
        tags = [{'name': 'v9.0.0', 'commit': {'sha': self.A}}]
        answers = {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            f'repos/cplieger/httpx/commits/{self.A}': committed(self.NOW + timedelta(days=3650)),
            'repos/cplieger/httpx/releases/tags/v9.0.0': None,
            **self.runs('httpx'),
        }
        s = self.collect('httpx', answers)
        self.assertEqual(s['stable_tags_without_release'], ['v9.0.0'])
        self.assertEqual(s['tags_in_grace'], 0)

    def test_a_tag_without_a_commit_sha_is_an_error_not_a_traceback(self):
        tags = [{'name': 'v1.4.0', 'commit': {}}]
        answers = {'repos/cplieger/httpx/tags?per_page=100&page=1': tags, **self.runs('httpx')}
        s = self.collect('httpx', answers)
        self.assertEqual(s['stable_tags_without_release'], [])
        self.assertEqual(s['errors'], ['tag v1.4.0 carries no commit sha; not graded'])

    def receipt_answers(self, statuses_c, tags=None, **extra) -> dict:
        """v1.3.0 (commit C, the highest) and v1.2.0 (commit A), both with a
        pipeline Release; C's statuses are `statuses_c`, A has none."""
        tags = tags or [
            {'name': 'v1.3.0', 'commit': {'sha': self.C}},
            {'name': 'v1.2.0', 'commit': {'sha': self.A}},
        ]
        return {
            'repos/cplieger/httpx/tags?per_page=100&page=1': tags,
            'repos/cplieger/httpx/releases/tags/v1.3.0': self.BOT,
            'repos/cplieger/httpx/releases/tags/v1.2.0': self.BOT,
            f'repos/cplieger/httpx/commits/{self.C}/status?per_page=100': statuses_c,
            f'repos/cplieger/httpx/commits/{self.A}/status?per_page=100': {'statuses': []},
            **self.commits('httpx', self.A, self.C),
            **self.runs('httpx'),
            **extra,
        }

    def test_the_highest_stable_tag_without_its_completion_receipt_is_hard(self):
        for statuses in (
            [],
            [{'context': 'release/complete/v1.3.0', 'state': 'pending'}],
            [{'context': 'release/complete/v1.2.0', 'state': 'success'}],
            [{'context': 'release/tag/v1.3.0', 'state': 'success'}],
        ):
            with self.subTest(statuses=statuses):
                s = self.collect('httpx', self.receipt_answers({'statuses': statuses}))
                self.assertEqual(s['stable_tags_without_receipt'], ['v1.3.0'])
                self.assertEqual(s['errors'], [])
                s2 = two_channel()
                s2['stable_tags_without_receipt'] = s['stable_tags_without_receipt']
                hard, _, _ = audit.compliance(s2)
                self.assertTrue(
                    any(
                        'stable tag v1.3.0 carries no release/complete/v1.3.0 receipt' in h
                        for h in hard
                    ),
                    hard,
                )

    def test_only_the_highest_stable_tag_needs_a_receipt(self):
        receipted = {'statuses': [{'context': 'release/complete/v1.3.0', 'state': 'success'}]}
        asked = []
        s = self.collect('httpx', self.receipt_answers(receipted), asked)
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertNotIn(f'repos/cplieger/httpx/commits/{self.A}/status?per_page=100', asked)

    def test_a_highest_tag_in_grace_grades_no_receipt_on_the_tag_below(self):
        answers = self.receipt_answers({'statuses': []})
        answers[f'repos/cplieger/httpx/commits/{self.C}'] = committed(self.NOW)
        asked = []
        s = self.collect('httpx', answers, asked)
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(s['tags_in_grace'], 1)
        self.assertFalse(any('/status?' in a for a in asked), asked)

    def test_a_commit_without_a_usable_date_grades_nothing_and_reads_no_status(self):
        responses = {
            'no committer': {'commit': {}},
            'no date': {'commit': {'committer': {}}},
            'unparsable date': {'commit': {'committer': {'date': 'yesterday'}}},
            'date without a zone': {'commit': {'committer': {'date': '2026-10-01T00:00:00'}}},
        }
        for label, body in responses.items():
            with self.subTest(label):
                answers = self.receipt_answers({'statuses': []})
                answers[f'repos/cplieger/httpx/commits/{self.C}'] = body
                asked = []
                s = self.collect('httpx', answers, asked)
                self.assertEqual(s['stable_tags_without_receipt'], [])
                self.assertEqual(s['stable_tags_without_release'], [])
                self.assertEqual(s['tags_in_grace'], 0)
                self.assertEqual(s['errors'], ['commit of tag v1.3.0 unreadable (API)'])
                self.assertNotIn(
                    f'repos/cplieger/httpx/commits/{self.C}/status?per_page=100', asked
                )

    def test_a_highest_tag_without_its_release_is_one_finding_not_two(self):
        answers = self.receipt_answers({'statuses': []})
        answers['repos/cplieger/httpx/releases/tags/v1.3.0'] = None
        s = self.collect('httpx', answers)
        self.assertEqual(s['stable_tags_without_release'], ['v1.3.0'])
        self.assertEqual(s['stable_tags_without_receipt'], [])

    def test_an_unreadable_release_grades_no_receipt_and_reads_no_status(self):
        answers = self.receipt_answers({'statuses': []})
        answers['repos/cplieger/httpx/releases/tags/v1.3.0'] = audit.API_ERROR
        asked = []
        s = self.collect('httpx', answers, asked)
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(s['errors'], ['release for tag v1.3.0 unreadable (API)'])
        self.assertNotIn(f'repos/cplieger/httpx/commits/{self.C}/status?per_page=100', asked)

    def test_each_lane_s_highest_stable_tag_needs_its_own_receipt(self):
        tags = [
            {'name': 'yamlenv/v1.1.0', 'commit': {'sha': self.B}},
            {'name': 'v1.3.0', 'commit': {'sha': self.C}},
        ]
        root_only = {'statuses': [{'context': 'release/complete/v1.3.0', 'state': 'success'}]}
        answers = self.receipt_answers(
            root_only,
            tags=tags,
            **{
                'repos/cplieger/httpx/releases/tags/yamlenv/v1.1.0': self.BOT,
                f'repos/cplieger/httpx/commits/{self.B}/status?per_page=100': {
                    'statuses': [{'context': 'release/tag/yamlenv/v1.1.0', 'state': 'success'}]
                },
                **self.commits('httpx', self.B),
                'repos/cplieger/httpx/contents/yamlenv/go.mod?ref=main': {'type': 'file'},
            },
        )
        s = self.collect('httpx', answers)
        self.assertEqual(s['stable_tags_without_receipt'], ['yamlenv/v1.1.0'])
        s2 = two_channel()
        s2['stable_tags_without_receipt'] = s['stable_tags_without_receipt']
        hard, _, _ = audit.compliance(s2)
        self.assertTrue(
            any('carries no release/complete/yamlenv/v1.1.0 receipt' in h for h in hard), hard
        )

    def retired_lane_answers(self, go_mod, main=MAIN_BRANCH):
        tags = [
            {'name': 'yamlenv/v1.1.0', 'commit': {'sha': self.B}},
            {'name': 'v1.3.0', 'commit': {'sha': self.C}},
        ]
        root_only = {'statuses': [{'context': 'release/complete/v1.3.0', 'state': 'success'}]}
        return self.receipt_answers(
            root_only,
            tags=tags,
            **{
                'repos/cplieger/httpx/releases/tags/yamlenv/v1.1.0': self.BOT,
                **self.commits('httpx', self.B),
                'repos/cplieger/httpx/contents/yamlenv/go.mod?ref=main': go_mod,
                'repos/cplieger/httpx/branches/main': main,
            },
        )

    def test_a_retired_lane_s_highest_tag_needs_no_receipt(self):
        # The lane's module is gone from main, so no release run can repair it.
        asked = []
        s = self.collect('httpx', self.retired_lane_answers(None), asked)
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(s['errors'], [])
        self.assertNotIn(f'repos/cplieger/httpx/commits/{self.B}/status?per_page=100', asked)

    def test_an_unreadable_lane_module_is_an_error_not_a_missing_receipt(self):
        s = self.collect('httpx', self.retired_lane_answers(audit.API_ERROR))
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(
            s['errors'], ['yamlenv/go.mod on main unreadable (API), so its receipt is not graded']
        )

    def test_a_repo_without_main_is_an_error_not_a_retired_lane(self):
        s = self.collect('httpx', self.retired_lane_answers(None, main=None))
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(
            s['errors'], ['httpx has no main branch, so the receipt of lane yamlenv is not graded']
        )

    def test_a_dev_only_repo_grades_no_stable_receipt_and_reads_no_main(self):
        for go_mod in (None, {'type': 'file'}):
            with self.subTest(go_mod=go_mod):
                asked = []
                s = self.collect(
                    'httpx', self.retired_lane_answers(go_mod, main=None), asked, main_channel=False
                )
                self.assertEqual(s['stable_tags_without_receipt'], [])
                self.assertEqual(s['errors'], [])
                self.assertFalse([a for a in asked if 'ref=main' in a or a.endswith('/main')])

    def test_an_unreadable_main_branch_is_an_error_not_a_retired_lane(self):
        s = self.collect('httpx', self.retired_lane_answers(None, main=audit.API_ERROR))
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(
            s['errors'], ['yamlenv/go.mod on main unreadable (API), so its receipt is not graded']
        )

    def test_a_truncated_status_list_is_an_error_not_a_missing_receipt(self):
        truncated = {'total_count': 101, 'statuses': [{'context': 'x', 'state': 'success'}] * 100}
        s = self.collect('httpx', self.receipt_answers(truncated))
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(
            s['errors'], [f'statuses of {self.C[:12]} truncated at 100, so receipts not graded']
        )

    def test_unreadable_statuses_grade_no_receipt(self):
        s = self.collect('httpx', self.receipt_answers(audit.API_ERROR))
        self.assertEqual(s['stable_tags_without_receipt'], [])
        self.assertEqual(s['errors'], [f'statuses of {self.C[:12]} unreadable (API)'])


DEV_ONLY = unittest.mock.patch.object(
    audit.release_channels, 'DEV_ONLY_REPOS', frozenset({'devonly-app'})
)


def dev_only() -> dict:
    """A dev-only repo graded clean: the dev ruleset alone and no renovate.json."""
    with DEV_ONLY:
        s = two_channel('devonly-app')
    s['rulesets_full'] = {'dev': live(DEV_RULESET), 'legacy-tags': live(LEGACY_TAGS_RULESET)}
    s['custom_rulesets'] = [
        {'name': 'dev', 'enforcement': 'active'},
        {'name': 'legacy-tags', 'enforcement': 'active'},
    ]
    s['ruleset_bypass_actors'] = [('dev', 'RepositoryRole', 5, 'always')]
    s['renovate_json'] = ''
    return s


class DevOnly(unittest.TestCase):
    """A dev-only repo is two-channel with no main: graded on the dev ruleset
    alone, wanting no renovate.json and no Docker Hub secrets."""

    def setUp(self):
        self.saved_host = audit.WEBHOOK_HOST
        audit.WEBHOOK_HOST = HOST

    def tearDown(self):
        audit.WEBHOOK_HOST = self.saved_host

    def test_the_settings_helper_reads_the_set(self):
        s = dev_only()
        self.assertEqual((s['two_channel'], s['main_channel']), (True, False))
        self.assertEqual(
            (two_channel()['two_channel'], two_channel()['main_channel']), (True, True)
        )

    def test_a_clean_dev_only_repo_has_no_finding(self):
        self.assertEqual(audit.compliance(dev_only())[:2], ([], []))

    def test_a_renovate_json_on_dev_is_hard(self):
        for text in (RENOVATE_JSON, '{}'):
            with self.subTest(text=text):
                s = dev_only()
                s['renovate_json'] = text
                hard, _, _ = audit.compliance(s)
                self.assertEqual(
                    hard,
                    [
                        (
                            'renovate.json on dev of a dev-only repo '
                            '(delete it, so the repo inherits default.json)'
                        )
                    ],
                )
        s = dev_only()
        s['renovate_json'] = None
        self.assertEqual(audit.compliance(s)[0], [])

    def test_a_leftover_main_ruleset_is_not_graded(self):
        s = dev_only()
        s['rulesets_full']['main'] = {'name': 'main', 'rules': []}
        s['custom_rulesets'].append({'name': 'main', 'enforcement': 'active'})
        s['ruleset_bypass_actors'].append(('main', 'RepositoryRole', 5, 'always'))
        self.assertEqual(audit.compliance(s)[:2], ([], []))

    def test_another_custom_ruleset_still_warns(self):
        s = dev_only()
        s['custom_rulesets'].append({'name': 'extra', 'enforcement': 'active'})
        s['ruleset_bypass_actors'].append(('main', 'RepositoryRole', 9, 'always'))
        hard, warn, _ = audit.compliance(s)
        self.assertEqual(hard, [])
        self.assertEqual(
            warn,
            [
                "unexpected custom ruleset 'extra' (active) (standard is the dev ruleset)",
                "ruleset 'main' has a bypass actor (RepositoryRole id 9)",
            ],
        )

    def test_a_missing_or_drifted_dev_ruleset_is_still_hard(self):
        s = dev_only()
        del s['rulesets_full']['dev']
        self.assertIn(
            "ruleset 'dev' missing (want the body in configs/rulesets/dev.json)",
            audit.compliance(s)[0],
        )

    def test_missing_docker_hub_secrets_are_not_owed(self):
        s = dev_only()
        s.update({'has_dockerfile': True, 'dockerhub_secrets': False})
        self.assertFalse([h for h in audit.compliance(s)[0] if 'DOCKERHUB' in h])

    def scenario(self, name: str) -> dict:
        sc = copy.deepcopy(MainDefaultIdentity.SCENARIOS[0])
        old = f'repos/cplieger/{sc["meta"]["name"]}'
        sc['meta']['name'] = name
        sc['answers'] = {
            on_branch(k.replace(old, f'repos/cplieger/{name}'), 'dev'): v
            for k, v in sc['answers'].items()
        }
        sc['answers'][f'repos/cplieger/{name}'].update(
            {'name': name, 'default_branch': 'dev', 'fork': False, 'archived': False}
        )
        return sc

    def test_collect_reads_nothing_on_main(self):
        with DEV_ONLY:
            got = audit_over_answers(audit, self.scenario('devonly-app'))
            two = audit_over_answers(audit, self.scenario('httpx'))
        self.assertFalse(
            [r for r in got['reads'] if '/branches/main' in r or 'ref=main' in r], got['reads']
        )
        self.assertIn('repos/cplieger/httpx/branches/main/protection', two['reads'])
        self.assertIn('repos/cplieger/devonly-app/contents/renovate.json?ref=dev', got['reads'])


class MainOnly(unittest.TestCase):
    def setUp(self):
        self.saved_host = audit.WEBHOOK_HOST
        audit.WEBHOOK_HOST = HOST

    def tearDown(self):
        audit.WEBHOOK_HOST = self.saved_host

    def test_clean_main_repo_is_graded_as_before(self):
        hard, warn, _ = audit.compliance(main_only())
        self.assertEqual(hard, [])
        self.assertEqual(warn, [])

    def test_main_repo_without_protection_is_hard(self):
        s = main_only()
        s['has_protection'] = False
        hard, _, _ = audit.compliance(s)
        self.assertIn('no branch protection on default branch', hard)

    def test_main_repo_custom_ruleset_is_drift(self):
        s = main_only()
        s['custom_rulesets'] = [{'name': 'dev', 'enforcement': 'active'}]
        _, warn, _ = audit.compliance(s)
        self.assertTrue(any("unexpected custom ruleset 'dev'" in w for w in warn), warn)

    def test_a_required_smoke_check_is_drift_in_every_repo(self):
        for name in ('docker-radvd', 'web-terminal-server'):
            with self.subTest(repo=name):
                s = self.public_main(name)
                s['gates']['main']['contexts']['smoke'] = [15368]
                _, warn, accepted = audit.compliance(s)
                self.assertIn(
                    "required context 'smoke' on main: not verifiable, check by hand", warn
                )
                self.assertEqual(accepted, [])

    def test_main_repo_release_hook_required(self):
        s = self.public_main('knell')
        s['webhooks'] = [hook(['registry_package'])]
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any("lack 'release'" in h for h in hard), hard)

    def public_main(self, name: str = 'httpx', release_caller=True, own_publisher=False) -> dict:
        s = main_only(name)
        s['visibility'] = 'public'
        s['release_caller'] = release_caller
        s['own_publisher'] = own_publisher
        return s

    def main_findings(self, s: dict) -> tuple[list, list]:
        hard, warn, _ = audit.compliance(s)
        return (
            [h for h in hard if h.startswith('default_branch=main')],
            [w for w in warn if w.startswith('default_branch=main')],
        )

    def test_a_public_release_caller_on_main_is_hard(self):
        self.assertEqual(
            self.main_findings(self.public_main()),
            (
                [
                    (
                        'default_branch=main with a release.yaml caller '
                        '(want dev, because release.yaml publishes only from a dev default)'
                    )
                ],
                [],
            ),
        )

    def test_a_public_own_publisher_on_main_outside_single_main_is_a_warning(self):
        s = self.public_main(release_caller=False, own_publisher=True)
        self.assertEqual(
            self.main_findings(s),
            (
                [],
                [
                    (
                        'default_branch=main publishing through its own publish.yaml '
                        '(list the repo in SINGLE_MAIN_REPOS)'
                    )
                ],
            ),
        )

    def test_a_single_main_repo_is_not_named(self):
        for name in ('tool-catalog', 'web-terminal-glyphs'):
            with self.subTest(repo=name):
                s = self.public_main(name, own_publisher=True)
                self.assertEqual(self.main_findings(s), ([], []))

    def test_a_repo_that_publishes_nothing_is_not_named(self):
        self.assertEqual(self.main_findings(self.public_main(release_caller=False)), ([], []))

    def test_an_unreadable_workflow_listing_names_nothing(self):
        s = self.public_main(release_caller=None, own_publisher=None)
        self.assertEqual(self.main_findings(s), ([], []))

    def test_a_private_repo_on_main_is_not_named(self):
        s = self.public_main(own_publisher=True)
        s['visibility'] = 'private'
        self.assertEqual(self.main_findings(s), ([], []))

    def test_a_two_channel_repo_is_not_named(self):
        s = two_channel()
        s['release_caller'] = True
        hard, warn, _ = audit.compliance(s)
        self.assertFalse(
            [x for x in hard + warn if 'release.yaml caller' in x or 'publish.yaml' in x]
        )

    def test_dockerhub_secrets_are_owed_only_by_a_two_channel_image_repo(self):
        line = (
            'DOCKERHUB_USERNAME/DOCKERHUB_TOKEN secrets missing '
            '(dual-publish image repo — the next release fails at the Docker Hub login)'
        )
        single = main_only()
        single.update({'has_dockerfile': True, 'dockerhub_secrets': False})
        self.assertNotIn(line, audit.compliance(single)[0])
        image = two_channel()
        image.update({'has_dockerfile': True, 'dockerhub_secrets': False})
        self.assertIn(line, audit.compliance(image)[0])
        image['dockerhub_secrets'] = True
        self.assertNotIn(line, audit.compliance(image)[0])

    def test_other_default_branch_is_hard(self):
        s = main_only()
        s['default_branch'] = 'master'
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any(h.startswith('default_branch=master') for h in hard), hard)


class ModulePath(unittest.TestCase):
    def public(self, name: str, module: str, image: bool) -> dict:
        s = main_only(name)
        s['visibility'] = 'public'
        s['has_dockerfile'] = image
        s['go_module'] = module
        return s

    def module_warnings(self, s: dict) -> list:
        _, warn, _ = audit.compliance(s)
        return [w for w in warn if w.startswith('go.mod module')]

    def test_an_image_repo_on_the_plain_path_is_clean(self):
        s = self.public('docker-age', 'github.com/cplieger/docker-age', image=True)
        self.assertEqual(self.module_warnings(s), [])

    def test_an_image_repo_with_a_major_suffix_warns_to_drop_it(self):
        s = self.public('docker-age', 'github.com/cplieger/docker-age/v4', image=True)
        warn = self.module_warnings(s)
        self.assertEqual(len(warn), 1, warn)
        self.assertIn('carries a /vN suffix', warn[0])
        self.assertIn('drop the suffix', warn[0])

    def test_an_image_repo_naming_another_repo_warns(self):
        s = self.public('docker-age', 'github.com/cplieger/age-decrypt', image=True)
        warn = self.module_warnings(s)
        self.assertEqual(len(warn), 1, warn)
        self.assertIn("want 'github.com/cplieger/docker-age'", warn[0])

    def test_a_library_with_a_major_suffix_is_clean(self):
        s = self.public('toolbelt', 'github.com/cplieger/toolbelt/v3', image=False)
        self.assertEqual(self.module_warnings(s), [])

    def test_a_library_naming_another_repo_warns(self):
        s = self.public('toolbelt', 'github.com/cplieger/tools/v3', image=False)
        self.assertEqual(len(self.module_warnings(s)), 1)

    def test_an_image_repo_has_no_used_by_package_to_expect(self):
        self.assertIsNone(
            audit.expected_used_by_package(
                'github.com/cplieger/docker-age', '{"name": "web"}', image=True
            )
        )

    def test_a_library_expects_its_module_path_then_its_npm_name(self):
        self.assertEqual(
            audit.expected_used_by_package('github.com/cplieger/toolbelt/v3', None, image=False),
            'github.com/cplieger/toolbelt/v3',
        )
        self.assertEqual(
            audit.expected_used_by_package(None, '{"name": "@cplieger/fetch"}', image=False),
            '@cplieger/fetch',
        )
        self.assertIsNone(audit.expected_used_by_package(None, '{not json', image=False))


class RulesetBodies(unittest.TestCase):
    def test_committed_bodies_match_the_documented_tables(self):
        dev_rules = {r['type'] for r in DEV_RULESET['rules']}
        self.assertEqual(
            dev_rules,
            {
                'pull_request',
                'required_status_checks',
                'required_linear_history',
                'non_fast_forward',
                'deletion',
            },
        )
        main_rules = [r['type'] for r in MAIN_RULESET['rules']]
        self.assertEqual(len(main_rules), len(set(main_rules)), main_rules)
        self.assertEqual(set(main_rules), dev_rules | {'creation'})
        self.assertNotIn('update', main_rules)
        for ruleset in (DEV_RULESET, MAIN_RULESET):
            self.assertEqual(
                ruleset['bypass_actors'],
                [{'actor_id': 5, 'actor_type': 'RepositoryRole', 'bypass_mode': 'always'}],
            )
        self.assertEqual(
            json.dumps(DEV_RULESET['conditions']['ref_name']['include']), '["refs/heads/dev"]'
        )
        self.assertEqual(
            MAIN_RULESET['conditions'],
            {'ref_name': {'include': ['refs/heads/main'], 'exclude': []}},
        )

    def test_both_branches_gate_merges_on_the_same_pull_request_and_validate_rules(self):
        def rule(ruleset, rtype):
            return next(r for r in ruleset['rules'] if r['type'] == rtype)

        for ruleset in (DEV_RULESET, MAIN_RULESET):
            with self.subTest(ruleset['name']):
                self.assertEqual(ruleset['enforcement'], 'active')
                self.assertEqual(
                    rule(ruleset, 'pull_request')['parameters']['required_approving_review_count'],
                    0,
                )
                checks = rule(ruleset, 'required_status_checks')['parameters']
                self.assertEqual(
                    checks['required_status_checks'],
                    [{'context': 'ci / validate', 'integration_id': audit.ACTIONS_APP_ID}],
                )
                self.assertFalse(checks['strict_required_status_checks_policy'])
        for rtype in ('pull_request', 'required_status_checks'):
            self.assertEqual(rule(MAIN_RULESET, rtype), rule(DEV_RULESET, rtype))


class PerfTrendRuleset(unittest.TestCase):
    """A repository that runs the performance trend keeps its perf-trend branch."""

    def enrolled(self, base) -> dict:
        s = base()
        s['perf_trend'] = True
        s['rulesets_full']['perf-trend'] = live(PERF_TREND_RULESET)
        s['custom_rulesets'] = [
            *s['custom_rulesets'],
            {'name': 'perf-trend', 'enforcement': 'active'},
        ]
        return s

    def test_the_committed_body_forbids_deleting_and_rewriting_the_branch_and_nothing_else(self):
        self.assertEqual(
            PERF_TREND_RULESET,
            {
                'name': 'perf-trend',
                'target': 'branch',
                'enforcement': 'active',
                'bypass_actors': [],
                'conditions': {'ref_name': {'include': ['refs/heads/perf-trend'], 'exclude': []}},
                'rules': [{'type': 'deletion'}, {'type': 'non_fast_forward'}],
            },
        )

    def test_an_enrolled_repository_with_the_ruleset_grades_clean(self):
        for base in (two_channel, main_only):
            with self.subTest(base=base.__name__):
                hard, warn, _ = audit.compliance(self.enrolled(base))
                self.assertEqual((hard, warn), ([], []))

    def test_a_missing_or_changed_ruleset_is_hard(self):
        s = self.enrolled(two_channel)
        del s['rulesets_full']['perf-trend']
        hard, _, _ = audit.compliance(s)
        self.assertIn(
            "ruleset 'perf-trend' missing (want the body in configs/rulesets/perf-trend.json)",
            hard,
        )
        s = self.enrolled(main_only)
        s['rulesets_full']['perf-trend']['rules'] = [{'type': 'non_fast_forward'}]
        hard, _, _ = audit.compliance(s)
        self.assertTrue(
            any("ruleset 'perf-trend' differs" in h and 'rule types' in h for h in hard), hard
        )

    def test_the_ruleset_is_unexpected_where_the_trend_does_not_run(self):
        for enrolled in (False, None):
            with self.subTest(enrolled=enrolled):
                s = self.enrolled(main_only)
                s['perf_trend'] = enrolled
                hard, warn, _ = audit.compliance(s)
                self.assertEqual([h for h in hard if 'perf-trend' in h], [])
                unexpected = (
                    "unexpected custom ruleset 'perf-trend' (active) "
                    '(standard is classic branch protection)'
                )
                want = [] if enrolled is None else [unexpected]
                self.assertEqual([w for w in warn if 'perf-trend' in w], want)


class LegacyTagsRuleset(unittest.TestCase):
    """A repository's legacy/ tags can be created and never moved or deleted."""

    def test_the_committed_body_forbids_moving_and_deleting_legacy_tags_and_nothing_else(self):
        self.assertEqual(
            LEGACY_TAGS_RULESET,
            {
                'name': 'legacy-tags',
                'target': 'tag',
                'enforcement': 'active',
                'bypass_actors': [],
                'conditions': {'ref_name': {'include': ['refs/tags/legacy/**'], 'exclude': []}},
                'rules': [{'type': 'deletion'}, {'type': 'update'}],
            },
        )

    def test_a_missing_or_changed_ruleset_is_hard_on_a_two_branch_repo(self):
        for base in (two_channel, dev_only):
            with self.subTest(base=base.__name__):
                s = base()
                del s['rulesets_full']['legacy-tags']
                hard, _, _ = audit.compliance(s)
                self.assertIn(
                    "ruleset 'legacy-tags' missing "
                    '(want the body in configs/rulesets/legacy-tags.json)',
                    hard,
                )
                s = base()
                s['rulesets_full']['legacy-tags']['target'] = 'branch'
                hard, _, _ = audit.compliance(s)
                self.assertTrue(
                    any("ruleset 'legacy-tags' differs" in h and 'target' in h for h in hard), hard
                )

    def test_a_main_only_repo_is_held_to_it_too(self):
        hard, warn, _ = audit.compliance(main_only())
        self.assertEqual((hard, warn), ([], []))
        s = main_only()
        del s['rulesets_full']['legacy-tags']
        hard, _, _ = audit.compliance(s)
        self.assertIn(
            "ruleset 'legacy-tags' missing (want the body in configs/rulesets/legacy-tags.json)",
            hard,
        )


class MainDefaultIdentity(unittest.TestCase):
    """Main-default repos read the API as the baseline audit.py did, plus an image
    repo's organization secrets: each recorded scenario's findings, errors and
    reads, in order, are its `expected` (testdata/audit/main-default.json), with
    its merge-model lines regraded squash-only; the gate is read from the
    committed caller now, so those reads replace the baseline's check-run
    reads, and ci is read by its listing id. A public release.yaml caller there
    is HARD."""

    SCENARIOS: ClassVar[list] = json.loads(MAIN_DEFAULT.read_text())['scenarios']

    @staticmethod
    def squash_only(sc: dict) -> dict:
        """The baseline's findings with its merge-model lines graded squash-only."""
        repo = sc['answers'][f'repos/cplieger/{sc["meta"]["name"]}']
        keys = set(audit.GOV_HARD) | set(audit.GOV_SOFT)
        want = copy.deepcopy(sc['expected'])
        for kind, table in (('hard', audit.GOV_HARD), ('warn', audit.GOV_SOFT)):
            rest = [line for line in want[kind] if line.split('=', 1)[0] not in keys]
            want[kind] = [
                f'{k}={repo.get(k)} (want {v})' for k, v in table.items() if repo.get(k) != v
            ] + rest
        return want

    def test_every_recorded_scenario_grades_and_reads_as_the_baseline(self):
        self.assertGreaterEqual(len(self.SCENARIOS), 7)
        for sc in self.SCENARIOS:
            with self.subTest(sc['name']):
                self.assertEqual(audit_over_answers(audit, sc), self.squash_only(sc))

    def test_a_repo_is_public_only_when_the_listing_and_the_repo_both_say_so(self):
        """A missing or conflicting visibility is unresolved: an error, no gate
        read and no public rule graded. Both answers private is private."""
        sc = next(sc for sc in self.SCENARIOS if sc['name'] == 'clean public library on main')
        name = sc['meta']['name']
        repo = f'repos/cplieger/{name}'
        rules = f'{repo}/rules/branches/main?per_page=100&page=1'
        self.assertIn(rules, audit_over_answers(audit, sc)['reads'])
        for label, meta, detail in (
            ('detail without private', None, lambda d: d.pop('private')),
            ('detail private', None, lambda d: d.update(private=True)),
            ('listing without visibility', lambda m: m.pop('visibility'), None),
            ('listing private', lambda m: m.update(visibility='private'), None),
            (
                'listing says private beside visibility public',
                lambda m: m.update(private=True),
                None,
            ),
            ('listing without private', lambda m: m.pop('private'), None),
            ('listing without an id', lambda m: m.pop('id'), None),
            ('listing with another id', lambda m: m.update(id=m['id'] + 1), None),
        ):
            with self.subTest(label):
                case = copy.deepcopy(sc)
                if meta:
                    meta(case['meta'])
                if detail:
                    detail(case['answers'][repo])
                got = audit_over_answers(audit, case)
                self.assertNotIn(rules, got['reads'])
                self.assertFalse([h for h in got['hard'] if 'ci.yaml' in h], got['hard'])
                self.assertEqual(
                    (got['hard'], got['warn'], got['errors']),
                    ([], [], [audit.VISIBILITY_UNRESOLVED]),
                )
        case = copy.deepcopy(sc)
        for answer in (case['meta'], case['answers'][repo]):
            answer.update(visibility='private', private=True)
        got = audit_over_answers(audit, case)
        self.assertNotIn(rules, got['reads'])
        self.assertNotIn(audit.VISIBILITY_UNRESOLVED, got['errors'])
        for label, ids in (
            ('without an id', lambda m: m.pop('id')),
            ('with another id', lambda m: m.update(id=m['id'] + 1)),
        ):
            with self.subTest(f'both private, listing {label}'):
                hidden = copy.deepcopy(case)
                ids(hidden['meta'])
                got = audit_over_answers(audit, hidden)
                self.assertEqual(got['errors'], [audit.VISIBILITY_UNRESOLVED])
                self.assertEqual(got['reads'], [repo], 'nothing past the settings is read')

    def test_a_repo_whose_settings_are_unreadable_or_unusable_is_fatal(self):
        meta = {'name': 'httpx', 'visibility': 'public', 'private': False}
        for reply, error in (
            (gh_http(500), audit.SETTINGS_UNREADABLE),
            (gh_http(404), audit.SETTINGS_UNREADABLE),
            (gh_http(401), audit.SETTINGS_DENIED),
            (gh_http(403), audit.SETTINGS_DENIED),
            (gh_ok('{not json'), audit.SETTINGS_UNUSABLE),
            (gh_ok('null'), audit.SETTINGS_UNUSABLE),
            (gh_ok([]), audit.SETTINGS_UNUSABLE),
            *(
                (
                    gh_ok({'visibility': 'public', 'private': False, **ident}),
                    audit.SETTINGS_UNUSABLE,
                )
                for ident in ({}, {'id': 0}, {'id': -1}, {'id': True}, {'id': '7'}, {'id': 1.0})
            ),
        ):
            with self.subTest(reply=reply.stdout):
                s = collect_over_settings(meta, reply)
                self.assertEqual(
                    (s['fatal'], s['visibility'], s['errors']), (True, 'unresolved', [error])
                )

    def test_no_check_run_or_pull_request_is_read_for_the_gate(self):
        for sc in self.SCENARIOS:
            with self.subTest(sc['name']):
                reads = audit_over_answers(audit, sc)['reads']
                self.assertFalse(
                    [r for r in reads if '/check-runs' in r or '/status' in r or '/pulls' in r],
                    reads,
                )

    def test_a_gate_run_that_never_reported_grades_as_recorded(self):
        for sc in self.SCENARIOS:
            with self.subTest(sc['name']):
                api = f'repos/cplieger/{sc["meta"]["name"]}'
                runs = {'total_count': 0, 'check_runs': []}
                sampled = {
                    f'{api}/pulls?state=all&sort=updated&direction=desc&per_page=3&page=1': [
                        {'head': {'sha': 'c' * 40}}
                    ],
                    f'{api}/commits/main/check-runs?per_page=100&page=1': runs,
                    f'{api}/commits/{"c" * 40}/check-runs?per_page=100&page=1': runs,
                    f'{api}/commits/main/status?per_page=100&page=1': {'statuses': []},
                }
                got = audit_over_answers(audit, {**sc, 'answers': {**sc['answers'], **sampled}})
                want = audit_over_answers(audit, sc)
                self.assertFalse(set(sampled) & set(got['reads']), got['reads'])
                self.assertEqual(
                    [got[k] for k in ('hard', 'warn', 'errors')],
                    [want[k] for k in ('hard', 'warn', 'errors')],
                )

    def test_a_token_that_hides_the_merge_model_gives_an_error_and_no_drift(self):
        for hidden in (list(audit.GOV_HARD), ['squash_merge_commit_message']):
            with self.subTest(hidden=hidden):
                self.merge_model_hidden(hidden)

    def merge_model_hidden(self, hidden: list) -> None:
        sc = copy.deepcopy(next(sc for sc in self.SCENARIOS if sc['meta']['name'] == 'notes'))
        self.assertEqual(sc['meta']['visibility'], 'private')
        for k in hidden:
            sc['answers']['repos/cplieger/notes'].pop(k)
        got = audit_over_answers(audit, sc)
        self.assertIn(audit.MERGE_MODEL_HIDDEN, got['errors'])
        self.assertFalse([h for h in got['hard'] if h.split('=', 1)[0] in audit.GOV_HARD])
        self.assertEqual(
            got['hard'],
            [h for h in self.squash_only(sc)['hard'] if h.split('=', 1)[0] not in audit.GOV_HARD],
        )

    def test_the_scenarios_cover_the_merge_model_squash_only_would_reject(self):
        repos = [sc['answers'][f'repos/cplieger/{sc["meta"]["name"]}'] for sc in self.SCENARIOS]
        self.assertTrue(any(r['allow_rebase_merge'] for r in repos))
        self.assertTrue(any(r['squash_merge_commit_title'] == 'COMMIT_OR_PR_TITLE' for r in repos))
        self.assertTrue(all(r['default_branch'] == 'main' for r in repos))


class SingleMainOnDev(unittest.TestCase):
    """A SINGLE_MAIN_REPOS member on dev is graded and read as the same repo on
    main, with the dev branch in its paths, plus the one wrong-branch finding."""

    @staticmethod
    def scenario(branch: str) -> dict:
        sc = copy.deepcopy(MainDefaultIdentity.SCENARIOS[0])
        old = f'repos/cplieger/{sc["meta"]["name"]}'
        sc['meta']['name'] = 'tool-catalog'
        sc['answers'] = {
            on_branch(k.replace(old, 'repos/cplieger/tool-catalog'), branch): v
            for k, v in sc['answers'].items()
        }
        sc['answers']['repos/cplieger/tool-catalog']['default_branch'] = branch
        return sc

    def test_no_two_branch_read_or_grade(self):
        on_main = audit_over_answers(audit, self.scenario('main'))
        on_dev = audit_over_answers(audit, self.scenario('dev'))
        self.assertNotIn('repos/cplieger/tool-catalog/branches/main/protection', on_dev['reads'])
        self.assertEqual(on_dev['reads'], [on_branch(r, 'dev') for r in on_main['reads']])
        self.assertEqual(
            sorted(on_dev['hard']),
            sorted(
                [
                    *on_main['hard'],
                    'default_branch=dev on a single-main repo (want main; tool-catalog publishes from main directly)',
                ]
            ),
        )
        self.assertEqual((on_dev['warn'], on_dev['errors']), (on_main['warn'], on_main['errors']))


class PrivateOnDev(unittest.TestCase):
    """A private repo on dev is graded and read as the same repo on main, with
    the dev branch in its paths, plus the one wrong-branch finding: the
    two-branch model enrols public repositories only."""

    @staticmethod
    def scenario(branch: str) -> dict:
        sc = copy.deepcopy(
            next(s for s in MainDefaultIdentity.SCENARIOS if s['meta']['name'] == 'notes')
        )
        sc['answers'] = {on_branch(k, branch): v for k, v in sc['answers'].items()}
        sc['answers']['repos/cplieger/notes'].update(
            {'default_branch': branch, 'fork': False, 'archived': False}
        )
        return sc

    def test_no_two_branch_read_or_grade(self):
        on_main = audit_over_answers(audit, self.scenario('main'))
        on_dev = audit_over_answers(audit, self.scenario('dev'))
        self.assertEqual(on_dev['reads'], [on_branch(r, 'dev') for r in on_main['reads']])
        self.assertFalse([r for r in on_dev['reads'] if '/contents/renovate.json' in r])
        self.assertEqual(
            sorted(on_dev['hard']),
            sorted(
                [
                    *on_main['hard'],
                    (
                        'default_branch=dev on a private repo (want main, because the two-branch model '
                        'enrols public repos only)'
                    ),
                ]
            ),
        )
        self.assertEqual((on_dev['warn'], on_dev['errors']), (on_main['warn'], on_main['errors']))
        with unittest.mock.patch.object(audit, 'PRIVATE_ON_DEV', frozenset({'notes'})):
            listed = audit_over_answers(audit, self.scenario('dev'))
        self.assertEqual(sorted(listed['hard']), sorted(on_main['hard']))


def on_branch(path: str, branch: str) -> str:
    """`path` with its default-branch segment (`/branches/main/`, a trailing
    `/branches/main`, `/commits/main/`, `ref=main`) naming `branch`."""
    for a, b in (
        ('/branches/main/', f'/branches/{branch}/'),
        ('/branches/main?', f'/branches/{branch}?'),
        ('/commits/main/', f'/commits/{branch}/'),
    ):
        path = path.replace(a, b)
    if path.endswith('/branches/main'):
        path = path.removesuffix('main') + branch
    return path.replace('ref=main', f'ref={branch}')


class SquashOnlyMergeModel(unittest.TestCase):
    def test_squash_only_with_the_pr_title_is_hard_on_a_two_channel_repo(self):
        for key, value in (
            ('allow_rebase_merge', True),
            ('allow_merge_commit', True),
            ('allow_squash_merge', False),
            ('squash_merge_commit_title', 'COMMIT_OR_PR_TITLE'),
            ('squash_merge_commit_message', 'PR_BODY'),
            ('delete_branch_on_merge', False),
            ('allow_auto_merge', False),
        ):
            with self.subTest(key=key):
                s = two_channel()
                s[key] = value
                hard, warn, _ = audit.compliance(s)
                want = audit.GOV_HARD[key]
                self.assertEqual(hard, [f'{key}={value} (want {want})'])
                self.assertFalse(any(w.startswith(f'{key}=') for w in warn), warn)

    def test_a_main_default_repo_is_graded_squash_only_too(self):
        s = main_only()
        s['allow_rebase_merge'] = True
        s['squash_merge_commit_title'] = 'COMMIT_OR_PR_TITLE'
        hard, warn, _ = audit.compliance(s)
        self.assertEqual(
            hard,
            [
                'allow_rebase_merge=True (want False)',
                'squash_merge_commit_title=COMMIT_OR_PR_TITLE (want PR_TITLE)',
            ],
        )
        self.assertFalse(any(w.startswith(('allow_', 'squash_merge_')) for w in warn), warn)

    def test_the_hard_and_soft_tables_share_no_key(self):
        self.assertEqual(set(audit.GOV_HARD) & set(audit.GOV_SOFT), set())


class TwoBranchRulesets(unittest.TestCase):
    def grade(self, ruleset_name: str, change) -> tuple[list, list]:
        s = two_channel()
        change(s['rulesets_full'][ruleset_name])
        s['ruleset_bypass_actors'] = [
            (name, a.get('actor_type'), a.get('actor_id'), a.get('bypass_mode'))
            for name, rs in s['rulesets_full'].items()
            for a in rs.get('bypass_actors') or []
        ]
        hard, warn, _ = audit.compliance(s)
        return hard, warn

    def test_the_update_rule_back_on_main_is_hard(self):
        hard, _ = self.grade('main', lambda rs: rs['rules'].append({'type': 'update'}))
        self.assertTrue(
            any("ruleset 'main' differs" in h and 'rule types' in h for h in hard), hard
        )

    def test_main_without_creation_is_hard(self):
        def drop(rs):
            rs['rules'] = [r for r in rs['rules'] if r['type'] != 'creation']

        hard, _ = self.grade('main', drop)
        self.assertTrue(
            any("ruleset 'main' differs" in h and 'rule types' in h for h in hard), hard
        )

    def test_only_main_s_committed_admin_bypass_is_exempt(self):
        def mode(rs):
            rs['bypass_actors'][0]['bypass_mode'] = 'pull_request'

        def other_role(rs):
            rs['bypass_actors'][0]['actor_id'] = 2

        for change, actor in ((mode, 'RepositoryRole id 5'), (other_role, 'RepositoryRole id 2')):
            with self.subTest(actor=actor, change=change.__name__):
                hard, warn = self.grade('main', change)
                self.assertTrue(any('bypass actors' in h for h in hard), hard)
                self.assertIn(f"ruleset 'main' has a bypass actor ({actor})", warn)
        hard, warn = self.grade('main', lambda rs: None)
        self.assertEqual((hard, warn), ([], []))

    def test_the_admin_bypass_on_dev_is_expected(self):
        hard, warn = self.grade('dev', lambda rs: None)
        self.assertFalse([h for h in hard if "ruleset 'dev'" in h], hard)
        self.assertNotIn("ruleset 'dev' has a bypass actor (RepositoryRole id 5)", warn)

    def test_a_dev_ruleset_without_the_admin_bypass_is_drift(self):
        hard, _ = self.grade('dev', lambda rs: rs['bypass_actors'].clear())
        self.assertTrue(
            any("ruleset 'dev' differs" in h and 'bypass actors' in h for h in hard), hard
        )

    def test_collect_records_each_bypass_mode(self):
        rs = live(MAIN_RULESET)
        answers = {
            'repos/cplieger/httpx/rulesets': [{'id': 2, 'name': 'main'}],
            'repos/cplieger/httpx/rulesets/2': rs,
        }
        originals = (audit.gh_json, audit.gh_pages)
        audit.gh_json = lambda *args: answers[args[-1]]
        audit.gh_pages = lambda path, **_kw: answers[path]
        s = {'errors': []}
        try:
            audit.collect_rulesets('httpx', s)
        finally:
            audit.gh_json, audit.gh_pages = originals
        self.assertEqual(s['ruleset_bypass_actors'], [('main', 'RepositoryRole', 5, 'always')])


class TwoBranchRenovateConfig(unittest.TestCase):
    WANT = '{"extends": ["github>cplieger/.github:two-branch"]}'

    def test_the_synced_config_extends_only_the_two_branch_preset(self):
        self.assertEqual(
            audit.two_branch_renovate(),
            ('renovate.json', {'extends': ['github>cplieger/.github:two-branch']}),
        )

    def hard_for(self, text) -> list:
        s = two_channel()
        s['renovate_json'] = text
        hard, _, _ = audit.compliance(s)
        return hard

    def test_the_synced_copy_in_any_layout_is_clean(self):
        for text in (
            RENOVATE_JSON,
            '{\n  "extends": [\n    "github>cplieger/.github:two-branch"\n  ]\n}\n',
        ):
            with self.subTest(text=text):
                self.assertEqual(self.hard_for(text), [])

    def test_a_missing_or_unparsable_config_is_hard(self):
        self.assertEqual(
            self.hard_for(''),
            [f'renovate.json missing on dev (want {self.WANT}, which the ci sync writes)'],
        )
        self.assertEqual(
            self.hard_for('{"extends": ['),
            [f'renovate.json on dev is not JSON (want {self.WANT}, which the ci sync writes)'],
        )

    def test_any_other_content_is_hard(self):
        for got in (
            {'extends': ['github>cplieger/.github']},
            {'extends': ['github>cplieger/.github', 'github>cplieger/.github:two-branch']},
            {'extends': ['github>cplieger/.github:two-branch'], 'automerge': False},
            ['github>cplieger/.github:two-branch'],
        ):
            with self.subTest(got=got):
                self.assertEqual(
                    self.hard_for(json.dumps(got)),
                    [
                        (
                            f'renovate.json on dev is {json.dumps(got)} '
                            f'(want {self.WANT}, which the ci sync writes)'
                        )
                    ],
                )

    def test_an_unread_config_grades_nothing(self):
        self.assertEqual(self.hard_for(None), [])

    def test_a_single_main_repo_on_dev_is_neither_read_nor_graded_for_it(self):
        sc = copy.deepcopy(MainDefaultIdentity.SCENARIOS[0])
        old = sc['meta']['name']
        sc['meta']['name'] = 'tool-catalog'
        sc['answers'] = {
            k.replace(f'repos/cplieger/{old}', 'repos/cplieger/tool-catalog'): v
            for k, v in sc['answers'].items()
        }
        sc['answers']['repos/cplieger/tool-catalog'].update(
            {'name': 'tool-catalog', 'default_branch': 'dev', 'fork': False, 'archived': False}
        )
        got = audit_over_answers(audit, sc)
        self.assertFalse([r for r in got['reads'] if '/contents/renovate.json' in r])
        self.assertFalse([h for h in got['hard'] if 'renovate.json' in h])
        self.assertIn(
            'default_branch=dev on a single-main repo (want main; tool-catalog publishes from main directly)',
            got['hard'],
        )
        sc['meta']['name'] = 'httpx'
        sc['answers'] = {
            k.replace('repos/cplieger/tool-catalog', 'repos/cplieger/httpx'): v
            for k, v in sc['answers'].items()
        }
        sc['answers']['repos/cplieger/httpx']['name'] = 'httpx'
        got = audit_over_answers(audit, sc)
        self.assertIn('repos/cplieger/httpx/contents/renovate.json?ref=dev', got['reads'])

    def collect_with(self, reply: subprocess.CompletedProcess) -> tuple[dict, list]:
        asked = []

        def fake_gh(*args):
            asked.append(gh_path(args))
            return reply

        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = fake_gh, lambda _seconds: None
        s = {'errors': []}
        try:
            audit.collect_renovate_config('httpx', 'dev', s)
        finally:
            audit.gh, audit.REST.sleep = saved
        return s, asked

    def test_collect_reads_the_file_on_the_default_branch(self):
        body = {'content': base64.b64encode(RENOVATE_JSON.encode()).decode()}
        s, asked = self.collect_with(gh_ok(body))
        self.assertEqual(asked, ['repos/cplieger/httpx/contents/renovate.json?ref=dev'])
        self.assertEqual((s['renovate_json'], s['errors']), (RENOVATE_JSON, []))

    def test_a_404_is_a_missing_file_and_any_other_failure_an_error(self):
        s, _ = self.collect_with(gh_http(404))
        self.assertEqual((s['renovate_json'], s['errors']), ('', []))
        for reply in (gh_http(403), gh_ok([{'name': 'x'}]), gh_ok({'content': 7})):
            with self.subTest(reply=reply.stdout):
                s, _ = self.collect_with(reply)
                self.assertIsNone(s['renovate_json'])
                self.assertEqual(
                    s['errors'], ['renovate.json on dev unreadable (API), so not graded']
                )

    def test_content_that_does_not_decode_is_an_error_not_a_finding(self):
        for name, content in (
            ('bad base64', '!!!!'),
            ('bad utf-8', base64.b64encode(b'{"extends": ["\xff"]}').decode()),
        ):
            with self.subTest(name):
                s, _ = self.collect_with(gh_ok({'content': content}))
                self.assertIsNone(s['renovate_json'])
                self.assertEqual(
                    s['errors'], ['renovate.json on dev unreadable (API), so not graded']
                )
        body = {'content': base64.encodebytes(RENOVATE_JSON.encode()).decode()}
        s, _ = self.collect_with(gh_ok(body))
        self.assertEqual((s['renovate_json'], s['errors']), (RENOVATE_JSON, []))


class RestTransport(unittest.TestCase):
    """The audit's readers keep their None / API_ERROR contracts on the shared
    REST policy, driven through the `gh` process boundary."""

    def replies(self, *replies: subprocess.CompletedProcess) -> tuple[list, list]:
        """Answer the next `gh` calls in order; (paths asked, sleeps taken)."""
        queue, asked, slept = list(replies), [], []

        def fake_gh(*args):
            asked.append(gh_path(args))
            return queue.pop(0)

        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = fake_gh, slept.append
        self.addCleanup(setattr, audit, 'gh', saved[0])
        self.addCleanup(setattr, audit.REST, 'sleep', saved[1])
        return asked, slept

    def test_a_5xx_is_retried_and_a_later_success_is_definitive(self):
        _, slept = self.replies(gh_http(502), gh_ok({'a': 1}))
        self.assertEqual(audit.gh_json('repos/cplieger/x'), {'a': 1})
        self.assertEqual(slept, [2])

    def test_a_5xx_that_outlasts_the_retries_is_an_api_error(self):
        asked, slept = self.replies(*(gh_http(503) for _ in range(4)))
        self.assertIs(audit.gh_json('repos/cplieger/x'), audit.API_ERROR)
        self.assertEqual((len(asked), slept), (4, [2, 4, 8]))

    def test_a_rate_limit_past_the_cap_is_an_api_error_never_absence(self):
        limited = subprocess.CompletedProcess(
            ['gh'],
            1,
            stdout='HTTP/2.0 403 Forbidden\nX-Ratelimit-Remaining: 0\r\n'
            'X-Ratelimit-Reset: 4102444800\r\n\r\n{"message": "API rate limit exceeded"}',
            stderr='',
        )
        _, slept = self.replies(limited, limited, limited)
        self.assertIs(audit.gh_json('repos/cplieger/x'), audit.API_ERROR)
        self.assertIs(audit.gh_json_strict('repos/cplieger/x'), audit.API_ERROR)
        self.assertIsNone(audit.file_text(audit.repo_api('x'), 'go.mod'))
        self.assertEqual(slept, [])

    def test_a_definitive_4xx_is_absence_for_gh_json_and_an_error_for_strict(self):
        self.replies(gh_http(403))
        self.assertIsNone(audit.gh_json('repos/cplieger/x'))
        self.replies(gh_http(403))
        self.assertIs(audit.gh_json_strict('repos/cplieger/x'), audit.API_ERROR)
        self.replies(gh_http(404))
        self.assertIsNone(audit.gh_json_strict('repos/cplieger/x'))

    def test_api_status_reads_the_status(self):
        self.replies(subprocess.CompletedProcess(['gh'], 0, stdout='HTTP/2.0 204 No Content\n\r\n'))
        self.assertEqual(audit.api_status('repos/cplieger/x/vulnerability-alerts'), (True, True))
        self.replies(gh_http(404))
        self.assertEqual(audit.api_status('repos/cplieger/x/vulnerability-alerts'), (False, True))

    def test_file_text_decodes_a_file_and_reads_a_404_as_absent(self):
        body = {'content': base64.encodebytes(b'module github.com/cplieger/x\n').decode()}
        asked, _ = self.replies(gh_ok(body))
        self.assertEqual(
            audit.file_text(audit.repo_api('x'), 'go.mod'), 'module github.com/cplieger/x\n'
        )
        self.assertEqual(asked, ['repos/cplieger/x/contents/go.mod'])
        asked, slept = self.replies(gh_http(404), gh_http(404))
        self.assertEqual(audit.file_text(audit.repo_api('x'), 'go.mod'), '')
        self.assertEqual((len(asked), slept), (2, [audit.CONTENTS_404_RECHECK_SECONDS]))

    def test_a_contents_404_that_a_second_read_contradicts_is_not_absence(self):
        body = {'content': base64.encodebytes(b'{}').decode()}
        self.replies(gh_http(404), gh_ok(body))
        self.assertEqual(audit.file_text(audit.repo_api('x'), 'renovate.json'), '{}')
        self.replies(gh_http(404), gh_http(502), gh_http(502), gh_http(502), gh_http(502))
        self.assertIsNone(audit.file_text(audit.repo_api('x'), 'renovate.json'))

    def test_a_404_outside_the_contents_api_is_read_once(self):
        asked, slept = self.replies(gh_http(404))
        self.assertIsNone(audit.gh_json_strict('repos/cplieger/x/branches/dev/protection'))
        self.assertEqual((len(asked), slept), (1, []))

    def test_file_text_reads_a_definitive_non_404_as_unknown(self):
        self.replies(gh_http(403))
        self.assertIsNone(audit.file_text(audit.repo_api('x'), 'go.mod'))

    def test_file_text_of_a_directory_is_unknown_not_content(self):
        self.replies(gh_ok([{'name': 'a.go'}]))
        self.assertIsNone(audit.file_text(audit.repo_api('x'), 'cmd'))
        self.replies(gh_ok({'type': 'submodule'}))
        self.assertIsNone(audit.file_text(audit.repo_api('x'), 'vendor'))

    def test_file_text_reads_content_that_does_not_decode_as_empty(self):
        for body in (
            {'content': '!!!!', 'encoding': 'base64'},
            {'content': 'a', 'encoding': 'base64'},
            {'content': '', 'encoding': 'none'},
        ):
            with self.subTest(body=body):
                self.replies(gh_ok(body))
                self.assertEqual(audit.file_text(audit.repo_api('x'), 'go.mod'), '')


class Discovery(unittest.TestCase):
    """main()'s REST repo listing."""

    REPOS: ClassVar[list] = [
        owner_fixture.repo_row(
            'cplieger',
            'httpx',
            id=repo_id('httpx'),
            created_at='2026-01-01T00:00:00Z',
            has_issues=True,
        ),
        owner_fixture.repo_row('cplieger', 'old', id=repo_id('old'), archived=True),
        owner_fixture.repo_row('cplieger', 'loki', id=repo_id('loki'), fork=True),
        CI_ROW,
    ]

    def run_main(
        self, fake_gh, *argv: str, collect=None, checkout=CI_ID
    ) -> tuple[int, list, list, str]:
        """(exit code, paths asked, metas collect() received, stderr) of main()
        when `collect` grades each meta, by default as unreadable, so main()
        reads nothing past the listing and exits 2 on those errors."""
        asked, metas = [], []

        def recorded(*args):
            asked.append(gh_path(args))
            return fake_gh(*args)

        def fake_collect(meta):
            metas.append(meta)
            if collect is not None:
                return collect(meta)
            return {
                'name': meta['name'],
                'infra': False,
                'errors': ['repo settings unreadable (API)'],
                'fatal': True,
                'visibility': 'unresolved',
                'admin_visible': False,
            }

        saved = (audit.gh, audit.collect)
        audit.gh, audit.collect = recorded, fake_collect
        try:
            report = audit_run(*argv, checkout=checkout)
        finally:
            audit.gh, audit.collect = saved
        self.public = text(report.public)
        return report.code, asked, metas, text(report.private)

    def test_the_listing_is_rest_and_drops_archived_repos_and_forks(self):
        code, asked, metas, _ = self.run_main(listing_gh(self.REPOS, other=settings_gh()))
        self.assertEqual(code, 2)
        self.assertEqual(
            asked,
            [
                'users/cplieger',
                'user/repos?affiliation=owner&per_page=100&page=1',
                'repos/cplieger/ci',
            ],
            'after the workers, one proof read of ci',
        )
        self.assertEqual(
            metas,
            [
                {
                    'name': 'httpx',
                    'id': repo_id('httpx'),
                    'archived': False,
                    'fork': False,
                    'private': False,
                    'visibility': 'public',
                    'default_branch': 'main',
                    'created_at': '2026-01-01T00:00:00Z',
                    'has_issues': True,
                }
            ],
            'the meta carries the listing fields and nothing else',
        )

    def test_a_failed_listing_exits_2(self):
        code, asked, metas, _ = self.run_main(lambda *_args: gh_http(401))
        self.assertEqual((code, len(asked), metas), (2, 1, []))

    def test_a_listing_row_naming_no_owner_fails_the_audit_before_any_repo(self):
        row = {k: v for k, v in self.REPOS[0].items() if k != 'owner'}
        code, asked, metas, private = self.run_main(listing_gh([row]))
        self.assertEqual((code, len(asked), metas), (2, 2, []))
        self.assertEqual(self.public, 'repo listing failed: OwnerError\n')
        self.assertIn('repo listing failed: a repository row names no owner login', private)

    def test_a_malformed_private_row_reaches_the_private_report_alone(self):
        canary = {**self.REPOS[0], 'name': 'canary-secret', 'private': True}
        canary['visibility'] = 'private'
        for label, row in (
            ('no owner', {k: v for k, v in canary.items() if k != 'owner'}),
            ('another owner', {**canary, 'full_name': 'escarcelle/canary-secret'}),
            ('another name', {**canary, 'full_name': 'cplieger/canary-secret', 'name': 'x'}),
        ):
            with self.subTest(label):
                code, _, metas, private = self.run_main(listing_gh([self.REPOS[0], row]))
                self.assertEqual((code, metas), (2, []))
                self.assertEqual(self.public, 'repo listing failed: OwnerError\n')
                self.assertIn('row 2', private)
                self.assertIn('canary-secret', private)

    def test_a_name_the_owner_does_not_have_is_refused_naming_the_owner(self):
        code, _, metas, private = self.run_main(listing_gh(self.REPOS), '--repo', 'theirs')
        self.assertEqual((code, metas), (2, []))
        self.assertIn('is not an audited repository of cplieger', self.public)
        self.assertNotIn('theirs', self.public, 'a --repo name is never echoed')
        self.assertIn('unknown --repo: theirs', private)

    def test_two_owners_each_audit_only_their_own_repository(self):
        """collect() runs for real over a `gh` that answers both owners' rows in
        every listing: only the own owner's repository is read, at the endpoint
        its account type names."""
        cis = [
            owner_fixture.repo_row(login, 'ci', id=repo_id(f'{login}/ci'), archived=True)
            for login in owner_fixture.ACCOUNT_TYPES
        ]
        for login in owner_fixture.ACCOUNT_TYPES:
            listing = owner_fixture.LISTING_PATHS[login]
            mine = f'repos/{owner_fixture.OWN_REPO[login]}'
            own_ci = (f'repos/{login}/ci', f'repositories/{repo_id(f"{login}/ci")}/')
            with (
                self.subTest(login),
                unittest.mock.patch.object(audit, 'OWNER', login),
                unittest.mock.patch.object(audit.REST, 'sleep', lambda _seconds: None),
                redirect_stdout(io.StringIO()),
            ):
                code, asked, metas, _ = self.run_main(
                    listing_gh([*owner_fixture.TWO_OWNER_LISTING, *cis], login),
                    collect=audit.collect,
                    checkout=repo_id(f'{login}/ci'),
                )
            self.assertEqual(code, 2, 'every read 404s, so no repo is readable')
            page = f'{listing}{"&" if "?" in listing else "?"}per_page=100&page=1'
            self.assertEqual(asked[:2], [f'users/{login}', page])
            self.assertEqual([m['name'] for m in metas], [mine.rsplit('/', 1)[1]])
            self.assertIn(mine, asked[2:])
            self.assertEqual(asked[-1], own_ci[0], 'its own ci is proven last')
            self.assertEqual(
                [
                    p
                    for p in asked[2:]
                    if p not in (mine, own_ci[0]) and not p.startswith((f'{mine}/', own_ci[1]))
                ],
                [],
            )

    def test_a_third_owner_is_refused_before_any_call(self):
        with unittest.mock.patch.object(audit, 'OWNER', 'evil'):
            code, asked, metas, private = self.run_main(listing_gh(self.REPOS))
        self.assertEqual((code, asked, metas), (2, [], []))
        self.assertIn("'evil'", private)


RUN_ENV: dict = {
    'GITHUB_SERVER_URL': 'https://github.com',
    'GITHUB_REPOSITORY': 'cplieger/ci',
    'GITHUB_REPOSITORY_ID': str(CI_ID),
    'GITHUB_RUN_ID': '7',
    'GITHUB_RUN_ATTEMPT': '1',
}
RUN_LINK = 'https://github.com/cplieger/ci/actions/runs/7'
TITLE = 'Repository audit findings'
STALE = 'go.mod: requires github.com/cplieger/dep v1.2.0, latest is v2'


def audit_run(*argv: str, output: Path | None = None, checkout: int = CI_ID) -> audit.Report:
    """The Report main() publishes for `argv`, without main()'s descriptor
    boundary; the step output it hands on goes to `output`, else nowhere, and
    under Actions the run checked out the repository with id `checkout`."""
    env = {'GITHUB_REPOSITORY_ID': str(checkout)}
    if output:
        env['GITHUB_OUTPUT'] = str(output)
    with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch.dict(audit.RUN):
        if output is None:
            os.environ.pop('GITHUB_OUTPUT', None)
        try:
            return audit.run(audit.parse_args(list(argv)))
        except audit.UsageError as stop:
            return audit.Report([stop.text], code=stop.code)


def text(lines: list) -> str:
    return '\n'.join(lines) + '\n'


def settings_gh(other=None, visibility='public', ids=repo_id):
    """A `gh` that answers each repo's settings read with `visibility` and the
    id `ids` gives its name, and every other read with `other` (a 404 when it
    is None)."""

    def fake_gh(*args):
        path = gh_path(args)
        name = path.removeprefix('repos/cplieger/')
        if name != path and '/' not in name:
            private = visibility != 'public'
            return gh_ok({'visibility': visibility, 'private': private, 'id': ids(name)})
        return gh_http(404) if other is None else other(*args)

    return fake_gh


def row(name: str, hard=(), warnings=(), **over) -> dict:
    return {
        'name': name,
        'repo_id': repo_id(name),
        'visibility': 'public',
        'has_issues': True,
        'in_grace': False,
        'errors': False,
        'hard': list(hard),
        'warnings': list(warnings),
        'targets': [],
        **over,
    }


def findings_file(path: Path, *rows, scoped=False, visibility='all', run=None, ci_id=CI_ID):
    """Write a findings file of `rows` at `path`, as a full grading run of this
    run writes one unless the keywords say otherwise; `ci_id` None leaves it out."""
    data = {
        'scoped': scoped,
        'visibility': visibility,
        'run': audit.run_identity() if run is None else run,
        'repos': list(rows),
        'not_public': {'repos': 0, 'hard': 0, 'warnings': 0, 'errors': 0},
    }
    if ci_id is not None:
        data['ci_id'] = ci_id
    path.write_text(json.dumps(data))
    return str(path)


class IssueFiling(unittest.TestCase):
    """--file-issues: one rolling `repo-audit` issue per graded repo, each read
    and write addressed by repository id, and each public outcome of a row
    after a read of every repository whose data it carries."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        env = unittest.mock.patch.dict(os.environ, RUN_ENV)
        env.start()
        self.addCleanup(env.stop)
        self.github = self.fresh()

    def fresh(self) -> https_fake.FakeGitHub:
        """A new fake GitHub holding ci, behind the filer's transport."""
        self.github = https_fake.FakeGitHub()
        self.github.add(CI_ID, 'ci')
        transport = unittest.mock.patch.object(
            audit, 'ID_REST', https_fake.client(self, self.github)
        )
        transport.start()
        self.addCleanup(transport.stop)
        return self.github

    def findings(self, *rows, **kw) -> str:
        """The findings file of `rows`, each row's repository added to the fake
        as public unless it is there already."""
        for r in rows:
            if isinstance(r, dict) and r.get('repo_id') not in self.github.repos:
                with contextlib.suppress(TypeError, KeyError):
                    self.github.add(r['repo_id'], r['name'])
        return findings_file(Path(self.tmp.name) / 'findings.json', *rows, **kw)

    def file(self, path: str, *, dry_run=False, sha=None) -> tuple[int, str, str]:
        """(exit code, the published text, what the tracker wrote to the operator
        sink), handed the digest of the file's bytes unless `sha` is given."""
        sink = io.StringIO()
        with redirect_stdout(sink), redirect_stderr(sink):
            report = audit.file_issues(path, digest(path) if sha is None else sha, dry_run)
        self.private = report.private
        return report.code, text(report.public), sink.getvalue()

    def rid(self, name: str) -> int:
        return repo_id(name)

    def tracker_calls(self, name: str) -> list[tuple[str, str]]:
        """Every request below the repository's own read: its issues and labels."""
        prefix = f'repositories/{repo_id(name)}/'
        return [(s.method, s.path) for s in self.github.sent if s.path.startswith(prefix)]

    def writes(self) -> list[tuple[str, str]]:
        return [(s.method, s.path) for s in self.github.sent if s.method != 'GET']

    def open_issues(self, name: str) -> list[dict]:
        return [i for i in self.github.issues.get(repo_id(name), []) if i['state'] == 'open']

    def test_findings_open_one_labelled_issue_with_each_line_as_printed(self):
        path = self.findings(
            row('httpx', hard=['no branch protection on default branch'], warnings=['0 topics'])
        )
        code, _, err = self.file(path)
        self.assertEqual(code, 0, err)
        [issue] = self.open_issues('httpx')
        self.assertEqual(issue['title'], TITLE)
        self.assertEqual({n['name'] for n in issue['labels']}, {'repo-audit', 'auto-generated'})
        body = issue['body']
        self.assertIn('## HARD findings\n\n```text\n[HARD] no branch protection', body)
        self.assertIn('## Warnings\n\n```text\n[warn] 0 topics\n```', body)
        self.assertTrue(body.endswith(f'Run: {RUN_LINK}\n'), body)
        self.assertIn(
            {
                'name': 'repo-audit',
                'color': 'd93f0b',
                'description': 'Repository governance audit findings',
            },
            self.github.labels[repo_id('httpx')],
        )
        self.assertEqual(
            [s.path for s in self.github.sent if not s.path.startswith('repositories/')], []
        )

    def test_a_second_run_updates_the_same_issue_in_place(self):
        self.file(self.findings(row('httpx', warnings=['0 topics'])))
        code, _, _ = self.file(self.findings(row('httpx', warnings=['1 topics'])))
        self.assertEqual(code, 0)
        [issue] = self.github.issues[repo_id('httpx')]
        self.assertIn('[warn] 1 topics', issue['body'])
        self.assertNotIn('[warn] 0 topics', issue['body'])
        self.assertNotIn('## HARD findings', issue['body'])

    def test_a_repo_made_private_since_grading_is_neither_named_nor_written(self):
        self.github.add(repo_id('hidden'), 'hidden', visibility='private', private=True)
        self.github.open_issue(repo_id('hidden'), TITLE)
        path = self.findings(
            row('hidden', hard=['x']), row('young', in_grace=True), row('open', hard=['y'])
        )
        for dry_run in (True, False):
            with self.subTest(dry_run=dry_run):
                code, out, sink = self.file(path, dry_run=dry_run)
                self.assertEqual(code, 0)
                self.assertNotIn('hidden', out + sink)
                self.assertIn('young: skipped, created less than 24h ago', out)
                self.assertIn('1 withheld (no longer the same public repository)', out)
        self.assertEqual(self.tracker_calls('hidden'), [])
        self.assertEqual(self.tracker_calls('young'), [])
        self.assertEqual({p.split('/')[1] for _, p in self.writes()}, {str(repo_id('open'))})
        self.assertEqual(self.github.issues[repo_id('hidden')][0]['body'], 'b')

    def test_a_failed_read_of_the_row_s_repository_is_unread_and_fails_the_step(self):
        path = self.findings(row('httpx', hard=['x']))
        self.github.refuse[('GET', f'repositories/{repo_id("httpx")}')] = 500
        code, out, _ = self.file(path)
        self.assertEqual(code, 1)
        self.assertEqual(self.tracker_calls('httpx'), [])
        self.assertNotIn('httpx', out)
        self.assertIn(' · 0 withheld (no longer the same public repository) · 1 unread (', out)

    def test_a_read_by_id_with_no_usable_answer_is_unread_and_fails_the_step(self):
        good = {
            'id': repo_id('httpx'),
            'name': 'httpx',
            'owner': {'login': 'cplieger'},
            'visibility': 'public',
            'private': False,
            'has_issues': True,
        }
        self.github.repos[repo_id('httpx')] = dict(good)
        code, _, _ = self.file(self.findings(row('httpx', hard=['x'])))
        self.assertEqual((code, len(self.open_issues('httpx'))), (0, 1), 'the control files')
        for drop, change in (
            ('visibility', {}),
            ('has_issues', {}),
            (None, {'has_issues': 'yes'}),
            ('id', {}),
            ('name', {}),
            ('owner', {}),
            (None, {'id': str(repo_id('httpx'))}),
            (None, {'private': None}),
            (None, {'id': 0}),
            (None, {'id': -repo_id('httpx')}),
            (None, {'id': True}),
            (None, {'owner': 'cplieger'}),
            (None, {'owner': {}}),
            (None, {'name': 7}),
            (None, {'name': '..'}),
        ):
            with self.subTest(drop=drop, change=change):
                self.fresh()
                path = self.findings(row('httpx', hard=['x']))
                answer = {k: v for k, v in good.items() if k != drop} | change
                self.github.repos[repo_id('httpx')] = answer
                code, out, _ = self.file(path)
                self.assertEqual(code, 1)
                self.assertEqual(self.tracker_calls('httpx'), [])
                self.assertNotIn('httpx', out)
                self.assertIn(
                    ' · 0 withheld (no longer the same public repository) · 1 unread (', out
                )

    def test_a_replay_file_with_missing_or_invalid_not_public_totals_is_refused(self):
        path = Path(self.findings(row('open', hard=['x'])))
        good = json.loads(path.read_text())
        for totals in (
            None,
            {},
            {'repos': -1, 'hard': 0, 'warnings': 0, 'errors': 0},
            {'repos': '1', 'hard': 0, 'warnings': 0, 'errors': 0},
            {'repos': True, 'hard': 0, 'warnings': 0, 'errors': 0},
            {'repos': 0, 'hard': 0, 'warnings': 0, 'errors': 0, 'names': 0},
        ):
            with self.subTest(totals=totals):
                data = dict(good)
                if totals is None:
                    del data['not_public']
                else:
                    data['not_public'] = totals
                path.write_text(json.dumps(data))
                code, out, _ = self.file(str(path))
                self.assertEqual(code, 2)
                self.assertIn('error: findings file has missing or invalid not_public totals', out)
        self.assertEqual(self.github.sent, [])

    def test_a_findings_file_without_a_ci_id_is_refused_before_any_call(self):
        for ci_id in (None, 0, -CI_ID, True, str(CI_ID), float(CI_ID)):
            with self.subTest(ci_id=ci_id):
                code, out, _ = self.file(self.findings(row('httpx', hard=['x']), ci_id=ci_id))
                self.assertEqual((code, out), (2, 'error: findings file has no ci repository id\n'))
        self.assertEqual(self.github.sent, [])

    def test_another_repository_answering_the_row_s_id_is_withheld(self):
        for label, change in (
            ('renamed', {'name': 'httpx-next'}),
            ('transferred', {'owner': {'login': 'someone'}}),
            ('another id', {'id': repo_id('httpx') + 1}),
        ):
            with self.subTest(label):
                self.fresh()
                path = self.findings(row('httpx', hard=['x']))
                self.github.repos[repo_id('httpx')].update(change)
                code, out, _ = self.file(path)
                self.assertEqual(code, 0)
                self.assertEqual(self.tracker_calls('httpx'), [])
                self.assertNotIn('httpx', out)
                self.assertIn('1 withheld', out)

    def test_a_row_is_named_by_the_spelling_its_read_gives(self):
        path = self.findings(row('httpx', in_grace=True), row('slogx', hard=['x']))
        self.github.repos[repo_id('httpx')]['name'] = 'HTTPX'
        self.github.refuse[('POST', f'repositories/{repo_id("slogx")}/issues')] = 422
        self.github.repos[repo_id('slogx')]['name'] = 'SlogX'
        code, out, _ = self.file(path)
        self.assertEqual(code, 1)
        self.assertIn('- HTTPX: skipped, created less than 24h ago\n', out)
        self.assertIn('- SlogX: filing failed (HTTP 422 on POST repositories/{id}/issues)\n', out)
        self.assertNotIn('httpx', out)

    def test_the_run_link_names_the_run_of_the_proven_ci_by_its_current_name(self):
        for label, env, ci_name, link in (
            ('this run', {}, 'ci', RUN_LINK),
            ('another checkout', {'GITHUB_REPOSITORY_ID': str(CI_ID + 1)}, 'ci', 'a local run'),
            ('no run id', {'GITHUB_RUN_ID': ''}, 'ci', 'a local run'),
            ('ci renamed', {}, 'ci-next', 'https://github.com/cplieger/ci-next/actions/runs/7'),
        ):
            with self.subTest(label), unittest.mock.patch.dict(os.environ, env):
                self.fresh()
                self.github.repos[CI_ID]['name'] = ci_name
                self.file(self.findings(row('httpx', hard=['x'])))
                [issue] = self.open_issues('httpx')
                self.assertTrue(issue['body'].endswith(f'Run: {link}\n'), issue['body'])
                intro = f'Findings of the governance audit in cplieger/{ci_name}.'
                self.assertTrue(issue['body'].startswith(intro), issue['body'])

    def test_a_run_link_needs_github_s_server_and_a_numeric_run_id(self):
        for env in (
            {'GITHUB_SERVER_URL': 'https://github.example'},
            {'GITHUB_RUN_ID': '7/../8'},
            {'GITHUB_RUN_ID': '\u0667'},
        ):
            with self.subTest(env), unittest.mock.patch.dict(os.environ, env):
                self.assertEqual(audit.run_url(CI_ID, 'ci'), 'a local run')
        self.assertEqual(audit.run_url(CI_ID, 'ci'), RUN_LINK)

    def test_ci_renamed_before_a_write_stops_it_unsent(self):
        self.file(self.findings(row('first', hard=['x'])))
        [issue] = self.open_issues('first')
        self.assertTrue(
            issue['body'].startswith('Findings of the governance audit in cplieger/ci.')
        )

        def rename(sent):
            if sent.method == 'GET' and '/issues' in sent.path:
                self.github.repos[CI_ID]['name'] = 'ci-next'

        self.github.before = rename
        before = len(self.writes())
        code, out, _ = self.file(self.findings(row('httpx', hard=['x'])))
        self.assertEqual(code, 1)
        self.assertEqual(self.writes()[before:], [])
        self.assertIn(' · 1 unread (not proven either way) · 0 failed', out)
        self.assertNotIn('httpx', out)

    def test_a_clean_repo_closes_its_issue_with_a_comment_naming_the_run(self):
        self.file(self.findings(row('httpx', hard=['x'])))
        code, _, _ = self.file(self.findings(row('httpx')))
        self.assertEqual(code, 0)
        self.assertEqual(self.github.issues[repo_id('httpx')][0]['state'], 'closed')
        [comment] = self.github.comments
        self.assertIn(RUN_LINK, comment[2])

    def test_a_clean_repo_without_an_issue_opens_nothing(self):
        code, out, _ = self.file(self.findings(row('httpx')))
        self.assertEqual(code, 0)
        self.assertEqual(self.github.issues.get(repo_id('httpx'), []), [])
        self.assertEqual(self.writes(), [])
        self.assertIn(' · 1 close-when-clean · ', out)

    def test_a_repo_in_grace_is_neither_opened_nor_closed(self):
        path = self.findings(row('new', hard=['x'], in_grace=True), row('old', in_grace=True))
        self.github.open_issue(repo_id('old'), TITLE)
        code, out, _ = self.file(path)
        self.assertEqual(code, 0)
        self.assertEqual(self.tracker_calls('new') + self.tracker_calls('old'), [])
        self.assertEqual(self.github.issues[repo_id('old')][0]['state'], 'open')
        self.assertIn('2 in grace', out)

    def test_a_repo_whose_read_hit_an_api_error_keeps_its_issue_untouched(self):
        for findings in (row('httpx', errors=True), row('httpx', hard=['x'], errors=True)):
            with self.subTest(hard=findings['hard']):
                self.fresh()
                path = self.findings(findings)
                self.github.open_issue(repo_id('httpx'), TITLE)
                code, out, _ = self.file(path)
                self.assertEqual(code, 0)
                self.assertEqual(self.tracker_calls('httpx'), [])
                self.assertEqual(self.github.issues[repo_id('httpx')][0]['body'], 'b')
                self.assertIn('skipped on audit errors', out)

    def test_a_repo_with_issues_disabled_writes_nothing(self):
        path = self.findings(row('httpx', hard=['x'], has_issues=False))
        self.github.repos[repo_id('httpx')]['has_issues'] = False
        code, out, _ = self.file(path)
        self.assertEqual(code, 0)
        self.assertEqual(self.writes(), [])
        self.assertIn('1 with issues disabled', out)

    def test_the_issue_setting_counted_is_the_one_github_gives_when_filing(self):
        for graded, live, files in ((True, False, 0), (False, True, 1)):
            with self.subTest(graded=graded, live=live):
                self.fresh()
                self.github.add(repo_id('httpx'), 'httpx', has_issues=live)
                code, out, _ = self.file(self.findings(row('httpx', hard=['x'], has_issues=graded)))
                self.assertEqual(code, 0)
                self.assertEqual(len(self.open_issues('httpx')), files)
                self.assertIn(f' · {1 - files} with issues disabled · ', out)

    def test_a_scoped_findings_file_is_refused_before_any_call(self):
        for scoped, visibility in ((True, 'all'), (False, 'public'), (None, 'all')):
            with self.subTest(scoped=scoped, visibility=visibility):
                path = self.findings(row('httpx', hard=['x']), scoped=scoped, visibility=visibility)
                code, out, _ = self.file(path)
                self.assertEqual(code, 2)
                self.assertIn('scoped run', out)
        self.assertEqual(self.github.sent, [])

    def test_an_unusable_findings_file_exits_2(self):
        bad = Path(self.tmp.name) / 'bad.json'
        for body in ('{not json', '{"repos": {}}'):
            with self.subTest(body=body):
                bad.write_text(body)
                self.assertEqual(self.file(str(bad))[0], 2)
        self.assertEqual(self.file(str(bad) + '.absent', sha='0' * 64)[0], 2)
        self.assertEqual(self.github.sent, [])

    def test_a_file_that_is_not_the_one_the_grading_run_wrote_is_refused_before_any_call(self):
        path = self.findings(row('httpx', hard=['no branch protection on default branch']))
        sha = digest(path)
        original = Path(path).read_bytes()
        changed = original.replace(b'"hard"', b'"hard" ')
        for label, body, given in (
            ('one byte changed', changed, sha),
            ('bytes that are not JSON, under the old digest', b'{not', sha),
            ('another digest', original, '0' * 64),
        ):
            with self.subTest(label):
                Path(path).write_bytes(body)
                code, out, _ = self.file(path, sha=given)
                self.assertEqual(
                    (code, out),
                    (
                        2,
                        'error: the findings file does not match the digest the grading run handed on\n',
                    ),
                )
        for label, run, env in (
            ('another run', 'another run', {}),
            (
                'an earlier attempt of this run',
                '7.1',
                {'GITHUB_ACTIONS': 'true', 'GITHUB_RUN_ATTEMPT': '2'},
            ),
        ):
            with self.subTest(label), unittest.mock.patch.dict(os.environ, env):
                if env:
                    self.assertEqual(audit.run_identity(), '7.2')
                code, out, _ = self.file(self.findings(row('httpx'), run=run))
                self.assertEqual(
                    (code, out), (2, 'error: the findings file comes from another run\n')
                )
        self.assertEqual(self.github.sent, [])

    def test_a_row_without_its_name_ids_or_lists_refuses_the_file_before_any_call(self):
        clean = row('httpx')
        broken_rows = [
            *({k: v for k, v in clean.items() if k != drop} for drop in clean),
            {**clean, 'name': 'httpx?x=1'},
            {**clean, 'hard': [1]},
            {**clean, 'in_grace': 0},
            {**clean, 'repo_id': True},
            {**clean, 'repo_id': 0},
            {**clean, 'repo_id': -1},
            {**clean, 'name': '..'},
            {**clean, 'name': 'a' * 101},
            {**clean, 'targets': None},
            {**clean, 'targets': [0]},
            {**clean, 'targets': [-1]},
            {**clean, 'targets': [True]},
            {**clean, 'targets': ['1']},
            {**clean, 'targets': [2, 1]},
            {**clean, 'targets': [1, 1]},
        ]
        for broken in broken_rows:
            with self.subTest(broken=broken):
                code, out, _ = self.file(self.findings(broken, row('other')))
                self.assertEqual(code, 2)
                self.assertIn(
                    'a row that is not a public repository with its name, id and lists', out
                )
        self.assertEqual(self.github.sent, [])

    def test_a_row_that_is_not_public_refuses_the_file_before_any_call(self):
        for visibility in ('private', 'unresolved', None):
            with self.subTest(visibility=visibility):
                path = self.findings(row('open', hard=['x']), row('secret', visibility=visibility))
                code, out, _ = self.file(path)
                self.assertEqual(code, 2)
                self.assertNotIn('secret', out)
        self.assertEqual(self.github.sent, [])

    def test_a_failed_write_after_one_that_succeeded_does_not_stop_the_others(self):
        path = self.findings(row('b', hard=['x']), row('a', hard=['y']), row('c', hard=['z']))
        self.github.refuse[('POST', f'repositories/{repo_id("a")}/labels')] = 502
        code, out, _ = self.file(path)
        self.assertEqual(code, 1)
        self.assertEqual((len(self.open_issues('b')), len(self.open_issues('c'))), (1, 1))
        self.assertIn('- a: filing failed (HTTP 502 on POST repositories/{id}/labels)\n', out)
        self.assertNotIn('refused', out, "GitHub's message goes to the sink")
        self.assertIn(' · 1 failed · 0 not reached\n', out)
        self.assertNotIn('filing stopped', out)

    def test_a_failed_first_write_stops_the_filing_with_its_route_status_and_run(self):
        path = self.findings(row('quiet'), row('a', hard=['x']), row('b', hard=['y']))
        self.github.refuse[('POST', f'repositories/{repo_id("a")}/labels')] = 404
        code, out, _ = self.file(path)
        self.assertEqual(code, 1)
        self.assertIn('- a: filing failed (HTTP 404 on POST repositories/{id}/labels)\n', out)
        self.assertIn(
            f'filing stopped: the first write of {RUN_LINK} failed '
            '(HTTP 404 on POST repositories/{id}/labels), so nothing else is filed\n',
            out,
        )
        self.assertIn(' · 1 failed · 1 not reached\n', out)
        self.assertEqual([s for s in self.github.sent if str(repo_id('b')) in s.path], [])
        self.assertEqual(self.github.issues.get(repo_id('a'), []), [])

    def test_a_first_write_whose_row_is_then_withheld_still_stops_the_filing(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        at = f'repositories/{repo_id("a")}/labels'
        self.github.refuse[('POST', at)] = 404

        def hide_dep(sent):
            if (sent.method, sent.path) == ('POST', at):
                self.github.hide(dep)

        self.github.before = hide_dep
        code, out, _ = self.file(
            self.findings(row('a', hard=['x'], targets=[dep]), row('b', hard=['y']))
        )
        self.assertEqual(code, 1)
        self.assertIn(
            f'filing stopped: the first write of {RUN_LINK} failed '
            '(HTTP 404 on POST repositories/{id}/labels), so nothing else is filed\n',
            out,
        )
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)
        self.assertIn(' · 0 failed · 1 not reached\n', out)
        self.assertNotIn('- a:', out)
        self.assertEqual([s for s in self.github.sent if str(repo_id('b')) in s.path], [])
        private = '\n'.join(self.private)
        self.assertIn(
            "withheld; writes ['POST repositories/{id}/labels 404']; "
            'HTTP 404 on POST repositories/{id}/labels',
            private,
        )
        self.assertNotIn('): failed;', private)

    def test_a_first_write_lost_to_a_proof_before_its_retry_still_stops_the_filing(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        issue = self.github.open_issue(repo_id('a'), TITLE)
        self.github.refuse[('PATCH', f'repositories/{repo_id("a")}/issues/{issue["number"]}')] = 502
        hide = unittest.mock.patch.object(
            audit,
            'ID_REST',
            https_fake.client(self, self.github, sleep=lambda _s: self.github.hide(dep)),
        )
        with hide:
            code, out, _ = self.file(
                self.findings(row('a', hard=['x'], targets=[dep]), row('b', hard=['y']))
            )
        self.assertEqual(code, 1)
        self.assertIn(
            f'filing stopped: the first write of {RUN_LINK} failed '
            '(HTTP 502 on PATCH repositories/{id}/issues/{number}), so nothing else is filed\n',
            out,
        )
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)
        self.assertEqual([s for s in self.github.sent if str(repo_id('b')) in s.path], [])

    def test_a_write_answered_in_a_shape_it_cannot_read_is_named_and_stops_nothing(self):
        route = self.github.route
        created = ('POST', f'repositories/{repo_id("a")}/issues')

        def spoil(sent):
            reply = route(sent)
            if (sent.method, sent.path) == created:
                reply = reply._replace(body={**reply.body, 'number': None})
            return reply

        self.github.route = spoil
        _, out, _ = self.file(self.findings(row('a', hard=['x']), row('b', hard=['y'])))
        self.assertIn(
            'a: filing failed (HTTP 201 on POST repositories/{id}/issues, '
            'an answer it could not read)',
            out,
        )
        self.assertNotIn('filing stopped', out)
        self.assertEqual(len(self.open_issues('b')), 1)

    def test_an_unexpected_error_while_a_label_refusal_is_read_names_no_write(self):
        self.github.labels[repo_id('a')] = [{'name': audit.ISSUE_LABEL}]
        broken = unittest.mock.patch.object(
            audit.tracker_issue, 'label_exists', side_effect=RecursionError('deep')
        )
        path = self.findings(row('a', hard=['x']), row('b', hard=['y']))
        with broken:
            _, out, _ = self.file(path)
        self.assertIn('a: filing failed (a failure outside its writes)', out)
        self.assertNotIn('filing stopped', out)
        self.assertIn(' · 0 not reached\n', out)

    def test_a_local_tracker_error_under_an_earlier_refusal_names_no_write(self):
        self.github.labels[repo_id('a')] = [{'name': audit.ISSUE_LABEL}]
        target = audit.tracker_issue.Target('b', 'b', None)
        local = audit.tracker_issue.malformed(target, 'a local refusal')
        path = self.findings(row('a', hard=['x']), row('b', hard=['y']))
        with unittest.mock.patch.object(audit.tracker_issue, 'label_exists', side_effect=local):
            _, out, _ = self.file(path)
        self.assertIn('a: filing failed (a failure outside its writes)', out)
        self.assertNotIn('HTTP 422', out)

    def test_an_answer_hook_that_fails_keeps_the_status_it_heard(self):
        def after(_client, method, path, _attempt, status):
            raise audit.ghrest.HookError(f'after_attempt failed on {method} {path}', status)

        path = self.findings(row('a', hard=['x']))
        with (
            unittest.mock.patch.object(audit.ghrest.Client, '_after', after),
            redirect_stderr(io.StringIO()),
        ):
            _, out, _ = self.file(path)
        self.assertIn(
            'a: filing failed (HTTP 201 on POST repositories/{id}/labels, '
            'then the filing step itself failed)',
            out,
        )

    def test_an_answer_hook_that_fails_on_no_answer_says_both_and_stops(self):
        answer, lost = self.github.answer, []

        def lose(sent):
            if sent.method == 'POST' and not lost:
                lost.append(sent)
                return https_fake.Late(ConnectionResetError())
            return answer(sent)

        def after(_client, method, path, _attempt, status):
            raise audit.ghrest.HookError(f'after_attempt failed on {method} {path}', status)

        self.github.answer = lose
        path = self.findings(row('a', hard=['x']), row('b', hard=['y']))
        with (
            unittest.mock.patch.object(audit.ghrest.Client, '_after', after),
            redirect_stderr(io.StringIO()),
        ):
            _, out, _ = self.file(path)
        self.assertIn(
            'no answer on POST repositories/{id}/labels, then the filing step itself failed', out
        )
        self.assertIn('filing stopped', out)
        self.assertEqual(self.open_issues('b'), [])

    def test_a_local_failure_after_a_resolved_label_is_no_write_of_its_own(self):
        self.github.labels[repo_id('a')] = [{'name': audit.ISSUE_LABEL}]
        real = Path.read_text

        def read_text(p, *args, **kw):
            if p.name == 'text.md':
                raise OSError('the body file is gone')
            return real(p, *args, **kw)

        path = self.findings(row('a', hard=['x']), row('b', hard=['y']))
        with unittest.mock.patch.object(Path, 'read_text', read_text):
            _, out, _ = self.file(path)
        self.assertIn('a: filing failed (a failure outside its writes)', out)
        self.assertNotIn('filing stopped', out)
        self.assertIn(' · 2 failed · 0 not reached\n', out)
        (line,) = [p for p in self.private if p.startswith('a (id ')]
        self.assertIn("'POST repositories/{id}/labels 422'", line)
        self.assertTrue(line.endswith('; a failure outside its writes'), line)

    def test_a_tracker_read_that_fails_as_a_source_is_lost_is_withheld(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        listing = ('GET', f'repositories/{repo_id("quiet")}/issues')
        self.github.refuse[listing] = 403

        def hide_dep(sent):
            if (sent.method, sent.path.partition('?')[0]) == listing:
                self.github.hide(dep)

        self.github.before = hide_dep
        code, out, _ = self.file(self.findings(row('quiet', targets=[dep])))
        self.assertEqual(code, 0)
        self.assertIn(' · 1 withheld (no longer the same public repository) · 0 unread', out)

    def test_a_resolved_label_refusal_then_a_refused_proof_does_not_stop_the_filing(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        self.github.labels[repo_id('a')] = [{'name': 'repo-audit'}]
        create = ('POST', f'repositories/{repo_id("a")}/labels')

        def hide_dep(sent):
            if (sent.method, sent.path) == create and sent.body['name'] == 'repo-audit':
                self.github.hide(dep)

        self.github.before = hide_dep
        _, out, _ = self.file(
            self.findings(row('a', hard=['x'], targets=[dep]), row('b', hard=['y']))
        )
        self.assertNotIn('filing stopped', out)
        self.assertEqual(len(self.open_issues('b')), 1)
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)

    def test_an_answered_write_before_a_failed_one_means_the_write_path_works(self):
        issue = self.github.open_issue(repo_id('a'), TITLE)
        self.github.refuse[('PATCH', f'repositories/{repo_id("a")}/issues/{issue["number"]}')] = 422
        self.github.refuse[('POST', f'repositories/{repo_id("b")}/labels')] = 404
        code, out, _ = self.file(
            self.findings(row('a'), row('b', hard=['y']), row('c', hard=['z']))
        )
        self.assertEqual(code, 1)
        self.assertEqual(len(self.github.comments), 1)
        self.assertIn(
            '- a: filing failed (HTTP 422 on PATCH repositories/{id}/issues/{number})\n', out
        )
        self.assertIn('- b: filing failed (HTTP 404 on POST repositories/{id}/labels)\n', out)
        self.assertNotIn('filing stopped', out)
        self.assertEqual(len(self.open_issues('c')), 1)

    def test_a_first_write_that_fails_on_every_attempt_stops_the_filing(self):
        path = self.findings(row('a', hard=['x']), row('b', hard=['y']))
        issue = self.github.open_issue(repo_id('a'), TITLE)
        self.github.refuse[('PATCH', f'repositories/{repo_id("a")}/issues/{issue["number"]}')] = 502
        code, out, _ = self.file(path)
        self.assertEqual(code, 1)
        self.assertIn(
            '- a: filing failed (HTTP 502 on PATCH repositories/{id}/issues/{number})\n', out
        )
        self.assertIn('filing stopped: the first write of ', out)
        self.assertEqual([s for s in self.github.sent if str(repo_id('b')) in s.path], [])

    def test_a_failed_write_whose_source_is_gone_by_then_is_only_withheld(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        path = self.findings(row('a', hard=['x'], targets=[dep]), row('b', hard=['y']))
        self.github.refuse[('POST', f'repositories/{repo_id("a")}/issues')] = 502

        def hide_dep(sent):
            if sent.method == 'POST' and sent.path.endswith('/issues'):
                self.github.hide(dep)

        self.github.before = hide_dep
        code, out, _ = self.file(path)
        self.assertEqual(code, 0)
        self.assertNotIn('- a:', out)
        self.assertNotIn('filing stopped', out)
        self.assertIn(' · 1 withheld (no longer the same public repository) · ', out)
        self.assertEqual(len(self.open_issues('b')), 1)

    def test_a_dry_run_reads_each_row_s_sources_by_id_and_nothing_else(self):
        for name in 'ceg':
            self.github.add(repo_id(name), name, has_issues=False)
        path = self.findings(
            row('a', hard=['x']),
            row('b'),
            row('c', hard=['z']),
            row('d', has_issues=False, hard=['w']),
            row('e', hard=['v']),
            row('g', in_grace=True),
        )
        code, out, _ = self.file(path, dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(
            {(s.method, s.path) for s in self.github.sent},
            {('GET', f'repositories/{i}') for i in (CI_ID, *map(repo_id, 'abcdeg'))},
        )
        self.assertIn('- a: would upsert (1 HARD, 0 warnings)\n', out)
        self.assertIn('b: would close-when-clean', out)
        self.assertIn('- c: would upsert (1 HARD, 0 warnings) (issues disabled', out)
        self.assertIn('- d: would upsert (1 HARD, 0 warnings)\n', out)
        self.assertIn('dry run: 4 upsert · 1 close-when-clean · 1 in grace', out)
        self.assertIn(' · 2 with issues disabled · ', out)

    def test_a_dependency_made_private_after_grading_withholds_every_row_it_reaches(self):
        dep = repo_id('dep')
        for dry_run in (False, True):
            with self.subTest(dry_run=dry_run):
                self.fresh()
                self.github.add(dep, 'dep', visibility='private', private=True)
                path = self.findings(
                    row('warned', warnings=[STALE], targets=[dep]),
                    row('quiet', targets=[dep]),
                    row('other', hard=['x']),
                )
                self.github.open_issue(repo_id('quiet'), TITLE)
                code, out, _ = self.file(path, dry_run=dry_run)
                self.assertEqual(code, 0)
                self.assertIn('2 withheld (no longer the same public repository)', out)
                self.assertNotIn('warned', out)
                self.assertNotIn('quiet', out)
                self.assertEqual(self.tracker_calls('warned') + self.tracker_calls('quiet'), [])
                self.assertEqual(self.open_issues('quiet')[0]['body'], 'b')
                self.assertEqual(len(self.open_issues('other')), 0 if dry_run else 1)

    def test_ci_made_private_withholds_every_row(self):
        path = self.findings(row('a', hard=['x']), row('b'))
        self.github.open_issue(repo_id('b'), TITLE)
        self.github.hide(CI_ID)
        code, out, _ = self.file(path)
        self.assertEqual(code, 0)
        self.assertIn('2 withheld (no longer the same public repository)', out)
        self.assertEqual(self.tracker_calls('a') + self.tracker_calls('b'), [])

    def test_a_source_lost_while_the_tracker_reads_is_not_counted(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')

        def hide_dep(sent):
            if sent.method == 'GET' and sent.path.startswith(f'repositories/{repo_id("quiet")}/'):
                self.github.hide(dep)

        self.github.before = hide_dep
        code, out, _ = self.file(self.findings(row('quiet', targets=[dep])))
        self.assertEqual(code, 0)
        self.assertIn('0 upsert · 0 close-when-clean', out)
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)
        self.assertEqual(self.writes(), [])

    def test_a_source_lost_as_a_write_is_answered_is_not_counted(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        create = ('POST', f'repositories/{repo_id("warned")}/issues')

        def hide_dep(sent):
            if (sent.method, sent.path) == create:
                self.github.hide(dep)

        self.github.before = hide_dep
        code, out, _ = self.file(self.findings(row('warned', warnings=[STALE], targets=[dep])))
        self.assertEqual(code, 0)
        self.assertEqual(len(self.open_issues('warned')), 1)
        self.assertIn('0 upsert · 0 close-when-clean', out)
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)
        [stage] = self.private
        self.assertIn('withheld; writes [', stage)
        self.assertIn("'POST repositories/{id}/issues 201'", stage)

    def test_a_named_line_whose_source_is_lost_before_publication_is_withheld(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        late = ('POST', f'repositories/{repo_id("z")}/issues')

        def hide_dep(sent):
            if (sent.method, sent.path) == late:
                self.github.hide(dep)

        self.github.before = hide_dep
        path = self.findings(
            row('g', in_grace=True, targets=[dep]),
            row('e', errors=True, targets=[dep]),
            row('z', hard=['x']),
        )
        code, out, _ = self.file(path)
        self.assertEqual(code, 0)
        self.assertNotIn('- g:', out)
        self.assertNotIn('- e:', out)
        self.assertIn('1 upsert · 0 close-when-clean · 0 in grace · 0 skipped on audit errors', out)
        self.assertIn(' · 2 withheld (no longer the same public repository)', out)

        self.fresh()
        self.github.add(dep, 'dep')

        def hide_on_b(sent):
            if (sent.method, sent.path) == ('GET', f'repositories/{repo_id("b")}'):
                self.github.hide(dep)

        self.github.before = hide_on_b
        code, out, _ = self.file(
            self.findings(row('a', hard=['x'], targets=[dep]), row('b', hard=['y'])), dry_run=True
        )
        self.assertEqual(code, 0)
        self.assertNotIn('- a:', out)
        self.assertIn('- b: would upsert (1 HARD, 0 warnings)\n', out)
        self.assertIn('dry run: 1 upsert', out)
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)

    def test_a_source_lost_mid_close_publishes_what_a_row_withheld_first_does(self):
        dep = repo_id('dep')

        def run(lost_after_comment):
            self.fresh()
            self.github.add(
                dep,
                'dep',
                **({} if lost_after_comment else {'visibility': 'private', 'private': True}),
            )
            self.github.open_issue(repo_id('quiet'), TITLE)
            if lost_after_comment:

                def hide_dep(sent):
                    if sent.method == 'POST' and sent.path.endswith('/comments'):
                        self.github.hide(dep)

                self.github.before = hide_dep
            return self.file(self.findings(row('quiet', targets=[dep]), row('other', hard=['x'])))

        late = run(lost_after_comment=True)
        self.assertEqual(len(self.github.comments), 1)
        self.assertEqual([m for m, _ in self.tracker_calls('quiet') if m == 'PATCH'], [])
        self.assertEqual(self.open_issues('quiet')[0]['state'], 'open')
        [stage] = self.private
        self.assertIn(
            "withheld; writes ['POST repositories/{id}/issues/{number}/comments 201']", stage
        )
        self.assertEqual(late[:2], run(lost_after_comment=False)[:2])
        self.assertEqual(self.private, [])
        self.assertIn('1 withheld (no longer the same public repository)', late[1])

    def test_a_transport_failure_after_the_comment_is_a_named_failed_filing(self):
        path = self.findings(row('quiet'))
        issue = self.github.open_issue(repo_id('quiet'), TITLE)
        at = f'repositories/{repo_id("quiet")}/issues/{issue["number"]}'
        self.github.refuse[('PATCH', at)] = 502
        code, out, _ = self.file(path)
        self.assertEqual(code, 1)
        self.assertIn(
            '- quiet: filing failed (HTTP 502 on PATCH repositories/{id}/issues/{number})\n', out
        )
        self.assertNotIn('filing stopped', out, 'its comment was written')
        self.assertEqual((len(self.github.comments), issue['state']), (1, 'open'))

    def test_each_attempt_of_each_write_follows_a_read_of_every_source(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        path = self.findings(row('quiet', targets=[dep]))
        issue = self.github.open_issue(repo_id('quiet'), TITLE)
        at = f'repositories/{repo_id("quiet")}/issues/{issue["number"]}'
        self.github.refuse[('PATCH', at)] = 502
        self.file(path)
        proof = [('GET', f'repositories/{i}') for i in (repo_id('quiet'), CI_ID, dep)]
        sent = [(s.method, s.path) for s in self.github.sent]
        attempts = [n for n, (method, _) in enumerate(sent) if method != 'GET']
        self.assertEqual(len(attempts), 1 + 4, sent)
        for n in attempts:
            self.assertEqual(sent[n - 3 : n], proof, sent)
        self.assertEqual(
            self.private,
            [
                (
                    f'quiet (id {repo_id("quiet")}): failed; writes '
                    "['POST repositories/{id}/issues/{number}/comments 201', "
                    "'PATCH repositories/{id}/issues/{number} 502']; "
                    'HTTP 502 on PATCH repositories/{id}/issues/{number}'
                )
            ],
        )

    def test_a_source_lost_during_a_retry_s_wait_stops_the_retry_unsent(self):
        dep = repo_id('dep')
        self.github.add(dep, 'dep')
        issue = self.github.open_issue(repo_id('quiet'), TITLE)
        at = f'repositories/{repo_id("quiet")}/issues/{issue["number"]}'
        self.github.refuse[('PATCH', at)] = 502
        hide = unittest.mock.patch.object(
            audit,
            'ID_REST',
            https_fake.client(self, self.github, sleep=lambda _s: self.github.hide(dep)),
        )
        with hide:
            code, out, _ = self.file(self.findings(row('quiet', targets=[dep])))
        self.assertEqual(code, 0)
        self.assertEqual([m for m, _ in self.writes()], ['POST', 'PATCH'])
        self.assertIn(' · 1 withheld (no longer the same public repository)', out)

    def test_a_redirect_on_an_id_route_is_never_followed(self):
        elsewhere = f'repositories/{repo_id("elsewhere")}'
        for label, move, outcome in (
            ('the issue listing', ('GET', 'issues'), ' · 1 unread ('),
            ('an issue update', ('PATCH', 'issues/1'), '- httpx: filing failed (HTTP 301 on PATCH'),
        ):
            with self.subTest(label):
                self.fresh()
                path = self.findings(row('httpx', hard=['x']))
                self.github.open_issue(repo_id('httpx'), TITLE)
                method, rest = move
                where = f'repositories/{repo_id("httpx")}/{rest}'
                self.github.moved[(method, where)] = f'{elsewhere}/{rest}'
                code, out, _ = self.file(path)
                self.assertEqual(code, 1)
                self.assertIn(outcome, out)
                self.assertEqual([s for s in self.github.sent if elsewhere in s.path], [])
                self.assertEqual(self.open_issues('httpx')[0]['body'], 'b')

    def test_a_finding_carrying_an_html_comment_or_backticks_renders_literally(self):
        marker = "README carries no '<!-- hub-overview BEGIN -->' pair, see ```x```"
        body = audit.issue_body([marker], [], RUN_LINK, 'ci')
        self.assertIn(f'````text\n[HARD] {marker}\n````', body)


class Grace(unittest.TestCase):
    NOW = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)

    def created(self, age: timedelta) -> str:
        return (self.NOW - age).isoformat().replace('+00:00', 'Z')

    def test_the_boundary_is_24_hours(self):
        self.assertTrue(audit.in_grace(self.created(timedelta(hours=23, minutes=59)), self.NOW))
        self.assertFalse(audit.in_grace(self.created(timedelta(hours=24)), self.NOW))

    def test_an_unparseable_or_unzoned_creation_time_is_unknown(self):
        for value in (None, '', 'yesterday', '2026-10-05T00:00:00'):
            with self.subTest(value=value):
                self.assertIsNone(audit.in_grace(value, self.NOW))


class FindingsOut(unittest.TestCase):
    """main() --findings-out: what the grading run hands the filing step."""

    # What each repo's settings answer when its row's visibility is proven last:
    # that visibility, and the id last_id gives the repo's name.
    last_visibility = 'public'
    last_id = staticmethod(repo_id)

    # What ci's settings answer at its proof: public with its id unless set;
    # the repos in `private_at_proof` answer private.
    ci_answer = None
    private_at_proof: ClassVar[frozenset] = frozenset()
    # Tag names each repo's id-addressed tag listing answers; the checkout's id.
    tags: ClassVar[dict] = {}
    checkout = CI_ID

    def last_read(self, *args):
        """The settings answer at the time of the call: a 404 when last_visibility is None."""
        for name, names in self.tags.items():
            if gh_path(args) == f'repositories/{repo_id(name)}/tags?per_page=100&page=1':
                return gh_ok(tag_rows(*names))
        if gh_path(args) == 'repos/cplieger/ci':
            return self.ci_answer or settings_gh()(*args)
        if gh_path(args).removeprefix('repos/cplieger/') in self.private_at_proof:
            return settings_gh(visibility='private')(*args)
        if self.last_visibility is None:
            return gh_http(404)
        return settings_gh(visibility=self.last_visibility, ids=self.last_id)(*args)

    def run_main(
        self, listing: list, settings: dict, *argv: str, codeowners=None, ci=True, collect=None
    ) -> tuple[int, str, dict | None]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out_path = Path(tmp.name) / 'findings.json'
        self.output = Path(tmp.name) / 'output'
        filed = []
        saved = (audit.gh, audit.collect, audit.tracker_issue.main)
        audit.gh = listing_gh([*listing, CI_ROW] if ci else listing, other=self.last_read)
        audit.collect = collect or (lambda meta: copy.deepcopy(settings[meta['name']]))
        audit.tracker_issue.main = lambda *a, **k: filed.append(a) or 0
        for phase, effect in (
            ('collect_requirements', None),
            ('collect_codeowners', codeowners),
        ):
            patch = unittest.mock.patch.object(audit, phase, side_effect=effect)
            patch.start()
            self.addCleanup(patch.stop)
        try:
            report = audit_run(
                '--findings-out', str(out_path), *argv, output=self.output, checkout=self.checkout
            )
        finally:
            audit.gh, audit.collect, audit.tracker_issue.main = saved
        self.private = text(report.private)
        self.assertEqual(filed, [], 'a grading run never files')
        findings = json.loads(out_path.read_text()) if out_path.exists() else None
        return report.code, text(report.public), findings

    @staticmethod
    def meta(
        name: str, branch: str = 'main', age: timedelta = timedelta(days=30), *, public=False
    ) -> dict:
        created = datetime.now(UTC) - age
        return owner_fixture.repo_row(
            'cplieger',
            name,
            id=repo_id(name),
            private=not public,
            visibility='public' if public else 'private',
            default_branch=branch,
            created_at=created.isoformat().replace('+00:00', 'Z'),
            has_issues=True,
        )

    def test_each_graded_public_repo_is_recorded_with_its_lines_grace_and_errors(self):
        broken, failing = clean_public('broken'), clean_public('failing')
        broken['has_protection'] = False
        failing['errors'] = ['vulnerability-alerts unreadable (API)']
        listing = [
            self.meta('broken', public=True),
            self.meta('failing', public=True),
            {
                **self.meta('young', age=timedelta(hours=23, minutes=59), public=True),
                'has_issues': False,
            },
            self.meta('secret'),
        ]
        secret = main_only('secret')
        secret['has_protection'] = False
        settings = {
            'broken': broken,
            'failing': failing,
            'young': clean_public('young'),
            'secret': secret,
        }
        code, out, findings = self.run_main(listing, settings)
        self.assertEqual(code, 1)
        self.assertEqual((findings['scoped'], findings['visibility']), (False, 'all'))
        self.assertNotIn('adoption', findings)
        self.assertEqual(
            findings['repos'],
            [
                row('broken', hard=['no branch protection on default branch']),
                row('failing', errors=True),
                row('young', in_grace=True, has_issues=False),
            ],
        )
        self.assertEqual(
            findings['not_public'], {'repos': 1, 'hard': 1, 'warnings': 0, 'errors': 0}
        )
        self.assertIn(' · 1 repos in grace (created < 24h, nothing filed)', out)
        self.assertIn(
            '\n1 clean · 1 hard failures · 0 warnings · 0 accepted deviations · 1 audit', out
        )
        self.assertIn(
            '\n1 repositories not proven public: 1 HARD, 0 warnings, 0 audit errors (', out
        )
        self.assertNotIn('secret', out)
        self.assertIn('- secret  (priv)\n-   [HARD] no branch protection', self.private)

    def test_a_row_records_ci_and_the_proven_targets_its_requirements_read(self):
        def needs(repo, version):
            return {
                'path': 'go.mod',
                'shown': f'github.com/cplieger/{repo} {version}',
                'repo': repo,
                'lane': '',
                'major': None,
            }

        consumer = clean_public('consumer')
        consumer['requirements'] = [
            needs('dep', 'v1.2.0'),
            needs('secret', 'v1.0.0'),
            needs('current', 'v2.0.0'),
        ]
        tidy = clean_public('tidy')
        tidy['requirements'] = [needs('current', 'v2.0.0')]
        self.tags = {'dep': ('v2.0.0',), 'current': ('v2.0.0',)}
        listing = [
            self.meta('consumer', public=True),
            self.meta('dep', public=True),
            self.meta('current', public=True),
            self.meta('tidy', public=True),
            self.meta('secret'),
        ]
        settings = {
            'consumer': consumer,
            'dep': clean_public('dep'),
            'current': clean_public('current'),
            'tidy': tidy,
            'secret': main_only('secret'),
        }
        _, _, findings = self.run_main(listing, settings)
        self.assertEqual(findings['ci_id'], CI_ID)
        self.assertEqual(
            {r['name']: r['targets'] for r in findings['repos']},
            {
                'consumer': sorted([repo_id('dep'), repo_id('current')]),
                'dep': [],
                'current': [],
                'tidy': [repo_id('current')],
            },
        )
        [consumer_row] = [r for r in findings['repos'] if r['name'] == 'consumer']
        self.assertIn(
            'go.mod: requires github.com/cplieger/dep v1.2.0, latest is v2',
            consumer_row['warnings'],
        )

    def test_a_target_whose_final_proof_did_not_pass_is_left_out(self):
        row = {'fatal': False, 'requirements': [{'repo': n} for n in ('a', 'b', 'c', 'gone')]}
        proofs = {'a': True, 'b': False, 'c': None}
        listed = {'a': 3, 'b': 1, 'c': 2, 'gone': 4}
        self.assertEqual(audit.row_targets(row, listed, proofs), [3])
        self.assertEqual(audit.row_targets(row | {'fatal': True}, listed, proofs), [])

    def test_a_run_whose_ci_is_not_proven_public_grades_nothing(self):
        listing = [self.meta('broken', public=True), self.meta('secret')]
        settings = {'broken': clean_public('broken'), 'secret': main_only('secret')}
        for label, ci, answer in (
            ('not listed', False, None),
            ('private', True, gh_ok({'visibility': 'private', 'private': True, 'id': CI_ID})),
            (
                'another repository',
                True,
                gh_ok({'visibility': 'public', 'private': False, 'id': CI_ID + 1}),
            ),
            ('unreadable', True, gh_http(404)),
            ('unusable', True, gh_ok('null')),
        ):
            with self.subTest(label):
                self.ci_answer = answer
                code, out, findings = self.run_main(listing, settings, ci=ci)
                self.assertEqual((code, out, findings), (2, f'{audit.CI_UNPROVEN}\n', None))
                self.assertFalse(self.output.exists(), 'no digest is handed on')

    def test_the_run_wide_notices_are_decided_from_the_public_rows_alone(self):
        """A private repo whose hooks or merge-model fields the token reads changes
        no public notice and no abort; the private report has the fleet-wide one."""
        listing = [self.meta('open', public=True), self.meta('canary-private')]
        for field, public, private, notice in (
            ('webhook_readable', False, True, audit.WEBHOOKS_UNREADABLE),
            ('admin_visible', False, True, audit.UNDER_SCOPED.splitlines()[0]),
            ('used_by_readable', False, True, audit.USED_BY_UNREADABLE),
        ):
            for shown, hidden in ((public, private), (private, public)):
                with self.subTest(field=field, public=shown):
                    settings = {
                        'open': clean_public('open'),
                        'canary-private': main_only('canary-private'),
                    }
                    for s, value in (
                        (settings['open'], shown),
                        (settings['canary-private'], hidden),
                    ):
                        s[field] = value
                        s['used_by_attempted'] = field == 'used_by_readable'
                    with unittest.mock.patch.object(audit, 'WEBHOOK_HOST', 'hooks.example'):
                        _, out, _ = self.run_main(listing, settings)
                    self.assertEqual(notice in out, not shown, out)
                    self.assertNotIn('canary-private', out)
                    self.assertIn('Run-wide notices over every repository:\n', self.private)
                    self.assertNotIn(notice, self.private, 'one repository reads it')

    def test_a_dependency_turned_private_after_its_own_worker_is_withheld_twice(self):
        """Its own row and the line of a consumer that read it as a dependency."""
        consumer = clean_public('consumer')
        consumer['requirements'] = [
            {
                'path': 'go.mod',
                'shown': 'github.com/cplieger/dep/v2',
                'repo': 'dep',
                'lane': '',
                'major': 2,
            }
        ]
        self.private_at_proof = frozenset({'dep'})
        self.tags = {'dep': ['v3.0.0']}
        code, out, findings = self.run_main(
            [self.meta('consumer', public=True), self.meta('dep', public=True)],
            {'consumer': consumer, 'dep': clean_public('dep')},
        )
        self.assertEqual(code, 2)
        self.assertEqual([r['name'] for r in findings['repos']], ['consumer'])
        self.assertIn(
            '[error] go.mod: requires github.com/cplieger/dep/v2, which names no public cplieger repository\n',
            out,
        )
        self.assertNotIn('- dep ', out)
        self.assertNotIn('latest is v3', out + self.private)
        self.assertTrue(findings['repos'][0]['errors'], 'the consumer files nothing')
        self.assertIn(f'- dep  (unresolved)\n-   [error] {audit.VISIBILITY_CHANGED}', self.private)
        self.private_at_proof = frozenset()
        _, out, _ = self.run_main(
            [self.meta('consumer', public=True), self.meta('dep', public=True)],
            {'consumer': consumer, 'dep': clean_public('dep')},
        )
        self.assertIn('go.mod: requires github.com/cplieger/dep/v2, latest is v3\n', out)

    def test_a_proof_read_that_raises_is_that_repo_s_outcome_alone(self):
        real = audit.repo_settings

        def raising(raised):
            def settings(name):
                if name == raised:
                    raise RuntimeError('a transport failure')
                return real(name)

            return settings

        listing = [self.meta('ok', public=True), self.meta('lost', public=True)]
        settings = {'ok': clean_public('ok'), 'lost': clean_public('lost')}
        with unittest.mock.patch.object(audit, 'repo_settings', raising('lost')):
            code, out, findings = self.run_main(listing, settings)
        self.assertEqual((code, [r['name'] for r in findings['repos']]), (2, ['ok']))
        self.assertIn(f'- lost  (unresolved)\n-   [error] {audit.LAST_READ_FAILED}', self.private)
        with unittest.mock.patch.object(audit, 'repo_settings', raising('ci')):
            code, out, findings = self.run_main(listing, settings)
        self.assertEqual((code, out, findings), (2, f'{audit.CI_UNPROVEN}\n', None))

    def test_the_standards_come_only_from_a_checkout_of_the_proven_ci(self):
        listing, settings = [self.meta('ok', public=True)], {'ok': clean_public('ok')}
        self.checkout = CI_ID + 1
        with unittest.mock.patch.dict(os.environ, {'GITHUB_ACTIONS': 'true'}):
            code, out, findings = self.run_main(listing, settings)
        self.assertEqual((code, out, findings), (2, f'{audit.CI_UNPROVEN}\n', None))
        with unittest.mock.patch.dict(os.environ):
            os.environ.pop('GITHUB_ACTIONS', None)
            code, _, findings = self.run_main(listing, settings)
        self.assertEqual((code, [r['name'] for r in findings['repos']]), (0, ['ok']))

    def test_two_repositories_giving_one_name_or_id_grade_nothing_unless_all_are_private(self):
        row = self.meta('dup', public=True)
        hidden = self.meta('canary-private')
        unresolved = {**self.meta('canary-unresolved'), 'id': row['id'], 'visibility': None}
        for label, first, other in (
            ('another id', row, {**row, 'id': 7}),
            ('another case', row, {**row, 'id': 7, 'name': 'DUP', 'full_name': 'cplieger/DUP'}),
            ('another name', row, {**row, 'name': 'renamed', 'full_name': 'cplieger/renamed'}),
            ('a private row with its id', row, {**hidden, 'id': row['id']}),
            (
                'a private row with its name',
                {**row, 'id': 7},
                {**hidden, 'name': 'dup', 'full_name': 'cplieger/dup'},
            ),
            ('an unresolved row with a private one', {**hidden, 'id': row['id']}, unresolved),
        ):
            with self.subTest(label):
                code, out, findings = self.run_main([first, other], {'dup': clean_public('dup')})
                self.assertEqual((code, out, findings), (2, f'{audit.LISTING_CONFLICT}\n', None))

    def test_the_rows_of_one_repository_grade_once_at_their_least_public_answer(self):
        open_row, hidden = self.meta('dup', public=True), self.meta('canary-private')
        settings = {'dup': clean_public('dup'), 'canary-private': main_only('canary-private')}
        later = {**hidden, 'pushed_at': '2026-12-17T01:00:00Z'}
        code, out, findings = self.run_main([open_row, dict(open_row), hidden, later], settings)
        self.assertEqual((code, [r['name'] for r in findings['repos']]), (0, ['dup']), out)
        self.assertIn('\n1 repositories not proven public: 0 HARD,', out)
        self.assertIn('\n1 clean · 0 hard failures · ', out)
        turned = {**open_row, 'visibility': 'private', 'private': True}
        for label, rows in (
            ('public first', [open_row, turned]),
            ('private first', [turned, open_row]),
        ):
            with self.subTest(label):
                code, out, findings = self.run_main(rows, settings)
                self.assertEqual(findings['repos'], [], out)
                self.assertNotIn('dup', out)
                self.assertIn('\n1 repositories not proven public: 0 HARD,', out)
                self.assertIn('- dup  (unresolved)\n', self.private)

    def test_private_rows_of_two_repositories_giving_one_name_or_id_are_withheld(self):
        open_row, hidden = self.meta('open', public=True), self.meta('canary-private')
        settings = {'open': clean_public('open'), 'canary-private': main_only('canary-private')}
        for label, other in (
            ('re-created', {**hidden, 'id': repo_id('canary-recreated')}),
            (
                'renamed',
                {**hidden, 'name': 'canary-renamed', 'full_name': 'cplieger/canary-renamed'},
            ),
        ):
            with self.subTest(label):
                code, out, findings = self.run_main([open_row, hidden, other], settings)
                self.assertEqual((code, [r['name'] for r in findings['repos']]), (2, ['open']), out)
                self.assertNotIn('canary', out)
                self.assertIn(
                    '\n2 repositories not proven public: 0 HARD, 0 warnings, 2 audit errors', out
                )
                self.assertEqual(findings['not_public']['errors'], 2)
                self.assertIn(f'canary-private: {audit.WITHHELD}\n', self.private)

    def test_a_listing_row_whose_name_is_not_its_full_name_tail_fails_the_listing(self):
        fork = {**self.meta('canary-private-fork'), 'fork': True, 'name': 'open-fork'}
        listing = [
            self.meta('open', public=True),
            {**self.meta('open-fork', public=True), 'fork': True},
            fork,
        ]
        code, out, findings = self.run_main(listing, {'open': clean_public('open')})
        self.assertEqual((code, out, findings), (2, 'repo listing failed: OwnerError\n', None))
        self.assertIn(
            "'cplieger/canary-private-fork' is listed with name 'open-fork'", self.private
        )

    def test_the_ci_refusal_after_the_workers_keeps_the_private_diagnostics(self):
        settings = {'canary-private': main_only('canary-private')}
        settings['canary-private']['version_tags_deferred'] = True
        real = audit.repo_settings

        def collect(meta):
            if meta['name'] == 'boom':
                raise RuntimeError('a collector failed on boom')
            return copy.deepcopy(settings[meta['name']])

        def settings_read(name):
            if name == 'ci':
                raise RuntimeError('a transport failure')
            return real(name)

        listing = [self.meta('boom', public=True), self.meta('canary-private')]
        with unittest.mock.patch.object(audit, 'repo_settings', settings_read):
            code, out, findings = self.run_main(listing, settings, collect=collect)
        self.assertEqual((code, out, findings), (2, f'{audit.CI_UNPROVEN}\n', None))
        self.assertIn('version tags deferred: canary-private\n', self.private)
        self.assertIn('boom: worker traceback\n', self.private)
        self.assertIn('a collector failed on boom', self.private)

    def test_the_private_diagnostics_keep_a_row_the_proof_pass_withholds(self):
        turned = clean_public('turned')
        turned['version_tags_deferred'] = True
        self.private_at_proof = frozenset({'turned'})
        _, out, _ = self.run_main(
            [self.meta('open', public=True), self.meta('turned', public=True)],
            {'open': clean_public('open'), 'turned': turned},
        )
        self.assertNotIn('turned', out)
        self.assertIn('version tags deferred: turned\n', self.private)

    def test_a_crash_before_collect_returns_is_proven_by_its_listing_identity(self):
        def collect(meta):
            raise RuntimeError(f'a collector failed on {meta["name"]}')

        listing = [self.meta('boom', public=True), self.meta('canary-private')]
        code, out, findings = self.run_main(listing, {}, collect=collect)
        self.assertEqual((code, [r['name'] for r in findings['repos']]), (2, ['boom']))
        self.assertIn(f'- boom  (pub)\n-   [error] {audit.WORKER_FAILED}\n', out)
        self.assertNotIn('canary-private', out)
        self.assertIn(f'- canary-private  (priv)\n-   [error] {audit.WORKER_FAILED}', self.private)
        self.private_at_proof = frozenset({'boom'})
        code, out, findings = self.run_main(listing, {}, collect=collect)
        self.assertEqual((code, findings['repos']), (2, []))
        self.assertNotIn('boom', out)

    def test_forks_are_named_and_counted_only_privately(self):
        ok = self.meta('ok', public=True)
        forks = [
            {**self.meta('canary-private-fork'), 'fork': True},
            {**self.meta('open-fork', public=True), 'fork': True},
        ]
        settings = {'ok': clean_public('ok')}
        without = self.run_main([ok], settings)
        self.assertEqual(self.run_main([ok, *forks], settings), without)
        self.assertIn('forks skipped: canary-private-fork, open-fork', self.private)

    def test_a_withheld_fork_or_archived_row_counts_in_no_public_total(self):
        open_row = self.meta('open', public=True)
        settings = {'open': clean_public('open')}
        without = self.run_main([open_row], settings)
        for flag in ('fork', 'archived'):
            hidden = {**self.meta('canary-private'), flag: True}
            other = {**hidden, 'id': repo_id('canary-recreated')}
            unflagged = {**hidden, flag: False}
            for label, rows in (
                ('flagged', [hidden]),
                ('flagged on the later page', [unflagged, hidden]),
                ('flagged on the earlier page', [hidden, unflagged]),
            ):
                with self.subTest(flag, rows=label):
                    self.assertEqual(self.run_main([open_row, *rows, other], settings), without)
                    self.assertIn(f'canary-private: {audit.WITHHELD}\n', self.private)

    def test_a_repository_archived_on_one_page_is_skipped_in_either_order(self):
        open_row = self.meta('open', public=True)
        archived = {**open_row, 'archived': True}
        settings = {'open': clean_public('open')}
        skipped = self.run_main([archived], settings)
        for rows in ([open_row, archived], [archived, open_row]):
            with self.subTest(first=rows[0]['archived']):
                self.assertEqual(self.run_main(rows, settings), skipped)

    def test_the_fleet_wide_diagnostics_go_to_the_private_report(self):
        listing = [self.meta('open', public=True), self.meta('canary-private')]
        settings = {'open': clean_public('open'), 'canary-private': main_only('canary-private')}
        settings['canary-private']['version_tags_deferred'] = True
        _, out, _ = self.run_main(listing, settings)
        self.assertNotIn('Note: version tags', out)
        self.assertIn('version tags deferred: canary-private\n', self.private)
        for s in settings.values():
            s['admin_visible'] = False
        code, out, _ = self.run_main(listing, settings)
        self.assertEqual(code, 2)
        self.assertIn(audit.UNDER_SCOPED.splitlines()[0], out)
        self.assertIn(
            'Run-wide notices over every repository:\n' + audit.UNDER_SCOPED.splitlines()[0],
            self.private,
        )
        settings['canary-private']['crash'] = 'a traceback a worker kept'
        self.run_main(listing, settings)
        self.assertIn(
            'canary-private: worker traceback\n\n- a traceback a worker kept', self.private
        )

    def test_the_findings_digest_is_handed_on_and_printed(self):
        code, out, findings = self.run_main(
            [self.meta('ok', public=True)], {'ok': clean_public('ok')}
        )
        self.assertEqual(code, 0, out)
        [handed] = self.output.read_text().splitlines()
        self.assertRegex(handed, r'^findings_sha256=[0-9a-f]{64}$')
        sha = handed.removeprefix('findings_sha256=')
        self.assertIn(f'\nfindings digest: sha256:{sha}\n', out)
        self.assertEqual(findings['run'], audit.run_identity())

    def test_a_digest_that_cannot_be_handed_on_exits_2(self):
        with unittest.mock.patch.object(audit, 'hand_on', return_value='EACCES'):
            code, out, _ = self.run_main([self.meta('ok', public=True)], {'ok': clean_public('ok')})
        self.assertEqual(code, 2)
        self.assertIn('\nfindings digest not handed on: EACCES\n', out)

    def test_a_repo_of_unresolved_visibility_is_never_clean(self):
        listing = [self.meta('httpx', public=True)]
        s = collect_over_settings(
            listing[0], gh_ok({'visibility': 'private', 'private': True, 'id': repo_id('httpx')})
        )
        code, out, findings = self.run_main(listing, {'httpx': s})
        self.assertNotEqual(code, 0, out)
        self.assertIn('\n0 clean · ', out)
        self.assertNotIn('httpx', out)
        self.assertIn(f'[error] {audit.VISIBILITY_UNRESOLVED}', self.private)
        self.assertEqual(findings['repos'], [])
        self.assertEqual(
            findings['not_public'], {'repos': 1, 'hard': 0, 'warnings': 0, 'errors': 1}
        )

    FATAL = (
        ('down', gh_http(500), audit.SETTINGS_UNREADABLE),
        ('denied', gh_http(403), audit.SETTINGS_DENIED),
        ('gone', gh_ok('null'), audit.SETTINGS_UNUSABLE),
        (
            'odd',
            gh_ok({'visibility': 'public', 'private': False, 'id': repo_id('odd')}),
            audit.VISIBILITY_UNRESOLVED,
        ),
    )

    def fatal_rows(self) -> dict:
        """Each fatal cause, read through collect() from its settings answer."""
        return {
            name: collect_over_settings(self.meta(name), reply) for name, reply, _ in self.FATAL
        }

    def test_an_ungraded_repo_is_counted_beside_a_graded_one(self):
        kept = clean_public('kept')
        kept['webhooks'] = [hook(['release'])]
        settings = {**self.fatal_rows(), 'kept': kept}
        listing = [*(self.meta(name) for name in self.fatal_rows()), self.meta('kept', public=True)]
        with unittest.mock.patch.object(audit, 'WEBHOOK_HOST', 'hooks.example'):
            code, out, findings = self.run_main(listing, settings)
        self.assertEqual(code, 2, out)
        self.assertNotIn("no repo's webhooks were readable", out)
        for name, _, error in self.FATAL:
            with self.subTest(name=name):
                self.assertIn(f'- {name}  (unresolved)\n-   [error] {error}\n', self.private)
                self.assertNotIn(name, out)
        self.assertEqual(findings['repos'], [row('kept')])
        self.assertEqual(
            findings['not_public'],
            {'repos': len(self.FATAL), 'hard': 0, 'warnings': 0, 'errors': len(self.FATAL)},
        )
        self.assertIn('\n1 clean · 0 hard failures · 0 warnings · ', out)

    def test_a_run_with_no_graded_repo_reports_each_repo_s_error(self):
        settings = self.fatal_rows()
        listing = [self.meta(name) for name in settings]
        listing[0]['created_at'] = 'not a time'
        with unittest.mock.patch.object(audit, 'WEBHOOK_HOST', 'hooks.example'):
            code, out, findings = self.run_main(listing, settings)
        self.assertEqual(code, 2, out)
        self.assertNotIn('under-scoped', out)
        self.assertNotIn("no repo's webhooks were readable", out)
        self.assertEqual(self.private.count('  [error] '), len(self.FATAL), self.private)
        for _, _, error in self.FATAL:
            self.assertIn(f'[error] {error}', self.private)
        self.assertEqual(findings['repos'], [])
        self.assertIn(
            f'\n{len(self.FATAL)} repositories not proven public: 0 HARD, 0 warnings,'
            f' {len(self.FATAL)} audit errors (',
            out,
        )
        self.assertIn('\n0 clean · 0 hard failures · 0 warnings · 0 accepted deviations', out)

    def test_a_visibility_scope_keeps_the_rows_the_listing_leaves_unresolved(self):
        listing = [
            self.meta('secret'),
            {**self.meta('inner'), 'visibility': 'internal'},
            {**self.meta('odd'), 'visibility': None},
            {**self.meta('mixed'), 'visibility': 'public'},
            {**self.meta('typed'), 'visibility': 1},
            {**self.meta('open'), 'private': False, 'visibility': 'public'},
        ]
        unresolved = ['mixed', 'odd', 'typed']
        read = gh_ok({'visibility': 'private', 'private': True, 'id': 1})
        settings = {
            'secret': main_only('secret'),
            'inner': main_only('inner'),
            'open': public_repo('open'),
            **{r['name']: collect_over_settings(r, read) for r in listing[2:5]},
        }
        for scope, public, hidden in (
            ('private', [], ['inner', 'secret']),
            ('public', ['open'], []),
        ):
            with self.subTest(scope=scope):
                _, _, findings = self.run_main(listing, settings, '--visibility', scope)
                self.assertEqual([r['name'] for r in findings['repos']], public)
                self.assertEqual(
                    findings['not_public'],
                    {
                        'repos': len(hidden) + len(unresolved),
                        'hard': 0,
                        'warnings': 0,
                        'errors': len(unresolved),
                    },
                )
                for name in unresolved:
                    self.assertIn(f'- {name}  (unresolved)\n-   [error] ', self.private)

    def test_a_private_repo_s_gate_is_neither_read_nor_printed(self):
        """The run summary is public: nothing of a private repo's gate is read or
        printed, whatever its protection, rules and caller hold (each answer
        below would print a value of it if the gate were graded)."""
        head, pin = 'c0ffee5eed' * 4, 'deadbeef42' * 4
        api = 'repos/cplieger/canary'
        caller = SYNCED_CALLER.replace(audit.PIN.search(SYNCED_CALLER).group(1), pin)
        rule = {'context': 'canary-rule-context', 'integration_id': 626262}
        answers = {
            f'{api}/rules/branches/main?per_page=100&page=1': [
                {
                    'type': 'required_status_checks',
                    'parameters': {'required_status_checks': [rule]},
                }
            ],
            f'{api}/branches/main': {'commit': {'sha': head}},
            f'{api}/contents/.github/workflows/ci.yaml?ref={head}': contents(caller),
            f'{api}/actions/workflows/ci.yaml': {'state': 'disabled_manually'},
            f'{api}/actions/permissions': {'enabled': True, 'allowed_actions': 'all'},
        }
        prot = {
            'required_status_checks': {
                'checks': [
                    {'context': 'ci / validate', 'app_id': 515151},
                    {'context': 'canary-classic-context', 'app_id': 424242},
                ]
            }
        }

        def fake_gh(*args):
            path = gh_path(args)
            return gh_paged(answers[path]) if path in answers else gh_http(404)

        reads = []

        def recorded(*args):
            reads.append(gh_path(args))
            return fake_gh(*args)

        s = main_only('canary')
        s['errors'] = []
        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = recorded, lambda _seconds: None
        audit._callee_inputs.clear()  # noqa: SLF001 (the pin is read afresh)
        try:
            audit.collect_gates('canary', s, {'main': prot})
        finally:
            audit.gh, audit.REST.sleep = saved
        self.assertEqual((reads, s['gates'], s['errors']), ([], {}, []))
        code, out, findings = self.run_main([self.meta('canary')], {'canary': s})
        self.assertEqual(code, 0, out)
        public = out + json.dumps(findings)
        # Rows a grader would print from, had they been collected.
        s['gates'] = {
            'main': {
                'sha': head,
                'contexts': {'ci / validate': [515151], 'canary-classic-context': [424242]},
                'caller': [f'jobs.ci uses is not {pin}'],
            }
        }
        s['gate_workflow'] = 'disabled_manually'
        s['actions_permissions'] = {'enabled': True, 'allowed_actions': 'selected'}
        code, out, findings = self.run_main([self.meta('canary')], {'canary': s})
        self.assertEqual(code, 0, out)
        public += out + json.dumps(findings)
        self.assertNotIn('ci.yaml', public)
        self.assertNotIn('disabled_manually', public)
        for value in (
            'canary-rule-context',
            'canary-classic-context',
            '626262',
            '424242',
            '515151',
        ):
            self.assertNotIn(value, public)
        for sha in (head, pin):
            prefixes = {sha[i : i + 7] for i in range(len(sha) - 6)}
            self.assertFalse([p for p in prefixes if p in public], sha)

    def test_a_repo_made_private_during_the_run_is_published_only_in_totals(self):
        broken = clean_public('broken')
        broken['has_protection'] = False
        self.last_visibility = 'private'
        code, out, findings = self.run_main([self.meta('broken', public=True)], {'broken': broken})
        self.assertEqual(code, 2)
        self.assertNotIn('broken', out)
        self.assertEqual(findings['repos'], [])
        self.assertIn(
            f'- broken  (unresolved)\n-   [error] {audit.VISIBILITY_CHANGED}', self.private
        )

    def test_a_repo_made_private_during_its_last_collector_is_published_only_in_totals(self):
        broken = clean_public('broken')
        broken['has_protection'] = False

        def turn_private(_s):
            self.last_visibility = 'private'

        code, out, findings = self.run_main(
            [self.meta('broken', public=True)], {'broken': broken}, codeowners=turn_private
        )
        self.assertEqual((code, findings['repos']), (2, []))
        self.assertNotIn('broken', out)
        self.assertIn(
            f'- broken  (unresolved)\n-   [error] {audit.VISIBILITY_CHANGED}', self.private
        )

    def test_a_failed_last_read_is_its_own_error_and_published_only_in_totals(self):
        self.last_visibility = None
        code, out, findings = self.run_main(
            [self.meta('lost', public=True)], {'lost': clean_public('lost')}
        )
        self.assertEqual((code, findings['repos']), (2, []))
        self.assertNotIn('lost', out)
        self.assertIn(f'- lost  (unresolved)\n-   [error] {audit.LAST_READ_FAILED}', self.private)

    def test_a_last_read_without_a_usable_id_is_a_failed_read(self):
        self.last_id = lambda _name: 0
        code, out, findings = self.run_main(
            [self.meta('lost', public=True)], {'lost': clean_public('lost')}
        )
        self.assertEqual((code, findings['repos']), (2, []))
        self.assertNotIn('lost', out)
        self.assertIn(f'- lost  (unresolved)\n-   [error] {audit.LAST_READ_FAILED}', self.private)

    def test_a_repo_made_private_before_its_worker_crashed_is_not_named(self):
        def turn_private_and_crash(_s):
            self.last_visibility = 'private'
            raise RuntimeError('a late collector failed')

        code, out, findings = self.run_main(
            [self.meta('gone', public=True)],
            {'gone': clean_public('gone')},
            codeowners=turn_private_and_crash,
        )
        self.assertEqual((code, findings['repos']), (2, []))
        self.assertNotIn('gone', out)
        self.assertIn(f'- gone  (unresolved)\n-   [error] {audit.WORKER_FAILED}', self.private)

    def test_a_crashed_repo_answered_after_the_crash_by_no_usable_id_or_another_is_not_named(
        self,
    ):
        for label, ids in (
            ('another repository', lambda name: repo_id(name) + 1),
            ('no usable id', lambda _name: -1),
        ):
            with self.subTest(label):
                self.last_id = repo_id

                def renamed_and_crash(_s, ids=ids):
                    self.last_id = ids
                    raise RuntimeError('a late collector failed')

                code, out, findings = self.run_main(
                    [self.meta('gone', public=True)],
                    {'gone': clean_public('gone')},
                    codeowners=renamed_and_crash,
                )
                self.assertEqual((code, findings['repos']), (2, []))
                self.assertNotIn('gone', out)
                self.assertIn(
                    f'- gone  (unresolved)\n-   [error] {audit.WORKER_FAILED}', self.private
                )

    def test_a_public_repo_whose_worker_crashed_stays_named_with_the_fixed_error(self):
        def crash(_s):
            raise RuntimeError('a late collector failed')

        code, out, findings = self.run_main(
            [self.meta('kept', public=True)], {'kept': clean_public('kept')}, codeowners=crash
        )
        self.assertEqual(code, 2)
        self.assertEqual([r['name'] for r in findings['repos']], ['kept'])
        self.assertIn(f'- kept  (pub)\n-   [error] {audit.WORKER_FAILED}', out)
        self.assertNotIn('a late collector failed', out)
        self.assertIn('a late collector failed', self.private)

    def output_dir(self) -> Path:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_an_output_failure_outranks_a_hard_finding_in_the_exit_code(self):
        """The rename fails (the target is a directory) after the write and the close."""
        broken = clean_public('broken')
        broken['has_protection'] = False
        parent = self.output_dir()
        (parent / 'findings.json').mkdir()
        code, out, _ = self.run_main(
            [self.meta('broken', public=True)],
            {'broken': broken},
            '--findings-out',
            str(parent / 'findings.json'),
        )
        self.assertEqual(code, 2)
        self.assertIn('[HARD] no branch protection on default branch', out)
        self.assertRegex(out, r'\nfindings file not written: E[A-Z]+\n')
        self.assertEqual([p.name for p in parent.iterdir()], ['findings.json'])
        self.assertEqual(list((parent / 'findings.json').iterdir()), [])

    def test_a_repo_graded_from_another_repository_s_settings_is_not_published(self):
        broken = clean_public('broken')
        broken['repo_id'] += 1
        code, out, findings = self.run_main([self.meta('broken', public=True)], {'broken': broken})
        self.assertEqual((code, findings['repos']), (2, []))
        self.assertNotIn('broken', out)

    def test_a_grading_crash_is_one_repo_s_fixed_error(self):
        ok, odd = clean_public('ok'), main_only('odd')
        odd['rulesets_full'] = {'legacy-tags': {'conditions': 'not a mapping'}}
        code, out, findings = self.run_main(
            [self.meta('ok', public=True), self.meta('odd')], {'ok': ok, 'odd': odd}
        )
        self.assertEqual(code, 2, out)
        self.assertEqual(findings['repos'], [row('ok')])
        self.assertNotIn('audit failed', out)
        self.assertIn('1 repositories not proven public: 0 HARD, 0 warnings, 1 audit errors', out)
        self.assertIn(f'- odd  (priv)\n-   [error] {audit.WORKER_FAILED}', self.private)

    def test_a_hard_finding_of_a_repo_not_proven_public_fails_the_run(self):
        secret = main_only('secret')
        secret['has_protection'] = False
        code, out, _ = self.run_main(
            [self.meta('ok', public=True), self.meta('secret')],
            {'ok': clean_public('ok'), 'secret': secret},
        )
        self.assertEqual(code, 1)
        self.assertIn('\n1 clean · 0 hard failures · ', out)

    def test_a_findings_file_that_cannot_be_written_leaves_the_older_one(self):
        parent = self.output_dir()
        older = parent / 'findings.json'
        older.write_text('an older file')
        with unittest.mock.patch.object(
            audit, 'write_lines', side_effect=OSError(errno.ENOSPC, 'full')
        ):
            code, out, _ = self.run_main(
                [self.meta('ok', public=True)],
                {'ok': clean_public('ok')},
                '--findings-out',
                str(older),
            )
        self.assertEqual(code, 2)
        self.assertIn('\nfindings file not written: ENOSPC\n', out)
        self.assertEqual([p.name for p in parent.iterdir()], ['findings.json'])
        self.assertEqual(older.read_text(), 'an older file')

    def test_an_unreadable_creation_time_is_an_error_so_nothing_is_filed(self):
        meta = self.meta('a', public=True)
        meta['created_at'] = None
        code, out, findings = self.run_main([meta], {'a': clean_public('a')})
        self.assertEqual(code, 2)
        self.assertEqual(findings['repos'][0]['errors'], True)
        self.assertIn('[error] creation time unreadable', out)

    def test_file_issues_takes_no_audit_option(self):
        report = audit_run('--file-issues', 'x.json', '--repo', 'a')
        self.assertEqual(report.code, 2)
        self.assertIn('takes no audit option', text(report.public))

    def test_file_issues_needs_the_digest_and_nothing_else_takes_it(self):
        for argv, message in (
            (('--file-issues', 'x.json'), 'needs --findings-sha256'),
            (('--file-issues', 'x.json', '--findings-sha256', 'A' * 64), 'needs --findings-sha256'),
            (('--file-issues', 'x.json', '--findings-sha256', '0' * 63), 'needs --findings-sha256'),
            (('--findings-sha256', '0' * 64), 'apply to --file-issues only'),
        ):
            with self.subTest(argv=argv):
                report = audit_run(*argv)
                self.assertEqual(report.code, 2)
                self.assertIn(message, text(report.public))

    def test_file_options_must_be_distinct_and_named(self):
        for argv, message in (
            (('--private-out', 'a.json', '--findings-out', './a.json'), 'name the same file'),
            (('--dump', 'a.json', '--findings-out', 'a.json'), 'name the same file'),
            (
                ('--private-out', 'p', '--file-issues', 'p', '--findings-sha256', '0' * 64),
                'name the same file',
            ),
            (('--private-out=',), 'path is empty'),
            (('--private-out', 'p', '--private-out='), 'path is empty'),
        ):
            with self.subTest(argv=argv):
                report = audit_run(*argv)
                self.assertEqual(report.code, 2)
                self.assertIn(message, text(report.public))

    def test_the_private_sinks_are_refused_under_actions_before_any_read(self):
        asked = []
        for value in ('true', ''):
            with (
                self.subTest(value=value),
                unittest.mock.patch.dict(os.environ, {'GITHUB_ACTIONS': value}),
                unittest.mock.patch.object(audit, 'gh', lambda *a: asked.append(a)),
            ):
                for flag in ('--private-out', '--dump'):
                    report = audit_run(flag, 'x.json')
                    self.assertEqual(report.code, 2)
                    self.assertIn('refused under GitHub Actions', text(report.public))
        self.assertEqual(asked, [])


# The exit status of a boundary driver run whose peer recorded a fault.
FAULT_EXIT = 97
BOUNDARY_DRIVER = """
import os
import subprocess
import sys

sys.path.insert(0, sys.argv[1])
import test_https_fake as https_fake
import test_audit as t

import audit

SECRET = 'canary-secret-value'
mode, names = sys.argv[2], sys.argv[3].split(',')


def leak():
    # Every way a value can reach a descriptor: Python's streams, fds 1 and 2,
    # and child processes writing to every descriptor they inherited, one started
    # by subprocess (which closes all but 0 to 2) and one by os.system (which
    # closes none).
    print(f'{SECRET}-print')
    print(f'{SECRET}-stderr', file=sys.stderr)
    sys.stdout.flush()
    os.write(1, f'{SECRET}-fd1'.encode())
    os.write(2, f'{SECRET}-fd2'.encode())
    fds = ' '.join(str(fd) for fd in range(3, 256))
    shell = (
        f'echo {SECRET}-child1; echo {SECRET}-child2 >&2; '
        f'for fd in {fds}; do (echo {SECRET}-child$fd >&$fd) 2>/dev/null; done'
    )
    subprocess.run(['sh', '-c', shell], check=False)
    os.system(shell.replace('child', 'system'))


def collect(meta):
    leak()
    name = meta['name']
    if name == names[0]:
        raise RuntimeError(f'{SECRET} in {name}')
    s = t.clean_public(name) if name.startswith('open') else t.main_only(name)
    s['has_protection'] = False
    s['version_tags_deferred'] = not name.startswith('open')
    return s


def codeowners(s):
    if s['name'] == 'open-crash':
        raise RuntimeError(f'{SECRET} in a public worker')


def owned_repos(*_args):
    leak()
    raise RuntimeError(SECRET)


def file(repo_id, argv, client):
    leak()
    return True


listing = [
    t.FindingsOut.meta('open', public=True),
    t.FindingsOut.meta('open-crash', public=True),
    {**t.FindingsOut.meta('canary-private-fork'), 'fork': True},
    {**t.FindingsOut.meta('open-fork', public=True), 'fork': True},
    *(t.FindingsOut.meta(n) for n in names),
    t.CI_ROW,
]
audit.gh = t.listing_gh(listing, other=t.settings_gh())
audit.collect = collect
audit.collect_requirements = lambda *_a: None
audit.collect_codeowners = codeowners
audit.tracker_issue.main_by_id = file
github = https_fake.FakeGitHub()
for m in listing:
    github.add(m['id'], m['name'], visibility=m['visibility'], private=m['private'])
audit.ID_REST = audit.ghrest.DirectClient(token=https_fake.BEARER, sleep=lambda _s: None)
if mode == 'crash':
    audit.owner.owned_repos = owned_repos
if mode == 'flushfail':

    class Full:
        # Fails its first flush, as a full disk would; later ones succeed, so
        # the interpreter's own flush at exit does not change the exit code.
        def __init__(self, stream):
            self.stream, self.failed = stream, False

        def write(self, text):
            return self.stream.write(text)

        def flush(self):
            if not self.failed:
                self.failed = True
                raise OSError(28, 'No space left on device')
            self.stream.flush()

    graded = audit.run

    def run_then_fill(args):
        report = graded(args)
        print(f'{SECRET}-buffered')
        sys.stdout = Full(sys.stdout)
        return report

    audit.run = run_then_fill
sys.argv = ['audit.py', *sys.argv[4:]]
try:
    with github.patch():
        audit.main()
except https_fake.PeerFaultError:
    os._exit(t.FAULT_EXIT)  # no shutdown flush can replace the status
"""
SECRET = 'canary-secret-value'
HIDDEN = ('canary-private-one', 'canary-private-two', 'canary-private-fork')
LEAKS = ('print', 'stderr', 'fd1', 'fd2', 'child1', 'child2', 'system1', 'system2')


class PublicationBoundary(unittest.TestCase):
    """main() run as audit.yaml runs it: a subprocess whose stdout goes through
    `| tee`, its stderr joined to it unless a test redirects it. What audit.main(),
    its child processes or a traceback writes never reaches the published text;
    only the Report's public lines do."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.driver = self.tmp / 'driver.py'
        self.driver.write_text(BOUNDARY_DRIVER)
        self.output = self.tmp / 'output'

    def run_audit(
        self, mode, *argv, names=HIDDEN[:2], actions=True, stderr='2>&1'
    ) -> tuple[int, str]:
        """(exit code, the published text) of one run; the text `tee` kept is the
        text the step printed. `stderr` is the driver's stderr redirection."""
        env = {k: v for k, v in os.environ.items() if k != 'GITHUB_ACTIONS'}
        if actions:
            env['GITHUB_ACTIONS'] = 'true'
        env.update(
            GITHUB_OUTPUT=str(self.output),
            GITHUB_RUN_ID='7',
            GITHUB_RUN_ATTEMPT='1',
            GITHUB_REPOSITORY_ID=str(CI_ID),
        )
        tee = self.tmp / 'tee.txt'
        # The run's status is Python's; a tee failure is reported on stderr.
        script = (
            f'set +e; python3 "$@" {stderr} | tee "$TEE"; s=("${{PIPESTATUS[@]}}"); '
            '[ "${s[1]}" = 0 ] || printf \'tee exited %s\\n\' "${s[1]}" >&2; exit "${s[0]}"'
        )
        done = subprocess.run(
            [
                'bash',
                '-c',
                script,
                'bash',
                str(self.driver),
                str(Path(__file__).resolve().parent),
                mode,
                ','.join(names),
                *argv,
            ],
            env={**env, 'TEE': str(tee)},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertNotEqual(done.returncode, FAULT_EXIT, 'the driver peer recorded a fault')
        self.assertEqual(done.stderr, '')
        self.assertEqual(tee.read_text(), done.stdout)
        return done.returncode, done.stdout

    def assert_private(self, published):
        for value in (SECRET, *HIDDEN):
            self.assertNotIn(value, published)

    def test_a_grading_run_publishes_only_its_public_report(self):
        findings = self.tmp / 'findings.json'
        code, published = self.run_audit('grade', '--findings-out', str(findings))
        self.assert_private(published)
        self.assert_private(findings.read_text())
        self.assertEqual(code, 1)
        self.assertIn(
            '- open  (pub)\n-   [HARD] no branch protection on default branch\n', published
        )
        self.assertIn(
            '- open-crash  (pub)\n-   [error] the audit of this repository failed (its '
            'traceback is not published)\n',
            published,
        )
        self.assertNotIn('fork', published)
        self.assertNotIn('Note: version tags not graded', published)
        self.assertIn(
            '2 repositories not proven public: 1 HARD, 0 warnings, 1 audit errors (', published
        )
        [handed] = self.output.read_text().splitlines()
        sha = handed.removeprefix('findings_sha256=')
        self.assertEqual(sha, digest(findings))
        self.assertIn(f'\nfindings digest: sha256:{sha}\n', published)
        code, filed = self.run_audit(
            'file', '--file-issues', str(findings), '--findings-sha256', sha
        )
        self.assert_private(filed)
        self.assertEqual(code, 0, filed)
        self.assertIn('1 upsert · ', filed)

    def test_the_public_report_does_not_depend_on_private_names_or_their_order(self):
        runs = set()
        for names in (HIDDEN[:2], HIDDEN[1::-1], ('zz-one', 'aa-two')):
            code, published = self.run_audit('grade', names=names)
            self.assertEqual(code, 1, published)
            self.assertIn('2 repositories not proven public: 1 HARD, 0 warnings', published)
            runs.add(published)
        self.assertEqual(len(runs), 1, runs)

    def test_a_crash_publishes_its_class_and_code_positions_only(self):
        code, published = self.run_audit('crash')
        self.assertEqual(code, 2)
        self.assert_private(published)
        self.assertRegex(published, r'^audit failed: RuntimeError( <- scripts/audit\.py:\d+)+\n$')

    def test_an_argument_error_echoes_no_argument(self):
        for argv in (['--repo'], ['--bogus', HIDDEN[0]], ['--priv', HIDDEN[0]]):
            with self.subTest(argv=argv):
                code, published = self.run_audit('grade', *argv)
                self.assertEqual(code, 2)
                self.assertEqual(
                    published, 'audit.py: error: invalid arguments (run with --help)\n'
                )

    def test_the_private_sinks_are_refused_under_actions_before_any_read(self):
        for flag in ('--private-out', '--dump'):
            with self.subTest(flag=flag):
                code, published = self.run_audit('grade', flag, str(self.tmp / 'x.json'))
                self.assertEqual(code, 2)
                self.assertEqual(
                    published,
                    'audit.py: error: --private-out and --dump write private detail, '
                    'so they are refused under GitHub Actions\n',
                )
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ['driver.py', 'tee.txt'])

    def test_outside_actions_the_private_detail_goes_to_a_0600_file(self):
        sink = self.tmp / 'private.txt'
        sink.write_text('an older report')
        code, published = self.run_audit('grade', '--private-out', str(sink), actions=False)
        self.assertEqual(code, 1)
        self.assert_private(published)
        self.assertEqual(stat.S_IMODE(sink.stat().st_mode), 0o600)
        detail = sink.read_text()
        self.assertNotIn('an older report', detail)
        for leak in LEAKS:
            self.assertIn(f'{SECRET}-{leak}', detail)
        self.assertIn(f'forks skipped: {HIDDEN[2]}', detail)
        self.assertIn(f'RuntimeError: {SECRET} in {HIDDEN[0]}', detail)
        self.assertIn(f'- {HIDDEN[1]}  (priv)\n-   [HARD] no branch protection', detail)
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir()), ['driver.py', 'private.txt', 'tee.txt']
        )

    def test_a_failed_flush_into_the_sink_keeps_the_older_report(self):
        sink = self.tmp / 'private.txt'
        sink.write_text('an older report')
        code, published = self.run_audit('flushfail', '--private-out', str(sink), actions=False)
        self.assertEqual(code, 2)
        self.assert_private(published)
        self.assertRegex(published, r'\noperator report not written: ENOSPC\n$')
        self.assertEqual(sink.read_text(), 'an older report')
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir()), ['driver.py', 'private.txt', 'tee.txt']
        )

    def test_a_run_started_with_stderr_closed_still_publishes_its_report(self):
        code, published = self.run_audit('grade', stderr='2>&-')
        self.assertEqual(code, 1)
        self.assert_private(published)
        self.assertIn('- open  (pub)\n-   [HARD] no branch protection', published)
        self.assertIn('2 repositories not proven public: 1 HARD, 0 warnings, 1 audit', published)

    def test_a_private_sink_that_cannot_be_written_fails_the_run_and_leaves_no_file(self):
        target = self.tmp / 'a-directory'
        target.mkdir()
        code, published = self.run_audit('grade', '--private-out', str(target), actions=False)
        self.assertEqual(code, 2)
        self.assert_private(published)
        self.assertRegex(published, r'\noperator report not written: E[A-Z]+\n$')
        self.assertEqual(
            sorted(p.name for p in self.tmp.iterdir()), ['a-directory', 'driver.py', 'tee.txt']
        )
        self.assertEqual(list(target.iterdir()), [])

    def test_no_subprocess_call_is_handed_a_descriptor(self):
        for name in ('audit.py', 'ghrest.py', 'owner.py', 'tracker_issue.py', 'trackerlib.py'):
            with self.subTest(name=name):
                source = (Path(__file__).resolve().parent / name).read_text()
                self.assertNotIn('pass_fds', source)
                self.assertNotIn('close_fds', source)

    def test_the_workflow_passes_no_private_sink(self):
        workflow = AuditWorkflow.WORKFLOW.read_text()
        runs = [
            s['run']
            for s in yaml.safe_load(workflow)['jobs']['audit']['steps']
            if 'scripts/audit.py' in s.get('run', '')
        ]
        self.assertEqual(len(runs), 2)
        for run in runs:
            self.assertNotIn('--private-out', run)
            self.assertNotIn('--dump', run)


CODEOWNERS_LINE = (
    "CODEOWNERS: '*' requests review from @cplieger on every pull request, "
    'bot-authored ones included'
)


class Codeowners(unittest.TestCase):
    """The CODEOWNERS file GitHub uses: a warning when its last `*` rule
    requests the owner's review, so a bot-authored pull request does too."""

    def setUp(self):
        self.asked = []
        self.files = {}
        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = self.fake_gh, lambda _seconds: None
        self.addCleanup(setattr, audit, 'gh', saved[0])
        self.addCleanup(setattr, audit.REST, 'sleep', saved[1])

    def fake_gh(self, *args):
        path = gh_path(args)
        self.asked.append(path)
        prefix = 'repos/cplieger/httpx/contents/'
        self.assertTrue(path.startswith(prefix), f'unexpected read {path}')
        answer = self.files.get(path.removeprefix(prefix), 404)
        if isinstance(answer, dict):
            return gh_ok(answer)
        return gh_http(answer) if isinstance(answer, int) else gh_ok(file_body(answer))

    def grade(self, files: dict | None = None) -> tuple[dict, list]:
        """Grade httpx with `files` ({path: text, a raw contents body, or the
        HTTP status its read fails with}); any other path is a 404."""
        self.files = files or {}
        self.asked.clear()
        s = main_only()
        audit.collect_codeowners(s)
        _, warn, _ = audit.compliance(s)
        return s, [w for w in warn if 'CODEOWNERS' in w]

    def read(self, *paths: str) -> list:
        return [f'repos/cplieger/httpx/contents/{p}' for p in paths]

    def distinct(self) -> list:
        """The paths asked, in order, once each: a 404 is read twice."""
        return list(dict.fromkeys(self.asked))

    def test_no_file_at_any_location_is_compliant(self):
        s, warn = self.grade()
        self.assertEqual((s['codeowners_wildcard'], s['errors'], warn), (None, [], []))
        self.assertEqual(
            self.distinct(), self.read('.github/CODEOWNERS', 'CODEOWNERS', 'docs/CODEOWNERS')
        )

    def test_a_star_rule_naming_the_owner_warns(self):
        for text in (
            '* @cplieger\n',
            '# default owner\n*\t@cplieger   # the maintainer\n',
            '* @someone @CPlieger\n',
        ):
            with self.subTest(text=text):
                s, warn = self.grade({'CODEOWNERS': text})
                self.assertEqual((s['codeowners_wildcard'], s['errors']), ('CODEOWNERS', []))
                self.assertEqual(warn, [CODEOWNERS_LINE])

    def test_the_last_star_rule_decides(self):
        _, warn = self.grade({'CODEOWNERS': '* @cplieger\n/docs/ @cplieger\n* @someone\n'})
        self.assertEqual(warn, [])
        _, warn = self.grade({'CODEOWNERS': '* @someone\n* @cplieger\n'})
        self.assertEqual(warn, [CODEOWNERS_LINE])

    def test_path_scoped_rules_alone_do_not_warn(self):
        for text in (
            '/docs/ @cplieger\n*.go @cplieger\n',
            '# * @cplieger\n',
            '* @cplieger-renovate\n',
            '* @someone # was @cplieger\n',
            '*\n',
        ):
            with self.subTest(text=text):
                s, warn = self.grade({'CODEOWNERS': text})
                self.assertEqual((s['codeowners_wildcard'], s['errors'], warn), (None, [], []))

    def test_the_first_file_present_is_the_only_one_read(self):
        s, warn = self.grade(
            {'.github/CODEOWNERS': '/docs/ @someone\n', 'CODEOWNERS': '* @cplieger\n'}
        )
        self.assertEqual((s['codeowners_wildcard'], warn), (None, []))
        self.assertEqual(self.distinct(), self.read('.github/CODEOWNERS'))
        s, warn = self.grade({'.github/CODEOWNERS': '* @cplieger\n', 'CODEOWNERS': '* @someone\n'})
        self.assertEqual(s['codeowners_wildcard'], '.github/CODEOWNERS')
        self.assertEqual(warn, [CODEOWNERS_LINE.replace('CODEOWNERS:', '.github/CODEOWNERS:')])
        s, warn = self.grade({'docs/CODEOWNERS': '* @cplieger\n'})
        self.assertEqual(s['codeowners_wildcard'], 'docs/CODEOWNERS')
        self.assertEqual(len(self.distinct()), 3)

    def test_an_empty_file_is_present_and_ends_the_lookup(self):
        s, warn = self.grade({'.github/CODEOWNERS': '', 'CODEOWNERS': '* @cplieger\n'})
        self.assertEqual((s['codeowners_wildcard'], s['errors'], warn), (None, [], []))
        self.assertEqual(self.distinct(), self.read('.github/CODEOWNERS'))
        s, warn = self.grade({'CODEOWNERS': '', 'docs/CODEOWNERS': '* @cplieger\n'})
        self.assertEqual((s['codeowners_wildcard'], s['errors'], warn), (None, [], []))
        self.assertEqual(self.distinct(), self.read('.github/CODEOWNERS', 'CODEOWNERS'))

    def test_an_unreadable_file_is_an_error_and_never_a_warning(self):
        s, warn = self.grade({'.github/CODEOWNERS': 403, 'CODEOWNERS': '* @cplieger\n'})
        self.assertEqual(s['errors'], ['.github/CODEOWNERS unreadable (API)'])
        self.assertEqual((s['codeowners_wildcard'], warn), (None, []))
        self.assertNotIn(self.read('CODEOWNERS')[0], self.asked)
        s, warn = self.grade({'.github/CODEOWNERS': 502, 'CODEOWNERS': '* @cplieger\n'})
        self.assertEqual(s['errors'], ['.github/CODEOWNERS unreadable (API)'])
        self.assertEqual((s['codeowners_wildcard'], warn), (None, []))
        self.assertNotIn(self.read('CODEOWNERS')[0], self.asked)
        s, warn = self.grade({'CODEOWNERS': 503, 'docs/CODEOWNERS': '* @cplieger\n'})
        self.assertEqual(s['errors'], ['CODEOWNERS unreadable (API)'])
        self.assertEqual((s['codeowners_wildcard'], warn), (None, []))

    def test_a_body_that_is_not_decodable_base64_is_an_error_and_ends_the_lookup(self):
        for body in UNDECODABLE_BODIES:
            with self.subTest(body=body):
                s, warn = self.grade({'.github/CODEOWNERS': body, 'CODEOWNERS': '* @cplieger\n'})
                self.assertEqual(s['errors'], ['.github/CODEOWNERS unreadable (API)'])
                self.assertEqual((s['codeowners_wildcard'], warn), (None, []))
                self.assertEqual(self.distinct(), self.read('.github/CODEOWNERS'))

    def test_the_warning_is_filed_without_waiting_for_adoption(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = findings_file(
            Path(tmp.name) / 'findings.json',
            row('httpx', warnings=[CODEOWNERS_LINE]),
            run='local',
        )
        github = https_fake.FakeGitHub()
        github.add(CI_ID, 'ci')
        github.add(repo_id('httpx'), 'httpx')
        with (
            unittest.mock.patch.dict(os.environ, RUN_ENV),
            unittest.mock.patch.object(audit, 'ID_REST', https_fake.client(self, github)),
            redirect_stdout(io.StringIO()),
            redirect_stderr(io.StringIO()),
        ):
            os.environ.pop('GITHUB_ACTIONS', None)
            code = audit.file_issues(path, digest(path), dry_run=False).code
        self.assertEqual(code, 0)
        [issue] = github.issues[repo_id('httpx')]
        self.assertIn(f'[warn] {CODEOWNERS_LINE}', issue['body'])

    def test_main_reads_each_graded_repo_and_prints_the_line(self):
        listing = [FindingsOut.meta('httpx', public=True), CI_ROW]
        self.files = {'CODEOWNERS': '* @cplieger\n'}

        fake_gh = listing_gh(listing, other=settings_gh(self.fake_gh))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out_path = Path(tmp.name) / 'findings.json'
        saved = (audit.gh, audit.collect)
        audit.gh, audit.collect = fake_gh, lambda meta: clean_public(meta['name'])
        patch = unittest.mock.patch.object(audit, 'collect_requirements')
        patch.start()
        self.addCleanup(patch.stop)
        try:
            report = audit_run('--findings-out', str(out_path))
        finally:
            audit.gh, audit.collect = saved
        self.assertIn(f'- httpx  (pub)\n-   [warn] {CODEOWNERS_LINE}\n', text(report.public))
        self.assertEqual(
            json.loads(out_path.read_text())['repos'][0]['warnings'], [CODEOWNERS_LINE]
        )


class AuditWorkflow(unittest.TestCase):
    """audit.yaml grades with AUDIT_PAT and files with CI_SCHEDULE, each in its
    own step's env."""

    WORKFLOW = Path(__file__).resolve().parent.parent / '.github' / 'workflows' / 'audit.yaml'

    def test_the_filing_token_is_scoped_to_the_filing_step(self):
        text = self.WORKFLOW.read_text()
        doc = yaml.safe_load(text)
        job = doc['jobs']['audit']
        steps = {s.get('name'): s for s in job['steps']}
        filing = steps['File audit findings as issues']
        self.assertEqual(
            filing['env'],
            {
                'GH_TOKEN': '${{ secrets.CI_SCHEDULE }}',
                'FINDINGS_SHA256': '${{ steps.grade.outputs.findings_sha256 }}',
                'GRADE_OUTCOME': '${{ steps.grade.outcome }}',
            },
        )
        rest = copy.deepcopy(doc)
        next(s for s in rest['jobs']['audit']['steps'] if s.get('name') == filing['name']).pop(
            'env'
        )
        self.assertNotIn('CI_SCHEDULE', json.dumps(rest), 'nowhere else in the workflow')
        self.assertNotIn('env', doc)
        self.assertNotIn('env', job)
        self.assertIn('!cancelled()', filing['if'])
        self.assertIn("github.event_name == 'schedule'", filing['if'])
        self.assertIn(
            '--file-issues "$findings" --findings-sha256 "$FINDINGS_SHA256"', filing['run']
        )
        self.assertNotIn('[ -f', filing['run'], 'the digest, not the file, decides')
        grading = steps['Run cross-repo audit']
        self.assertEqual(grading['id'], 'grade')
        self.assertIn('--findings-out "$RUNNER_TEMP/audit-findings.json"', grading['run'])
        self.assertNotIn('CI_SCHEDULE', json.dumps(grading))
        self.assertNotIn('issues', json.dumps(job.get('permissions', {})))
        self.assertEqual(doc['concurrency'], {'group': 'audit', 'cancel-in-progress': False})


class Context(unittest.TestCase):
    """The owner comes from the Actions context, and everything named after it
    follows; a third owner or none stops the script before any call."""

    SCRIPT = Path(audit.__file__)

    def test_an_organization_owner_names_its_own_preset_workflows_and_scopes(self):
        env = {'GITHUB_REPOSITORY_OWNER': 'escarcelle', 'GITHUB_REPOSITORY': 'escarcelle/ci'}
        spec = importlib.util.spec_from_file_location('audit_escarcelle', self.SCRIPT)
        module = importlib.util.module_from_spec(spec)
        with unittest.mock.patch.dict(os.environ, env):
            spec.loader.exec_module(module)
        self.assertEqual(
            (module.OWNER, module.CI, module.PRESET, module.PIN.pattern),
            (
                'escarcelle',
                'escarcelle/ci',
                'github>escarcelle/.github',
                r'escarcelle/ci/\.github/workflows/ci\.yaml@([0-9a-f]{40})',
            ),
        )
        self.assertEqual(
            (module.GO_FIRST_PARTY, module.NPM_SCOPE), ('github.com/escarcelle/', '@escarcelle/')
        )
        self.assertEqual(module.NPM_LANE_HALVES['@escarcelle/sse'], ('go', 'sse'))
        self.assertTrue(
            module.issue_intro('ci').startswith(
                'Findings of the governance audit in escarcelle/ci.'
            )
        )
        problems = module.caller_problems('httpx', SYNCED_CALLER, 'main', lambda _pin: {})
        self.assertTrue(any("not escarcelle/ci's ci.yaml" in p for p in problems), problems)

    def test_the_script_refuses_a_third_owner_or_none_before_any_call(self):
        base = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        for env in (
            {'GITHUB_REPOSITORY_OWNER': 'evil-private-name'},
            {'GITHUB_REPOSITORY': 'evil-private-name/ci'},
            {},
        ):
            with self.subTest(env=env):
                done = subprocess.run(
                    ['python3', str(self.SCRIPT)],
                    env={**base, **env, 'GH_TOKEN': ''},
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(done.stdout, '')
                self.assertEqual(
                    done.stderr,
                    'audit.py: GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY) names no '
                    'known owner, so the owner whose repositories this serves is unknown\n',
                )


def tag_rows(*names: str) -> list:
    """A tag listing page as the API returns it."""
    return [{'name': n, 'commit': {'sha': 'a' * 40}} for n in names]


def file_body(text: str) -> dict:
    return {'content': base64.b64encode(text.encode()).decode(), 'encoding': 'base64'}


# A lax decode reads each of these as '' or as text the body does not validly
# carry, so grading on it would pass a file nobody could read.
UNDECODABLE_BODIES = (
    {'content': '!!!!', 'encoding': 'base64'},
    {'content': base64.b64encode(b'* @cplieger\n').decode() + '!', 'encoding': 'base64'},
    {'content': '', 'encoding': 'none'},
    {'content': 'a', 'encoding': 'base64'},
)


def go_mod(*requires: str, tail: str = '') -> str:
    lines = ''.join(f'\t{r}\n' for r in requires)
    return f'module github.com/cplieger/consumer\n\ngo 1.27\n\nrequire (\n{lines})\n{tail}'


def package_json(**deps: dict) -> str:
    return json.dumps({'name': '@cplieger/consumer', **deps})


class FirstPartyMajors(unittest.TestCase):
    """Each go.mod and package.json on the default branch against the latest
    stable major of the first-party module it requires."""

    OWNED: ClassVar[set] = {'consumer', 'httpx', 'slogx', 'envx', 'reactive', 'go'}

    def setUp(self):
        self.asked = []
        self.answers = {}
        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = self.fake_gh, lambda _seconds: None
        self.addCleanup(setattr, audit, 'gh', saved[0])
        self.addCleanup(setattr, audit.REST, 'sleep', saved[1])

    def fake_gh(self, *args):
        path = gh_path(args)
        self.asked.append(path)
        self.assertIn(path, self.answers, f'unexpected read {path}')
        answer = self.answers[path]
        return gh_http(answer) if isinstance(answer, int) else gh_ok(answer)

    def serve(self, files: dict, tags: dict, name: str = 'consumer', tree=None) -> None:
        """Answer `name`'s tree (or `tree`, a body or an HTTP status) and each
        of `files` ({path: text}); `tags` maps a module repo to its tag names,
        or to the HTTP status its listing fails with, read by the repo's id."""
        self.answers[f'repos/cplieger/{name}/git/trees/main?recursive=1'] = (
            tree
            if tree is not None
            else {'tree': [{'path': p, 'type': 'blob'} for p in files], 'truncated': False}
        )
        for path, text in files.items():
            self.answers[f'repos/cplieger/{name}/contents/{path}'] = (
                text if isinstance(text, (int, dict)) else file_body(text)
            )
        for repo, names in tags.items():
            self.answers[f'repositories/{repo_id(repo)}/tags?per_page=100&page=1'] = (
                names if isinstance(names, int) else tag_rows(*names)
            )

    @staticmethod
    def consumer(name: str, root=None) -> dict:
        return {
            'name': name,
            'visibility': 'public',
            'default_branch': 'main',
            'errors': [],
            'root_manifests': root or {},
        }

    def prove(self, rows: list, owned=None, settings=None) -> None:
        """The run's proof pass and projection of `rows`: the listing gives each
        of `owned` (OWNED by default) as public with its id, and each answers its
        proof public with that id, or with `settings[name]` (an answer or an
        HTTP status)."""
        listed = {n: repo_id(n) for n in (self.OWNED if owned is None else owned)}
        for n in listed:
            self.answers[f'repos/cplieger/{n}'] = (settings or {}).get(n) or {
                'visibility': 'public',
                'private': False,
                'id': repo_id(n),
            }
        with ThreadPoolExecutor(max_workers=8) as pool:
            proofs, majors = audit.proof_pass(pool, rows, listed)
        for s in rows:
            audit.requirement_findings(s, proofs, majors)

    def grade(self, files: dict, tags: dict, *, root=None, name='consumer', tree=None, **proof):
        """(stale_majors, errors) of the check on `name` after the proof pass
        (`proof` as prove() takes it); `root` stands in for the root manifests
        collect() already read."""
        self.serve(files, tags, name, tree)
        s = self.consumer(name, root)
        audit.collect_requirements(s)
        self.prove([s], **proof)
        return s['stale_majors'], s['errors']

    def tag_reads(self) -> list:
        return [p for p in self.asked if '/tags?' in p]

    def test_a_pin_behind_the_latest_major_warns(self):
        got = self.grade(
            {'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.2.0')},
            {'httpx': ['v5.0.1', 'v5.0.0', 'v4.2.0']},
        )
        self.assertEqual(got, (['go.mod: requires github.com/cplieger/httpx/v4, latest is v5'], []))

    def test_a_pin_on_the_latest_major_is_current(self):
        got = self.grade(
            {'go.mod': go_mod('github.com/cplieger/httpx/v5 v5.0.1 // indirect')},
            {'httpx': ['v5.0.1', 'v4.2.0']},
        )
        self.assertEqual(got, ([], []))

    def test_a_path_without_a_suffix_is_current_until_a_v2_exists(self):
        for tags, want in (
            (['v1.4.0', 'v1.0.0'], []),
            (['v0.3.0'], []),
            (['v2.0.0', 'v1.4.0'], ['go.mod: requires github.com/cplieger/slogx, latest is v2']),
        ):
            with self.subTest(tags=tags):
                got = self.grade(
                    {'go.mod': go_mod('github.com/cplieger/slogx v1.4.0')}, {'slogx': tags}
                )
                self.assertEqual(got, (want, []))

    def test_an_npm_range_is_compared_by_the_major_it_pins(self):
        for key, spec, warns in (
            ('dependencies', '^2.1.0', True),
            ('devDependencies', '2.1.2', True),
            ('peerDependencies', '~2.1.0', True),
            ('optionalDependencies', '2.x', True),
            ('dependencies', '^3.0.0', False),
        ):
            with self.subTest(key=key, spec=spec):
                got = self.grade(
                    {
                        'web/package.json': package_json(
                            **{key: {'@cplieger/reactive': spec, 'lit': '^3'}}
                        )
                    },
                    {'reactive': ['v3.0.0', 'v2.1.2']},
                )
                want = [f'web/package.json: requires @cplieger/reactive {spec}, latest is v3']
                self.assertEqual(got, (want if warns else [], []))

    def test_an_npm_v0_range_is_behind_a_v1_and_current_on_v0(self):
        for spec in ('^0.9.0', '0.9.2', '~0.9.0'):
            for tags, warns in ((['v0.9.2', 'v0.8.0'], False), (['v1.0.0', 'v0.9.2'], True)):
                with self.subTest(spec=spec, latest=tags[0]):
                    got = self.grade(
                        {'package.json': package_json(dependencies={'@cplieger/reactive': spec})},
                        {'reactive': tags},
                    )
                    want = [f'package.json: requires @cplieger/reactive {spec}, latest is v1']
                    self.assertEqual(got, (want if warns else [], []))

    def test_an_npm_spec_that_pins_no_single_major_reads_no_tags(self):
        for spec in (
            '>=2',
            'npm:@cplieger/reactive@2.0.0',
            'file:../reactive',
            'workspace:*',
            'github:cplieger/reactive',
            '^2 || ^3',
            'latest',
        ):
            with self.subTest(spec=spec):
                self.asked.clear()
                got = self.grade(
                    {'package.json': package_json(dependencies={'@cplieger/reactive': spec})},
                    {'reactive': ['v3.0.0']},
                )
                self.assertEqual((got, self.tag_reads()), (([], []), []))

    def test_a_nested_module_is_judged_by_its_lane_tags(self):
        mod = go_mod(
            'github.com/cplieger/envx/v3 v3.0.0', 'github.com/cplieger/envx/yamlenv/v2 v2.0.1'
        )
        lanes = ['v3.0.0', 'v2.0.3', 'yamlenv/v2.0.1', 'yamlenv/v1.2.3']
        self.assertEqual(self.grade({'go.mod': mod}, {'envx': lanes}), ([], []))
        got = self.grade({'go.mod': mod}, {'envx': ['yamlenv/v3.0.0', *lanes]})
        self.assertEqual(
            got, (['go.mod: requires github.com/cplieger/envx/yamlenv/v2, latest is v3'], [])
        )

    def test_a_lane_s_npm_half_is_judged_by_that_lane_in_the_go_repository(self):
        for spec in ('1.0.0-dev.56', '^1.0.0-dev.6'):
            files = {'web/package.json': package_json(dependencies={'@cplieger/httpwire': spec})}
            lanes = ['httpwire/v1.0.0-dev.56', 'sse/v2.0.0', 'v1.0.0']
            with self.subTest(spec=spec):
                self.assertEqual(self.grade(files, {'go': lanes}), ([], []))
                got = self.grade(files, {'go': ['httpwire/v2.0.0', *lanes]})
                want = f'web/package.json: requires @cplieger/httpwire {spec}, latest is v2'
                self.assertEqual(got, ([want], []))

    def test_single_line_and_quoted_requirements_are_read(self):
        mod = (
            'module github.com/cplieger/consumer\n\n'
            'require github.com/cplieger/httpx/v4 v4.0.0 // indirect\n'
            'require "github.com/cplieger/slogx" v1.0.0\n'
        )
        got = self.grade({'go.mod': mod}, {'httpx': ['v5.0.0'], 'slogx': ['v2.0.0']})
        self.assertEqual(
            got,
            (
                [
                    'go.mod: requires github.com/cplieger/httpx/v4, latest is v5',
                    'go.mod: requires github.com/cplieger/slogx, latest is v2',
                ],
                [],
            ),
        )

    def test_a_nested_go_mod_is_read_and_named_in_the_line(self):
        got = self.grade(
            {'go.mod': go_mod(), 'tools/go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0')},
            {'httpx': ['v5.0.0']},
        )
        self.assertEqual(
            got, (['tools/go.mod: requires github.com/cplieger/httpx/v4, latest is v5'], [])
        )

    def test_a_dev_tag_above_the_latest_stable_is_ignored(self):
        got = self.grade(
            {'go.mod': go_mod('github.com/cplieger/httpx/v5 v5.1.0')},
            {'httpx': ['v6.0.0-dev.3', 'v6.0.0-dev.2', 'v5.1.0']},
        )
        self.assertEqual(got, ([], []))

    def test_a_requirement_replaced_by_a_local_directory_is_skipped(self):
        for target in ('../httpx', './third_party/httpx', '/src/httpx'):
            with self.subTest(target=target):
                self.asked.clear()
                mod = go_mod(
                    'github.com/cplieger/httpx/v4 v4.0.0',
                    tail=f'\nreplace github.com/cplieger/httpx/v4 => {target}\n',
                )
                self.assertEqual(self.grade({'go.mod': mod}, {'httpx': ['v5.0.0']}), ([], []))
                self.assertEqual(self.tag_reads(), [])
        mod = go_mod(
            'github.com/cplieger/httpx/v4 v4.0.0',
            tail='\nreplace (\n\tgithub.com/cplieger/httpx/v4 v4.0.0 => example.com/fork/httpx/v4 v4.0.1\n)\n',
        )
        got = self.grade({'go.mod': mod}, {'httpx': ['v5.0.0']})
        self.assertEqual(got, (['go.mod: requires github.com/cplieger/httpx/v4, latest is v5'], []))

    def test_unreadable_tags_are_an_error_and_never_a_warning(self):
        got = self.grade({'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0')}, {'httpx': 500})
        self.assertEqual(
            got,
            (
                [],
                [
                    'go.mod: github.com/cplieger/httpx/v4 not graded, because tags of httpx unreadable (API)'
                ],
            ),
        )

    def test_a_module_s_tags_and_proof_are_read_once_for_every_consumer(self):
        rows = []
        for name in (f'c{i}' for i in range(8)):
            self.serve(
                {'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0')},
                {'httpx': ['v5.0.0']},
                name,
            )
            rows.append(self.consumer(name))
            audit.collect_requirements(rows[-1])
        self.prove(rows)
        self.assertEqual(
            [s['stale_majors'] for s in rows],
            [['go.mod: requires github.com/cplieger/httpx/v4, latest is v5']] * 8,
        )
        self.assertEqual(len(self.tag_reads()), 1)
        self.assertEqual(self.asked.count('repos/cplieger/httpx'), 1)

    def test_a_dependency_s_tags_are_read_by_its_listing_id(self):
        """Its name answering another repository's tags changes nothing."""
        self.answers['repos/cplieger/httpx/tags?per_page=100&page=1'] = tag_rows('v9.0.0')
        got = self.grade(
            {'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0')}, {'httpx': ['v5.0.0']}
        )
        self.assertEqual(got, (['go.mod: requires github.com/cplieger/httpx/v4, latest is v5'], []))
        self.assertEqual(
            self.tag_reads(), [f'repositories/{repo_id("httpx")}/tags?per_page=100&page=1']
        )

    def test_the_proof_of_a_dependency_follows_its_tag_read(self):
        self.grade({'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0')}, {'httpx': ['v5.0.0']})
        [tags] = self.tag_reads()
        self.assertLess(self.asked.index(tags), self.asked.index('repos/cplieger/httpx'))

    def test_manifests_under_skipped_directories_are_not_read(self):
        skipped = [
            'vendor/github.com/cplieger/httpx/v4/go.mod',
            'web/node_modules/@cplieger/reactive/package.json',
            'internal/testdata/go.mod',
            '.github/package.json',
            '_scratch/go.mod',
        ]
        tree = {'tree': [{'path': p, 'type': 'blob'} for p in skipped], 'truncated': False}
        self.assertEqual(self.grade({}, {}, tree=tree), ([], []))
        self.assertEqual(
            self.asked,
            ['repos/cplieger/consumer/git/trees/main?recursive=1', 'repos/cplieger/consumer'],
            'the tree, then the proof of the consumer alone',
        )

    def test_the_root_manifests_collect_read_are_not_read_again(self):
        text = go_mod('github.com/cplieger/httpx/v4 v4.0.0')
        tree = {'tree': [{'path': 'go.mod', 'type': 'blob'}], 'truncated': False}
        got = self.grade({}, {'httpx': ['v5.0.0']}, root={'go.mod': text}, tree=tree)
        self.assertEqual(got, (['go.mod: requires github.com/cplieger/httpx/v4, latest is v5'], []))
        self.assertNotIn('repos/cplieger/consumer/contents/go.mod', self.asked)
        # collect() already recorded the unreadable root file as an error.
        self.assertEqual(self.grade({}, {}, root={'go.mod': None}, tree=tree), ([], []))

    def test_a_target_not_proven_public_gives_one_line_whatever_its_tags(self):
        """Not listed as public, turned private or another repository at its proof,
        or a failed proof read: the one line the consumer's own manifest gives,
        whatever its tags hold (stale, current, no stable tag, unreadable)."""
        files = {
            'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0'),
            'web/package.json': package_json(dependencies={'@cplieger/httpx': '^4.0.0'}),
        }
        want = [
            'go.mod: requires github.com/cplieger/httpx/v4, which names no public cplieger repository',
            'web/package.json: requires @cplieger/httpx ^4.0.0, which names no public cplieger repository',
        ]
        hid = repo_id('httpx')
        for tags in (['v5.0.0'], ['v4.0.0'], ['v5.0.0-dev.1'], 500):
            for case, owned, answer in (
                ('not listed as public', self.OWNED - {'httpx'}, None),
                ('turned private', None, {'visibility': 'private', 'private': True, 'id': hid}),
                (
                    'another repository',
                    None,
                    {'visibility': 'public', 'private': False, 'id': hid + 1},
                ),
                ('a failed proof read', None, 404),
            ):
                with self.subTest(case=case, tags=tags):
                    self.asked.clear()
                    got = self.grade(
                        files, {'httpx': tags}, owned=owned, settings={'httpx': answer}
                    )
                    self.assertEqual(got, ([], want))
                    if owned is not None:
                        self.assertEqual([p for p in self.asked if 'httpx' in p], [])

    def test_a_library_that_has_moved_is_no_fault(self):
        files = {
            'go.mod': go_mod(
                'github.com/cplieger/go/health v1.2.0',
                'github.com/cplieger/plexapi/v4 v4.0.0',
                'github.com/cplieger/gone v1.0.0',
            ),
            'web/package.json': package_json(dependencies={'@cplieger/reactive': '^1.0.0'}),
        }
        none = 'which names no public cplieger repository'
        gone = f'go.mod: requires github.com/cplieger/gone, {none}'
        moved = self.OWNED - {'go', 'reactive'}
        self.assertEqual(self.grade(files, {}, owned=moved), ([], [gone]))
        # Still listed here, and not public at its proof: that is no move.
        got = self.grade(files, {}, owned=moved | {'plexapi'}, settings={'plexapi': 404})
        plexapi = f'go.mod: requires github.com/cplieger/plexapi/v4, {none}'
        self.assertEqual(got, ([], [plexapi, gone]))

    def test_a_tag_read_that_raises_is_that_requirement_s_error_alone(self):
        with unittest.mock.patch.object(
            audit.release_channels, 'tags_by_lane', side_effect=RuntimeError('x')
        ):
            got = self.grade(
                {'go.mod': go_mod('github.com/cplieger/httpx/v4 v4.0.0')}, {'httpx': ['v5.0.0']}
            )
        self.assertEqual(
            got,
            (
                [],
                [
                    'go.mod: github.com/cplieger/httpx/v4 not graded, because tags of httpx unreadable'
                ],
            ),
        )

    def test_a_proof_read_that_raises_proves_nothing(self):
        with unittest.mock.patch.object(audit, 'repo_settings', side_effect=RuntimeError('x')):
            self.assertIsNone(audit.still_public('httpx', repo_id('httpx')))

    def test_an_unreadable_or_truncated_tree_grades_nothing(self):
        for tree, errors in (
            (500, ['file tree unreadable (API), so first-party majors not graded']),
            (
                [{'path': 'go.mod'}],
                ['file tree unreadable (API), so first-party majors not graded'],
            ),
            ({'sha': 'a' * 40}, ['file tree unreadable (API), so first-party majors not graded']),
            (
                {'tree': [], 'truncated': True},
                ['file tree truncated, so first-party majors not graded'],
            ),
            (409, []),
        ):
            with self.subTest(tree=tree):
                self.assertEqual(self.grade({}, {}, tree=tree), ([], errors))

    def test_an_unreadable_manifest_is_an_error(self):
        for status in (500, 404):
            with self.subTest(status=status):
                got = self.grade({'tools/go.mod': status}, {})
                self.assertEqual(
                    got,
                    ([], ['tools/go.mod unreadable (API), so its first-party majors not graded']),
                )

    def test_a_manifest_body_that_is_not_decodable_base64_is_an_error(self):
        error = 'tools/go.mod unreadable (API), so its first-party majors not graded'
        for body in UNDECODABLE_BODIES:
            with self.subTest(body=body):
                self.assertEqual(self.grade({'tools/go.mod': body}, {}), ([], [error]))

    def test_an_empty_root_read_is_read_again_strictly(self):
        tree = {'tree': [{'path': 'go.mod', 'type': 'blob'}], 'truncated': False}
        error = 'go.mod unreadable (API), so its first-party majors not graded'
        for body in UNDECODABLE_BODIES:
            with self.subTest(body=body):
                got = self.grade({'go.mod': body}, {}, root={'go.mod': ''}, tree=tree)
                self.assertEqual(got, ([], [error]))
        self.assertEqual(self.grade({'go.mod': ''}, {}, root={'go.mod': ''}, tree=tree), ([], []))

    def test_a_package_json_that_is_not_an_object_is_an_error(self):
        for text in ('[1, 2]', '{"dependencies": '):
            with self.subTest(text=text):
                got = self.grade({'web/package.json': text}, {})
                self.assertEqual(
                    got,
                    (
                        [],
                        [
                            'web/package.json is not a JSON object, so its first-party majors not graded'
                        ],
                    ),
                )

    def test_main_proves_each_dependency_after_every_read_of_it(self):
        """A run scoped to the consumer proves it, its public dependency and ci
        last; a dependency the listing does not give as public with a usable id
        (private, unresolved, no id, absent) is never read and gives the one line."""
        listing = [
            FindingsOut.meta('consumer', public=True),
            {**FindingsOut.meta('httpx', public=True), 'archived': True},
            FindingsOut.meta('slogx'),
            {**FindingsOut.meta('envx', public=True), 'visibility': None},
            {**FindingsOut.meta('ui-primitives', public=True), 'id': 0},
            CI_ROW,
        ]
        self.answers['users/cplieger'] = {'login': 'cplieger', 'type': 'User'}
        self.answers['user/repos?affiliation=owner&per_page=100&page=1'] = listing
        proofs = [f'repos/cplieger/{n}' for n in ('ci', 'consumer', 'httpx')]
        for path in proofs:
            name = path.rsplit('/', 1)[1]
            self.answers[path] = {'visibility': 'public', 'private': False, 'id': repo_id(name)}
        for path in audit.CODEOWNERS_PATHS:
            self.answers[f'repos/cplieger/consumer/contents/{path}'] = 404
        hidden = (
            'github.com/cplieger/slogx',
            'github.com/cplieger/envx/v3',
            'github.com/cplieger/gone/v2',
        )
        self.serve(
            {
                'go.mod': go_mod(
                    'github.com/cplieger/httpx/v4 v4.0.0', *(f'{m} v1.0.0' for m in hidden)
                ),
                'web/package.json': package_json(
                    dependencies={'@cplieger/ui-primitives': '^1.0.0'}
                ),
            },
            {'httpx': ['v5.0.0']},
        )
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        out_path = Path(tmp.name) / 'findings.json'
        saved = audit.collect
        audit.collect = lambda meta: clean_public(meta['name'])
        try:
            with unittest.mock.patch.dict(os.environ):
                os.environ.pop('GITHUB_ACTIONS', None)
                report = audit_run('--findings-out', str(out_path), '--repo', 'consumer')
        finally:
            audit.collect = saved
        line = 'go.mod: requires github.com/cplieger/httpx/v4, latest is v5'
        published = text(report.public)
        self.assertIn(f'- consumer  (pub)\n-   [warn] {line}\n', published)
        none = 'which names no public cplieger repository'
        for shown in (
            *(f'go.mod: requires {m}' for m in hidden),
            'web/package.json: requires @cplieger/ui-primitives ^1.0.0',
        ):
            self.assertIn(f'[error] {shown}, {none}\n', published)
        [consumer] = json.loads(out_path.read_text())['repos']
        self.assertEqual((consumer['warnings'], consumer['errors']), ([line], True))
        self.assertRegex(published, r'\nfindings digest: sha256:[0-9a-f]{64}\n')
        self.assertEqual(
            self.tag_reads(), [f'repositories/{repo_id("httpx")}/tags?per_page=100&page=1']
        )
        self.assertEqual(
            [
                p
                for p in self.asked
                if any(n in p for n in ('slogx', 'envx', 'ui-primitives', 'gone'))
            ],
            [],
        )
        self.assertEqual(sorted(self.asked[-3:]), proofs, 'the proofs follow every other read')
        self.assertEqual([self.asked.count(p) for p in proofs], [1, 1, 1])


def public_repo(name: str = 'httpx') -> dict:
    s = main_only(name)
    s['visibility'] = 'public'
    s['license'] = audit.LICENSE_DEFAULT
    s['repo_id'] = repo_id(name)
    return s


def clean_public(name: str = 'httpx') -> dict:
    """A public main-default repo that grades clean."""
    s = public_repo(name)
    s['release_caller'] = False
    return s


class VisibilityDerivedRules(unittest.TestCase):
    """Rules keyed on the private flag or INFRA, never on a private repo's name."""

    def setUp(self):
        self.saved_host = audit.WEBHOOK_HOST
        audit.WEBHOOK_HOST = HOST

    def tearDown(self):
        audit.WEBHOOK_HOST = self.saved_host

    def test_a_private_or_infra_repo_needs_a_push_hook(self):
        for s in (main_only('notes'), public_repo('ci'), public_repo('.github')):
            s['infra'] = s['name'] in audit.INFRA
            with self.subTest(repo=s['name']):
                s['webhooks'] = [hook(['release'])]
                hard, _, _ = audit.compliance(s)
                self.assertTrue(any("lack 'push'" in h for h in hard), hard)
                s['webhooks'] = [hook(['push'])]
                hard, _, _ = audit.compliance(s)
                self.assertFalse(any('webhook' in h for h in hard), hard)

    def test_a_public_app_repo_still_needs_a_release_hook(self):
        s = public_repo('tool-catalog')
        s['webhooks'] = [hook(['push'])]
        hard, _, _ = audit.compliance(s)
        self.assertTrue(any("lack 'release'" in h for h in hard), hard)

    def test_a_broken_caller_is_hard_in_every_public_repo_and_never_graded_in_a_private_one(
        self,
    ):
        """A private repo's gate findings would print in this public repository's
        run summary, so its gate is not graded, whatever its rows hold."""
        bespoke = main_only('notes')
        bespoke['gates'] = {'main': gate_row({'validate': [15368]}, ['absent'])}
        cases = [public_repo('httpx'), public_repo('ci'), main_only('notes'), bespoke]
        for s in cases:
            s['infra'] = s['name'] in audit.INFRA
            s['gates']['main']['caller'] = ['absent']
            with self.subTest(repo=s['name'], visibility=s['visibility']):
                hard, warn, _ = audit.compliance(s)
                caller = audit.SELF_CALLER if s['name'] == 'ci' else audit.CALLER
                gate = [line for line in hard + warn if caller in line or 'validate' in line]
                if s['visibility'] != 'public':
                    self.assertEqual(gate, [])
                else:
                    self.assertIn(f'{caller} on main at 11111111: absent', hard)

    def test_a_public_repo_without_a_license_is_hard_whether_or_not_its_gate_is_proven(self):
        for caller in ([], ['absent']):
            s = public_repo()
            s['license'] = None
            s['gates']['main']['caller'] = caller
            with self.subTest(caller=caller):
                hard, warn, _ = audit.compliance(s)
                self.assertIn('license missing', hard)
                self.assertNotIn('license missing', warn)


class GateByConstruction(unittest.TestCase):
    """The required gate is graded from the committed caller at each graded
    branch's head: the default branch, and main where a repo releases from main
    beside it (ci#1476: a gate run still in progress read as a phantom)."""

    def problems(self, text: str, branch: str = 'dev', name: str = 'httpx', inputs=None) -> list:
        given = CALLEE_INPUTS if inputs is None else inputs
        return audit.caller_problems(name, text, branch, lambda _pin: given)

    def edited(self, old: str, new: str) -> str:
        self.assertEqual(SYNCED_CALLER.count(old), 1, old)
        return SYNCED_CALLER.replace(old, new)

    def test_the_synced_caller_and_ci_s_own_caller_are_proven(self):
        self.assertEqual(self.problems(SYNCED_CALLER, 'dev'), [])
        self.assertEqual(self.problems(SYNCED_CALLER, 'main'), [])
        own = (Path(audit.__file__).resolve().parent.parent / audit.SELF_CALLER).read_text()
        self.assertEqual(self.problems(own, 'main', name='ci'), [])

    def test_each_broken_property_is_named(self):
        pr = '  pull_request:\n    branches: [dev, main]\n'
        uses = 'uses: cplieger/ci/.github/workflows/ci.yaml@'
        cases = [
            (pr, '  pull_request:\n    types: [opened]\n', 'on.pull_request has types'),
            (pr, '  pull_request:\n    paths: [src/**]\n', 'on.pull_request has paths'),
            (
                pr,
                '  pull_request:\n    branches-ignore: [dev]\n',
                'on.pull_request has branches-ignore',
            ),
            (pr, "  pull_request:\n    branches: [dev, '!dev']\n", 'has an exclusion pattern'),
            (pr, '  pull_request:\n    branches: dev\n', 'is not a list of branch names'),
            (pr, '  pull_request:\n    branches: [main]\n', 'does not list dev'),
            (pr, '', 'no pull_request trigger'),
            ('  ci:\n', '  ci:\n    if: false\n', 'jobs.ci has if'),
            ('  ci:\n', '  ci:\n    name: CI\n', 'jobs.ci has name'),
            ('  ci:\n', '  ci:\n    needs: missing-job\n', 'jobs.ci has needs'),
            (
                '  ci:\n',
                '  ci:\n    strategy:\n      matrix:\n        a: [1, 2]\n',
                'jobs.ci has strategy',
            ),
            ('  ci:\n', '  ci:\n    runs-on: ubuntu-26.04\n', 'jobs.ci has runs-on'),
            ('jobs:\n', 'jobs:\n  other:\n    uses: ./x.yaml\n', 'jobs beside ci: 1'),
            ('      security-events: write\n', '', 'jobs.ci permissions are not'),
            (uses, 'uses: cplieger/ci/.github/workflows/ci.yaml@v3 # ', 'not cplieger/ci'),
            ('  push:\n', '  push:\n  push:\n', 'duplicate key'),
            ('permissions:\n  contents: read\n', 'permissions: &p\n  contents: read\n', 'anchors'),
            ('name: CI\n', 'name: [CI\n', 'not parseable by the audit'),
        ]
        for old, new, want in cases:
            with self.subTest(want=want, new=new):
                got = self.problems(self.edited(old, new))
                self.assertTrue(any(want in p for p in got), got)

    def test_the_trigger_may_be_a_name_a_list_or_a_mapping(self):
        start = SYNCED_CALLER.index('on:\n')
        end = SYNCED_CALLER.index('permissions:\n')
        for on in ('on: pull_request\n', 'on: [push, pull_request]\n', 'on:\n  pull_request:\n'):
            with self.subTest(on=on):
                text = SYNCED_CALLER[:start] + on + '\n' + SYNCED_CALLER[end:]
                self.assertEqual(self.problems(text), [])

    def test_the_call_must_fit_the_callee_at_its_pin(self):
        fewer = {k: v for k, v in CALLEE_INPUTS.items() if k != 'install-gitleaks'}
        got = self.problems(SYNCED_CALLER, inputs=fewer)
        self.assertEqual(len(got), 1, got)
        self.assertRegex(
            got[0],
            r'^jobs.ci passes 1 inputs ci.yaml at [0-9a-f]{12} does not take$',
        )
        got = self.problems(SYNCED_CALLER, inputs={**CALLEE_INPUTS, 'token': {'required': 'true'}})
        self.assertEqual(len(got), 1, got)
        self.assertRegex(
            got[0], r'^jobs.ci does not pass token, which ci.yaml at [0-9a-f]{12} requires$'
        )
        got = self.problems(SYNCED_CALLER, inputs='the pin 3a60c8b020d0 is not on cplieger/ci main')
        self.assertEqual(got, ['the pin 3a60c8b020d0 is not on cplieger/ci main'])
        self.assertIs(
            audit.caller_problems('httpx', SYNCED_CALLER, 'dev', lambda _pin: audit.API_ERROR),
            audit.API_ERROR,
        )

    def test_a_callee_pin_is_read_once_and_must_be_on_ci_main(self):
        pin = 'b' * 40
        answers = {
            f'{CI_API}/compare/main...{pin}?per_page=1': {'status': 'behind'},
            f'{CI_API}/contents/.github/workflows/ci.yaml?ref={pin}': contents(
                b'on:\n  workflow_call:\n    inputs:\n      runner: {}\n' + CALLEE_JOBS
            ),
        }
        for status, want in (
            ('behind', {'runner': {}}),
            ('identical', {'runner': {}}),
            ('ahead', f'the pin {pin[:12]} is not on cplieger/ci main'),
            ('diverged', f'the pin {pin[:12]} is not on cplieger/ci main'),
            (None, 'jobs.ci uses a sha that is not a commit of cplieger/ci'),
        ):
            with self.subTest(status=status):
                sc = {'answers': dict(answers)}
                key = f'{CI_API}/compare/main...{pin}?per_page=1'
                if status is None:
                    del sc['answers'][key]
                else:
                    sc['answers'][key] = {'status': status}
                got, reads = self.over(
                    sc, lambda: [audit.callee_inputs(pin), audit.callee_inputs(pin)]
                )
                self.assertEqual(got, [want, want])
                self.assertEqual(reads.count(key), 1, reads)

    def over(self, sc: dict, call):
        reads = []

        def fake_gh(*args):
            path = gh_path(args)
            reads.append(path)
            if path in sc.get('slow', ()):
                time.sleep(0.3)  # the other workers ask while this read is open
            if path in sc.get('statuses', {}):
                return gh_http(sc['statuses'][path])
            if path not in sc['answers']:
                return gh_http(404)
            return gh_paged(sc['answers'][path])

        saved = (audit.gh, audit.REST.sleep)
        audit.gh, audit.REST.sleep = fake_gh, lambda _seconds: None
        audit._callee_inputs.clear()  # noqa: SLF001 (each case reads afresh)
        try:
            return call(), reads
        finally:
            audit.gh, audit.REST.sleep = saved

    def test_required_contexts_join_classic_protection_and_every_active_rule(self):
        classic = {
            'required_status_checks': {
                'contexts': ['ci / validate', 'smoke'],
                'checks': [{'context': 'ci / validate', 'app_id': 15368}],
            }
        }
        rules = [
            {'type': 'deletion'},
            {
                'type': 'required_status_checks',
                'parameters': {
                    'required_status_checks': [
                        {'context': 'ci / validate', 'integration_id': -1},
                        {'context': 'lint'},
                    ]
                },
            },
        ]
        self.assertEqual(
            audit.required_contexts(classic, rules),
            {'ci / validate': [15368, None], 'smoke': [None], 'lint': [None]},
        )

    def test_the_context_is_graded_exactly_with_its_source(self):
        cases = [
            ({'ci / validator': [15368]}, "main does not require 'ci / validate'", 'hard'),
            ({'ci / validate': [99]}, 'is pinned to app_id=99', 'hard'),
            ({'ci / validate': [None]}, 'accepts any app (want 15368', 'hard'),
            # A rule pinning the context to Actions binds an any-app rule beside it.
            ({'ci / validate': [15368, None]}, None, None),
            ({'ci / validate': [15368]}, None, None),
        ]
        for contexts, want, kind in cases:
            with self.subTest(contexts=contexts):
                s = public_repo()
                s['release_caller'] = False
                s['gates']['main']['contexts'] = contexts
                hard, warn, _ = audit.compliance(s)
                got = {'hard': hard, 'warn': warn}
                if want is None:
                    self.assertEqual((hard, warn), ([], []))
                else:
                    self.assertTrue(any(want in line for line in got[kind]), got)

    def test_an_extra_context_on_main_is_a_check_by_hand_beside_a_healthy_dev(self):
        s = two_channel()
        s['gates']['main']['contexts']['smoke'] = [15368]
        hard, warn, _ = audit.compliance(s)
        self.assertEqual(hard, [])
        self.assertEqual(warn, ["required context 'smoke' on main: not verifiable, check by hand"])

    def test_a_gate_whose_run_never_reported_is_clean_when_its_caller_is_proven(self):
        """ci#1476: no check run is read, so an unfinished gate run cannot grade."""
        for base in (two_channel, dev_only, public_repo):
            with self.subTest(base=base.__name__):
                s = base()
                s['release_caller'] = s['two_channel']
                hard, _, _ = audit.compliance(s)
                self.assertEqual(hard, [])

    def test_actions_state_is_part_of_the_gate(self):
        cases = [
            (
                {'gate_workflow': 'disabled_manually'},
                'hard',
                'workflow is disabled_manually (want active)',
            ),
            ({'actions_permissions': {'enabled': False}}, 'hard', 'GitHub Actions is disabled'),
            (
                {'actions_permissions': {'enabled': True, 'allowed_actions': 'local_only'}},
                'warn',
                'allows local only actions: check by hand that the call to cplieger/ci',
            ),
            (
                {'actions_permissions': {'enabled': True, 'allowed_actions': 'selected'}},
                'warn',
                'allows selected actions: check by hand',
            ),
        ]
        for change, kind, want in cases:
            with self.subTest(change=change):
                s = public_repo()
                s.update(change)
                hard, warn, _ = audit.compliance(s)
                self.assertTrue(
                    any(want in line for line in {'hard': hard, 'warn': warn}[kind]), (hard, warn)
                )
        for allowed in ('local_only', 'selected'):
            with self.subTest(own_call=allowed):
                # ci's call is local, but the jobs it runs use actions.
                s = proven(base_settings('ci', 'main'), 'main')
                s['visibility'] = 'public'
                s['actions_permissions'] = {'enabled': True, 'allowed_actions': allowed}
                hard, warn = audit.gate_findings(s)
                self.assertEqual(hard, [])
                self.assertEqual(len(warn), 1, warn)

    def answers(self, callee: bytes = b''):
        """Every read collect_gates makes for httpx's main, answered healthy, and
        main's classic protection."""
        callee = callee or CALLEE_TEXT
        api = 'repos/cplieger/httpx'
        base = {
            f'{api}/rules/branches/main?per_page=100&page=1': [],
            f'{api}/branches/main': {'commit': {'sha': GATE_SHA}},
            f'{api}/contents/.github/workflows/ci.yaml?ref={GATE_SHA}': contents(SYNCED_CALLER),
            f'{api}/actions/workflows/ci.yaml': {'state': 'active'},
            f'{api}/actions/permissions': {'enabled': True, 'allowed_actions': 'all'},
        }
        prot = {
            'required_status_checks': {'checks': [{'context': 'ci / validate', 'app_id': 15368}]}
        }
        for pin in audit.PIN.findall(SYNCED_CALLER):
            base[f'{CI_API}/compare/main...{pin}?per_page=1'] = {'status': 'behind'}
            base[f'{CI_API}/contents/.github/workflows/ci.yaml?ref={pin}'] = contents(callee)
        return base, prot

    def test_the_gate_is_collected_and_a_failed_read_grades_nothing(self):
        api = 'repos/cplieger/httpx'
        base, prot = self.answers()
        s = {'visibility': 'public', 'errors': []}
        self.over({'answers': base}, lambda: audit.collect_gates('httpx', s, {'main': prot}))
        self.assertEqual(s['errors'], [])
        want = {'sha': GATE_SHA, 'contexts': {'ci / validate': [15368]}, 'caller': []}
        self.assertEqual(s['gates'], {'main': want})
        self.assertEqual(s['gate_workflow'], 'active')
        json.dumps(s)  # the settings dump writes this state as JSON
        for failed in (
            f'{api}/rules/branches/main?per_page=100&page=1',
            f'{api}/branches/main',
            f'{api}/contents/.github/workflows/ci.yaml?ref={GATE_SHA}',
        ):
            with self.subTest(failed=failed):
                s = {'visibility': 'public', 'errors': []}
                sc = {'answers': base, 'statuses': {failed: 502}}
                self.over(sc, lambda s=s: audit.collect_gates('httpx', s, {'main': prot}))
                self.assertIsNone(s['gates']['main'])
                self.assertEqual(len(s['errors']), 1, s['errors'])
                self.assertEqual(audit.gate_findings({**s, 'name': 'httpx'}), ([], []))

    def test_every_read_the_gate_needs_must_succeed_and_be_well_formed(self):
        """A failed or malformed read is an [error] and grades no gate finding: an
        unreadable caller must not read as absent, nor missing Actions state as
        healthy."""
        api = 'repos/cplieger/httpx'
        base, prot = self.answers()
        pin = audit.PIN.findall(SYNCED_CALLER)[0]
        caller = f'{api}/contents/.github/workflows/ci.yaml?ref={GATE_SHA}'
        failed = [
            (path, status)
            for path in (
                f'{api}/rules/branches/main?per_page=100&page=1',
                f'{api}/branches/main',
                caller,
                f'{CI_API}/compare/main...{pin}?per_page=1',
                f'{CI_API}/contents/.github/workflows/ci.yaml?ref={pin}',
                f'{api}/actions/workflows/ci.yaml',
                f'{api}/actions/permissions',
            )
            for status in (403, 502)
        ]
        failed += [(f'{api}/branches/main', 404), (f'{api}/actions/workflows/ci.yaml', 404)]
        failed += [(f'{api}/actions/permissions', 404)]
        malformed = [
            (caller, {'content': '%%%', 'encoding': 'base64'}),
            (caller, {'content': base64.b64encode(b'on: push\n').decode()}),
            (f'{api}/branches/main', {'commit': None}),
            (f'{CI_API}/compare/main...{pin}?per_page=1', []),
            (f'{api}/actions/permissions', []),
            (f'{api}/actions/workflows/ci.yaml', {}),
            (f'{api}/actions/workflows/ci.yaml', {'state': 'paused-by-someone'}),
            (f'{api}/actions/permissions', {}),
            (f'{api}/actions/permissions', {'enabled': True}),
            (f'{api}/actions/permissions', {'enabled': True, 'allowed_actions': 'some'}),
        ]
        cases = [({'answers': base, 'statuses': {p: st}}, (p, st)) for p, st in failed]
        cases += [({'answers': {**base, p: body}}, (p, body)) for p, body in malformed]
        for sc, label in cases:
            with self.subTest(label=label):
                s = {'visibility': 'public', 'errors': []}
                self.over(sc, lambda s=s, sc=sc: audit.collect_gates('httpx', s, {'main': prot}))
                self.assertEqual(len(s['errors']), 1, s['errors'])
                self.assertEqual(audit.gate_findings({**s, 'name': 'httpx'}), ([], []))

    def test_an_unreadable_protection_is_an_error_and_no_gate_finding(self):
        """A 403 on classic protection is no unprotected branch: it is an [error],
        which keeps the repo's issue as it is (FindingsOut)."""
        for sc in MainDefaultIdentity.SCENARIOS:
            name = sc['meta']['name']
            path = f'repos/cplieger/{name}/branches/main/protection'
            if path not in sc['answers']:
                continue
            with self.subTest(sc['name']):
                sc = {**sc, 'statuses': {**sc.get('statuses', {}), path: 403}}
                got = audit_over_answers(audit, sc)
                self.assertIn('branch protection unreadable (API)', got['errors'])
                self.assertFalse(
                    [h for h in got['hard'] if 'protection' in h or 'ci / validate' in h],
                    got['hard'],
                )

    def test_no_value_read_from_a_caller_reaches_a_finding(self):
        """A private repo's findings print in this public repository's run summary."""
        secret = 'ghp_' + 'Z' * 36
        uses = 'uses: cplieger/ci/.github/workflows/ci.yaml@'
        cases = [
            (uses, f'uses: {secret} # '),
            (uses, f'uses: cplieger/ci/.github/workflows/ci.yaml@{secret} # '),
            ('    with:\n', f'    with:\n      {secret}: x\n'),
            ('    with:\n', f'    {secret}: x\n    with:\n'),
            ('jobs:\n', f'jobs:\n  {secret}:\n    uses: ./x.yaml\n'),
            ('  pull_request:\n', f'  pull_request:\n    {secret}: x\n'),
            ('name: CI\n', f'name: [{secret}\n'),
            ('name: CI\n', f'name: CI\n{secret}: &a x\n'),
        ]
        for old, new in cases:
            with self.subTest(new=new):
                got = self.problems(self.edited(old, new))
                self.assertTrue(got)
                self.assertFalse([p for p in got if 'Z' * 8 in p], got)

    def test_a_with_value_and_a_trigger_entry_must_have_their_type(self):
        given = "      install-gitleaks: ${{ vars.CI_INSTALL_GITLEAKS == 'true' }}\n"
        start = SYNCED_CALLER.index('on:\n')
        end = SYNCED_CALLER.index('permissions:\n')
        block = SYNCED_CALLER[SYNCED_CALLER.index('    with:\n') :]
        cases = [
            (given, '      install-gitleaks: 123\n', 'not the boolean'),
            (given, '      install-gitleaks: [true]\n', 'a list or mapping'),
            (block, '    with: []\n', 'with is not a mapping'),
        ]
        for old, new, want in cases:
            with self.subTest(new=new):
                got = self.problems(self.edited(old, new))
                self.assertTrue(any(want in p for p in got), got)
        for value in ('true', 'FALSE', '${{ inputs.x }}'):
            with self.subTest(value=value):
                text = self.edited(given, f'      install-gitleaks: {value}\n')
                self.assertEqual(self.problems(text), [])
        text = SYNCED_CALLER[:start] + 'on: [pull_request, {}]\n\n' + SYNCED_CALLER[end:]
        self.assertIn('on is a list with an entry that is not an event name', self.problems(text))

    def test_the_callee_must_keep_the_validate_contract(self):
        """The audit applies gate_contract to the callee at each pin (ci's own
        test applies it to ci.yaml, test_gate_contract.py)."""
        jobs = CALLEE_JOBS.decode()
        for text, want in (
            ('on:\n  workflow_call:\n    inputs:\n      runner: {}\n' + jobs, {'runner': {}}),
            ('on:\n  workflow_call:\n' + jobs, {}),
            ('on:\n  workflow_call:\n    inputs: ~\n' + jobs, {}),
            (
                'on:\n  workflow_call:\n    inputs: [runner]\n' + jobs,
                'declares inputs that are not a mapping',
            ),
            (
                'on:\n  push:\n' + jobs,
                'breaks the validate contract (not a workflow_call with jobs)',
            ),
            (
                'on:\n  workflow_call:\n' + jobs.replace('    if: always()\n', ''),
                'breaks the validate contract (validate does not run with if: always())',
            ),
            ('on: [workflow_call\n', 'is not a workflow the audit can read'),
        ):
            with self.subTest(text=text):
                self.assertEqual(audit.callee_inputs_of(text), want)
        base, prot = self.answers(b'on:\n  push:\n')
        s = {'visibility': 'public', 'errors': []}
        self.over({'answers': base}, lambda: audit.collect_gates('httpx', s, {'main': prot}))
        self.assertEqual(len(s['gates']['main']['caller']), 1, s['gates'])
        self.assertRegex(
            s['gates']['main']['caller'][0],
            r'^ci.yaml at [0-9a-f]{12} breaks the validate contract \(not a workflow_call',
        )

    def test_an_empty_caller_is_no_absent_one_and_a_bad_declaration_no_crash(self):
        self.assertEqual(self.problems(''), ['not a workflow mapping'])
        self.assertEqual(audit.caller_problems('httpx', audit.ABSENT, 'dev', None), ['absent'])
        inputs = {**CALLEE_INPUTS, 'token': {'required': ['true']}}
        self.assertEqual(self.problems(SYNCED_CALLER, inputs=inputs), [])

    def test_ci_s_own_caller_is_graded_against_its_own_ci_yaml(self):
        root = Path(audit.__file__).resolve().parent.parent
        own = (root / audit.SELF_CALLER).read_text()
        callee = (root / audit.CALLER).read_bytes()
        api = 'repos/cplieger/ci'
        # ci's caller is its own repository's file; the ci.yaml it calls is read as ci's.
        here = f'{CI_API}/contents/.github/workflows/ci.yaml?ref={GATE_SHA}'
        base = {
            f'{api}/rules/branches/main?per_page=100&page=1': [],
            f'{api}/branches/main': {'commit': {'sha': GATE_SHA}},
            f'{api}/contents/.github/workflows/self-ci.yaml?ref={GATE_SHA}': contents(own),
            here: contents(callee),
            f'{api}/actions/workflows/self-ci.yaml': {'state': 'active'},
            f'{api}/actions/permissions': {'enabled': True, 'allowed_actions': 'all'},
        }
        prot = {
            'required_status_checks': {'checks': [{'context': 'ci / validate', 'app_id': 15368}]}
        }
        own_with = own.replace(
            '    uses: ./.github/workflows/ci.yaml\n',
            '    uses: ./.github/workflows/ci.yaml\n    with:\n      runner: x\n',
        )
        self.assertNotEqual(own_with, own)
        beside = own.replace('jobs:\n', 'jobs:\n  probe:\n    uses: ./x.yaml\n', 1)
        for answers, want in (
            (base, []),
            (
                {
                    **base,
                    f'{api}/contents/.github/workflows/self-ci.yaml?ref={GATE_SHA}': contents(
                        own_with
                    ),
                },
                [],
            ),
            (
                {
                    **base,
                    f'{api}/contents/.github/workflows/self-ci.yaml?ref={GATE_SHA}': contents(
                        beside
                    ),
                },
                ['jobs beside ci: 1 (their failure blocks no merge)'],
            ),
            ({k: v for k, v in base.items() if k != here}, ['ci.yaml at this commit is absent']),
        ):
            with self.subTest(want=want, with_=answers is not base):
                s = {'visibility': 'public', 'errors': []}
                _, reads = self.over(
                    {'answers': answers}, lambda s=s: audit.collect_gates('ci', s, {'main': prot})
                )
                self.assertEqual(s['errors'], [])
                self.assertEqual(s['gates']['main']['caller'], want)
                self.assertIn(here, reads)

    def test_a_pin_asked_for_at_once_by_several_workers_is_read_once(self):
        pin = 'd' * 40
        key = f'{CI_API}/compare/main...{pin}?per_page=1'
        sc = {
            'answers': {
                key: {'status': 'behind'},
                f'{CI_API}/contents/.github/workflows/ci.yaml?ref={pin}': contents(CALLEE_TEXT),
            },
            'slow': {key},
        }
        start = threading.Barrier(4)

        def ask():
            start.wait()
            return audit.callee_inputs(pin)

        def run():
            with ThreadPoolExecutor(max_workers=4) as pool:
                return list(pool.map(lambda _i: ask(), range(4)))

        got, reads = self.over(sc, run)
        self.assertEqual(got, [audit.callee_inputs_of(CALLEE_TEXT.decode())] * 4)
        self.assertEqual(reads.count(key), 1, reads)
        self.assertEqual(len(reads), 2, reads)

    def test_a_pin_that_is_no_ci_commit_is_not_quoted(self):
        """A 40-hex value in the sha position may be a credential, not a commit."""
        pin = 'e' * 40
        key = f'{CI_API}/compare/main...{pin}?per_page=1'
        got, _ = self.over({'answers': {}}, lambda: audit.callee_inputs(pin))
        self.assertEqual(got, 'jobs.ci uses a sha that is not a commit of cplieger/ci')
        for body in ({}, {'status': 'unknown'}, {'status': []}, []):
            with self.subTest(body=body):
                got, _ = self.over({'answers': {key: body}}, lambda: audit.callee_inputs(pin))
                self.assertIs(got, audit.API_ERROR)
                self.assertNotIn(pin, audit._callee_inputs)  # noqa: SLF001 (a failed read is not kept)


class WorkflowYaml(unittest.TestCase):
    """Workflow text read as GitHub reads it, or refused."""

    def test_every_scalar_stays_a_string(self):
        self.assertEqual(
            audit.workflow_yaml.load('on: push\nyes: 1\nx: ~\n'),
            {'on': 'push', 'yes': '1', 'x': '~'},
        )

    def test_what_it_cannot_read_as_github_does_is_refused(self):
        for text, want in (
            ('a: 1\na: 2\n', 'duplicate key'),
            ('a: &x 1\nb: *x\n', 'anchors and aliases'),
            ('a: !!str 1\n', 'explicit tags'),
            ('a: 1\n---\nb: 2\n', 'another document'),
            ('? [a]\n: 1\n', 'not a scalar'),
            ('a: [1\n', 'line 2'),
        ):
            with self.subTest(text=text):
                with self.assertRaises(audit.workflow_yaml.RefusedError) as caught:
                    audit.workflow_yaml.load(text)
                self.assertIn(want, str(caught.exception))


class Topics(unittest.TestCase):
    def topic_warnings(self, s: dict, count: int) -> list:
        s['topics'] = [f't{i}' for i in range(count)]
        _, warn, _ = audit.compliance(s)
        return [w for w in warn if 'topics' in w]

    def test_a_public_repo_wants_five_to_ten_topics(self):
        for count, want in ((0, True), (4, True), (5, False), (10, False), (11, True)):
            with self.subTest(count=count):
                got = self.topic_warnings(public_repo(), count)
                self.assertEqual(got, [f'{count} topics (want 5-10)'] if want else [])

    def test_a_private_repo_is_not_graded_on_topics(self):
        for count in (0, 11):
            with self.subTest(count=count):
                self.assertEqual(self.topic_warnings(main_only(), count), [])


if __name__ == '__main__':
    unittest.main()
