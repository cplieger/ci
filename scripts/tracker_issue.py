#!/usr/bin/env python3
"""Maintain one automation-owned issue: the transport the scheduled writers share.

The weekly and daily workflows that file findings as issues (bench, fuzz,
gremlins, links, stryker trackers and the notify-failure run tracker) all go
through this script instead of carrying their own issue shell. One copy means
one answer to the three questions the copies used to disagree on:

- A repo with issues disabled never fails the run. Every mode reads the
  repository's `has_issues` first and skips with a `::notice::` when it is
  false. A FAILED read falls through to the issue ops: a loud failure beats a
  silently dropped finding.
- Labels are created on first use from the palette below, so a writer is
  self-installing in any repo. `auto-generated` is always added to an issue
  this script creates.
- Any other API failure exits 1 with the error and writes nothing further,
  once scripts/ghrest.py's retry policy has given up; nothing is swallowed. The
  caller decides whether the repo's failure ends the run.

Modes (`--mode`):

    fetch             write the open issue's body to --body-file; an empty
                      file when there is none
    upsert            edit the open issue's body from --body-file, or create it
    recur             comment --comment-file on the open issue, or create it
                      from --body-file
    close-when-clean  close the open issue with --comment-file's text; no open
                      issue is a no-op
    list              print `number<TAB>title` for each open issue with --label

`fetch`, `upsert` and `close-when-clean` find the issue by --label plus exact
--title; `recur` by exact title among every open issue (a finding's title is
its identity, so the label is not part of the match). With `--any-title` the
label alone identifies the issue, for a writer that keeps one issue per repo
and words its title from what the issue holds: only `upsert` then takes
--title, which it also sets on the open issue, and `fetch --title-file` writes the
current title. Under `--any-title` the oldest open issue is the one: `upsert`
closes any newer ones as its duplicates, and `close-when-clean` closes them all.
`upsert` writes nothing when the body and title already match.
After `upsert` or `recur`, `--flag-label NAME --flag on|off` adds or removes
NAME on the issue.
`--assignee LOGIN` assigns LOGIN on a created issue and on an open one that
lacks it; a failed assignment of an open issue warns and the run goes on.

From the command line every call is REST (`gh api`). Authentication is gh's: pass
the token as GH_TOKEN in the environment.

scripts/audit.py files through main_by_id instead: the repository is named by its
id, every call goes to `repositories/{id}/...` through the client it hands in, and
a failed or malformed `has_issues` read, issue listing or created issue, a label
not created and an assignment that fails each fail the call instead of falling
through.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote

import ghrest
import workflow_commands

ALWAYS_LABEL = 'auto-generated'
# (color, description) per label this transport creates. Unknown labels get
# the neutral pair, so a caller's typo creates a grey label rather than failing.
LABELS = {
    'auto-generated': ('ededed', 'Maintained by automation'),
    'bench-regression': ('b60205', 'Benchmark regression'),
    'bench-tracker': ('0e8a16', 'Weekly benchmark tracker'),
    'broken-links': ('d93f0b', 'Automated weekly external-link check'),
    'fuzz-finding': ('b60205', 'Fuzz-discovered regression'),
    'gremlins-tracker': ('5319e7', 'Gremlins mutation testing tracker'),
    'mutation-regression': ('b60205', 'Mutation efficacy regression'),
    'release-blocked': ('b60205', 'main has not shipped, or a fix needs a manual route'),
    'renovate-heartbeat': ('b60205', 'The resident Renovate opened no pull request in the window'),
    'repo-audit': ('d93f0b', 'Repository governance audit findings'),
    'stryker-tracker': ('1d76db', 'Stryker mutation testing tracker'),
    'weekly-ci-failure': ('b60205', 'An unwatched CI run failed and needs triage'),
}
DEFAULT_LABEL = ('ededed', 'Maintained by automation')
# Each owned by one writer that calls main() with allow_reserved=True:
# release-blocked by scripts/release_maintenance.py, repo-audit by
# scripts/audit.py. The command line may only read issues under them.
RESERVED_LABELS = frozenset({'release-blocked', 'repo-audit'})
READ_MODES = frozenset({'fetch', 'list'})


class GhError(Exception):
    """An API call this script cannot proceed past: `error` is the ApiError it
    stands for, `status` that error's HTTP status, None when it got no answer."""

    def __init__(self, err: ghrest.ApiError):
        super().__init__(str(err))
        self.error, self.status = err, err.status


class Target(NamedTuple):
    """The repository the issue ops address: `base` is its API path, `shown` how
    a message names it and `client` the transport. `strict` is the id entry's:
    see the module text."""

    base: str
    shown: str
    client: ghrest.Client
    strict: bool = False


def api(target: Target, method: str, path: str, body: dict | None = None):
    try:
        if method == 'GET':
            return target.client.get(path)
        return target.client.send(method, path, body)
    except ghrest.ApiError as err:
        raise GhError(err) from None


def malformed(target: Target, what: str) -> GhError:
    return GhError(ghrest.ApiError(None, f'{target.shown}: {what}'))


def issue_number(target: Target, issue) -> int:
    number = issue.get('number') if isinstance(issue, dict) else None
    if type(number) is not int or number < 1:
        raise malformed(target, 'an issue without a usable number')
    return number


def issues_enabled(target: Target) -> bool:
    try:
        data = target.client.get(target.base)
    except ghrest.ApiError as err:
        if target.strict:
            raise GhError(err) from None
        workflow_commands.say(
            t'could not read the issue setting for {target.shown}, so the issue ops run '
            t'anyway: {err}',
            file=sys.stderr,
        )
        return True
    if target.strict and not (isinstance(data, dict) and isinstance(data.get('has_issues'), bool)):
        raise malformed(target, 'has_issues is not a boolean')
    return isinstance(data, dict) and data.get('has_issues') is True


def open_issues(target: Target, label: str = '') -> list[dict]:
    path = f'{target.base}/issues?state=open'
    if label:
        path += f'&labels={quote(label, safe="")}'
    try:
        rows = target.client.pages(path)
    except ghrest.ApiError as err:
        raise GhError(err) from None
    if target.strict and not all(isinstance(row, dict) for row in rows):
        raise malformed(target, 'a listing row that is not an object')
    issues = [row for row in rows if 'pull_request' not in row]
    if target.strict:
        for row in issues:
            issue_number(target, row)
            if not isinstance(row.get('title'), str):
                raise malformed(target, 'an issue without a title')
            labels = [] if row.get('labels') is None else row['labels']
            if (
                not isinstance(row.get('body'), str | None)
                or not isinstance(labels, list)
                or not all(
                    isinstance(entry, dict) and isinstance(entry.get('name'), str)
                    for entry in labels
                )
            ):
                raise malformed(target, 'an issue with a malformed body or labels')
    return issues


def find_open(target: Target, title: str, label: str = '') -> dict | None:
    """The open issue with exactly `title`: within `label` when given, else among
    every open issue (the search API's 30-a-minute pool would throttle a fan-out)."""
    for issue in open_issues(target, label):
        if issue.get('title') == title:
            return issue
    return None


def find_by_label(target: Target, label: str) -> tuple[dict | None, list[dict]]:
    """The oldest open issue under `label`, whatever its title, and the newer ones.
    A newer one is a duplicate: a listing that came back empty while the issue
    existed (GitHub outage, 2026-10-22) let an upsert create it."""
    issues = sorted(open_issues(target, label), key=lambda issue: issue['number'])
    return (issues[0] if issues else None), issues[1:]


def find_issue(args: argparse.Namespace) -> tuple[dict | None, list[dict]]:
    """The issue the mode acts on, and the duplicates of it (only under --any-title)."""
    if args.any_title:
        return find_by_label(args.target, args.label)
    return find_open(args.target, args.title, label=args.label), []


def close_issue(target: Target, number: int, comment: str, reason: str) -> None:
    path = f'{target.base}/issues/{number}'
    api(target, 'POST', f'{path}/comments', {'body': comment})
    api(target, 'PATCH', path, {'state': 'closed', 'state_reason': reason})


def label_names(issue: dict) -> set[str]:
    return {entry['name'] for entry in issue.get('labels') or []}


def label_exists(target: Target, name: str) -> bool:
    try:
        label = target.client.get(f'{target.base}/labels/{quote(name, safe="")}')
    except ghrest.ApiError:
        return False
    found = label.get('name') if isinstance(label, dict) else None
    return isinstance(found, str) and found.casefold() == name.casefold()


def ensure_label(target: Target, name: str) -> None:
    color, description = LABELS.get(name, DEFAULT_LABEL)
    try:
        target.client.send(
            'POST',
            f'{target.base}/labels',
            {'name': name, 'color': color, 'description': description},
        )
    except ghrest.ApiError as err:
        if target.strict:
            # A refusal is read as an existing label only when the label reads back.
            if err.status == 422 and label_exists(target, name):
                return
            raise GhError(err) from None
        if err.status == 422 and 'already_exists' in str(err):
            return
        workflow_commands.say(
            t'label {name!r} not created in {target.shown}: {err}', file=sys.stderr
        )


def create(
    target: Target, title: str, labels: list[str], body_file: Path, assignee: str = ''
) -> int:
    for name in labels:
        ensure_label(target, name)
    payload: dict = {'title': title, 'body': body_file.read_text(), 'labels': labels}
    if assignee:
        # GitHub drops an assignee without push access instead of failing the create.
        payload['assignees'] = [assignee]
    issue = api(target, 'POST', f'{target.base}/issues', payload)
    number = issue_number(target, issue) if target.strict else issue['number']
    taken(target, issue, assignee)
    workflow_commands.say(t'created #{number} in {target.shown}: {title}')
    return number


def lacks_assignee(target: Target, issue: dict, assignee: str) -> bool:
    """Whether the open `issue` lacks `assignee`, read before any write to it,
    so assignees that are not objects with a text or null login fail the call
    before it changes anything; a null or missing list is none."""
    if not assignee:
        return False
    assignees = [] if issue.get('assignees') is None else issue['assignees']
    if not isinstance(assignees, list) or not all(
        isinstance(entry, dict) and isinstance(entry.get('login'), str | None)
        for entry in assignees
    ):
        raise malformed(target, 'an issue with malformed assignees')
    # GitHub logins match without case.
    return assignee.casefold() not in {(entry.get('login') or '').casefold() for entry in assignees}


def ensure_assignee(target: Target, issue: dict, assignee: str) -> None:
    """Assign `assignee` to an open issue that lacks_assignee; a failure only
    warns, because the finding itself is already written, except under the id
    entry, where it fails the call."""
    try:
        answered = target.client.send(
            'POST',
            f'{target.base}/issues/{issue["number"]}/assignees',
            {'assignees': [assignee]},
        )
    except ghrest.ApiError as err:
        if target.strict:
            raise GhError(err) from None
        print(
            workflow_commands.command(
                'warning', f'{target.shown}#{issue["number"]}: could not assign {assignee}: {err}'
            )
        )
        return
    taken(target, answered, assignee)
    workflow_commands.say(t'assigned {assignee} to #{issue["number"]}')


def taken(target: Target, answered, assignee: str) -> None:
    """Under the id entry, GhError unless the issue a write answered lists
    `assignee`, since GitHub drops one it cannot assign and still answers 2xx."""
    if target.strict and assignee:
        issue = answered if isinstance(answered, dict) else {}
        if lacks_assignee(target, issue, assignee):
            raise malformed(target, f'{assignee} was not assigned')


def set_flag(target: Target, number: int, current: set[str], flag_label: str, flag: str) -> None:
    path = f'{target.base}/issues/{number}/labels'
    if flag == 'on' and flag_label not in current:
        ensure_label(target, flag_label)
        api(target, 'POST', path, {'labels': [flag_label]})
        workflow_commands.say(t'flagged #{number} {flag_label}')
    elif flag == 'off' and flag_label in current:
        api(target, 'DELETE', f'{path}/{quote(flag_label, safe="")}')
        workflow_commands.say(t'unflagged #{number} {flag_label}')


def create_labels(args: argparse.Namespace) -> list[str]:
    labels = [args.label, ALWAYS_LABEL, *args.extra_label]
    if args.flag == 'on' and args.flag_label not in labels:
        labels.append(args.flag_label)
    return list(dict.fromkeys(labels))


def mode_fetch(args: argparse.Namespace) -> int:
    issue, duplicates = find_issue(args)
    args.body_file.write_text((issue.get('body') or '') if issue else '')
    if args.title_file:
        args.title_file.write_text((issue.get('title') or '') if issue else '')
    print(f'fetched #{issue["number"]}' if issue else 'no open issue to fetch')
    for dup in duplicates:
        print(
            workflow_commands.command(
                'warning', f'{args.target.shown}#{dup["number"]} duplicates #{issue["number"]}'
            )
        )
    return 0


def mode_upsert(args: argparse.Namespace) -> int:
    issue, duplicates = find_issue(args)
    if issue:
        number, current = issue['number'], label_names(issue)
        assign = lacks_assignee(args.target, issue, args.assignee)
        edit = {}
        if (issue.get('body') or '') != (body := args.body_file.read_text()):
            edit['body'] = body
        if issue.get('title') != args.title:
            edit['title'] = args.title
        if edit:
            api(args.target, 'PATCH', f'{args.target.base}/issues/{number}', edit)
            workflow_commands.say(t'updated #{number} in {args.target.shown}')
        else:
            workflow_commands.say(t'unchanged #{number} in {args.target.shown}')
        if assign:
            ensure_assignee(args.target, issue, args.assignee)
    else:
        labels = create_labels(args)
        number = create(args.target, args.title, labels, args.body_file, args.assignee)
        current = set(labels)
    for dup in duplicates:
        close_issue(args.target, dup['number'], f'Duplicate of #{number}.\n', 'duplicate')
        workflow_commands.say(
            t'closed #{dup["number"]} in {args.target.shown} as a duplicate of #{number}'
        )
    if args.flag_label:
        set_flag(args.target, number, current, args.flag_label, args.flag)
    return 0


def mode_recur(args: argparse.Namespace) -> int:
    issue = find_open(args.target, args.title)
    if issue:
        number, current = issue['number'], label_names(issue)
        assign = lacks_assignee(args.target, issue, args.assignee)
        api(
            args.target,
            'POST',
            f'{args.target.base}/issues/{number}/comments',
            {'body': args.comment_file.read_text()},
        )
        workflow_commands.say(t'commented on #{number} in {args.target.shown}')
        if assign:
            ensure_assignee(args.target, issue, args.assignee)
    else:
        labels = create_labels(args)
        number = create(args.target, args.title, labels, args.body_file, args.assignee)
        current = set(labels)
    if args.flag_label:
        set_flag(args.target, number, current, args.flag_label, args.flag)
    return 0


def mode_close_when_clean(args: argparse.Namespace) -> int:
    issue, duplicates = find_issue(args)
    if not issue:
        workflow_commands.say(
            t'no open issue to close in {args.target.shown}: {args.title or args.label}'
        )
        return 0
    for each in (issue, *duplicates):
        close_issue(args.target, each['number'], args.comment_file.read_text(), 'completed')
        workflow_commands.say(t'closed #{each["number"]} in {args.target.shown}')
    return 0


def mode_list(args: argparse.Namespace) -> int:
    for issue in open_issues(args.target, label=args.label):
        print(f'{issue["number"]}\t{issue["title"]}')
    return 0


MODES = {
    'fetch': mode_fetch,
    'upsert': mode_upsert,
    'recur': mode_recur,
    'close-when-clean': mode_close_when_clean,
    'list': mode_list,
}
NEEDS_TITLE = {'fetch', 'upsert', 'recur', 'close-when-clean'}
NEEDS_BODY = {'fetch', 'upsert', 'recur'}
NEEDS_COMMENT = {'recur', 'close-when-clean'}
TAKES_FLAG = {'upsert', 'recur'}
TAKES_ANY_TITLE = {'fetch', 'upsert', 'close-when-clean'}


def parse_args(
    argv: list[str] | None = None, *, allow_reserved: bool = False, by_id: bool = False
) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    if not by_id:
        p.add_argument('--repo', required=True, help='OWNER/NAME')
    p.add_argument('--label', required=True, help='the label that identifies this writer')
    p.add_argument(
        '--title',
        default='',
        help='exact issue title for every mode but list, or for upsert only with --any-title',
    )
    p.add_argument('--mode', required=True, choices=sorted(MODES))
    p.add_argument(
        '--body-file', type=Path, help='issue body: read by upsert/recur, written by fetch'
    )
    p.add_argument('--comment-file', type=Path, help='comment text for recur and close-when-clean')
    p.add_argument(
        '--extra-label',
        action='append',
        default=[],
        help='additional label on a created issue (repeatable)',
    )
    p.add_argument('--flag-label', default='', help='label to add or remove after upsert/recur')
    p.add_argument('--flag', choices=['on', 'off'], help='add (on) or remove (off) --flag-label')
    p.add_argument('--assignee', default='', help='login to assign after upsert/recur')
    p.add_argument(
        '--any-title',
        action='store_true',
        help='match the open issue by --label alone, and let upsert set --title on it',
    )
    p.add_argument('--title-file', type=Path, help="fetch writes the open issue's title here")
    args = p.parse_args(argv)

    if (
        args.mode in NEEDS_TITLE
        and not args.title
        and not (args.any_title and args.mode != 'upsert')
    ):
        p.error(f'--title is required for --mode {args.mode}')
    if args.mode in NEEDS_BODY and args.body_file is None:
        p.error(f'--body-file is required for --mode {args.mode}')
    if args.mode in NEEDS_COMMENT and args.comment_file is None:
        p.error(f'--comment-file is required for --mode {args.mode}')
    if bool(args.flag_label) != bool(args.flag):
        p.error('--flag-label and --flag go together')
    if args.flag_label and args.mode not in TAKES_FLAG:
        p.error(f'--flag-label applies to {", ".join(sorted(TAKES_FLAG))}, not {args.mode}')
    if args.assignee and args.mode not in TAKES_FLAG:
        p.error(f'--assignee applies to {", ".join(sorted(TAKES_FLAG))}, not {args.mode}')
    if args.any_title and args.mode not in TAKES_ANY_TITLE:
        p.error(f'--any-title applies to {", ".join(sorted(TAKES_ANY_TITLE))}, not {args.mode}')
    if args.title_file and args.mode != 'fetch':
        p.error(f'--title-file applies to fetch, not {args.mode}')
    if args.label in RESERVED_LABELS and args.mode not in READ_MODES and not allow_reserved:
        p.error(
            f'--label {args.label} is reserved for its own writer. Only fetch and list take it.'
        )
    return args


def main(argv: list[str] | None = None, *, allow_reserved: bool = False) -> int:
    args = parse_args(argv, allow_reserved=allow_reserved)
    args.target = Target(f'repos/{args.repo}', args.repo, ghrest.DEFAULT)
    if not issues_enabled(args.target):
        subject = args.title or args.label
        print(
            workflow_commands.command(
                'notice', f'{args.repo} has issues disabled; skipped {args.mode} for {subject}'
            ),
            file=sys.stderr,
        )
        if args.mode == 'fetch':
            args.body_file.write_text('')
            if args.title_file:
                args.title_file.write_text('')
        return 0
    try:
        return MODES[args.mode](args)
    except GhError as err:
        print(workflow_commands.command('error', f'{args.repo}: {err}'), file=sys.stderr)
        return 1


def main_by_id(repo_id: int, argv: list[str], client: ghrest.Client) -> bool:
    """main() for the writer that names its repository by id: `argv` without
    --repo, every call to `repositories/{repo_id}/...` through `client`, the
    reserved labels allowed. False when the repository has issues disabled,
    True once the mode is done; GhError when a tracker call fails or answers in
    a shape the id entry refuses, raised and not printed, so the caller decides
    what of it to publish. Any other error, a text file that cannot be read
    among them, passes through as it is, as does whatever the client's
    before_write raises unless it is an ApiError, which a tracker call wraps;
    a 422 from it on a label create counts as an existing label when the label
    then reads back, as any 422 there does."""
    args = parse_args(argv, allow_reserved=True, by_id=True)
    if type(repo_id) is not int or repo_id < 1:
        raise GhError(ghrest.ApiError(None, 'not a repository id'))
    base = f'repositories/{repo_id}'
    args.target = Target(base, base, client, strict=True)
    if not issues_enabled(args.target):
        return False
    MODES[args.mode](args)
    return True


if __name__ == '__main__':
    sys.exit(main())
