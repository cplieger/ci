#!/usr/bin/env python3
"""Keep one issue open while this repository lacks commits of its primary copy.

ci and .github each exist under both OWNERS, from one seeded history. Shared work
lands in the copy configs/behind-check.json names primary and reaches the other
by a squash merge whose body carries `Merges personal <sha>..<sha>`. Run in the
other copy, this counts the primary's default-branch commits since the merge base
that `git cherry` finds no equal patch of here and no such line names, keeping the
`behind-check` issue open while any are left. This copy's own unshared commits
since the newest commit carrying the line are reported and never open it. The
primary's own run ends at once. An unknown owner, a shallow checkout or no shared
history fails the run.

--repo-dir is a full-history checkout with its branches under refs/remotes/origin;
the public primary is fetched into it anonymously. REST goes through ghrest.py and
tracker_issue.py, authenticated by gh's GH_TOKEN. Stdlib only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import ghrest
import tracker_issue
import workflow_commands

OWNERS = ('cplieger', 'escarcelle')
CONFIG = Path(__file__).resolve().parent.parent / 'configs' / 'behind-check.json'
LABEL = 'behind-check'
GITHUB = 'https://github.com'
PRIMARY_REF = 'refs/behind-check/primary'
MERGE_LINE = re.compile(
    r'^Merges personal ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})[ \t\r]*$', re.MULTILINE
)


class CheckError(Exception):
    """A state this check cannot count past."""


class Commit(NamedTuple):
    sha: str
    date: datetime
    subject: str


class Count(NamedTuple):
    primary_repo: str
    primary_head: str
    compare_start: str
    behind: list[Commit]
    own: list[Commit]


def git(repo_dir: Path, *args: str) -> str:
    proc = subprocess.run(['git', '-C', str(repo_dir), *args], capture_output=True, text=True)
    if proc.returncode:
        raise CheckError(f'git {" ".join(args)} failed with {proc.stderr.strip()}')
    return proc.stdout


def commit_of(repo_dir: Path, rev: str) -> str | None:
    proc = subprocess.run(
        ['git', '-C', str(repo_dir), 'rev-parse', '--verify', '--quiet', f'{rev}^{{commit}}'],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def primary_of(config: Path) -> str:
    try:
        primary = json.loads(config.read_text()).get('primary')
    except (OSError, ValueError, AttributeError) as err:
        raise CheckError(f'{config} is not a JSON object with a primary owner: {err}') from None
    if primary not in OWNERS:
        raise CheckError(f'{config} names {primary!r} as primary, not one of {", ".join(OWNERS)}')
    return primary


def cherry(repo_dir: Path, upstream: str, head: str, limit: str) -> set[str]:
    """The commits in limit..head whose patch upstream holds no equal of."""
    out = git(repo_dir, 'cherry', upstream, head, limit)
    return {line[2:] for line in out.splitlines() if line.startswith('+ ')}


def commits(repo_dir: Path, limit: str, head: str, wanted: set[str]) -> list[Commit]:
    """The commits of `wanted` in limit..head, oldest first."""
    out = git(repo_dir, 'log', '--reverse', '--format=%H%x00%cI%x00%s', f'{limit}..{head}')
    rows = (line.split('\0', 2) for line in out.splitlines())
    return [
        Commit(sha, datetime.fromisoformat(date), subj) for sha, date, subj in rows if sha in wanted
    ]


def named_ranges(
    repo_dir: Path, head: str, primary_repo: str
) -> tuple[set[str], str | None, str | None]:
    """The primary commits every `Merges personal` line on head's history names, the
    newest commit carrying such a line, and the end of the newest range that resolves."""
    out = git(repo_dir, 'log', '--format=%H%x00%B%x00', head)
    fields = out.split('\0')
    merged: set[str] = set()
    last_merge = end = None
    for sha, body in zip((f.strip() for f in fields[0::2]), fields[1::2], strict=False):
        for line in MERGE_LINE.finditer(body):
            last_merge = last_merge or sha
            start, stop = commit_of(repo_dir, line[1]), commit_of(repo_dir, line[2])
            if start is None or stop is None:
                print(
                    workflow_commands.command(
                        'warning',
                        f'{sha[:12]} names {line[0].strip()!r}, which {primary_repo} does not resolve, so its commits stay counted',
                    )
                )
                continue
            merged.update(git(repo_dir, 'rev-list', f'{start}..{stop}').split())
            end = end or stop
    return merged, last_merge, end


def count(repo_dir: Path, repo: str, primary: str) -> Count:
    branch = ghrest.get(f'repos/{repo}')['default_branch']
    head = commit_of(repo_dir, f'refs/remotes/origin/{branch}')
    if head is None:
        raise CheckError(f'{repo_dir} holds no origin/{branch}, the default branch of {repo}')
    if git(repo_dir, 'rev-parse', '--is-shallow-repository').strip() == 'true':
        raise CheckError(f'{repo_dir} is a shallow checkout, and the count needs the whole history')
    primary_repo = f'{primary}/{repo.partition("/")[2]}'
    git(
        repo_dir,
        'fetch',
        '--quiet',
        '--no-tags',
        f'{GITHUB}/{primary_repo}.git',
        f'+HEAD:{PRIMARY_REF}',
    )
    primary_head = git(repo_dir, 'rev-parse', PRIMARY_REF).strip()
    proc = subprocess.run(
        ['git', '-C', str(repo_dir), 'merge-base', head, primary_head],
        capture_output=True,
        text=True,
    )
    if proc.returncode:
        raise CheckError(
            f'{repo} shares no history with {primary_repo}. A copy is seeded by pushing the'
            f' default branch history of {primary_repo} into it, never from a git init copy,'
            ' or every commit would count as behind'
        )
    base = proc.stdout.strip()
    merged, last_merge, end = named_ranges(repo_dir, head, primary_repo)
    behind = cherry(repo_dir, head, primary_head, base) - merged
    since = last_merge or base
    own = cherry(repo_dir, primary_head, head, since)
    return Count(
        primary_repo,
        primary_head,
        end or base,
        commits(repo_dir, base, primary_head, behind),
        commits(repo_dir, since, head, own),
    )


def plural(n: int) -> str:
    return f'{n} commit' if n == 1 else f'{n} commits'


def code(text: str) -> str:
    """TEXT as a Markdown code span, so a subject's `@name` or `#123` links nothing."""
    fence = '`' * (max(map(len, re.findall('`+', text)), default=0) + 1)
    pad = ' ' if text.startswith('`') or text.endswith('`') else ''
    return f'{fence}{pad}{text}{pad}{fence}'


def listing(repo: str, rows: list[Commit]) -> str:
    if not rows:
        return 'None.'
    return '\n'.join(
        f'- {code(c.subject)} ([{c.sha[:7]}]({GITHUB}/{repo}/commit/{c.sha}), {c.date:%Y-%m-%d})'
        for c in rows
    )


def own_section(repo: str, result: Count) -> str:
    return (
        f'### Commits of {repo} since the last merge\n\n'
        f'{plural(len(result.own))} that {result.primary_repo} lacks, listed for information.'
        ' They never open this issue.\n\n'
        f'{listing(repo, result.own)}'
    )


def summary(repo: str, result: Count) -> str:
    return '\n\n'.join(
        [
            '## Behind check',
            f'{plural(len(result.behind))} on {result.primary_repo} not merged into {repo}.',
            f'### Not merged yet\n\n{listing(result.primary_repo, result.behind)}',
            own_section(repo, result),
        ]
    )


def issue_body(repo: str, result: Count, run_url: str, now: datetime) -> str:
    oldest = min(c.date for c in result.behind)
    compare = (
        f'{GITHUB}/{result.primary_repo}/compare/{result.compare_start}...{result.primary_head}'
    )
    return '\n\n'.join(
        [
            (
                f'{plural(len(result.behind))} on the default branch of {result.primary_repo} are'
                f' not merged into {repo} yet. The oldest landed {oldest:%Y-%m-%d},'
                f' {(now - oldest).days} days ago.'
            ),
            f'[Compare {result.compare_start[:7]}...{result.primary_head[:7]}]({compare})',
            listing(result.primary_repo, result.behind),
            'Bring them in with a squash merge pull request whose commit body carries this line:',
            f'```\nMerges personal {result.compare_start}..{result.primary_head}\n```',
            own_section(repo, result),
            'This issue is checked daily and closes once every commit is merged.',
            f'Run: {run_url}',
        ]
    )


def report(repo: str, result: Count, run_url: str, now: datetime) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        if result.behind:
            body = Path(tmp) / 'body.md'
            body.write_text(issue_body(repo, result, run_url, now) + '\n')
            return tracker_issue.main(
                [
                    *('--repo', repo, '--label', LABEL, '--any-title', '--mode', 'upsert'),
                    *('--title', f'Behind {result.primary_repo} by {plural(len(result.behind))}'),
                    *('--body-file', str(body)),
                ]
            )
        comment = Path(tmp) / 'comment.md'
        comment.write_text(
            f'Every commit on {result.primary_repo} up to {result.primary_head[:7]} is merged'
            f' into {repo}. Closing.\n'
        )
        return tracker_issue.main(
            [
                *('--repo', repo, '--label', LABEL, '--any-title'),
                *('--mode', 'close-when-clean', '--comment-file', str(comment)),
            ]
        )


def primary_for(owner: str, config: Path) -> str | None:
    """The owner whose copy OWNER's is compared against, None when OWNER's is the primary."""
    if owner not in OWNERS:
        raise CheckError(f'{owner} is not one of the owners this check knows, {", ".join(OWNERS)}')
    primary = primary_of(config)
    return None if owner == primary else primary


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--repo', required=True, help='OWNER/NAME of the repository the run checks')
    p.add_argument('--repo-dir', type=Path, required=True, help='its full-history checkout')
    p.add_argument('--run-url', required=True)
    p.add_argument('--summary-file', type=Path, required=True, help='the job summary to append to')
    args = p.parse_args(argv)
    try:
        primary = primary_for(args.repo.partition('/')[0], CONFIG)
        if primary is None:
            print(
                workflow_commands.command(
                    'notice', f'{args.repo} is the primary copy, so it is behind nothing'
                )
            )
            return 0
        result = count(args.repo_dir, args.repo, primary)
    except (CheckError, ghrest.ApiError) as err:
        print(workflow_commands.command('error', str(err)), file=sys.stderr)
        return 1
    workflow_commands.say(
        t'{result.primary_repo}: {plural(len(result.behind))} not merged into {args.repo}'
    )
    workflow_commands.say(t'{args.repo}: {plural(len(result.own))} of its own since the last merge')
    with args.summary_file.open('a') as fh:
        fh.write(summary(args.repo, result) + '\n')
    return report(args.repo, result, args.run_url, now or datetime.now(UTC))


if __name__ == '__main__':
    sys.exit(main())
