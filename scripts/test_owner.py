"""owner.py and owner.sh: the running ci's owner from context, the fixed list of
known owners, and the listing of that owner's repositories by account type."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import behind_check
import owner
import owner_fixture
import yaml

SCRIPTS = Path(__file__).resolve().parent
UNKNOWN_OWNERS = ['evil', 'cpliegerx', 'escarcelle-org', 'Cplieger', 'cplieger/ci']
# Repository names a URL or API path may and may not be built from: a path
# segment, a separator or nothing would leave the owner.
VALID_NAMES = ['ci', '.github', 'a.b_c-d', 'x' * 100]
BAD_NAMES = ['../x', 'a/b', '..', '.', '', 'a b', 'x' * 101, '../../github/docs']


class ContextOwner(unittest.TestCase):
    def test_the_owner_variable_names_the_owner(self):
        env = {'GITHUB_REPOSITORY_OWNER': 'escarcelle', 'GITHUB_REPOSITORY': 'cplieger/ci'}
        self.assertEqual(owner.context_owner(env), 'escarcelle')

    def test_without_the_owner_variable_the_repository_names_it(self):
        for env in (
            {'GITHUB_REPOSITORY': 'escarcelle/ci'},
            {'GITHUB_REPOSITORY_OWNER': '', 'GITHUB_REPOSITORY': 'escarcelle/ci'},
        ):
            with self.subTest(env):
                self.assertEqual(owner.context_owner(env), 'escarcelle')

    def test_neither_variable_is_an_error_naming_the_owner_variable(self):
        for env in ({}, {'GITHUB_REPOSITORY_OWNER': '', 'GITHUB_REPOSITORY': ''}):
            with self.subTest(env), self.assertRaises(owner.OwnerError) as caught:
                owner.context_owner(env)
            self.assertIn('GITHUB_REPOSITORY_OWNER is not set', str(caught.exception))

    def test_an_unknown_owner_is_refused_from_either_variable(self):
        cases = [
            ({'GITHUB_REPOSITORY_OWNER': n}, 'GITHUB_REPOSITORY_OWNER') for n in UNKNOWN_OWNERS
        ]
        cases += [
            ({'GITHUB_REPOSITORY': f'{n}/ci'}, 'GITHUB_REPOSITORY') for n in UNKNOWN_OWNERS[:4]
        ]
        for env, var in cases:
            with self.subTest(env), self.assertRaises(owner.OwnerError) as caught:
                owner.context_owner(env)
            self.assertIn(f'{var} names', str(caught.exception))
            self.assertIn('not one of the known owners cplieger, escarcelle', str(caught.exception))

    def test_check_owner_names_its_source(self):
        self.assertEqual(owner.check_owner('cplieger', '--owner'), 'cplieger')
        with self.assertRaises(owner.OwnerError) as caught:
            owner.check_owner('evil', '--owner')
        self.assertEqual(
            str(caught.exception),
            "--owner names 'evil', which is not one of the known owners cplieger, escarcelle",
        )
        with self.assertRaises(owner.OwnerError) as caught:
            owner.check_owner('', 'a carve-out row')
        self.assertIn('a carve-out row is empty', str(caught.exception))

    def test_an_owner_argument_is_checked_and_its_absence_reads_the_context(self):
        context = {'GITHUB_REPOSITORY_OWNER': 'cplieger'}
        self.assertEqual(owner.argument_or_context('escarcelle', '--owner', context), 'escarcelle')
        self.assertEqual(owner.argument_or_context(None, '--owner', context), 'cplieger')
        for value, env, words in (
            ('evil', context, "--owner names 'evil'"),
            ('', context, '--owner is empty'),
            (None, {'GITHUB_REPOSITORY_OWNER': 'evil'}, "GITHUB_REPOSITORY_OWNER names 'evil'"),
            (None, {}, 'GITHUB_REPOSITORY_OWNER is not set'),
        ):
            with self.subTest(value=value, env=env), self.assertRaises(owner.OwnerError) as caught:
                owner.argument_or_context(value, '--owner', env)
            self.assertIn(words, str(caught.exception))

    def test_context_repository_is_owner_slash_name_with_a_known_owner(self):
        self.assertEqual(
            owner.context_repository({'GITHUB_REPOSITORY': 'escarcelle/ci'}), 'escarcelle/ci'
        )
        for repository, words in (
            ('', 'GITHUB_REPOSITORY is not set'),
            ('cplieger', 'not <owner>/<name>'),
            ('cplieger/', 'not <owner>/<name>'),
            ('cplieger/a/b', 'not <owner>/<name>'),
            ('evil/ci', "names 'evil'"),
        ):
            with self.subTest(repository), self.assertRaises(owner.OwnerError) as caught:
                owner.context_repository({'GITHUB_REPOSITORY': repository})
            self.assertIn(words, str(caught.exception))

    def test_check_repository_is_owner_slash_name_with_a_known_owner_naming_its_source(self):
        for repository in ('cplieger/ci', 'escarcelle/ci'):
            self.assertEqual(owner.check_repository(repository, '--ci'), repository)
        for repository, words in (
            ('', "--ci is '', not <owner>/<name>"),
            ('ci', "--ci is 'ci', not <owner>/<name>"),
            ('escarcelle/', "--ci is 'escarcelle/', not"),
            ('escarcelle/ci/x', "--ci is 'escarcelle/ci/x', not"),
            ('/ci', '--ci is empty'),
            ('evil/ci', "--ci names 'evil'"),
        ):
            with self.subTest(repository), self.assertRaises(owner.OwnerError) as caught:
                owner.check_repository(repository, '--ci')
            self.assertIn(words, str(caught.exception))

    def test_check_name_takes_one_repository_name_and_refuses_a_path(self):
        for name in VALID_NAMES:
            with self.subTest(name):
                self.assertEqual(owner.check_name(name, '--repo'), name)
        for name in BAD_NAMES:
            with self.subTest(name), self.assertRaises(owner.OwnerError) as caught:
                owner.check_name(name, '--repo')
            self.assertIn(f'--repo is {name!r}, not one repository name', str(caught.exception))

    def test_check_repository_refuses_a_path_name_and_another_owner(self):
        for name in BAD_NAMES:
            with self.subTest(name), self.assertRaises(owner.OwnerError):
                owner.check_repository(f'cplieger/{name}', '--repository')
        self.assertEqual(
            owner.check_repository('escarcelle/ci', '--repository', 'escarcelle'), 'escarcelle/ci'
        )
        with self.assertRaises(owner.OwnerError) as caught:
            owner.check_repository('cplieger/ci', '--repository', 'escarcelle')
        self.assertIn("'cplieger/ci', not a repository of escarcelle", str(caught.exception))

    def test_module_owner_exits_naming_the_variable(self):
        with (
            unittest.mock.patch.dict(os.environ, clear=True),
            unittest.mock.patch.object(sys, 'argv', ['some-script.py']),
            self.assertRaises(SystemExit) as caught,
        ):
            owner.module_owner()
        self.assertIn(
            'some-script.py: GITHUB_REPOSITORY_OWNER is not set', str(caught.exception.code)
        )
        with unittest.mock.patch.dict(os.environ, {'GITHUB_REPOSITORY_OWNER': 'escarcelle'}):
            self.assertEqual(owner.module_owner(), 'escarcelle')

    def test_the_behind_check_owners_are_owner_py_s(self):
        self.assertEqual(behind_check.OWNERS, owner.KNOWN_OWNERS)


class Listing(unittest.TestCase):
    def test_account_type_reads_the_users_endpoint(self):
        api = owner_fixture.FakeApi()
        self.assertEqual(owner.account_type(api, 'cplieger'), 'User')
        self.assertEqual(owner.account_type(api, 'escarcelle'), 'Organization')
        self.assertEqual(api.paths, ['users/cplieger', 'users/escarcelle'])

    def test_an_unknown_account_type_is_an_error(self):
        for answer in ({'type': 'Bot'}, {}, None, [], {'type': None}):

            class Api:
                def get(self, path, answer=answer):
                    return answer

            with self.subTest(answer), self.assertRaises(owner.OwnerError) as caught:
                owner.account_type(Api(), 'cplieger')
            self.assertIn('neither User nor Organization', str(caught.exception))

    def test_an_unknown_owner_is_refused_before_any_read(self):
        api = owner_fixture.FakeApi()
        with self.assertRaises(owner.OwnerError):
            owner.account_type(api, 'evil')
        with self.assertRaises(owner.OwnerError):
            owner.owned_repos(api, 'evil')
        self.assertEqual(api.paths, [])

    def test_the_paths_follow_the_account_type(self):
        self.assertEqual(owner.repos_path('User', 'cplieger'), 'user/repos?affiliation=owner')
        self.assertEqual(owner.repos_path('Organization', 'escarcelle'), 'orgs/escarcelle/repos')
        self.assertEqual(owner.packages_path('User', 'cplieger'), 'users/cplieger/packages')
        self.assertEqual(
            owner.packages_path('Organization', 'escarcelle'), 'orgs/escarcelle/packages'
        )
        for fn in (owner.repos_path, owner.packages_path):
            with self.subTest(fn.__name__), self.assertRaises(owner.OwnerError):
                fn('Bot', 'cplieger')

    def test_two_owners_each_listing_holds_only_its_own_owners_repository(self):
        for name, path in owner_fixture.LISTING_PATHS.items():
            with self.subTest(name):
                api = owner_fixture.FakeApi()
                rows = owner.owned_repos(api, name)
                self.assertEqual([r['full_name'] for r in rows], [owner_fixture.OWN_REPO[name]])
                self.assertEqual(api.paths, [f'users/{name}', path])

    def test_a_row_that_cannot_be_attributed_fails_the_listing(self):
        good = owner_fixture.repo_row('cplieger', 'mine')
        for bad in (
            {**good, 'owner': None},
            {**good, 'owner': {}},
            {**good, 'owner': 'cplieger'},
            {k: v for k, v in good.items() if k != 'full_name'},
            {**good, 'full_name': 7},
            {**good, 'full_name': 'escarcelle/mine'},
            {**good, 'full_name': 'cplieger'},
            {**good, 'full_name': 'cplieger/'},
            {**good, 'full_name': 'cplieger/a/b'},
            {**good, 'full_name': 'cplieger/..'},
            {**good, 'full_name': 'cplieger/.'},
            {**good, 'full_name': 'cplieger/mine\n'},
            'cplieger/mine',
        ):
            with self.subTest(bad):
                api = owner_fixture.FakeApi(listing=[good, bad])
                with self.assertRaises(owner.OwnerError):
                    owner.owned_repos(api, 'cplieger')

    def test_owned_rows_filters_any_listing_and_refuses_an_unknown_owner(self):
        rows = owner_fixture.TWO_OWNER_LISTING
        for name, full in owner_fixture.OWN_REPO.items():
            with self.subTest(name):
                got = owner.owned_rows(rows, name)
                self.assertEqual([r['full_name'] for r in got], [full])
        for name in UNKNOWN_OWNERS:
            with self.subTest(name), self.assertRaises(owner.OwnerError):
                owner.owned_rows([owner_fixture.repo_row('evil', 'x')], name)


GH_STUB = """#!/usr/bin/env bash
printf '%s\\n' "$*" >>"$GH_LOG"
[ "$1" = api ] || exit 2
case "$2" in
  users/*)
    [ "$3 $4" = '--jq .type' ] || exit 2
    [ -n "${GH_FAIL:-}" ] && { echo 'gh: Server Error (HTTP 502)' >&2; exit 1; }
    jq -r --arg o "${2#users/}" '.[$o]' "$TYPES" ;;
  --paginate)
    [ "$#" = 3 ] || exit 2
    cat "$LISTING" ;;
  *) exit 2 ;;
esac
"""


class Shell(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='owner-sh-'))
        self.addCleanup(lambda: subprocess.run(['rm', '-rf', str(self.tmp)], check=True))
        (self.tmp / 'bin').mkdir()
        (self.tmp / 'bin' / 'gh').write_text(GH_STUB)
        (self.tmp / 'bin' / 'gh').chmod(0o755)
        (self.tmp / 'types.json').write_text(json.dumps(owner_fixture.ACCOUNT_TYPES))
        self.listing(owner_fixture.TWO_OWNER_LISTING)

    def listing(self, rows):
        (self.tmp / 'listing.json').write_text(json.dumps(rows))

    def sh(self, body: str, **env) -> subprocess.CompletedProcess:
        script = f'. {SCRIPTS}/gha-log.sh\n. {SCRIPTS}/owner.sh\n{body}'
        full = {
            'PATH': f'{self.tmp / "bin"}:{os.environ["PATH"]}',
            'GH_LOG': str(self.tmp / 'gh.log'),
            'TYPES': str(self.tmp / 'types.json'),
            'LISTING': str(self.tmp / 'listing.json'),
            **env,
        }
        return subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', script],
            env=full,
            capture_output=True,
            text=True,
            check=False,
        )

    def gh_calls(self) -> list[str]:
        log = self.tmp / 'gh.log'
        return log.read_text().splitlines() if log.exists() else []

    def test_the_shell_list_is_owner_py_s(self):
        res = self.sh('printf "%s\\n" "${KNOWN_OWNERS[@]}"')
        self.assertEqual(tuple(res.stdout.split()), owner.KNOWN_OWNERS)

    def test_owner_known_accepts_only_the_list_and_names_its_source(self):
        for name in owner.KNOWN_OWNERS:
            self.assertEqual(self.sh(f'owner_known {name} src').returncode, 0)
        for name in UNKNOWN_OWNERS:
            with self.subTest(name):
                res = self.sh(f"owner_known '{name}' github.repository_owner")
                self.assertEqual(res.returncode, 1)
                self.assertEqual(
                    res.stderr,
                    f'::error::github.repository_owner names {name}, which is not one of the '
                    'known owners cplieger, escarcelle\n',
                )
        res = self.sh("owner_known '' github.repository_owner")
        self.assertEqual(res.returncode, 1)
        self.assertIn('::error::github.repository_owner is empty', res.stderr)

    def test_ci_owner_reads_the_context(self):
        for env, want in (
            (
                {'GITHUB_REPOSITORY_OWNER': 'escarcelle', 'GITHUB_REPOSITORY': 'cplieger/ci'},
                'escarcelle',
            ),
            ({'GITHUB_REPOSITORY': 'escarcelle/ci'}, 'escarcelle'),
            ({'GITHUB_REPOSITORY_OWNER': '', 'GITHUB_REPOSITORY': 'cplieger/ci'}, 'cplieger'),
        ):
            with self.subTest(env):
                res = self.sh('o=$(ci_owner); echo "got $o"', **env)
                self.assertEqual((res.returncode, res.stdout), (0, f'got {want}\n'))

    def test_ci_owner_fails_naming_the_variable(self):
        for env, words in (
            ({}, 'is empty'),
            ({'GITHUB_REPOSITORY_OWNER': '', 'GITHUB_REPOSITORY': ''}, 'is empty'),
            ({'GITHUB_REPOSITORY_OWNER': 'evil'}, 'names evil'),
            ({'GITHUB_REPOSITORY': 'evil/ci'}, 'names evil'),
        ):
            with self.subTest(env):
                res = self.sh('o=$(ci_owner); echo "got $o"', **env)
                self.assertEqual((res.returncode, res.stdout), (1, ''))
                self.assertIn(
                    f'::error::GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY) {words}', res.stderr
                )

    def test_owner_repo_accepts_only_a_repository_of_its_owner(self):
        for name, full in owner_fixture.OWN_REPO.items():
            with self.subTest(name):
                self.assertEqual(self.sh(f'owner_repo {name} {full}').returncode, 0)
        for repo in (
            'mine',
            'escarcelle/mine',
            'evil/mine',
            'cplieger/',
            'cplieger/a/b',
            'cplieger/a b',
            'cplieger/.',
            'cplieger/..',
            'cplieger/../x',
            'cplieger/../../github/docs',
        ):
            with self.subTest(repo):
                res = self.sh(f"owner_repo cplieger '{repo}'")
                self.assertEqual(res.returncode, 1)
                self.assertEqual(
                    res.stderr,
                    f'::error::{repo} is not <owner>/<name> under cplieger, the owner this ci '
                    'serves\n',
                )
        res = self.sh('owner_repo evil evil/mine')
        self.assertEqual(res.returncode, 1)
        self.assertIn('::error::owner names evil', res.stderr)

    def test_repo_name_takes_one_repository_name_and_refuses_a_path(self):
        for name in VALID_NAMES:
            with self.subTest(name):
                self.assertEqual(self.sh(f"repo_name '{name}' REPO").returncode, 0)
        for name in BAD_NAMES:
            with self.subTest(name):
                res = self.sh(f"repo_name '{name}' REPO")
                self.assertEqual(res.returncode, 1)
                self.assertEqual(
                    res.stderr,
                    f'::error::REPO is {name or "empty"}, not one repository name (letters, '
                    'digits, ".", "_" and "-", never "." or "..")\n',
                )

    def test_the_shell_name_rule_is_owner_py_s(self):
        self.assertIn('[A-Za-z0-9._-]{1,100}', owner.REPOSITORY_NAME.pattern)
        self.assertIn('^[A-Za-z0-9._-]{1,100}$', (SCRIPTS / 'owner.sh').read_text())

    def test_owner_repos_path_follows_the_account_type(self):
        for name, want in (
            ('cplieger', 'user/repos?per_page=100&affiliation=owner'),
            ('escarcelle', 'orgs/escarcelle/repos?per_page=100'),
        ):
            with self.subTest(name):
                res = self.sh(f'owner_repos_path {name}')
                self.assertEqual((res.returncode, res.stdout), (0, want + '\n'))
        self.assertEqual(
            self.gh_calls(), ['api users/cplieger --jq .type', 'api users/escarcelle --jq .type']
        )

    def test_owner_repos_path_fails_on_an_unknown_type_or_a_failed_read(self):
        (self.tmp / 'types.json').write_text(json.dumps({'cplieger': 'Bot'}))
        res = self.sh('p=$(owner_repos_path cplieger); echo "got $p"')
        self.assertEqual((res.returncode, res.stdout), (1, ''))
        self.assertIn(
            '::error::users/cplieger answers type Bot, neither User nor Organization', res.stderr
        )
        res = self.sh('p=$(owner_repos_path cplieger); echo "got $p"', GH_FAIL='1')
        self.assertEqual((res.returncode, res.stdout), (1, ''))
        self.assertIn('HTTP 502', res.stderr)

    def test_two_owners_owner_repos_lists_only_its_own_owners_repository(self):
        for name, path in (
            ('cplieger', 'user/repos?per_page=100&affiliation=owner'),
            ('escarcelle', 'orgs/escarcelle/repos?per_page=100'),
        ):
            with self.subTest(name):
                (self.tmp / 'gh.log').unlink(missing_ok=True)
                res = self.sh(f'owner_repos {name} | jq -r .full_name')
                self.assertEqual(
                    (res.returncode, res.stdout), (0, owner_fixture.OWN_REPO[name] + '\n')
                )
                self.assertEqual(self.gh_calls()[1].split()[:3], ['api', '--paginate', path])

    def test_a_redefined_owner_read_makes_both_reads(self):
        res = self.sh(
            'owner_read() { printf "read %s\\n" "$*" >>"$GH_LOG"; gh api "$@"; }\n'
            'owner_repos escarcelle | jq -r .full_name'
        )
        self.assertEqual((res.returncode, res.stdout), (0, 'escarcelle/theirs\n'))
        self.assertEqual(
            self.gh_calls(),
            [
                'read users/escarcelle --jq .type',
                'api users/escarcelle --jq .type',
                'read --paginate orgs/escarcelle/repos?per_page=100',
                'api --paginate orgs/escarcelle/repos?per_page=100',
            ],
        )

    def test_owner_repos_refuses_an_unknown_owner_without_a_read(self):
        res = self.sh('owner_repos evil')
        self.assertEqual(res.returncode, 1)
        self.assertIn('::error::owner names evil', res.stderr)
        self.assertEqual(self.gh_calls(), [])

    def test_owner_repos_stops_when_the_type_read_fails(self):
        res = self.sh('owner_repos cplieger', GH_FAIL='1')
        self.assertEqual((res.returncode, res.stdout), (1, ''))
        self.assertEqual(self.gh_calls(), ['api users/cplieger --jq .type'])

    def test_a_row_that_cannot_be_attributed_fails_owner_repos(self):
        good = owner_fixture.repo_row('cplieger', 'mine')
        for bad in (
            {**good, 'owner': None},
            {k: v for k, v in good.items() if k != 'full_name'},
            {**good, 'full_name': 'escarcelle/mine'},
            {**good, 'full_name': 'cplieger/'},
            {**good, 'full_name': 'cplieger/..'},
            {**good, 'full_name': 'cplieger/.'},
            {**good, 'full_name': 'cplieger/mine\n'},
        ):
            with self.subTest(bad):
                self.listing([good, bad])
                res = self.sh('owner_repos cplieger >/dev/null')
                self.assertNotEqual(res.returncode, 0)


ROOT = SCRIPTS.parent
# Each script that reads the running ci's owner or repository from the context, with
# its arguments and the variable its refusal names.
CONTEXT_READERS = {
    'actions/render-hub-overview/render-hub-overview.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/apply-rulesets.sh': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/audit.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/classify-repos.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/community_data_refresh.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/dispatch_scans.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/ghcr_retention.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/gremlins-prepare.sh': (['cplieger/mine'], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/inventory-corpus.sh': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/links-body.py': (['--report', 'r.md', '--run-url', 'u'], 'GITHUB_REPOSITORY'),
    'scripts/promote.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/rebuild-stale.sh': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/release_maintenance.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/sync-files.py': ([], 'GITHUB_REPOSITORY_OWNER'),
    'scripts/sync-hub-overviews.py': ([], 'GITHUB_REPOSITORY_OWNER'),
}
CONTEXT_READ = (
    r'owner\.(module_owner|context_owner|context_repository|argument_or_context)\(|\$\(ci_owner\)'
)
COMPOSED_OWNER_PATH = r'affiliation=owner|cplieger/\$\{?|cplieger/\{'


def git_grep(pattern: str, *paths: str) -> list[str]:
    """`path:line:text` hits of the tracked files; a failed grep fails the test."""
    done = subprocess.run(
        ['git', '-C', str(ROOT), 'grep', '-nE', pattern, '--', *paths],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode not in (0, 1):
        raise AssertionError(f'git grep failed: {done.stderr}')
    return done.stdout.splitlines()


def is_test_file(path: str) -> bool:
    return (
        path.startswith(('scripts/test', 'scripts/testdata/')) or path == 'scripts/owner_fixture.py'
    )


class Scope(unittest.TestCase):
    def test_no_composed_owner_path(self):
        """Outside the tests, the only owner path is owner.py's and owner.sh's user arm."""
        arms = set()
        for hit in git_grep(COMPOSED_OWNER_PATH, '.github', 'scripts', 'actions'):
            path, _, text = hit.split(':', 2)
            if is_test_file(path):
                continue
            with self.subTest(hit):
                self.assertIn(path, ('scripts/owner.py', 'scripts/owner.sh'))
                self.assertIn('affiliation=owner', text)
                self.assertNotIn('cplieger/', text)
            arms.add(path)
        self.assertEqual(arms, {'scripts/owner.py', 'scripts/owner.sh'})

    def test_every_context_reader_is_listed(self):
        found = set()
        for hit in git_grep(CONTEXT_READ, 'scripts', 'actions'):
            path = hit.split(':', 1)[0]
            if not is_test_file(path) and path not in ('scripts/owner.py', 'scripts/owner.sh'):
                found.add(path)
        self.assertEqual(found, set(CONTEXT_READERS))

    def test_every_script_needs_the_owner(self):
        """Run outside Actions with neither variable set, each script exits non-zero
        naming the variable, with no gh call and no clone: there is no fallback owner."""
        base = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith('GITHUB_') and k not in ('GH_TOKEN', 'GH_HOST')
        }
        for path, (args, variable) in CONTEXT_READERS.items():
            run = ['bash'] if path.endswith('.sh') else ['python3']
            tmp = Path(tempfile.mkdtemp(prefix='owner-ctx-'))
            self.addCleanup(subprocess.run, ['rm', '-rf', str(tmp)], check=True)
            (tmp / 'scripts').symlink_to(SCRIPTS)
            (tmp / 'r.md').write_text('')
            (tmp / 'bin').mkdir()
            (tmp / 'bin' / 'gh').write_text('#!/bin/sh\necho "gh $*" >>"$GH_LOG"\nexit 1\n')
            (tmp / 'bin' / 'gh').chmod(0o755)
            env = {
                **base,
                'PATH': f'{tmp / "bin"}:{base["PATH"]}',
                'GH_LOG': str(tmp / 'gh.log'),
                'GITHUB_OUTPUT': str(tmp / 'output'),
            }
            with self.subTest(path):
                done = subprocess.run(
                    [*run, str(ROOT / path), *args],
                    cwd=tmp,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=60,
                    check=False,
                )
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(f'{variable} ', done.stderr)
                self.assertIn('is unknown', done.stderr)
                self.assertNotIn('cplieger', done.stderr + done.stdout)
                self.assertFalse((tmp / 'gh.log').exists(), 'a gh call before the refusal')
                self.assertFalse((tmp / 'source').exists())


class AccountHolder(unittest.TestCase):
    def test_every_workflow_assignee_is_the_account_holder(self):
        """An ASSIGNEE from the context names an organization after a move, which
        GitHub cannot assign; each one is the fixed person instead."""
        found = []
        for path in sorted((SCRIPTS.parent / '.github' / 'workflows').glob('*.y*ml')):
            text = path.read_text()
            doc = yaml.safe_load(text) or {}
            for job_name, job in (doc.get('jobs') or {}).items():
                envs = [job.get('env') or {}]
                envs += [step.get('env') or {} for step in job.get('steps') or []]
                for env in envs:
                    if 'ASSIGNEE' in env:
                        found.append(path.name)
                        with self.subTest(path.name, job=job_name):
                            self.assertEqual(env['ASSIGNEE'], owner.ACCOUNT_HOLDER)
            with self.subTest(path.name, what='--assignee'):
                for value in re.findall(r'--assignee\s+(\S+)', text):
                    self.assertEqual(value, '"$ASSIGNEE"')
        self.assertEqual(
            sorted(found), ['behind-check.yaml', 'notify-failure.yaml', 'renovate-heartbeat.yaml']
        )


WORKFLOWS = SCRIPTS.parent / '.github' / 'workflows'
CHECK_STEP = 'Check the repository input'


def checks_out_the_input(step: dict) -> bool:
    return 'inputs.repository' in str((step.get('with') or {}).get('repository', ''))


def written_after_the_check(jobs: dict, name: str, output: str) -> bool:
    """Whether job `name` has CHECK_STEP and its `output` comes from a later step."""
    steps = jobs[name].get('steps') or []
    check = [i for i, s in enumerate(steps) if s.get('name') == CHECK_STEP]
    source = re.fullmatch(
        r'\$\{\{ steps\.([\w-]+)\.outputs\.[\w-]+ \}\}',
        str((jobs[name].get('outputs') or {}).get(output, '')),
    )  # fmt: skip
    writers = [i for i, s in enumerate(steps) if source and s.get('id') == source[1]]
    return bool(check and writers and writers[0] > check[0])


# Function names are case-insensitive (actions/runner ExpressionParser ExtensionFunctions).
STATUS_FUNCTION = re.compile(r'\b(success|always|cancelled|failure)\s*\(\s*\)', re.IGNORECASE)


def checked(jobs: dict, name: str) -> bool:
    """Whether job `name` runs only once CHECK_STEP passed, in it or in a job it needs.

    Any status function in an `if` drops the implicit success() (GitHub "Status check
    functions"). Beyond a plain `success() && ...` conjunction such a job can run after
    a failed need, so it counts only when its `if`, a conjunction, requires
    `needs.<job>.outputs.<output> != ''` of an output that job writes after its check."""
    job = jobs[name]
    if any(s.get('name') == CHECK_STEP for s in job.get('steps') or []):
        return True
    needs = job.get('needs') or []
    needs = [needs] if isinstance(needs, str) else needs
    condition = str(job.get('if', ''))
    expression = re.fullmatch(r'\s*\$\{\{(.*)\}\}\s*', condition, re.DOTALL)
    conjuncts = (expression[1] if expression else condition).split('&&')
    status = [m[1].lower() for m in STATUS_FUNCTION.finditer(condition)]
    implicit = (
        status == ['success']
        and '||' not in condition
        and any(STATUS_FUNCTION.fullmatch(c.strip()) for c in conjuncts)
    )
    if status and not implicit:
        return '||' not in condition and any(
            need in needs and written_after_the_check(jobs, need, output)
            for need, output in re.findall(r"needs\.([\w-]+)\.outputs\.([\w-]+) != ''", condition)
        )  # fmt: skip
    return any(checked(jobs, n) for n in needs)


class RepositoryInput(unittest.TestCase):
    """A workflow that checks out a caller-named repository checks the name first."""

    def test_every_checkout_of_a_caller_named_repository_follows_the_check(self):
        found = []
        for path in sorted(WORKFLOWS.glob('*.y*ml')):
            jobs = (yaml.safe_load(path.read_text()) or {}).get('jobs') or {}
            for name, job in jobs.items():
                steps = job.get('steps') or []
                for i, step in enumerate(steps):
                    if not checks_out_the_input(step):
                        continue
                    found.append(f'{path.name}:{name}')
                    with self.subTest(path.name, job=name, step=step.get('name')):
                        own = [j for j, s in enumerate(steps) if s.get('name') == CHECK_STEP]
                        if own:
                            self.assertLess(own[0], i)
                            check = steps[own[0]]
                            self.assertEqual(check['if'], "${{ inputs.repository != '' }}")
                            self.assertEqual(check['env']['REPOSITORY'], '${{ inputs.repository }}')
                            self.assertFalse(
                                [s for s in steps[: own[0]] if 'checkout' in s.get('uses', '')
                                 and s.get('with', {}).get('path') != '.cplieger-ci'],
                            )  # fmt: skip
                        else:
                            self.assertTrue(checked(jobs, name), 'no check in the job or its needs')
        self.assertEqual(
            sorted(set(found)),
            [
                'deadset-ci.yaml:analyze',
                'go-os-ci.yaml:validate',
                'perf-ci.yaml:build',
                'perf-ci.yaml:compare',
                'perf-ci.yaml:plan',
                'perf-measure.yaml:measure',
            ],
        )

    def test_a_job_that_runs_after_a_failed_check_is_not_checked(self):
        jobs = yaml.safe_load((WORKFLOWS / 'perf-ci.yaml').read_text())['jobs']
        self.assertIn("needs.plan.outputs.set != ''", jobs['compare']['if'])
        self.assertTrue(checked(jobs, 'compare'))
        for condition, want in (
            ("${{ !cancelled() && needs.plan.outputs.set != '' }}", True),
            ("${{ needs.plan.outputs.set != '' }}", True),
            ("${{ !cancelled() && inputs.mode == 'gate' }}", False),
            ("${{ always() && needs.measure.outputs.set != '' }}", False),
            ("${{ always() && needs.plan.outputs.sha != '' }}", True),
            ("${{ failure() || needs.plan.outputs.set != '' }}", False),
            ('${{ cancelled() }}', False),
            ("${{ success() || inputs.mode == 'gate' }}", False),
            ('${{ !success() }}', False),
            ("${{ success() && needs.plan.outputs.set != '' }}", True),
            ("${{ success() && inputs.mode == 'gate' }}", True),
            ('${{ Success() && !Always() }}', False),
            ("${{ ALWAYS ( ) && inputs.mode == 'gate' }}", False),
            ("success() && inputs.mode == 'gate'", True),
        ):
            with self.subTest(condition):
                changed = {**jobs, 'compare': {**jobs['compare'], 'if': condition}}
                self.assertEqual(checked(changed, 'compare'), want)
        steps = jobs['plan']['steps']
        early = {**jobs['plan'], 'steps': [{'id': 'plan'}, *steps]}
        self.assertFalse(checked({**jobs, 'plan': early}, 'compare'))
        self.assertFalse(checked({**jobs, 'plan': {**jobs['plan'], 'outputs': {}}}, 'compare'))

    def run_check(self, workflow: str, job: str, repository: str, owner_: str):
        step = next(
            s for s in yaml.safe_load((WORKFLOWS / workflow).read_text())['jobs'][job]['steps']
            if s.get('name') == CHECK_STEP
        )  # fmt: skip
        return subprocess.run(
            ['bash', '-c', step['run']],
            env={
                'PATH': os.environ['PATH'],
                'CI_TOOLS': str(SCRIPTS),
                'REPOSITORY': repository,
                'GITHUB_REPOSITORY_OWNER': owner_,
                'GITHUB_REPOSITORY': f'{owner_}/ci',
            },
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_check_takes_only_a_repository_of_the_caller_s_owner(self):
        for workflow, job in (
            ('deadset-ci.yaml', 'analyze'),
            ('go-os-ci.yaml', 'validate'),
            ('perf-ci.yaml', 'plan'),
            ('perf-measure.yaml', 'measure'),
        ):
            for name, own in owner_fixture.OWN_REPO.items():
                other = next(f for o, f in owner_fixture.OWN_REPO.items() if o != name)
                with self.subTest(workflow, owner=name):
                    done = self.run_check(workflow, job, own, name)
                    self.assertEqual((done.returncode, done.stderr), (0, ''))
                for repository in (
                    other,
                    'evil/mine',
                    f'{name}/../x',
                    f'{name}/../../github/docs',
                    f'{name}/a/b',
                    f'{name}/..',
                    f'{name}/.',
                    f'{name}/',
                    'mine',
                ):
                    with self.subTest(workflow, owner=name, repository=repository):
                        done = self.run_check(workflow, job, repository, name)
                        self.assertEqual(done.returncode, 1)
                        self.assertIn(
                            f'::error::{repository} is not <owner>/<name> under {name}',
                            done.stderr,
                        )
            with self.subTest(workflow, owner='evil'):
                done = self.run_check(workflow, job, 'evil/mine', 'evil')
                self.assertEqual(done.returncode, 1)
                self.assertIn('names evil, which is not one of the known owners', done.stderr)


if __name__ == '__main__':
    unittest.main()
