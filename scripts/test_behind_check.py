"""scripts/behind_check.py over local git fixtures and an in-memory issue tracker.

Both copies are bare repositories under a fixture forge that git reaches through
`url.<forge>.insteadOf https://github.com/`, so the script fetches the primary at
the URL it builds for GitHub. Each run clones the checked copy whole, as the
workflow's checkout does. The fixtures write their own config, and every case
runs in both directions.

Run: python3 -m unittest discover -s scripts -p 'test_behind_check.py'
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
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

ROOT = Path(__file__).resolve().parent.parent
SHIPPED = ROOT / 'configs' / 'behind-check.json'
WORKFLOW = ROOT / '.github' / 'workflows' / 'behind-check.yaml'
NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


class FakeGitHub:
    """The REST calls the check and the tracker make, over issues kept in memory."""

    def __init__(self, repo: str):
        self.repo = repo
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
        if route == f'repos/{self.repo}' and method == 'GET':
            return 200, {'default_branch': 'main', 'has_issues': True}
        if route == f'repos/{self.repo}/labels':
            return 201, {}
        if route == f'repos/{self.repo}/issues' and method == 'GET':
            return 200, [i for i in self.issues if i['state'] == 'open']
        if route == f'repos/{self.repo}/issues' and method == 'POST':
            issue = {
                'number': len(self.issues) + 1,
                'state': 'open',
                'title': body['title'],
                'body': body['body'],
                'labels': [{'name': n} for n in body['labels']],
                'assignees': [{'login': n} for n in body.get('assignees', [])],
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
    ORG = 'escarcelle/ci'
    PRIMARY = 'cplieger/ci'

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
        self.config = self.tmp / 'behind-check.json'
        self.set_primary(self.PRIMARY)
        self.enterContext(unittest.mock.patch.object(behind_check, 'CONFIG', self.config))
        self.github = FakeGitHub(self.ORG)
        self.enterContext(unittest.mock.patch.object(ghrest.DEFAULT, 'run', self.github))
        self.runs = 0
        self.primary = self.clone_of(self.PRIMARY, init=True)
        self.commit(self.primary, 'seed.txt', 'feat: the seed')
        self.push(self.primary)
        self.seed = self.head(self.primary)
        self.org = self.clone_of(self.ORG, init=True)
        self.git(self.org, 'fetch', '-q', str(self.forge / f'{self.PRIMARY}.git'), 'main')
        self.git(self.org, 'reset', '-q', '--hard', 'FETCH_HEAD')
        self.push(self.org)

    # ── fixture helpers ─────────────────────────────────────────────────────

    def set_primary(self, repo: str, floor: str | None = None) -> None:
        owner, _, name = repo.partition('/')
        doc = {'primary': owner} | ({'floor': {name: floor}} if floor else {})
        self.config.write_text(json.dumps(doc))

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

    def commit_staged(self, work: Path, subject: str, body: str = '', *, empty=False) -> str:
        date = next(self.dates)
        env = {**os.environ, 'GIT_AUTHOR_DATE': date, 'GIT_COMMITTER_DATE': date}
        message = f'{subject}\n\n{body}' if body else subject
        allow = ['--allow-empty'] if empty else []
        subprocess.run(
            ['git', '-C', str(work), 'commit', '-q', *allow, '-m', message], env=env, check=True
        )
        return self.head(work)

    def head(self, work: Path) -> str:
        return self.git(work, 'rev-parse', 'HEAD')

    def push(self, work: Path) -> None:
        self.git(work, 'push', '-q', 'origin', 'HEAD:main')

    def squash_into_org(self, subject: str, body: str = '') -> None:
        """A squash merge pull request bringing the primary's head into the org copy."""
        self.squash(self.PRIMARY, self.org, subject, body)

    def squash(self, source: str, into: Path, subject: str, body: str = '') -> None:
        self.git(into, 'fetch', '-q', str(self.forge / f'{source}.git'), 'main')
        self.git(into, 'merge', '-q', '--squash', 'FETCH_HEAD')
        self.commit_staged(into, subject, body)
        self.push(into)

    def run_check(
        self, repo: str | None = None, *, depth: int | None = None, assignee: str | None = None
    ):
        repo = repo or self.ORG
        self.runs += 1
        checkout = self.tmp / f'checkout-{self.runs}'
        shallow = ['--depth', str(depth)] if depth else []
        cloned = repo if repo in (self.ORG, self.PRIMARY) else self.ORG
        url = f'file://{self.forge}/{cloned}.git'
        subprocess.run(['git', 'clone', '-q', *shallow, url, str(checkout)], check=True)
        summary = self.tmp / f'summary-{self.runs}.md'
        argv = ['--repo', repo, '--repo-dir', str(checkout), '--run-url', 'https://run.invalid/1']
        argv += ['--assignee', assignee] if assignee else []
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = behind_check.main([*argv, '--summary-file', str(summary)], now=NOW)
        text = summary.read_text(newline='') if summary.exists() else ''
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
        self.assertEqual(issue['title'], f'Behind {self.PRIMARY} by 1 commit')
        self.assertEqual(
            [lab['name'] for lab in issue['labels']], ['behind-check', 'auto-generated']
        )
        self.assertIn(
            f'- `fix: the primary change` ([{sha[:7]}](https://github.com/{self.PRIMARY}/commit/{sha}), 2026-12-02)',
            issue['body'],
        )
        self.assertIn('The oldest landed 2026-12-02, 8 days ago.', issue['body'])
        link = f'https://github.com/{self.PRIMARY}/compare/{self.seed}...{sha}'
        self.assertIn(f']({link})', issue['body'])
        # The link works on the primary: both ends exist there and the start precedes the head.
        bare = self.forge / f'{self.PRIMARY}.git'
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
        self.assertIn(f'{self.PRIMARY}: 0 commits not merged into {self.ORG}', out)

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
        self.assertEqual(issue['title'], f'Behind {self.PRIMARY} by 1 commit')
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
        self.assertEqual(issue['title'], f'Behind {self.PRIMARY} by 2 commits')
        self.assertIn(f'[{one[:7]}]', issue['body'])
        self.assertIn(f'[{two[:7]}]', issue['body'])
        self.assertIn(f'{self.PRIMARY}: 2 commits not merged into {self.ORG}', out)
        self.assertIn(f'2 commits on {self.PRIMARY} not merged into {self.ORG}.', summary)

    def test_a_cherry_picked_commit_counts_as_merged_by_its_patch(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        self.git(self.org, 'fetch', '-q', str(self.forge / f'{self.PRIMARY}.git'), 'main')
        self.git(self.org, 'cherry-pick', 'FETCH_HEAD')
        self.push(self.org)
        code, out, _, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(self.github.open_issues(), [])
        self.assertIn(f'{self.PRIMARY}: 0 commits not merged into {self.ORG}', out)

    def test_an_org_only_commit_appears_in_the_summary_and_opens_no_issue(self):
        sha = self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        code, out, _, summary = self.run_check()
        self.assertEqual(code, 0)
        self.assertEqual(self.github.issues, [])
        self.assertIn(f'### Commits of {self.ORG} since the last merge', summary)
        self.assertIn(
            f'- `feat: org only` ([{sha[:7]}](https://github.com/{self.ORG}/commit/{sha})', summary
        )
        self.assertIn(f'{self.ORG}: 1 commit of its own since the last merge', out)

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
        self.assertIn(f'{self.ORG}: 1 commit of its own since the last merge', out)

    def test_the_log_states_both_counts(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        _, out, _, _ = self.run_check()
        self.assertIn(f'- {self.PRIMARY}: 1 commit not merged into {self.ORG}\n', out)
        self.assertIn(f'- {self.ORG}: 1 commit of its own since the last merge\n', out)

    def test_a_range_line_the_primary_cannot_resolve_warns_and_leaves_its_commits_counted(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        self.squash_into_org('chore: merge personal', 'Merges personal 1234567..89abcde')
        code, out, _, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn('::warning::', out)
        self.assertIn('is no range of the default branch', out)
        self.assertEqual(self.issue()['title'], f'Behind {self.PRIMARY} by 2 commits')

    def test_a_missed_line_before_a_named_merge_starts_the_link_at_the_merge_base(self):
        a0 = self.commit(self.primary, 'a0.txt', 'fix: zero')
        a = self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        self.squash_into_org('chore: merge personal')
        b = self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        self.squash_into_org('chore: merge personal', f'Merges personal {a}..{b}')
        self.run_check()
        body = self.issue()['body']
        self.assertIn(f'[{a0[:7]}]', body)
        self.assertIn(f'[{a[:7]}]', body)
        self.assertIn(f'/compare/{self.seed}...{b})', body)
        line = f'Merges personal {self.seed}..{b}'
        self.assertIn(line, body)
        self.commit_staged(self.org, 'chore: name the missed range', line, empty=True)
        self.push(self.org)
        self.run_check()
        self.assertEqual(self.github.open_issues(), [])

    def test_a_line_naming_a_commit_of_this_copy_warns_and_counts_on(self):
        mine = self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        self.squash_into_org('chore: merge personal', f'Merges personal {self.seed}..{mine}')
        code, out, _, _ = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn('is no range of the default branch', out)
        issue = self.issue()
        self.assertEqual(issue['title'], f'Behind {self.PRIMARY} by 2 commits')
        self.assertIn(f'/compare/{self.seed}...', issue['body'])

    def test_a_subject_with_a_line_separator_or_a_lone_cr_is_listed_whole(self):
        subject = 'fix: quote\u2028pasted\x85here\rand on'
        sha = self.commit(self.primary, 'a.txt', subject)
        self.push(self.primary)
        code, _, _, summary = self.run_check()
        self.assertEqual(code, 0)
        self.assertIn(f'- `{subject}` ([{sha[:7]}]', summary)
        self.assertIn(f'[{sha[:7]}]', self.issue()['body'])

    def test_the_issue_is_assigned_to_the_person_the_workflow_names(self):
        text = WORKFLOW.read_text()
        self.assertEqual(re.findall(r'--assignee (\S+)', text), ['"$ASSIGNEE"'])
        (assignee,) = re.findall(r'^\s+ASSIGNEE: (\S+)$', text, re.MULTILINE)
        self.assertEqual(assignee, 'cplieger')
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.push(self.primary)
        self.run_check(assignee=assignee)
        self.assertEqual(self.issue()['assignees'], [{'login': 'cplieger'}])

    def test_a_commit_made_only_here_before_the_flip_never_counts_after_it(self):
        self.commit(self.primary, 'a.txt', 'fix: one')
        self.commit(self.primary, 'b.txt', 'fix: two')
        self.push(self.primary)
        line = f'Merges personal {self.seed}..{self.head(self.primary)}'
        self.squash_into_org('chore: merge personal', line)
        self.commit(self.org, 'org.txt', 'feat: org only')
        self.push(self.org)
        self.assertEqual(self.run_check()[0], 0)
        self.assertEqual(self.github.issues, [])
        floor = self.head(self.org)
        self.set_primary(self.ORG, floor)
        self.github.repo = self.PRIMARY
        code, out, _, _ = self.run_check(self.PRIMARY)
        self.assertEqual(code, 0)
        self.assertNotIn('::warning::', out)
        self.assertIn(f'{self.ORG}: 0 commits not merged into {self.PRIMARY}', out)
        self.assertIn(f'{self.PRIMARY}: 0 commits of its own since the last merge', out)
        self.assertEqual(self.github.issues, [])
        later = self.commit(self.org, 'later.txt', 'feat: after the flip')
        self.push(self.org)
        self.run_check(self.PRIMARY)
        issue = self.issue()
        self.assertEqual(issue['title'], f'Behind {self.ORG} by 1 commit')
        self.assertIn(f'[{later[:7]}]', issue['body'])
        self.assertIn(f'/compare/{floor}...{later})', issue['body'])
        back = f'Merges personal {floor}..{later}'
        self.assertIn(back, issue['body'])
        # A squash body carries every brought commit's message, the pre-flip line included.
        self.squash(self.ORG, self.primary, 'chore: merge org', f'{line}\n\n{back}')
        code, out, _, _ = self.run_check(self.PRIMARY)
        self.assertEqual(code, 0)
        self.assertNotIn('::warning::', out)
        self.assertEqual(self.github.open_issues(), [])

    def test_a_flipped_config_with_no_floor_for_the_repository_fails_before_any_read(self):
        self.config.write_text(
            json.dumps({'primary': behind_check.OWNERS[1], 'floor': {'.github': 'a' * 40}})
        )
        code, _, err, _ = self.run_check(f'{behind_check.OWNERS[0]}/ci')
        self.assertEqual(code, 1)
        self.assertIn('gives no floor for ci: the flip sets floor.ci', err)
        self.assertEqual(self.github.calls, [])

    def test_the_issue_body_stays_under_githubs_cap_however_many_commits(self):
        rows = [behind_check.Commit(f'{n:040x}', NOW, f'fix: {"x" * 200} {n}') for n in range(400)]
        result = behind_check.Count(self.PRIMARY, 'f' * 40, 'e' * 40, rows, rows)
        body = behind_check.issue_body(self.ORG, result, 'https://run.invalid/1', NOW)
        self.assertLess(len(body), 65536)
        self.assertRegex(body, r'- and \d+ more; the compare link shows them all')
        self.assertRegex(body, r'- and \d+ more; the job summary of the run lists them all')
        self.assertIn('fix: ' + 'x' * 200 + ' 399', behind_check.summary(self.ORG, result))

    # ── refusals ────────────────────────────────────────────────────────────

    def test_no_merge_base_fails_naming_the_seed_rule(self):
        unrelated = self.tmp / 'unrelated'
        subprocess.run(['git', 'init', '-q', '-b', 'main', str(unrelated)], check=True)
        self.commit(unrelated, 'x.txt', 'feat: a git init copy')
        self.git(
            unrelated, 'push', '-q', '--force', str(self.forge / f'{self.ORG}.git'), 'HEAD:main'
        )
        code, _, err, _ = self.run_check()
        self.assertEqual(code, 1)
        self.assertIn(f'::error::{self.ORG} shares no history with {self.PRIMARY}', err)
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
        code, out, _, summary = self.run_check(self.PRIMARY)
        self.assertEqual(code, 0)
        self.assertIn(f'::notice::{self.PRIMARY} is the primary copy, so it is behind nothing', out)
        self.assertEqual((self.github.calls, summary), ([], ''))

    def test_the_shipped_config_names_a_known_primary_and_a_floor_after_the_flip(self):
        primary, floor = behind_check.config_of(SHIPPED)
        self.assertIn(primary, behind_check.OWNERS)
        if primary != behind_check.OWNERS[0]:
            self.assertLessEqual({'ci', '.github'}, floor.keys())
        bad = self.tmp / 'bad.json'
        bad.write_text('{"primary": "someone"}')
        with self.assertRaisesRegex(behind_check.CheckError, 'names .someone. as primary'):
            behind_check.config_of(bad)
        bad.write_text('{"primary": "escarcelle", "floor": {"ci": "abc1234"}}')
        with self.assertRaisesRegex(behind_check.CheckError, 'floor is not an object of full'):
            behind_check.config_of(bad)


class FlippedBehindCheckTest(BehindCheckTest):
    """Every case with escarcelle as the primary, as after the flip, which records a floor."""

    ORG = 'cplieger/ci'
    PRIMARY = 'escarcelle/ci'

    def setUp(self):
        super().setUp()
        self.set_primary(self.PRIMARY, self.seed)


if __name__ == '__main__':
    unittest.main()
