#!/usr/bin/env python3
"""Refuse a pull request whose docs name a release that is not tagged yet.

Refused, of what `git diff BASE...HEAD` adds under a docs/ folder: an upgrade
heading naming a version, a docs/migrating.md version above its lane's highest
tag, and a file named for such a version (docs/workflows.md has the rules).
Usage: migrating-tags.py BASE, from the repository root; an empty BASE (a push
or a dispatch) passes with nothing read. Exit 0 passes, 1 lists the refusals.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import PurePosixPath

import workflow_commands as wc

CORE = (
    r'(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)'
    r'(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?'
)
VERSION_NAME = re.compile(rf'v?{CORE}')
TAG_NAME = re.compile(rf'v{CORE}(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?')
# Not inside a word or a longer dotted number such as an address; a range
# such as v1.2.0..v1.3.0 holds two versions.
BEFORE, AFTER = r'(?<!\w)(?<!\d\.)', r'(?!\w|\.\d)'
NAMED = re.compile(rf'{BEFORE}v?{CORE}{AFTER}')
# A bare dotted triple on a migrating.md line is often no release (a WCAG
# criterion, a data set's version), so a version there carries its v or is
# an npm specifier's, right after the @.
PINNED = re.compile(rf'(?:{BEFORE}v|(?<=@)){CORE}{AFTER}')
# The name written right before a version: a lane, a module path ending in
# one, or a Go module's /vN major suffix.
LANE_TOKEN = re.compile(r'(?P<token>[\w./-]*)@?[ \t`]*$')
HEADING = re.compile(r' {0,3}#{1,6}[ \t]+(?P<text>.*)')
UPGRADE = re.compile(r'(?:upgrading[ \t]+to|from|since)\b', re.IGNORECASE)
FENCE = re.compile(r' {0,3}(?P<fence>`{3,}|~{3,})(?P<info>.*)')
HUNK = re.compile(r'@@ -\d+(?:,\d+)? \+(?P<start>\d+)(?:,\d+)? @@')
INDEX = re.compile(r'index [0-9a-f]+\.\.(?P<blob>[0-9a-f]+)')
ESCAPES = {b'a': 7, b'b': 8, b't': 9, b'n': 10, b'v': 11, b'f': 12, b'r': 13, b'"': 34, b'\\': 92}
FIX = (
    'name the section by its change; '
    '`git diff <old tag>..<new tag> -- <path>` gives the steps between two pins'
)


def precedence(m: re.Match[str]) -> tuple:
    """The semver precedence key of a CORE match: a prerelease sorts below its release."""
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
        m = TAG_NAME.fullmatch(name)
        if m and (best is None or precedence(m) > best[0]):
            found[lane] = (precedence(m), tag)
    return found


def docs_dir(path: str) -> str | None:
    """The directory holding PATH's nearest docs/ ancestor, or None outside every docs/."""
    parts = PurePosixPath(path).parts[:-1]
    if 'docs' not in parts:
        return None
    return '/'.join(parts[: len(parts) - 1 - parts[::-1].index('docs')])


def file_version(name: str) -> re.Match[str] | None:
    """The version a file NAME is named for: its stem's, unless the extension is digits
    and so the version's own last part, else the whole name's."""
    stem, _, extension = name.rpartition('.')
    return (
        None if extension.isdigit() else VERSION_NAME.fullmatch(stem)
    ) or VERSION_NAME.fullmatch(name)


def unquote(name: str) -> str:
    """A path as git's C quoting writes it, for a name holding a quote, a backslash or a
    control character; core.quotePath makes every other byte above ASCII an octal escape."""
    if not name.startswith('"'):
        return name
    raw = re.sub(
        rb'\\([0-7]{3}|.)',
        lambda m: bytes([int(m[1], 8) if len(m[1]) == 3 else ESCAPES[m[1]]]),
        name[1:-1].encode(),
    )
    return raw.decode(errors='replace')


def added_lines(base: str):
    """Yields (path, post-image blob, line number, text) for each line the diff adds."""
    diff = git(
        '-c',
        'core.quotePath=true',
        'diff',
        '-M',
        '--unified=0',
        '--full-index',
        '--src-prefix=a/',
        '--dst-prefix=b/',
        '--submodule=short',
        '--no-color',
        '--no-ext-diff',
        '--no-textconv',
        f'{base}...HEAD',
    )
    path = blob = number = None
    for line in diff.split('\n'):
        if line.startswith('diff --git '):
            path = blob = number = None
        elif number is not None and line.startswith('+'):
            yield path, blob, number, line[1:]
            number += 1
        elif m := HUNK.match(line):
            number = int(m['start'])
        elif number is not None:
            continue
        elif m := INDEX.match(line):
            blob = m['blob']
        elif line.startswith(('+++ b/', '+++ "b/')):
            # git ends the header with a tab when the name holds a space.
            path = unquote(line[4:].removesuffix('\t')).removeprefix('b/')


def fenced(text: str) -> set[int]:
    """The numbers of TEXT's lines inside a fenced code block, as CommonMark reads one: a
    backtick fence's info has no backtick, and the closing fence is the opener's
    character, at least as long, with nothing after it."""
    inside = ''
    lines = set()
    for number, line in enumerate(text.split('\n'), 1):
        m = FENCE.match(line)
        if inside:
            lines.add(number)
            if (
                m
                and m['fence'][0] == inside[0]
                and len(m['fence']) >= len(inside)
                and not m['info'].strip()
            ):
                inside = ''
        elif m and not (m['fence'][0] == '`' and '`' in m['info']):
            inside = m['fence']
            lines.add(number)
    return lines


def refusals(base: str) -> list[tuple[str, int, str]]:
    tagged = lanes(git('tag', '--list').split('\n'))
    named_lanes = sorted(tagged.keys() - {''}, key=len, reverse=True)

    def above(m: re.Match[str], lane: str) -> str | None:
        best = tagged.get(lane)
        where = f'lane {lane}' if lane else 'the root lane'
        if best is None:
            return f'{m[0]} is not tagged yet: {where} has no tag'
        if precedence(m) > best[0]:
            return f'{m[0]} is not tagged yet: {where} is at {best[1]}'
        return None

    def lane_of(path: str) -> str:
        directory = docs_dir(path)
        return directory if directory in tagged else ''

    def owner(before: str, lane: str) -> str:
        token = LANE_TOKEN.search(before)['token'].removesuffix('/')
        token = re.sub(r'/v\d+$', '', token)
        for named in named_lanes:
            if token == named or token.endswith(f'/{named}'):
                return named
        return lane

    found = []
    fields = iter(git('diff', '--name-status', '-z', '-M', f'{base}...HEAD').split('\0')[:-1])
    for code in fields:
        if code[0] in 'RC':
            next(fields)
        path = next(fields)
        if code[0] in 'ARC' and docs_dir(path) is not None:
            m = file_version(PurePosixPath(path).name)
            if m and (why := above(m, lane_of(path))):
                found.append((path, 1, f'the file is named for a version, and {why}'))

    fences: dict[str, set[int]] = {}
    for path, blob, number, text in added_lines(base):
        if docs_dir(path) is None or not path.endswith('.md'):
            continue
        heading = HEADING.fullmatch(text)
        if heading and UPGRADE.match(heading['text']) and NAMED.search(heading['text']):
            if blob not in fences:
                fences[blob] = fenced(git('cat-file', 'blob', blob))
            if number not in fences[blob]:
                found.append(
                    (path, number, f'the heading {heading["text"].strip()!r} names a version')
                )
        if PurePosixPath(path).name == 'migrating.md' and PurePosixPath(path).parent.name == 'docs':
            lane = lane_of(path)
            for m in PINNED.finditer(text):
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
