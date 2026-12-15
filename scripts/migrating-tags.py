#!/usr/bin/env python3
"""Refuse a pull request whose docs name a release that is not tagged yet.

Usage: migrating-tags.py BASE, run from the repository root, BASE being the
pull request's base commit. An empty BASE (a push or a dispatch) passes with
nothing read. Of what `git diff BASE...HEAD` adds, it refuses:
- a Markdown heading in a .md file under a docs/ directory, at any depth, whose
  text opens with Upgrading to, From or Since and names a version;
- in a docs/migrating.md, a version above its lane's highest tag;
- a file under a docs/ directory named, less its extension, for such a version.
A file under DIR/docs/ belongs to lane DIR when tags DIR/v* exist, otherwise to
the root lane, tags v*; a version written DIR/vX.Y.Z belongs to lane DIR.
Versions compare by semver precedence, with or without the v, and a lane with
no tag has every version above it.

Exit 0 passes, 1 lists the refusals.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import PurePosixPath

import workflow_commands as wc

VERSION = (
    r'v?(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)'
    r'(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
)
VERSION_NAME = re.compile(VERSION)
# Not part of a word or of a longer dotted number such as an address.
NAMED = re.compile(rf'(?<![\w.]){VERSION}(?!\w|\.\d)')
HEADING = re.compile(r' {0,3}#{1,6}[ \t]+(?P<text>.*)')
UPGRADE = re.compile(r'(?:upgrading[ \t]+to|from|since)\b', re.IGNORECASE)
HUNK = re.compile(r'@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,\d+)? @@')
FIX = (
    'name the section by its change; '
    '`git diff <old tag>..<new tag> -- <path>` gives the steps between two pins'
)


def precedence(m: re.Match[str]) -> tuple:
    """The semver precedence key of a VERSION match: a prerelease sorts below its release."""
    pre = m['pre']
    ids = (
        ()
        if pre is None
        else tuple((0, int(p), '') if p.isdigit() else (1, 0, p) for p in pre.split('.'))
    )
    return int(m['major']), int(m['minor']), int(m['patch']), pre is None, ids


def git(*args: str) -> str:
    r = subprocess.run(
        ['git', '--literal-pathspecs', *args],
        capture_output=True,
        text=True,
        errors='replace',
    )
    if r.returncode:
        raise SystemExit(f'git {args[0]} failed: {r.stderr.strip()}')
    return r.stdout


def lanes(tags: list[str]) -> dict[str, tuple[tuple, str] | None]:
    """Each lane holding a v* tag, '' being the root, with its highest version tag's key and name."""
    found: dict[str, tuple[tuple, str] | None] = {}
    for tag in tags:
        lane, _, name = tag.rpartition('/')
        if not name.startswith('v'):
            continue
        best = found.setdefault(lane, None)
        m = VERSION_NAME.fullmatch(name)
        if m and (best is None or precedence(m) > best[0]):
            found[lane] = (precedence(m), tag)
    return found


def docs_dir(path: str) -> str | None:
    """The directory holding PATH's nearest docs/ ancestor, or None outside every docs/."""
    parts = PurePosixPath(path).parts[:-1]
    if 'docs' not in parts:
        return None
    return '/'.join(parts[: len(parts) - 1 - parts[::-1].index('docs')])


def added_lines(base: str, path: str):
    """Yields (line number, text) for each line the diff adds to PATH."""
    diff = git(
        'diff',
        '--unified=0',
        '--no-renames',
        '--no-color',
        '--no-ext-diff',
        '--no-textconv',
        f'{base}...HEAD',
        '--',
        path,
    )
    number = None
    for line in diff.split('\n'):
        if m := HUNK.match(line):
            number = int(m['start'])
        elif number is not None and line.startswith('+'):
            yield number, line[1:]
            number += 1


def refusals(base: str) -> list[tuple[str, int, str]]:
    tagged = lanes(git('tag', '--list').split('\n'))

    def above(m: re.Match[str], lane: str) -> str | None:
        best = tagged.get(lane)
        where = f'lane {lane}' if lane else 'the root lane'
        if best is None:
            return f'{m[0]} is not tagged yet: {where} has no tag'
        if precedence(m) > best[0]:
            return f'{m[0]} is not tagged yet: {where} is at {best[1]}'
        return None

    def owner(before: str, lane: str) -> str:
        prefix = re.search(r'[\w./-]*$', before)[0]
        return prefix[:-1] if prefix.endswith('/') and prefix[:-1] in tagged.keys() - {''} else lane

    found = []
    status = git('diff', '--name-status', '-z', '--no-renames', f'{base}...HEAD').split('\0')
    for code, path in zip(status[0:-1:2], status[1::2], strict=True):
        directory = docs_dir(path)
        if code == 'D' or directory is None:
            continue
        lane = directory if directory in tagged else ''
        name = PurePosixPath(path).name
        if code == 'A':
            m = VERSION_NAME.fullmatch(name) or VERSION_NAME.fullmatch(name.rpartition('.')[0])
            if m and (why := above(m, lane)):
                found.append((path, 1, f'the file is named for a version, and {why}'))
        if not name.endswith('.md'):
            continue
        migrating = name == 'migrating.md' and PurePosixPath(path).parent.name == 'docs'
        for number, text in added_lines(base, path):
            heading = HEADING.fullmatch(text)
            if heading and UPGRADE.match(heading['text']) and NAMED.search(heading['text']):
                found.append(
                    (path, number, f'the heading {heading["text"].strip()!r} names a version')
                )
            if migrating:
                for m in NAMED.finditer(text):
                    if why := above(m, owner(text[: m.start()], lane)):
                        found.append((path, number, why))
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        raise SystemExit('usage: migrating-tags.py BASE')
    if not argv[0]:
        wc.say(t'migrating tags: no pull request base, nothing to check')
        return 0
    found = refusals(argv[0])
    if not found:
        wc.say(t'migrating tags: OK')
        return 0
    wc.say(t'migrating tags: FAIL, {len(found)} refusal(s)')
    for path, number, why in found:
        print(wc.command('error', f'{why}. Fix: {FIX}', file=path, line=number))
    return 1


if __name__ == '__main__':
    raise SystemExit(wc.run_main(lambda: main(sys.argv[1:])))
