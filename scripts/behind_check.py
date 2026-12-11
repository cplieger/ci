#!/usr/bin/env python3
"""Keep one issue open while this repository lacks commits of its primary copy.

ci and .github each exist under both OWNERS, from one seeded history. Shared work
lands in the copy configs/behind-check.json names primary and reaches the other
by a squash merge whose body carries `Merges personal <sha>..<sha>`. Run in the
other copy, this counts the primary's default-branch commits since the merge base
that `git cherry` finds no equal patch of here and no such line names, keeping the
`behind-check` issue open while any are left. Once the direction has flipped,
nothing at or below the config's floor for the repository counts, and the
commits a line on the primary's history names are not this copy's own. This
copy's own unshared commits since the newest commit carrying the line are
reported and never open it. The primary's own run ends at once. An unknown
owner, a flipped config with no floor, a shallow checkout or no shared history
fails the run.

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

# The first is the primary the copies were seeded from; any other primary is a flip.
OWNERS = ('cplieger', 'escarcelle')
CONFIG = Path(__file__).resolve().parent.parent / 'configs' / 'behind-check.json'
LABEL = 'behind-check'
GITHUB = 'https://github.com'
PRIMARY_REF = 'refs/behind-check/primary'
SHA = re.compile(r'[0-9a-f]{40}')
MERGE_LINE = re.compile(
    r'^Merges personal ([0-9a-f]{7,40})\.\.([0-9a-f]{7,40})[ \t\r]*$', re.MULTILINE
)
# Each listing's share of GitHub's 65536-character issue body, beside the fixed text.
LISTING_MAX = 30_000


class CheckError(Exception):
    """A state this check cannot count past."""


class Commit(NamedTuple):
    sha: str
    date: datetime
    subject: str


class Line(NamedTuple):
    commit: str
    text: str
    start: str | None
    stop: str | None


class Count(NamedTuple):
    primary_repo: str
    primary_head: str
    compare_start: str
    behind: list[Commit]
    own: list[Commit]


def git(repo_dir: Path, *args: str) -> str:
    # Decoded here because text=True would turn a lone CR in a subject into a newline.
    proc = subprocess.run(['git', '-C', str(repo_dir), *args], capture_output=True)
    if proc.returncode:
        raise CheckError(f'git {" ".join(args)} failed with {proc.stderr.decode().strip()}')
    return proc.stdout.decode()


def commit_of(repo_dir: Path, rev: str) -> str | None:
    proc = subprocess.run(
        ['git', '-C', str(repo_dir), 'rev-parse', '--verify', '--quiet', f'{rev}^{{commit}}'],
        capture_output=True,
        text=True,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def is_ancestor(repo_dir: Path, rev: str, head: str) -> bool:
    proc = subprocess.run(
        ['git', '-C', str(repo_dir), 'merge-base', '--is-ancestor', rev, head],
        capture_output=True,
        text=True,
    )
    if proc.returncode > 1:
        raise CheckError(f'git merge-base --is-ancestor failed with {proc.stderr.strip()}')
    return proc.returncode == 0


def config_of(config: Path) -> tuple[str, dict[str, str]]:
    """The primary owner CONFIG names and its floor, a commit of the primary per repository name."""
    try:
        doc = json.loads(config.read_text())
        primary, floor = doc.get('primary'), doc.get('floor', {})
    except (OSError, ValueError, AttributeError) as err:
        raise CheckError(f'{config} is not a JSON object with a primary owner: {err}') from None
    if primary not in OWNERS:
        raise CheckError(f'{config} names {primary!r} as primary, not one of {", ".join(OWNERS)}')
    if not isinstance(floor, dict) or not all(
        isinstance(sha, str) and SHA.fullmatch(sha) for sha in floor.values()
    ):
        raise CheckError(f'{config} floor is not an object of full commit SHAs: {floor!r}')
    return primary, floor


def cherry(repo_dir: Path, upstream: str, head: str, limit: str) -> set[str]:
    """The commits in limit..head whose patch upstream holds no equal of."""
    out = git(repo_dir, 'cherry', upstream, head, limit)
    return {line[2:] for line in out.splitlines() if line.startswith('+ ')}


def commits(repo_dir: Path, limit: str, head: str, wanted: set[str]) -> list[Commit]:
    """The commits of `wanted` in limit..head, oldest first."""
    out = git(repo_dir, 'log', '--reverse', '--format=%H%x00%cI%x00%s', f'{limit}..{head}')
    # Only git's own newline ends a row: splitlines() also splits a subject at CR, U+2028 or NEL.
    rows = (line.split('\0', 2) for line in out.split('\n') if line)
    return [
        Commit(sha, datetime.fromisoformat(date), subj) for sha, date, subj in rows if sha in wanted
    ]


def merge_lines(repo_dir: Path, head: str) -> list[Line]:
    """Every `Merges personal` line on head's history, newest commit first, with
    each end resolved to a commit of the checkout or None."""
    fields = git(repo_dir, 'log', '--format=%H%x00%B%x00', head).split('\0')
    return [
        Line(sha, m[0].strip(), commit_of(repo_dir, m[1]), commit_of(repo_dir, m[2]))
        for sha, body in zip((f.strip() for f in fields[0::2]), fields[1::2], strict=False)
        for m in MERGE_LINE.finditer(body)
    ]


def on(repo_dir: Path, line: Line, head: str) -> bool:
    """Whether both ends of LINE lie on head's history."""
    ends = (line.start, line.stop)
    return None not in ends and all(is_ancestor(repo_dir, end, head) for end in ends)


def span(repo_dir: Path, line: Line) -> set[str]:
    return set(git(repo_dir, 'rev-list', f'{line.start}..{line.stop}').split())


class Ranges(NamedTuple):
    merged: set[str]
    end: str | None
    last_merge: str | None
    taken: set[str]


def ranges(repo_dir: Path, head: str, primary_head: str, primary_repo: str) -> Ranges:
    """What the `Merges personal` lines on both histories account for: the primary
    commits this copy's lines name, the end of the newest such range, this copy's
    newest commit carrying a line, and the commits of this copy that lines on the
    primary's history name, which merges made before the flip brought there."""
    theirs = [line for line in merge_lines(repo_dir, primary_head) if on(repo_dir, line, head)]
    # A squash body lists the messages of every commit it brings, so a merge back after
    # the flip repeats each of those lines here.
    copied = {(line.start, line.stop) for line in theirs}
    ours = merge_lines(repo_dir, head)
    merged: set[str] = set()
    end = None
    for line in ours:
        if on(repo_dir, line, primary_head):
            merged |= span(repo_dir, line)
            end = end or line.stop
        elif (line.start, line.stop) not in copied:
            print(
                workflow_commands.command(
                    'warning',
                    f'{line.commit[:12]} names {line.text!r}, which is no range of the default'
                    f' branch of {primary_repo}, so its commits stay counted',
                )
            )
    return Ranges(
        merged,
        end,
        ours[0].commit if ours else None,
        set().union(*(span(repo_dir, line) for line in theirs)),
    )


def count(repo_dir: Path, repo: str, primary: str, floor: str | None) -> Count:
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
    start = floor or base
    named = ranges(repo_dir, head, primary_head, primary_repo)
    behind = cherry(repo_dir, head, primary_head, start) - named.merged
    end = named.end
    # Only a start every unmerged commit follows gives a link and a line that bring them all.
    if end and not behind <= set(git(repo_dir, 'rev-list', f'{end}..{primary_head}').split()):
        end = None
    since = named.last_merge or base
    own = cherry(repo_dir, primary_head, head, since) - named.taken
    return Count(
        primary_repo,
        primary_head,
        end or start,
        commits(repo_dir, start, primary_head, behind),
        commits(repo_dir, since, head, own),
    )


def plural(n: int) -> str:
    return f'{n} commit' if n == 1 else f'{n} commits'


def code(text: str) -> str:
    """TEXT as a Markdown code span, so a subject's `@name` or `#123` links nothing."""
    fence = '`' * (max(map(len, re.findall('`+', text)), default=0) + 1)
    pad = ' ' if text.startswith('`') or text.endswith('`') else ''
    return f'{fence}{pad}{text}{pad}{fence}'


def listing(repo: str, rows: list[Commit], cap: int | None = None, rest: str = '') -> str:
    """ROWS as Markdown list items; past CAP characters the rest is one line ending in REST."""
    if not rows:
        return 'None.'
    lines: list[str] = []
    size = 0
    for c in rows:
        item = (
            f'- {code(c.subject)} ([{c.sha[:7]}]({GITHUB}/{repo}/commit/{c.sha}),'
            f' {c.date:%Y-%m-%d})'
        )
        size += len(item) + 1
        if cap is not None and size > cap:
            lines.append(f'- and {len(rows) - len(lines)} more; {rest}')
            break
        lines.append(item)
    return '\n'.join(lines)


def own_section(repo: str, result: Count, cap: int | None = None) -> str:
    return (
        f'### Commits of {repo} since the last merge\n\n'
        f'{plural(len(result.own))} that {result.primary_repo} lacks, listed for information.'
        ' They never open this issue.\n\n'
        f'{listing(repo, result.own, cap, "the job summary of the run lists them all")}'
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
            listing(
                result.primary_repo, result.behind, LISTING_MAX, 'the compare link shows them all'
            ),
            'Bring them in with a squash merge pull request whose commit body carries this line:',
            f'```\nMerges personal {result.compare_start}..{result.primary_head}\n```',
            own_section(repo, result, LISTING_MAX),
            'This issue is checked daily and closes once every commit is merged.',
            f'Run: {run_url}',
        ]
    )


def report(repo: str, result: Count, run_url: str, now: datetime, assignee: str) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        if result.behind:
            body = Path(tmp) / 'body.md'
            body.write_text(issue_body(repo, result, run_url, now) + '\n')
            return tracker_issue.main(
                [
                    *('--repo', repo, '--label', LABEL, '--any-title', '--mode', 'upsert'),
                    *('--title', f'Behind {result.primary_repo} by {plural(len(result.behind))}'),
                    *('--body-file', str(body), '--assignee', assignee),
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


def primary_for(repo: str, config: Path) -> tuple[str, str | None] | None:
    """The owner whose copy of REPO it is compared against and the floor of that count,
    None when REPO is the primary copy."""
    owner, _, name = repo.partition('/')
    if owner not in OWNERS:
        raise CheckError(f'{owner} is not one of the owners this check knows, {", ".join(OWNERS)}')
    primary, floor = config_of(config)
    if owner == primary:
        return None
    if primary != OWNERS[0] and name not in floor:
        raise CheckError(
            f'{config} names {primary} as primary and gives no floor for {name}: the flip'
            f' sets floor.{name} to the head of the default branch of {primary}/{name}'
        )
    return primary, floor.get(name)


def main(argv: list[str] | None = None, now: datetime | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('--repo', required=True, help='OWNER/NAME of the repository the run checks')
    p.add_argument('--repo-dir', type=Path, required=True, help='its full-history checkout')
    p.add_argument('--run-url', required=True)
    p.add_argument('--summary-file', type=Path, required=True, help='the job summary to append to')
    p.add_argument('--assignee', default='', help='login to assign the open issue to')
    args = p.parse_args(argv)
    try:
        compared = primary_for(args.repo, CONFIG)
        if compared is None:
            print(
                workflow_commands.command(
                    'notice', f'{args.repo} is the primary copy, so it is behind nothing'
                )
            )
            return 0
        result = count(args.repo_dir, args.repo, *compared)
    except (CheckError, ghrest.ApiError) as err:
        print(workflow_commands.command('error', str(err)), file=sys.stderr)
        return 1
    workflow_commands.say(
        t'{result.primary_repo}: {plural(len(result.behind))} not merged into {args.repo}'
    )
    workflow_commands.say(t'{args.repo}: {plural(len(result.own))} of its own since the last merge')
    with args.summary_file.open('a') as fh:
        fh.write(summary(args.repo, result) + '\n')
    return report(args.repo, result, args.run_url, now or datetime.now(UTC), args.assignee)


if __name__ == '__main__':
    sys.exit(main())
