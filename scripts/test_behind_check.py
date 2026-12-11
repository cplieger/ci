"""scripts/behind_check.py over local git fixtures and an in-memory issue tracker.

Both copies are bare repositories under a fixture forge that git reaches through
`url.<forge>.insteadOf https://github.com/`, so the script fetches the primary at
the URL it builds for GitHub. Each run clones the org copy whole, as the
workflow's checkout does.

Run: python3 -m unittest discover -s scripts -p 'test_behind_check.py'
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

import behind_check
import ghrest

ORG = 'escarcelle/ci'
PRIMARY = 'cplieger/ci'
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


class FakeGitHub:
    """The REST calls the check and the tracker make, over issues kept in memory."""

    def __init__(self):
        self.issues: list[dict] = []
        self.comments: list[tuple[int, str]] = []
        self.calls: list[str] = []

    def __call__(self, args, stdin=None, timeout=None):
        method, path, i = 'GET', '', 2
        while i < len(args):
            if args[i] in ('-X', '-H', '--input'):
                method = args[i + 1] if args[i] == '-X' else method
                i += 2
            else:
                path, i = args[i], i + 1
        route = urlsplit(path).path.lstrip('/')
        self.calls.append(f'{method} {route}')
        body = json.loads(stdin) if stdin else None
        status, doc = self.answer(method, route, body)
        out = f'HTTP/2.0 {status} X\r\nContent-Type: application/json\r\n\r\n{json.dumps(doc)}'
        return subprocess.CompletedProcess(args, 0 if status < 400 else 1, out.encode(), b'')

    def answer(self, method, route, body):
        parts = route.split('/')
        if route == f'repos/{ORG}' and method == 'GET':
            return 200, {'default_branch': 'main', 'has_issues': True}
        if route == f'repos/{ORG}/labels':
            return 201, {}
        if route == f'repos/{ORG}/issues' and method == 'GET':
            return 200, [i for i in self.issues if i['state'] == 'open']
        if route == f'repos/{ORG}/issues' and method == 'POST':
            issue = {
                'number': len(self.issues) + 1,
                'state': 'open',
                'title': body['title'],
                'body': body['body'],
                'labels': [{'name': n} for n in body['labels']],
            }
            self.issues.append(issue)
            return 201, issue
        if parts[-1] == 'comments':
            self.comments.append((int(parts[-2]), body['body']))
            return 201, {}
        if method == 'PATCH':
            self.issues[int(parts[-1]) - 1].update(body)
            return 200, {}
        return 404, {'message': f'unexpected {method} {route}'}

    def open_issues(self) -> list[dict]:
        return [i for i in self.issues if i['state'] == 'open']


class BehindCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.forge = self.tmp / 'forge'
        self.dates = iter(f'2026-12-{day:02d}T10:00:00Z' for day in range(1, 29))
        self.enterContext(
            unittest.mock.patch.dict(
                os.environ,
                {
                    'GIT_CONFIG_GLOBAL': '/dev/null',
                    'GIT_CONFIG_NOSYSTEM': '1',
                    'GIT_CONFIG_COUNT': '1',
                    'GIT_CONFIG_KEY_0': f'url.{self.forge}/.insteadOf',
                    'GIT_CONFIG_VALUE_0': 'https://github.com/',
                    'GIT_AUTHOR_NAME': 'Test',
                    'GIT_AUTHOR_EMAIL': 'test@example.invalid',
                    'GIT_COMMITTER_NAME': 'Test',
                    'GIT_COMMITTER_EMAIL': 'test@example.invalid',
                },
            )
        )
        self.github = FakeGitHub()
        self.enterContext(unittest.mock.patch.object(ghrest.DEFAULT, 'run', self.github))
        self.runs = 0
        self.primary = self.clone_of(PRIMARY, init=True)
        self.commit(self.primary, 'seed.txt', 'feat: the seed')
        self.push(self.primary)
        self.seed = self.head(self.primary)
        self.org = self.clone_of(ORG, init=True)
        self.git(self.org, 'fetch', '-q', str(self.forge / f'{PRIMARY}.git'), 'main')
        self.git(self.org, 'reset', '-q', '--hard', 'FETCH_HEAD')
        self.push(self.org)

    # ── fixture helpers ─────────────────────────────────────────────────────

    def git(self, cwd: Path, *args: str) -> str:
        return subprocess.run(
            ['git', '-C', str(cwd), *args], capture_output=True, text=True, check=True
        ).stdout.strip()

    def clone_of(self, repo: str, *, init=False) -> Path:
        bare = self.forge / f'{repo}.git'
        work = self.tmp / 'work' / repo
        if init:
            subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(bare)], check=True)
            subprocess.run(['git', 'init', '-q', '-b', 'main', str(work)], check=True)
            self.git(work, 'remote', 'add', 'origin', str(bare))
        return work

    def commit(self, work: Path, name: str, subject: str, body: str = '') -> str:
        (work / name).write_text(f'{subject}\n')
        self.git(work, 'add', name)
        return self.commit_staged(work, subject, body)

    def commit_staged(self, work: Path, subject: str, body: str = '') -> str:
        date = next(self.dates)
        env = {**os.environ, 'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date}
        message = f'{subject}\n\n{body}' if body else subject
        subprocess.run(['git', '-C', str(work), 'commit', '-q', '-m', message], env=env, check=True)
        return self.head(work)

    def head(self, work: Path) -> str:
        return self.git(work, 'rev-parse', 'HEAD')

    def push(self, work: Path) -> None:
        self.git(work, 'push', '-q', 'origin', 'HEAD:main')

    def squash_into_org(self, subject: str, body: str = '') -> None:
        """A squash merge pull request bringing the primary's head into the org copy."""
        self.git(self.org, 'fetch', '-q', str(self.forge / f'{PRIMARY}.git'), 'main')
        self.git(self.org, 'merge', '-q', '--squash', 'FETCH_HEAD')
        self.commit_staged(self.org, subject, body)
        self.push(self.org)

    def run_check(self, repo: str = ORG, *, depth: int | None = None):
        self.runs += 1
        checkout = self.tmp / f'checkout-{self.runs}'
        shallow = ['--depth', str(depth)] if depth else []
        url = f'file://{self.forge}/{ORG}.git'
        subprocess.run(['git', 'clone', '-q', *shallow, url, str(checkout)], check=True)
        summary = self.tmp / f'summary-{self.runs}.md'
        argv = ['--repo', repo, '--repo-dir', str(checkout), '--run-url', 'https://run.invalid/1']
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = behind_check.main([*argv, '--summary-file', str(summary)], now=NOW)
        text = summary.read_text() if summary.exists() else ''
        return code, out.getvalue(), err.getvalue(), text

    def issue(self) -> dict:
        (issue,) = self.github.open_issues()
        return issue

    # ── acceptance cases ────────────────────────────────────────────────────

    def test_a_primary_commit_opens_the_issue_listing_it_with_a_working_compare_link(self):
        sha = self.commit(self.primary, 'a.txt', 'fix: the primary change')
        self.push(self.primary)
        code, _, _, _ = self.run_check()
        self.assertEqual(code, 0)
        issue = self.issue()
        self.assertEqual(issue['title'], 'Behind cplieger/ci by 1 commit')
        self.assertEqual(
            [lab['name'] for lab in issue['labels']], ['behind-check', 'auto-generated']
        )
        self.assertIn(
            f'- `fix: the primary change` ([{sha[:7]}](https://github.com/{PRIMARY}/commit/{sha}), 2026-12-02)',
            issue['body'],
        )
        self.assertIn('The oldest landed 2026-12-02, 8 days ago.', issue['body'])
        link = f'https://github.com/{PRIMARY}/compare/{self.seed}...{sha}'
        self.assertIn(f']({link})', issue['body'])
        # The link works on the primary: both ends exist there and the start precedes the head.
        bare = self.forge / f'{PRIMARY}.git'
        self.git(bare, 'merge-base', '--is-ancestor', self.seed, sha)

    def test_a_squash_merge_naming_the_range_closes_the_issue(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        self.run_check()
        self.assertEqual(len(self.github.open_issues()), 1)
        head = self.head(self.primary)
        self.squash_into_org('chore: merge personal', f'Merges personal {self.seed}..{head}')
        code, out, _, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(self.github.open_issues(), [])
        self.assertEqual(self.github.issues[0]['state'], 'closed')
        self.assertIn(f'{PRIMARY}: 0 commits not merged into {ORG}', out)

    def test_after_a_named_merge_the_compare_link_starts_at_the_range_end(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        end = self.head(self.primary)
        self.squash_into_org(
            'chore: merge personal', f'Merges personal {self.seed[:12]}..{end[:12]}'
        )
        later = self.commit(self.primary, 'b.txt', 'fix: later')
        self.push(self.primary)
        self.run_check()
        issue = self.issue()
        self.assertEqual(issue['title'], 'Behind cplieger/ci by 1 commit')
        self.assertIn(f'/compare/{end}...{later})', issue['body'])
        self.assertIn(f'Merges personal {end}..{later}', issue['body'])

    def test_a_squash_of_two_commits_with_no_range_line_leaves_both_counted(self):
        one = self.commit(self.primary, 'a.txt', 'fix: one')
        two = self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        self.squash_into_org('chore: merge personal')
        code, out, _, summary = self.run_check()
        self.assertEqual(code, 0)
        issue = self.issue()
        self.assertEqual(issue['title'], 'Behind cplieger/ci by 2 commits')
        self.assertIn(f'[{one[:7]}]', issue['body'])
        self.assertIn(f'[{two[:7]}]', issue['body'])
        self.assertIn(f'{PRIMARY}: 2 commits not merged into {ORG}', out)
        self.assertIn('2 commits on cplieger/ci not merged into escarcelle/ci.', summary)

    def test_a_cherry_picked_commit_counts_as_merged_by_its_patch(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        self.git(self.org, 'fetch', '-q', str(self.forge / f'{PRIMARY}.git'), 'main')
        self.git(self.org, 'cherry-pick', 'FETCH_HEAD')
        self.push(self.org)
        code, out, _, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(self.github.open_issues(), [])
        self.assertIn(f'{PRIMARY}: 0 commits not merged into {ORG}', out)

    def test_an_org_only_commit_appears_in_the_summary_and_opens_no_issue(self):
        sha = self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        code, out, _, summary = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(self.github.issues, [])
        self.assertIn('### Commits of escarcelle/ci since the last merge', summary)
        self.assertIn(
            f'- `feat: org only` ([{sha[:7]}](https://github.com/{ORG}/commit/{sha})', summary
        )
        self.assertIn(f'{ORG}: 1 commit of its own since the last merge', out)

    def test_org_commits_before_the_last_merge_drop_out_and_later_ones_show_in_the_issue(self):
        self.commit(self.org, 'early.txt', 'feat: before the merge')
        self.push(self.org)
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        end = self.head(self.primary)
        self.squash_into_org('chore: merge personal', f'Merges personal {self.seed}..{end}')
        self.commit(self.org, 'late.txt', 'feat: after the merge')
        self.push(self.org)
        self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        _, out, _, _ = self.run_check()
        body = self.issue()['body']
        self.assertIn('`feat: after the merge`', body)
        self.assertNotIn('before the merge', body)
        self.assertIn(f'{ORG}: 1 commit of its own since the last merge', out)

    def test_the_log_states_both_counts(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        _, out, _, _ = self.run_check()
        self.assertIn(f'- {PRIMARY}: 1 commit not merged into {ORG}\n', out)
        self.assertIn(f'- {ORG}: 1 commit of its own since the last merge\n', out)

    def test_a_range_line_the_primary_cannot_resolve_warns_and_leaves_its_commits_counted(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        self.squash_into_org('chore: merge personal', 'Merges personal 1234567..89abcde')
        code, out, _, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn('::warning::', out)
        self.assertIn('does not resolve', out)
        self.assertEqual(self.issue()['title'], 'Behind cplieger/ci by 2 commits')

    # ── refusals ────────────────────────────────────────────────────────────

    def test_no_merge_base_fails_naming_the_seed_rule(self):
        unrelated = self.tmp / 'unrelated'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(unrelated)], check=True)
        self.commit(unrelated, 'x.txt', 'feat: a git init copy')
        self.git(unrelated, 'push', '-q', '--force', str(self.forge / f'{ORG}.git'), 'HEAD:main')
        code, _, err, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn('::error::escarcelle/ci shares no history with cplieger/ci', err)
        self.assertIn('never from a git init copy', err)
        self.assertEqual(self.github.issues, [])

    def test_a_shallow_checkout_fails(self):
        self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        code, _, err, _ = self.run_check(depth=1)
        self.assertEqual(code, 1)
        self.assertIn('is a shallow checkout', err)

    def test_a_third_owner_fails_before_any_read(self):
        code, _, err, _ = self.run_check('someone/ci')
        self.assertEqual(code, 1)
        self.assertIn('::error::someone is not one of the owners this check knows', err)
        self.assertEqual(self.github.calls, [])

    def test_the_primary_owners_own_run_exits_at_once(self):
        self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        code, out, _, summary = self.run_check(PRIMARY)
        self.assertEqual(code, 0)
        self.assertIn('::notice::cplieger/ci is the primary copy, so it is behind nothing', out)
        self.assertEqual((self.github.calls, summary), ([], ''))

    def test_the_config_names_one_of_the_known_owners_as_primary(self):
        self.assertIn(behind_check.primary_of(behind_check.CONFIG), behind_check.OWNERS)
        bad = self.tmp / 'bad.json'
        bad.write_text('{"primary": "someone"}')
        with self.assertRaisesRegex(behind_check.CheckError, 'names .someone. as primary'):
            behind_check.primary_of(bad)


if __name__ == '__main__':
    unittest.main()
