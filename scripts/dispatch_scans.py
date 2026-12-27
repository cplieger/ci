#!/usr/bin/env python3
"""The daily security fanout: every repository whose `security.yml` must run today,
dispatched under the retry policy the REST callers share.

    python3 scripts/dispatch_scans.py [--only "<names>"] [--dry-run]

Discovery keeps the visibility rule: the owner's public, non-fork, non-archived
repositories that have a `security.yml`. Private repositories draw the account's
included minutes and run their own scans, and a fork carries upstream's code, so a
scan of it reports findings only upstream can fix. A repository
release_channels.has_main_channel accepts is dispatched twice, on its default branch
and on `main`, where security-scan.yaml scans the published image.

One job does discovery and dispatch, because a dispatch is a single API call and a
matrix job per row bought a runner and a checkout for each of them.

A dispatch that fails on GitHub's side says nothing about whether it was applied, so
it is never repeated blindly: after a settle, the workflow's runs for that branch are
read, and the call is sent again only when no run of this attempt's window is there.
A duplicate scan would cost minutes; a lost one leaves a repository unscanned for the
day, which is what happened to cplieger/ui on 2026-11-30 (ci #1259). Every row is
reported whatever its neighbours did, and the job fails for a row that ended
undispatched.

A dispatched scan runs in its own repository, which tells nobody when it fails. So each
run first reads the earlier ones, and fails for a branch where none has succeeded within
OVERDUE. One failure alone is not reported, since the next scan repeats it.

Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import secrets
import sys
import time
from datetime import datetime
from typing import NamedTuple
from urllib.parse import quote

import fanout
import ghrest
import owner
import release_channels
import workflow_commands

OWNER = owner.module_owner()
WORKFLOW = 'security.yml'
# Reads only; every worker may have a request in flight (fanout.MAX_WORKERS).
WORKERS = 8
# GitHub asks for a second between mutating requests:
# https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api
WRITE_GAP = 1.0
# A dispatched run appears a moment after the call returns, so the confirmation read
# waits before it concludes that nothing was created. Doubles per attempt.
SETTLE = 10
# How far back a run may have been created and still belong to this attempt: the
# attempt's own clock, less the skew between the runner and GitHub.
SLACK = 120
ATTEMPTS = 4
# Two nights without a good scan, and the hours a night's scan may start late.
OVERDUE = 60 * 3600


class Target(NamedTuple):
    """One dispatch: a repository's `<owner>/<name>` and the ref its scan runs on."""

    full_name: str
    ref: str


class Row(NamedTuple):
    """What became of one target. `note` is empty when nothing went wrong."""

    target: Target
    state: str
    note: str

    @property
    def failed(self) -> bool:
        return self.state in ('failed', 'not scanned')


def client(pacer: ghrest.Pacer) -> ghrest.Client:
    """A REST client whose calls are admitted by `pacer`, so the threads sharing it
    hold together while a rate limit is in force."""
    return ghrest.Client(run=ghrest.paced(ghrest.run_process, pacer), pause=pacer.pause)


def owned_repos(api: ghrest.Client) -> list[dict]:
    """Every repository of OWNER a scan may be dispatched on, in listing order."""
    return [
        r
        for r in owner.owned_repos(api, OWNER)
        if r.get('archived') is False and r.get('fork') is False and r.get('visibility') == 'public'
    ]


def has_security_workflow(api: ghrest.Client, full_name: str) -> bool:
    """Whether `full_name` has a `security.yml` to dispatch."""
    return api.get_or_none(f'repos/{full_name}/actions/workflows/{WORKFLOW}') is not None


def plan(
    api: ghrest.Client, repos: list[dict], workers: int = WORKERS
) -> tuple[list[Target], list[Row]]:
    """The rows to dispatch, in the listing's order, each repository's default branch
    before its `main` row, and a failed row for every repository whose probe GitHub
    refused: a repository that may have a `security.yml` is never dropped quietly, and
    one unreadable probe never costs the other repositories their dispatch."""
    rows: list[Target] = []
    refused: list[Row] = []

    def probe(repo: dict) -> str:
        try:
            return 'present' if has_security_workflow(api, repo['full_name']) else 'absent'
        except ghrest.ApiError as err:
            return f'the {WORKFLOW} probe was refused: {err}'

    for repo, state in fanout.ordered(repos, probe, workers):
        if state == 'absent':
            continue
        if state != 'present':
            refused.append(Row(Target(repo['full_name'], repo['default_branch']), 'failed', state))
            continue
        rows.append(Target(repo['full_name'], repo['default_branch']))
        if release_channels.has_main_channel(repo):
            rows.append(Target(repo['full_name'], 'main'))
    return rows, refused


def created_at(run: dict) -> float:
    """A run's creation time as an epoch second; ApiError when it carries none,
    since a run of unknown age can neither confirm a dispatch nor rule one out."""
    stamp = run.get('created_at')
    if isinstance(stamp, str):
        try:
            return datetime.fromisoformat(stamp).timestamp()
        except ValueError:
            pass
    raise ghrest.ApiError(None, f'a run carries no creation time {run!r:.200}')


def runs_path(target: Target) -> str:
    """The listing of the `workflow_dispatch` runs of `target`, newest first."""
    return (
        f'repos/{target.full_name}/actions/workflows/{WORKFLOW}/runs'
        f'?event=workflow_dispatch&branch={quote(target.ref, safe="")}'
    )


def unscanned(api: ghrest.Client, target: Target, now: float) -> Row | None:
    """A failed row when no scan of `target` has succeeded within OVERDUE, or when its
    scans cannot be read. A branch whose first scan is younger than that is new."""

    def settles(run: dict) -> bool:
        return run.get('conclusion') == 'success' or now - created_at(run) > OVERDUE

    try:
        runs = api.runs(runs_path(target), stop=settles, per_page=20)
        overdue = bool(runs) and now - created_at(runs[-1]) > OVERDUE
    except ghrest.ApiError as err:
        return Row(target, 'not scanned', f'its scans could not be read: {err}')
    if not overdue:
        return None
    note = (
        f'no scan has succeeded for {OVERDUE // 3600} hours, the newest: {runs[0].get("html_url")}'
    )
    return Row(target, 'not scanned', note)


def dispatched_since(api: ghrest.Client, target: Target, since: float) -> bool:
    """Whether a `workflow_dispatch` run of `target` was created at or after `since`.
    The listing is newest first, so its first run answers: an empty page before
    it is not the end, and no run listed at all is the only `False` it gives
    without one."""
    newest = api.runs(runs_path(target), stop=lambda _run: True, per_page=20)
    return bool(newest) and created_at(newest[0]) >= since


def dispatch(
    api: ghrest.Client,
    target: Target,
    *,
    attempts: int = ATTEMPTS,
    sleep=time.sleep,
    now=time.time,
) -> Row:
    """Dispatch one target, confirming rather than repeating a call that failed on
    GitHub's side. A refusal that is a fact about the repository (a 4xx that is not a
    rate limit) ends the row at once."""
    path = f'repos/{target.full_name}/actions/workflows/{WORKFLOW}/dispatches'
    for attempt in range(1, attempts + 1):
        window = now() - SLACK
        try:
            api.send('POST', path, {'ref': target.ref})
        except ghrest.ApiError as err:
            if err.definitive or attempt == attempts:
                return Row(target, 'failed', str(err))
            sleep(SETTLE * 2 ** (attempt - 1))
            try:
                if dispatched_since(api, target, window):
                    return Row(target, 'dispatched', f'{err}, but the run was created')
            except ghrest.ApiError as read_err:
                return Row(target, 'failed', f'{err}; the run list refused the check: {read_err}')
        else:
            return Row(target, 'dispatched', '' if attempt == 1 else f'on attempt {attempt}')
    raise AssertionError('unreachable')


def dispatch_all(api: ghrest.Client, rows: list[Target], *, sleep=time.sleep) -> list[Row]:
    """Every target dispatched in order, paced for GitHub's writes. One row's refusal
    never ends the run: the rest are dispatched and reported."""
    out = []
    for index, target in enumerate(rows):
        if index:
            sleep(WRITE_GAP)
        out.append(dispatch(api, target, sleep=sleep))
    return out


def wanted(only: str) -> list[str]:
    """The repository names a `--only` input limits the run to."""
    return [name for name in only.replace(',', ' ').split() if name]


def table(rows: list[Row]) -> str:
    """The run's report, as the step summary's markdown."""
    lines = [
        '## Daily security scan',
        '',
        '| Repository | Ref | Dispatch | Note |',
        '|---|---|---|---|',
    ]
    lines += [f'| {r.target.full_name} | {r.target.ref} | {r.state} | {r.note} |' for r in rows]
    return '\n'.join(lines) + '\n'


def publish_failed(rows: list[Row]) -> None:
    """Hand the failed rows to the step's `failed` output, which daily-security.yaml
    passes to its notify job, so the issue names them."""
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    body = ''.join(
        f'- {r.target.full_name} at {r.target.ref}: {workflow_commands.shown(r.note)}\n'
        for r in rows
        if r.failed
    )
    delimiter = secrets.token_hex(16)
    with open(path, 'a') as fh:
        fh.write(f'failed<<{delimiter}\n{body}{delimiter}\n')


def report(rows: list[Row]) -> None:
    """Log the table, append it to the step summary, and annotate every failed row."""
    publish_failed(rows)
    text = table(rows)
    summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if summary:
        with open(summary, 'a') as fh:
            fh.write(text)
    workflow_commands.say_lines(text)
    for row in rows:
        if row.failed:
            print(
                workflow_commands.command(
                    'error', f'{row.target.full_name} at {row.target.ref}: {row.note}'
                ),
                file=sys.stderr,
            )
    workflow_commands.say(t'rows: {len(rows)}, failed: {sum(r.failed for r in rows)}')


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument('--only', default='', help='space/comma-separated repository names')
    p.add_argument('--dry-run', action='store_true', help='list the rows, dispatch nothing')
    args = p.parse_args(argv)

    api = client(ghrest.Pacer())
    try:
        repos = owned_repos(api)
    except owner.OwnerError as err:
        print(workflow_commands.command('error', str(err)), file=sys.stderr)
        return 1
    names = wanted(args.only)
    if names:
        known = {r['name'] for r in repos}
        unknown = [n for n in names if n not in known]
        if unknown:
            print(
                workflow_commands.command(
                    'error', f'not public, non-fork repositories of {OWNER}: {", ".join(unknown)}'
                ),
                file=sys.stderr,
            )
            return 1
        repos = [r for r in repos if r['name'] in names]
    rows, refused = plan(api, repos)
    if not rows and not refused:
        # Discovery is a listing, not an enrolment list: zero rows means the listing or
        # the workflow probe broke, never a quiet day.
        print(
            workflow_commands.command('error', f'no repository of {OWNER} has a {WORKFLOW}'),
            file=sys.stderr,
        )
        return 1
    if args.dry_run:
        report([Row(t, 'would dispatch', '') for t in rows] + refused)
        return 1 if refused else 0
    earlier = [
        row
        for _, row in fanout.ordered(rows, lambda t: unscanned(api, t, time.time()), WORKERS)
        if row
    ]
    results = dispatch_all(api, rows) + refused + earlier
    report(results)
    return 1 if any(r.failed for r in results) else 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
