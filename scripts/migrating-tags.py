#!/usr/bin/env python3
"""Refuse a pull request whose docs title a section by a version or name an untagged one.

Refused, of what `git diff BASE...HEAD` adds under a docs/ folder: a heading
titled by a version, a docs/migrating.md `git diff` range end that is no tag,
and a file named for a version above its lane's highest tag; body prose is
never read (docs/workflows.md has the rules). Usage: migrating-tags.py BASE,
from the repository root; an empty BASE (a push or a dispatch) passes with
nothing read. Exit 0 passes, 1 lists the refusals.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import PurePosixPath

import workflow_commands as wc

IDS = r'[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*'
CORE = rf'(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:-(?P<pre>{IDS}))?'
# CORE without its groups: a pattern holding two versions cannot repeat a group name.
VERSION = rf'v?\d+\.\d+\.\d+(?:-{IDS})?'
VERSION_NAME = re.compile(rf'v?{CORE}')
TAG_NAME = re.compile(rf'v{CORE}(?:\+{IDS})?')
# Not inside a word or a longer dotted number such as an address.
NAMED = re.compile(rf'(?<!\w)(?<!\d\.)v?{CORE}(?!\w|\.\d)')
ONLY_VERSIONS = re.compile(rf'{VERSION}(?:[ \t]*(?:(?i:to)|\.\.\.?)[ \t]*{VERSION})?')
GIT_DIFF = re.compile(r'git[ \t]+diff(?:[ \t]+-[^\s`]*)*[ \t]+(?P<range>(?:<[^>\n]*>|[^\s`<\]])+)')
# A range end naming a release, lane-prefixed or not; a placeholder such as
# <old tag> or v1.0.0-dev.<old> is a template and never matches.
RANGE_END = re.compile(rf'(?:[\w.-]+/)*{VERSION}(?:\+{IDS})?')
HEADING = re.compile(r' {0,3}#{1,6}[ \t]+(?P<text>.*?)(?:[ \t]+#+)?\s*')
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
    """Git's stdout decoded without universal newlines, so its lines split only at LF, as
    git counts them, and a lone CR stays inside its line."""
    r = subprocess.run(['git', '--literal-pathspecs', *args], capture_output=True)
    if r.returncode:
        raise SystemExit(f'git {args[0]} failed: {r.stderr.decode(errors="replace").strip()}')
    return r.stdout.decode(errors='replace')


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
    """A path as git's C quoting writes it, for a name holding a quote, a backslash, a
    control character or, by default, a byte above ASCII."""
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


def range_ends(text: str):
    """Each end of a `git diff A..B` or `A...B` range on TEXT that names a release."""
    for m in GIT_DIFF.finditer(text):
        ends = re.split(r'\.{2,3}', m['range'], maxsplit=1)
        if len(ends) == 2:
            for end in ends:
                end = re.sub(r'^(?:refs/)?tags/', '', end.strip('.,;:!?()[]*_\'"'))
                if RANGE_END.fullmatch(end):
                    yield end


def refusals(base: str) -> list[tuple[str, int, str]]:
    names = git('tag', '--list').split('\n')
    tags = set(names)
    tagged = lanes(names)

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
        migrating = PurePosixPath(path).match('docs/migrating.md')
        heading = HEADING.fullmatch(text)
        title = heading and heading['text'].strip()
        if heading and (
            (UPGRADE.match(title) and NAMED.search(title))
            or (migrating and ONLY_VERSIONS.fullmatch(title.replace('`', '').strip()))
        ):
            if blob not in fences:
                fences[blob] = fenced(git('cat-file', 'blob', blob))
            if number not in fences[blob]:
                found.append((path, number, f'the heading {title!r} names a version'))
        if migrating:
            for end in range_ends(text):
                if end not in tags:
                    found.append((path, number, f'the range end {end} is not a tag'))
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
