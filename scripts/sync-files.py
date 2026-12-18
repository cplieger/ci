#!/usr/bin/env python3
"""File-sync engine: push canonical files from this checkout into consumer repos as PRs.

Per manifest target (a repo, or a repo and a `base:`): clone, copy the mapped files, commit
`chore(sync): ...`, force-push `repo-sync/ci/default` (`repo-sync/ci/<base>` for a base target)
and keep one `dependencies` PR open. No diff, no PR; an open sync PR whose diff evaporated is
closed; an open sync PR whose merge already gives the tree this run would push is pushed again
only when its required check failed and GitHub's record of its last CI run names another base
(sync_repo).
Files are only added or updated. A failed
target never stops the rest, and the exit is then non-zero. --arm-open-prs is sync.yaml's
auto-merge sweep (arm_open_prs). Repos run on --workers threads (fanout.py), a repo's targets
and PR writes in turn (by_repo), each target's log printed whole in target order (repo, then
base).
"""

import argparse
import datetime as dt
import functools
import os
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from urllib.parse import quote

import fanout
import ghrest
import owner
import release_channels
import workflow_commands
import yaml

OWNER = owner.module_owner()
# The repository the sync copies from, named in each commit and pull request.
CI = f'{OWNER}/ci'
BRANCH = f'{release_channels.SYNC_HEAD_PREFIX}ci/default'
BASES = frozenset({'dev', 'main'})
COMMIT_SUBJECT = f'chore(sync): synced file(s) with {CI}'
PR_TITLE = COMMIT_SUBJECT
PR_LABEL = 'dependencies'
CLOSE_COMMENT = "Closing: the target branch already contains this sync's content."
# Measured over the merged sync pull requests of eight repositories, created to
# merged ran 0.2h to 23.1h, so 48h sits clear of the longest observed merge and
# spans two daily scheduled waves. A head older than that, counted from its own
# commit, is graded by what is holding its pull request rather than waited on.
STALE_AFTER = dt.timedelta(hours=48)
# The file the synced CI caller lands as; its pull-request runs at a head tell a check not
# started yet from one that will never come.
CI_WORKFLOW = 'ci.yaml'
# The App whose installation token sync.yaml pushes with, so commit and push name one actor.
GIT_USER = 'tribble-trouble[bot]'
GIT_EMAIL = '338123824+tribble-trouble[bot]@users.noreply.github.com'
# Repo-local credential helper: git asks gh, gh uses GH_TOKEN/keyring. The
# leading ! marks a shell-out helper; scoped to each clone, never global.
CRED_HELPER = '!gh auth git-credential'
# Seconds between the starts of two writes once repos run concurrently (ghrest.Pacer
# cites GitHub's rule); --workers 1 is the serial engine and spaces nothing.
WRITE_GAP = 1.0
PACER = ghrest.Pacer()
RUN = ghrest.paced(ghrest.run_process, PACER)
REST = ghrest.Client(run=RUN, pause=PACER.pause)


class ManifestError(ValueError):
    """The manifest names something the engine refuses to write."""


def run(args, cwd=None, check=True):
    """subprocess.run wrapper: captured text output, optional check."""
    return subprocess.run(args, cwd=cwd, check=check, capture_output=True, text=True)


def branch_for(base):
    """The sync head for a base."""
    return BRANCH if base is None else f'{release_channels.SYNC_HEAD_PREFIX}ci/{base}'


def target_label(repo, base):
    return repo if base is None else f'{repo} (base: {base})'


def load_mapping(manifest_path):
    """Manifest -> {(repo, base or None): {dest: source}}. A target in several
    groups gets the union of their files; a duplicate dest keeps the LAST
    group's source (groups are emitted most-generic-first by classify-repos.py).
    ManifestError on an unreadable manifest, one with no target, a target that is
    not OWNER/<name>, or a base other than dev or main."""
    try:
        cfg = yaml.safe_load(Path(manifest_path).read_text())
    except (OSError, yaml.YAMLError) as err:
        msg = f'cannot read the manifest {manifest_path}: {err}'
        raise ManifestError(msg) from None
    groups = cfg.get('group') if isinstance(cfg, dict) else None
    if not isinstance(groups, list) or not groups:
        msg = f'{manifest_path} lists no sync group, so it is no classify-repos.py manifest'
        raise ManifestError(msg)
    mapping = {}
    for group in groups:
        if not isinstance(group, dict):
            msg = f'{manifest_path}: a sync group is not a mapping: {group!r}'
            raise ManifestError(msg)
        repos = [r.strip() for r in (group.get('repos') or '').splitlines() if r.strip()]
        base = group.get('base')
        if base is not None and base not in BASES:
            msg = f'unknown base {base!r} for {", ".join(repos)} (want one of {sorted(BASES)})'
            raise ManifestError(msg)
        files = group.get('files') or []
        for repo in repos:
            target_owner, _, name = repo.partition('/')
            if target_owner != OWNER or not name or '/' in name:
                msg = (
                    f'{manifest_path}: {repo!r} is not <owner>/<name> under {OWNER}, '
                    'the owner this ci serves'
                )
                raise ManifestError(msg)
            dest_map = mapping.setdefault((repo, base), {})
            for entry in files:
                if isinstance(entry, str):
                    dest_map[entry] = entry
                else:
                    dest_map[entry['dest']] = entry['source']
    return mapping


def target_key(target):
    repo, base = target
    return repo, base or ''


def by_repo(items):
    """`items`, tuples led by their repo, as one list per repo, every order kept. The
    fan-out unit for writes: GitHub rejects a push racing another write to the same
    repository (`! [remote rejected] ... (failed)`), so one repo's targets never write
    from two workers at once."""
    groups = {}
    for item in items:
        groups.setdefault(item[0], []).append(item)
    return list(groups.values())


def clone(repo, dest_dir, base):
    """Shallow-clone the base (the default branch without one) with the gh
    credential helper wired in repo-locally (covers private targets and the
    later push)."""
    branch = [] if base is None else ['--branch', base]
    run(
        [
            'git',
            '-c',
            f'credential.helper={CRED_HELPER}',
            'clone',
            '--quiet',
            '--depth',
            '1',
            *branch,
            f'https://github.com/{repo}.git',
            str(dest_dir),
        ]
    )
    run(['git', 'config', 'credential.helper', CRED_HELPER], cwd=dest_dir)
    run(['git', 'config', 'user.name', GIT_USER], cwd=dest_dir)
    run(['git', 'config', 'user.email', GIT_EMAIL], cwd=dest_dir)


def copy_files(source_root, clone_dir, dest_map):
    """Copy sources from the checkout into the clone; return the staged dest paths
    that differ."""
    written = []
    for dest, source in sorted(dest_map.items()):
        target = clone_dir / dest
        src = source_root / source
        if not src.is_file():
            msg = f'source file missing in ci checkout: {source}'
            raise FileNotFoundError(msg)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(src, target)  # copies bytes + mode (x-bit survives)
        written.append(dest)
    if written:
        run(['git', 'add', '--', *written], cwd=clone_dir)
    diff = run(['git', 'diff', '--cached', '--name-only'], cwd=clone_dir).stdout.split()
    return sorted(diff)


def default_branch(clone_dir):
    """The branch a clone without --branch checked out: the repo's default."""
    return run(['git', 'rev-parse', '--abbrev-ref', 'HEAD'], cwd=clone_dir).stdout.strip()


def own_head(row, repo):
    return ((row.get('head') or {}).get('repo') or {}).get('full_name') == repo


def open_pulls(repo, base):
    """The open sync pull requests of this target, newest first: only heads in this
    repository. A fork's pull request can carry the same branch name, and the sweep
    arms or merges every row returned here with a write credential."""
    scope = '' if base is None else f'&base={base}'
    rows = REST.pages(f'repos/{repo}/pulls?state=open&sort=created&direction=desc{scope}')
    head = branch_for(base)
    return [
        row for row in rows if (row.get('head') or {}).get('ref') == head and own_head(row, repo)
    ]


def open_pull(repo, base):
    rows = open_pulls(repo, base)
    return rows[0] if rows else None


def add_label(repo, number):
    """Label the PR when the repo has PR_LABEL; a missing label is never created, and a
    failure is a warning, never a failed sync."""
    try:
        if REST.get_or_none(f'repos/{repo}/labels/{PR_LABEL}') is not None:
            REST.send('POST', f'repos/{repo}/issues/{number}/labels', {'labels': [PR_LABEL]})
    except ghrest.ApiError as err:
        print(
            workflow_commands.command(
                'warning', f'{repo}#{number}: label {PR_LABEL} was not applied: {err}'
            )
        )


def ensure_pr(repo, base, into, changed, seen):
    """Open the sync PR into `into` unless one is open. `seen` is the open one read before the
    push, None when there was none; it is read again, since GitHub can merge it before the
    push lands."""
    if seen is not None and open_pull(repo, base) is not None:
        print('  PR already open; force-push refreshed it')
        return
    # GitHub renders a newline in a PR body as a line break: one line per paragraph.
    body_lines = [
        (
            f'Synced from [{CI}](https://github.com/{CI}) by '
            '`scripts/sync-files.py`. Files carrying a `Synced from cplieger/ci` header are '
            f'overwritten on every sync, so change the canonical copy in {CI} '
            "instead. Auto-merges once this repo's required checks pass."
        ),
        '',
        'Files updated in this run:',
        *[f'- `{path}`' for path in changed],
    ]
    pr = REST.send(
        'POST',
        f'repos/{repo}/pulls',
        {'title': PR_TITLE, 'head': branch_for(base), 'base': into, 'body': '\n'.join(body_lines)},
    )
    add_label(repo, pr['number'])
    workflow_commands.say(t'  opened PR: {pr["html_url"]}')


def close_stale_pr(repo, base, row):
    """No diff this run: close a leftover open sync PR whose content has since landed
    on its target branch some other way. Each failed step is a warning. `row` comes
    from open_pulls, so its head branch is this repository's to delete."""
    number, label = row['number'], target_label(repo, base)
    steps = [
        ('comment', 'POST', f'repos/{repo}/issues/{number}/comments', {'body': CLOSE_COMMENT}),
        ('close', 'PATCH', f'repos/{repo}/pulls/{number}', {'state': 'closed'}),
        ('branch delete', 'DELETE', f'repos/{repo}/git/refs/heads/{branch_for(base)}', None),
    ]
    for what, method, path, body in steps:
        try:
            REST.send(method, path, body)
        except ghrest.ApiError as err:
            # 422 is GitHub's answer for a ref that no longer exists.
            if what != 'branch delete' or err.status != 422:
                print(
                    workflow_commands.command(
                        'warning', f'{label}: stale sync PR #{number}: {what} failed: {err}'
                    )
                )
    print(f'  closed stale sync PR #{number}')


def carries(clone_dir, number, head, into):
    """Whether merging open sync PR `number` at `head` into `into` gives exactly the tree this
    run would push, the checked-out base plus the staged files: a push would then only
    restart the PR's checks. The merge is GitHub's own test merge, refs/pull/<number>/merge,
    whose parents are the base and the head it merged, read together with `into`'s live tip.
    A base that moved since the clone, a test merge of another base or head, one GitHub has
    not made or is still remaking (a conflict, a base it has not caught up with), or any
    git failure answers no, and the branch is pushed again."""
    refs = [f'+refs/pull/{number}/merge:refs/sync/merge', f'+refs/heads/{into}:refs/sync/base']
    fetch = ['git', 'fetch', '--quiet', '--depth', '1', 'origin', *refs]
    if run(fetch, cwd=clone_dir, check=False).returncode != 0:
        return False
    # cat-file shows the parents a depth-1 fetch keeps out of rev-parse.
    merge = run(['git', 'cat-file', '-p', 'refs/sync/merge'], cwd=clone_dir, check=False)
    tips = run(['git', 'rev-parse', 'HEAD', 'refs/sync/base'], cwd=clone_dir, check=False)
    staged = run(['git', 'write-tree'], cwd=clone_dir, check=False)
    if merge.returncode or tips.returncode or staged.returncode:
        return False
    header = merge.stdout.split('\n\n', 1)[0].splitlines()
    tree = [line.split()[1] for line in header if line.startswith('tree ')]
    parents = [line.split()[1] for line in header if line.startswith('parent ')]
    checked_out, live = tips.stdout.split()
    return (
        live == checked_out and parents == [checked_out, head] and tree == [staged.stdout.strip()]
    )


def sync_repo(repo, base, dest_map, source_root, dry_run):
    """Sync one target. Returns 'changed', 'kept', 'clean', or 'dry'."""
    branch = branch_for(base)
    with tempfile.TemporaryDirectory(prefix='sync-') as tmp:
        clone_dir = Path(tmp) / 'repo'
        clone(repo, clone_dir, base)
        into = base if base is not None else default_branch(clone_dir)
        run(['git', 'checkout', '--quiet', '-B', branch], cwd=clone_dir)
        changed = copy_files(source_root, clone_dir, dest_map)

        if not changed:
            print('  in sync (no diff)')
            if not dry_run:
                # A clean target is in sync whether or not its leftover PR can be read.
                try:
                    row = open_pull(repo, base)
                except ghrest.ApiError as err:
                    print(
                        workflow_commands.command(
                            'warning',
                            f'{target_label(repo, base)}: the open sync PR lookup failed: {err}',
                        )
                    )
                    return 'clean'
                if row is not None:
                    close_stale_pr(repo, base, row)
            return 'clean'

        workflow_commands.say(t'  {len(changed)} file(s) differ: {", ".join(changed)}')
        if dry_run:
            return 'dry'

        row = open_pull(repo, base)
        head = ((row or {}).get('head') or {}).get('sha')
        onto = ((row or {}).get('base') or {}).get('ref')
        if head and onto == into and carries(clone_dir, row['number'], head, into):
            number = row['number']
            live = run(['git', 'rev-parse', 'HEAD'], cwd=clone_dir).stdout.strip()
            tested = tested_base(repo, number, head, branch)
            if tested in (None, (into, live)) or not check_failed(repo, head, branch):
                print(f'  open sync PR #{number} already merges to these files: not pushed')
                return 'kept'
            print(
                f'  open sync PR #{number} already merges to these files, but its required check '
                f'failed and its last CI run tested {tested[0]}@{tested[1][:10]}, not '
                f'{into}@{live[:10]}: pushing it again to re-run that check on the current base'
            )
        run(['git', 'commit', '--quiet', '-m', COMMIT_SUBJECT], cwd=clone_dir)
        run(
            ['git', 'push', '--quiet', '--force', 'origin', f'HEAD:refs/heads/{branch}'],
            cwd=clone_dir,
        )
        ensure_pr(repo, base, into, changed, row)
        return 'changed'


def sync_target(target, dest_map, source_root, dry_run):
    """sync_repo inside the target's log group; None when the target failed."""
    repo, base = target
    label = target_label(repo, base)
    print(workflow_commands.command('group', label))
    try:
        return sync_repo(repo, base, dest_map, source_root, dry_run)
    except (subprocess.CalledProcessError, ghrest.ApiError, OSError) as exc:
        detail = (
            exc.stderr.strip()
            if isinstance(exc, subprocess.CalledProcessError) and exc.stderr
            else str(exc)
        )
        print(workflow_commands.command('warning', f'{label}: sync failed — {detail}'))
        return None
    finally:
        print(workflow_commands.command('endgroup'))


def fork_names():
    """Full names of every fork OWNER owns.

    Fail closed: a target repo is only writable by this engine once it is known
    NOT to be a fork, so an unreadable repo list aborts the run rather than
    proceeding on an unverified manifest.
    """
    try:
        # The App token's listing (classify-repos.py discover_repos says why).
        repos = REST.pages(
            'installation/repositories',
            key='repositories',
            row=lambda r: (
                isinstance(r, dict)
                and isinstance(r.get('name'), str)
                and type(r.get('fork')) is bool
            ),
        )
        owned = owner.owned_rows(repos, OWNER)
    except (ghrest.ApiError, owner.OwnerError) as err:
        sys.exit(
            f"sync-files: cannot read {OWNER}'s repo list, so forks cannot "
            f'be excluded — refusing to sync: {err}'
        )
    return {repo['full_name'] for repo in owned if repo['fork']}


def drop_forks(mapping):
    """Remove fork targets from the mapping, naming each one dropped.

    classify-repos.py already filters forks, but --manifest is an argument, so
    the engine cannot assume the file it was handed was generated that way.
    """
    forks = fork_names()
    kept = {}
    for target, dest_map in mapping.items():
        if target[0] in forks:
            print(
                workflow_commands.command(
                    'notice', f'{target_label(*target)}: skipped, repo is a fork'
                )
            )
            continue
        kept[target] = dest_map
    return kept


def sweep_lookup(target):
    """The target's open sync PRs; none, after a warning, when the lookup failed."""
    repo, base = target
    try:
        return open_pulls(repo, base)
    except ghrest.ApiError as err:
        print(
            workflow_commands.command(
                'warning', f'{target_label(repo, base)}: the open sync PR lookup failed: {err}'
            )
        )
        return []


def delete_merged_head(repo, number):
    """The branch delete `gh pr merge --delete-branch` makes; a 422 means the merge
    already deleted it. The PR came from open_pulls, so its head is this repository's."""
    try:
        REST.send('DELETE', f'repos/{repo}/git/refs/heads/{BRANCH}')
    except ghrest.ApiError as err:
        if err.status != 422:
            workflow_commands.say(
                t'  WARN: merged {repo}#{number} but could not delete {BRANCH}: {err}'
            )


def fresh(repo, number):
    """A fresh read of the pull request; None when it cannot be read."""
    try:
        return REST.get(f'repos/{repo}/pulls/{number}')
    except ghrest.ApiError:
        return None


def arm_default(repo, number):
    """Arm a main-default target's PR, else squash-merge it directly: GitHub refuses
    --auto on a pull request that is already merge-ready. A rate-limit refusal is no
    such answer, so it leaves the PR open unless a re-read finds it merged: `gh pr
    merge` is several requests, and the refused one can follow the merge."""
    # gh reads an OWNER/REPO#NUMBER shorthand as a branch name, hence --repo.
    args = ['pr', 'merge', '--auto', '--squash', '--delete-branch', '--repo', repo, str(number)]
    try:
        auto = RUN(args)
    except (ghrest.ApiError, OSError) as err:
        workflow_commands.say(
            t'  WARN: failed to merge {repo}#{number}: auto-merge did not run ({err})'
        )
        return
    if auto.returncode == 0:
        workflow_commands.say(t'{repo}#{number}: armed')
        return
    refused = ' '.join(auto.stderr.decode(errors='replace').split()) or f'exit {auto.returncode}'
    if ghrest.refused_by_rate_limit(auto):
        if (row := fresh(repo, number)) and row.get('merged_at'):
            workflow_commands.say(t'{repo}#{number}: merged')
            return
        workflow_commands.say(
            t'  WARN: failed to merge {repo}#{number}: auto-merge rate limited ({refused})'
        )
        return
    try:
        REST.send('PUT', f'repos/{repo}/pulls/{number}/merge', {'merge_method': 'squash'})
    except ghrest.ApiError as err:
        workflow_commands.say(
            t'  WARN: failed to merge {repo}#{number}: auto-merge refused ({refused}) and {err}'
        )
        return
    workflow_commands.say(t'{repo}#{number}: merged')
    delete_merged_head(repo, number)


def arm(pr, merge_checked):
    """Arm or merge one open sync PR. Every refusal is only a warning: arm_open_prs
    grades the sweep on how long each pull request's head has waited, not on whether this
    minute's arm succeeded."""
    repo, base, number, _created = pr
    workflow_commands.say(t'Enabling auto-merge on {repo}#{number}')
    if base is None:
        arm_default(repo, number)
        return
    # A base target's PR is armed or merged only after merge_checked's fresh read of its
    # base and head; merge_checked owns why.
    if not merge_checked(repo, number, base=base, head=branch_for(base)):
        workflow_commands.say(t'  WARN: failed to merge {repo}#{number}')


def check_failed(repo, sha, branch):
    """Whether the required check at the head `sha` of the open sync PR from `branch` concluded
    without success, a cancelled run included. A pull request's CI does not run again when its
    base moves, so a push from the current base is what re-runs that check there. Every other
    state answers no: a missing or unreadable check keeps the head, so the sweep reports it once
    the head is past STALE_AFTER."""
    import release_maintenance

    api = release_maintenance.Api(run=RUN, pause=PACER.pause)
    return validate_state(api, repo, sha, branch) == 'red'


def validate_state(api, repo, sha, branch):
    """The required check at `sha` as 'green', 'red', 'pending', 'queued' or 'absent'; None
    when a listing could not be read. 'pending' is the check still running; 'queued' is no
    run of the check yet while a pull-request run of the repository's CI workflow from
    `branch` at `sha` is still queued or running, which creates it; 'absent' is neither,
    which no waiting clears."""
    import release_maintenance

    try:
        runs = release_maintenance.validate_runs(api, repo, sha)
        ci = [] if runs else ci_runs(api, repo, sha, branch)
    except release_maintenance.GhError:
        return None
    if not runs:
        return 'queued' if any(r.get('status') != 'completed' for r in ci) else 'absent'
    if any(r.get('status') == 'completed' and r.get('conclusion') != 'success' for r in runs):
        return 'red'
    return 'pending' if any(r.get('status') != 'completed' for r in runs) else 'green'


def ci_runs(api, repo, sha, branch):
    """The runs of `repo`'s CI workflow that pull-request pushes to `branch` started at
    `sha`, so a dispatched run or another branch's never counts; none when the repository
    has no such workflow, which then never answers the check."""
    import release_maintenance

    scope = f'head_sha={sha}&event=pull_request&branch={quote(branch, safe="")}'
    try:
        return api.runs(f'repos/{repo}/actions/workflows/{CI_WORKFLOW}/runs?{scope}')
    except release_maintenance.GhError as err:
        if err.status == 404:
            return []
        raise


def tested_base(repo, number, head, branch):
    """The base, as (ref, sha), that GitHub recorded for sync PR `number` in the newest (by
    run_number) pull-request run of the CI workflow at `head`, once that run has completed. The
    record is a snapshot taken with the run, so a base that moved since never reads as tested.
    None while that run is queued or running, when no run of the pull request is listed, when
    the record lacks either value, or when the runs cannot be read."""
    import release_maintenance

    api = release_maintenance.Api(run=RUN, pause=PACER.pause)
    try:
        runs = ci_runs(api, repo, head, branch)
    except release_maintenance.GhError:
        return None
    mine = [
        (ci.get('run_number') or 0, ci.get('status'), pr.get('base') or {})
        for ci in runs
        for pr in ci.get('pull_requests') or []
        if pr.get('number') == number
    ]
    if not mine:
        return None
    _, status, base = max(mine, key=lambda m: m[0])
    tested = base.get('ref'), base.get('sha')
    return tested if status == 'completed' and all(tested) else None


def stale_reason(repo, row, state, check):
    """Why a pull request whose head is past STALE_AFTER has not merged, as (reason, ours):
    `ours` is whether this engine can act on it, so a consumer's own check that is red or still
    running is never reported as a sync failure. A check GitHub never created is this
    engine's: the workflow that would answer it is a file this engine syncs. `row` is a
    fresh read of the pull request, None when it failed."""
    if row is None:
        return 'could not be read', True
    if not row.get('auto_merge'):
        return ('a draft, which no run can arm' if row.get('draft') else 'not armed'), True
    head = row.get('head') or {}
    answer = state(repo, head.get('sha') or '', head.get('ref') or '')
    reasons = {
        None: (f'armed, and its `{check}` could not be read', True),
        'absent': (f'armed, and no `{check}` run exists at its head', True),
        'green': (f'armed with `{check}` green, and GitHub has not merged it', True),
        'pending': (f'armed, and its own `{check}` is still running', False),
        'queued': (f'armed, and its own CI run has not reached `{check}` yet', False),
        'red': (f'armed, waiting on its own red `{check}`', False),
    }
    return reasons[answer]


def head_age(repo, row, now, opened_for):
    """How long the pull request's head has waited, from its commit's committer date, which
    the engine stamps just before each push: a refreshed head starts a new wait. A head
    pushed from elsewhere keeps its own commit's date. `opened_for`, the pull request's own
    age, when the head, its commit or the date cannot be read."""
    sha = ((row or {}).get('head') or {}).get('sha')
    if not sha:
        return opened_for
    try:
        stamp = REST.get(f'repos/{repo}/commits/{sha}')['commit']['committer']['date']
        return now - dt.datetime.fromisoformat(stamp)
    except ghrest.ApiError, KeyError, TypeError, ValueError:
        return opened_for


def graded(prs, now, state, check):
    """The swept pull requests whose head is older than STALE_AFTER as (stuck, waiting),
    each entry `repo#number (<hours>h, <reason>)` in sweep order with the head's age: the
    ones this engine can act on, and the ones waiting on their own repository's
    required check. `prs` is the listing read before the arms, so each candidate is read
    again: one this sweep merged is in neither list. A pull request opened inside the window
    is not read at all: its head became its head no earlier than it opened."""
    stuck, waiting = [], []
    for repo, _base, number, created in prs:
        age = now - dt.datetime.fromisoformat(created)
        if age <= STALE_AFTER:
            continue
        row = fresh(repo, number)
        if row is not None and row.get('state') != 'open':
            continue
        age = head_age(repo, row, now, age)
        if age <= STALE_AFTER:
            continue
        reason, ours = stale_reason(repo, row, state, check)
        entry = f'{repo}#{number} ({age // dt.timedelta(hours=1)}h, {reason})'
        (stuck if ours else waiting).append(entry)
    return stuck, waiting


def publish_stuck(stale):
    """Hand the stuck list to the step's `stuck` output, which sync.yaml passes to
    notify-failure.yaml, so the tracker issue names each pull request rather than only
    the step that failed."""
    path = os.environ.get('GITHUB_OUTPUT')
    if not path:
        return
    # The random delimiter no value can end early (the Actions docs' multiline form).
    delimiter = f'ghadelimiter_{uuid.uuid4()}'
    body = ''.join(f'- {item}\n' for item in stale)
    with open(path, 'a') as fh:
        fh.write(f'stuck<<{delimiter}\n{body}{delimiter}\n')


def arm_open_prs(mapping, workers):
    """Arm or merge every open sync PR a fresh read finds; 1 when the head of one of them is
    past STALE_AFTER and this engine can act on it, else 0. One past the window that is armed
    and waiting on its own repository's red or running required check is a warning:
    nothing here can clear another repository's check. So a failure that refuses every arm
    at once, an expired token or a narrowed scope, is warnings on a green run until a head
    stays unchanged past the window, which a sync refreshing every head each day postpones.
    A target whose lookup fails is warned and skipped, and does not change the exit."""
    # Imported in each function that reads a check or a run, so file propagation loads
    # the tracker modules only for a target whose open sync PR it may keep.
    import release_maintenance

    api = release_maintenance.Api(run=RUN, pause=PACER.pause)
    merge_checked = functools.partial(release_maintenance.report_merge_checked, api)
    targets = sorted(mapping, key=target_key)
    prs = [
        (repo, base, row['number'], row['created_at'])
        for (repo, base), rows in fanout.ordered(targets, sweep_lookup, workers)
        for row in rows
    ]
    # fanout.ordered yields lazily, so draining it is what runs the arms.
    for _group in fanout.ordered(
        by_repo(prs), lambda group: [arm(pr, merge_checked) for pr in group], workers
    ):
        pass
    stuck, waiting = graded(
        prs,
        dt.datetime.now(dt.UTC),
        functools.partial(validate_state, api),
        release_maintenance.VALIDATE_CHECK,
    )
    hours = STALE_AFTER // dt.timedelta(hours=1)
    if waiting:
        print(
            workflow_commands.command(
                'warning',
                f'sync pull request(s) past {hours}h on their own checks: {", ".join(waiting)}',
            )
        )
    if not stuck:
        return 0
    publish_stuck(stuck)
    print(
        workflow_commands.command(
            'error', f'sync pull request(s) stuck past {hours}h: {", ".join(stuck)}'
        )
    )
    return 1


def main():
    ap = argparse.ArgumentParser(description=f'{OWNER} file-sync engine')
    ap.add_argument(
        '--manifest',
        default='.github/sync.yml',
        help='repo↔file mapping (generated by classify-repos.py)',
    )
    ap.add_argument(
        '--source-dir', default='.', help=f'root of the {CI} checkout holding the sources'
    )
    ap.add_argument(
        '--dry-run', action='store_true', help='report diffs only; no push, no PR, no close'
    )
    ap.add_argument(
        '--only',
        default=os.environ.get('SYNC_ONLY', ''),
        help='comma/space-separated repo names to limit the run (default: $SYNC_ONLY)',
    )
    ap.add_argument(
        '--allow-forks', action='store_true', help='sync forks too (default: forks are skipped)'
    )
    ap.add_argument(
        '--arm-open-prs',
        action='store_true',
        help='arm or merge the open sync PRs of the selected targets, then exit',
    )
    ap.add_argument(
        '--workers',
        type=int,
        default=fanout.WORKERS,
        help=f'repos handled at once, 1 to {fanout.MAX_WORKERS} (default {fanout.WORKERS})',
    )
    args = ap.parse_args()
    if not 1 <= args.workers <= fanout.MAX_WORKERS:
        ap.error(f'--workers must be 1 to {fanout.MAX_WORKERS}')
    PACER.gap = WRITE_GAP if args.workers > 1 else 0.0

    source_root = Path(args.source_dir).resolve()
    try:
        mapping = load_mapping(args.manifest)
    except ManifestError as err:
        sys.exit(workflow_commands.command('error', f'sync-files: {err}'))
    if args.only:
        wanted = {w.strip() for w in args.only.replace(',', ' ').split() if w.strip()}
        # A mistyped name would otherwise sync nothing for it and still pass.
        unknown = sorted(wanted - {t[0].split('/')[-1] for t in mapping})
        if unknown or not wanted:
            names = ', '.join(map(repr, unknown)) or 'an empty list'
            sys.exit(
                workflow_commands.command('error', f'sync-files: --only names no target: {names}')
            )
        mapping = {t: f for t, f in mapping.items() if t[0].split('/')[-1] in wanted}
    if not args.allow_forks:
        mapping = drop_forks(mapping)
    if args.arm_open_prs:
        sys.exit(arm_open_prs(mapping, args.workers))

    if not mapping:
        print('nothing to sync (empty mapping after filters)')
        return

    counts = {'changed': 0, 'kept': 0, 'clean': 0, 'dry': 0}
    failures = []
    repos = by_repo(sorted(mapping, key=target_key))
    outcomes = fanout.ordered(
        repos,
        lambda group: [sync_target(t, mapping[t], source_root, args.dry_run) for t in group],
        args.workers,
    )
    for group, group_outcomes in outcomes:
        for target, outcome in zip(group, group_outcomes, strict=True):
            if outcome is None:
                failures.append(target_label(*target))
            else:
                counts[outcome] += 1

    total = len(mapping)
    noun = 'repo(s)' if all(base is None for _repo, base in mapping) else 'target(s)'
    failed = t' ({", ".join(failures)})' if failures else t''
    print()
    workflow_commands.say(
        t'{total} {noun}: {counts["changed"]} synced · '
        t'{counts["clean"]} already in sync · {counts["kept"]} open PRs kept · '
        t'{counts["dry"]} with pending diffs (dry-run) · '
        t'{len(failures)} failed{failed}'
    )
    if failures:
        sys.exit(1)


if __name__ == '__main__':
    main()
