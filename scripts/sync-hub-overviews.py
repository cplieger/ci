#!/usr/bin/env python3
"""Push the generated Docker Hub overview page to every image repo, out of band.

The stable release writes each repo's Hub page; this renders it from the local
working tree and PATCHes it directly, so a renderer change need not wait on 22
release cadences. It also sets the Hub short description from the GitHub About
line (read with an authenticated `gh api`), cut to Hub's 100-byte limit and left
alone when the line is empty or unreadable. Dry-run by default; `--apply` writes.
The owner, of the GitHub repositories and the Hub images alike, is --owner, else
GITHUB_REPOSITORY_OWNER (or the owner part of GITHUB_REPOSITORY), and must be a
known one. Credentials: DOCKERHUB_TOKEN with DOCKERHUB_USERNAME, else the
`docker login` entry in ~/.docker/config.json; the token is never printed.

Usage:
    sync-hub-overviews.py --owner <owner> --workspace /workspace      # dry run, all repos
    sync-hub-overviews.py --owner <owner> --only docker-radvd --apply  # one repo, for real
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import subprocess
import sys
from pathlib import Path

import ghrest
import owner
import workflow_commands

HUB_API = 'https://hub.docker.com/v2'
DOCKER_INDEX = 'https://index.docker.io/v1/'
RENDERER = (
    Path(__file__).resolve().parent.parent / 'actions/render-hub-overview/render-hub-overview.py'
)
TIMEOUT = 30
# Hub answers 400 to a longer short description, so it is cut here the way the
# release's peter-evans/dockerhub-description step cuts it: at 100 UTF-8 bytes.
SHORT_DESCRIPTION_MAX_BYTES = 100


def short_description(about: str) -> str:
    """The About line cut to Hub's byte limit without splitting a character."""
    raw = about.encode()[:SHORT_DESCRIPTION_MAX_BYTES]
    return raw.decode(errors='ignore')


def hub_credentials() -> tuple[str, str]:
    """Return (username, secret) from the environment or the docker config."""
    user = os.environ.get('DOCKERHUB_USERNAME', '')
    token = os.environ.get('DOCKERHUB_TOKEN', '')
    if user and token:
        return user, token
    cfg = Path(os.environ.get('DOCKER_CONFIG', Path.home() / '.docker')) / 'config.json'
    if not cfg.is_file():
        raise SystemExit(
            'no credentials: set DOCKERHUB_USERNAME + DOCKERHUB_TOKEN, '
            f'or run `docker login` (looked for {cfg})'
        )
    auth = json.loads(cfg.read_text()).get('auths', {}).get(DOCKER_INDEX, {}).get('auth')
    if not auth:
        raise SystemExit(f'{cfg} holds no {DOCKER_INDEX} entry; run `docker login`')
    decoded = base64.b64decode(auth).decode()
    user, _, token = decoded.partition(':')
    if not user or not token:
        raise SystemExit(f'{cfg}: {DOCKER_INDEX} entry is not user:secret')
    return user, token


class HubError(Exception):
    """A Hub request that failed: `status` is its HTTP status, None when no
    answer came back."""

    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _hub_call(path: str, jwt: str = '', data: dict | None = None, method: str = '') -> dict:
    """The JSON object one Hub API call at HUB_API answered with a 2xx; HubError
    otherwise, with the status when an answer came, naming the call and what
    failed, never Hub's own words."""
    headers = {}
    if jwt:
        headers['Authorization'] = f'JWT {jwt}'
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers['Content-Type'] = 'application/json'
    method = method or ('GET' if body is None else 'POST')
    try:
        resp = ghrest.request(
            method,
            f'{HUB_API}{path}',
            headers=headers,
            body=body,
            timeout=TIMEOUT,
            where=f'{method} {path}',
        )
    except ghrest.ApiError as err:
        raise HubError(err.status, str(err)) from None
    if not 200 <= resp.status < 300:
        raise HubError(resp.status, f'{method} {path}: HTTP {resp.status}')
    if method == 'PATCH' and not resp.body:
        return {}
    try:
        doc = json.loads(resp.body)
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        raise HubError(resp.status, f'{method} {path}: HTTP {resp.status}, not a JSON object')
    return doc


def hub_login(user: str, secret: str) -> str:
    try:
        token = _hub_call('/users/login/', data={'username': user, 'password': secret}).get('token')
    except HubError as e:
        if e.status is None:
            raise SystemExit(f'Docker Hub unreachable: {e}') from None
        if e.status in (401, 403):
            raise SystemExit(
                f'Docker Hub rejected the credentials for {user} (HTTP {e.status}). '
                'The token is wrong, expired or revoked. A PAT that no longer '
                'authenticates here fails `docker login` too, so check it against '
                'the registry before assuming this endpoint is the problem.'
            ) from None
        raise SystemExit(f'Docker Hub login failed: {e}') from None
    if not isinstance(token, str) or not token:
        raise SystemExit('Docker Hub login answered no token')
    return token


def hub_get_repo(jwt: str, image: str) -> dict | None:
    """The Hub repository record, or None when Hub's answer is an error or
    cannot be read."""
    try:
        return _hub_call(f'/repositories/{image}/', jwt=jwt)
    except HubError as e:
        if e.status is None:
            raise
        print(f'    read failed: {e}', file=sys.stderr)
        return None


def hub_patch(jwt: str, image: str, fields: dict[str, str]) -> bool:
    """Whether Hub took the write: False when it refused it or its answer
    cannot be read, so the next run reads the page again."""
    try:
        _hub_call(f'/repositories/{image}/', jwt=jwt, data=fields, method='PATCH')
        return True
    except HubError as e:
        if e.status is None:
            raise
        print(f'    write failed: {e}', file=sys.stderr)
        return False


def github_about(owner: str, repo: str) -> str | None:
    """The repo's GitHub About line, '' when unset, None when unreadable."""
    try:
        body = ghrest.get(f'repos/{owner}/{repo}')
    except ghrest.ApiError as err:
        workflow_commands.say(t'    About line unreadable: {err}', file=sys.stderr)
        return None
    about = body.get('description') if isinstance(body, dict) else None
    return (about or '').strip()


def pending_fields(
    page: str, about: str | None, current: dict[str, str | None]
) -> tuple[dict[str, str], list[str]]:
    """The Hub fields that differ from the rendered state, and notes on skipped ones."""
    fields: dict[str, str] = {}
    notes: list[str] = []
    if (current.get('full_description') or '').strip() != page.strip():
        fields['full_description'] = page
    if about is None:
        return fields, notes
    if not about:
        notes.append('GitHub About line is empty; short description left alone')
        return fields, notes
    short = short_description(about)
    if short != about:
        notes.append(
            f'GitHub About line is {len(about.encode())} bytes, cut to '
            f'{len(short.encode())} for the {SHORT_DESCRIPTION_MAX_BYTES}-byte limit'
        )
    if short != (current.get('description') or ''):
        fields['description'] = short
    return fields, notes


def image_repos(workspace: Path, only: list[str]) -> list[Path]:
    """Local clones that publish an image: a Dockerfile plus a README."""
    found = []
    for d in sorted(p for p in workspace.iterdir() if p.is_dir()):
        if only and d.name not in only:
            continue
        if (d / 'Dockerfile').is_file() and (d / 'README.md').is_file():
            found.append(d)
    return found


def render(repo: Path, owner: str, ref: str) -> str | None:
    proc = subprocess.run(
        [
            sys.executable,
            str(RENDERER),
            '--repo-root',
            str(repo),
            '--owner',
            owner,
            '--repo',
            repo.name,
            '--image',
            f'{owner}/{repo.name}',
            '--ref',
            ref,
        ],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        workflow_commands.say(
            t'    render failed: {proc.stderr.strip().splitlines()[-1]}', file=sys.stderr
        )
        return None
    return proc.stdout


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--workspace', default='.', help='directory holding the repo clones')
    ap.add_argument('--only', action='append', default=[], help='limit to this repo (repeatable)')
    ap.add_argument('--owner', help='GitHub owner (default: GITHUB_REPOSITORY_OWNER)')
    ap.add_argument('--ref', default='main', help='git ref the links point at (default: main)')
    ap.add_argument('--apply', action='store_true', help='write to Docker Hub (default: dry run)')
    args = ap.parse_args()
    try:
        args.owner = owner.argument_or_context(args.owner, '--owner')
    except owner.OwnerError as err:
        raise SystemExit(str(err)) from err

    if not RENDERER.is_file():
        raise SystemExit(f'renderer not found at {RENDERER}')

    repos = image_repos(Path(args.workspace), args.only)
    if not repos:
        raise SystemExit(f'no image repos found under {args.workspace}')

    user, secret = hub_credentials()
    jwt = hub_login(user, secret)
    workflow_commands.say(t'authenticated to Docker Hub as {user}')
    print()

    changed = same = skipped = failed = unreadable = 0
    for repo in repos:
        image = f'{args.owner}/{repo.name}'
        workflow_commands.say(t'{repo.name}')
        page = render(repo, args.owner, args.ref)
        if page is None:
            skipped += 1
            continue
        current = hub_get_repo(jwt, image)
        if current is None:
            failed += 1
            continue
        about = github_about(args.owner, repo.name)
        unreadable += about is None
        fields, notes = pending_fields(page, about, current)
        for note in notes:
            workflow_commands.say(t'    {note}')
        if not fields:
            print(f'    already current ({len(page.encode())} bytes)')
            same += 1
            continue
        if 'full_description' in fields:
            on_hub = len((current.get('full_description') or '').encode())
            print(f'    {on_hub} bytes on Hub -> {len(page.encode())} bytes rendered')
        if 'description' in fields:
            workflow_commands.say(t'    short description -> {fields["description"]!r}')
        if not args.apply:
            changed += 1
            continue
        if hub_patch(jwt, image, fields):
            print('    pushed')
            changed += 1
        else:
            failed += 1

    verb = 'pushed' if args.apply else 'would change'
    print(
        f'\n{verb}: {changed}   already current: {same}   '
        f'render-skipped: {skipped}   failed: {failed}   About unreadable: {unreadable}'
    )
    if not args.apply and changed:
        print('dry run, re-run with --apply to write')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
