#!/usr/bin/env python3
"""Refuse a ports.yaml that breaks the rules of the images' port registry.

The rules on FILE alone: every entry holds a name, a repository and its ports,
each number/protocol, and an n from 1 to 78 that is not 21 or 61 unless it is
an image with no block, which lists at least one port; no two entries share an
n or a name. A port number belongs to one entry, no entry lists a port in the
block of an n other than its own, and a retired entry lists none.
With --base, the registry the pull request's base holds, an n stays with its
app: every n the base holds is still in FILE, the entry at that n keeps its
name or its repository, a retired entry keeps both, no name moves to another
n, and the n values new in FILE are the lowest ones the base leaves free.
With --table, a Markdown page whose table is headed App and Port: each row
names a live entry by its repository's name, once, each number its other cells
show is a port that entry lists, written as its own code span, and every live
entry with a port has a row. Only these numbers are not ports: digits inside a
word (IPv4), digits joined by dots (1.0, 127.0.0.1), the HTTP versions
HTTP/1.0, HTTP/1.1, HTTP/2 and HTTP/3 in any letter case, and a setting set to
0 in its own code span (METRICS_PORT=0).

Exit 0 passes, 1 lists the refusals, 2 means FILE, the base or the page cannot
be read.
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import workflow_commands as wc
import yaml

FIRST, LAST = 1, 78
EXCLUDED = {21: "Gerrit's SSH port 29418", 61: "TP-Link Omada's 29810 to 29817"}
KEYS = ('n', 'name', 'repository', 'ports', 'retired')
BLOCK_START, BLOCK_SIZE = 29200, 10
PORT = re.compile(r'(?P<number>0|[1-9][0-9]{0,4})/(?P<protocol>tcp|udp)')
# A port shown in a table row; one with no protocol is TCP.
SHOWN_PORT = re.compile(r'(?P<number>[1-9][0-9]{0,4})(?:/(?P<protocol>tcp|udp))?')
# The not-a-port forms are a closed list: digits inside a word (IPv4, 2xx),
# digits joined by dots (1.0, 127.0.0.1), HTTP/1.0, HTTP/1.1, HTTP/2 and
# HTTP/3 in any letter case, and a SETTING_OFF span. Every other number is
# read, so HTTP/8080 or udp/9443 fails closed. A word is letters and digits:
# an underscore is Markdown emphasis, so _9999_ is read as a port.
HTTP_VERSION = r'(?<![^\W_])(?i:http)/(?:1\.[01]|[23])(?![^\W_]|\.[0-9])'
NUMBER = r'(?<![^\W_])(?<![0-9]\.)[0-9]+(?![^\W_]|\.[0-9])'
TEXT_TOKEN = re.compile(rf'{HTTP_VERSION}|(?P<number>{NUMBER})')
ROW_TOKEN = re.compile(rf'`(?P<span>[^`]*)`|{HTTP_VERSION}|(?P<number>{NUMBER})')
# A setting set to 0, which turns its listener off rather than naming a port.
SETTING_OFF = re.compile(r'[A-Z][A-Z0-9_]*=0')
TABLE_HEAD = re.compile(r'\|\s*App\s*\|\s*Port\s*\|')
FENCE = re.compile(r' {0,3}(?P<fence>`{3,}|~{3,})')
NAME = re.compile(r'[a-z0-9]+(?:-[a-z0-9]+)*')
REPOSITORY = re.compile(r'[A-Za-z0-9-]+/[A-Za-z0-9._-]+')
DECIMAL = re.compile(r'-?(?:0|[1-9][0-9]*)')
# Any longer n is out of range, and int() refuses a literal past 4300 digits.
MAX_DIGITS = 9


class Overlong(str):
    """A decimal n of more than MAX_DIGITS digits, kept as text and refused as out of range."""

    __slots__ = ()

    def __repr__(self) -> str:
        return f'{self[:MAX_DIGITS]}...'


class Loader(yaml.SafeLoader):
    """SafeLoader that refuses a repeated key, which plain YAML loading drops silently."""


def _mapping(loader: Loader, node: yaml.MappingNode) -> dict:
    seen = set()
    for key_node, _ in node.value:
        if isinstance(key_node, yaml.ScalarNode):
            if key_node.value in seen:
                raise yaml.constructor.ConstructorError(
                    None, None, f'duplicate key {key_node.value!r}', key_node.start_mark
                )
            seen.add(key_node.value)
    return loader.construct_mapping(node, deep=True)


def _int(loader: Loader, node: yaml.ScalarNode) -> int | str:
    # YAML 1.1 reads 010 as 8 and 0x5 as 5; such a literal stays text and is
    # refused as not a decimal integer.
    value = loader.construct_scalar(node)
    if not DECIMAL.fullmatch(value):
        return value
    return Overlong(value) if len(value.lstrip('-')) > MAX_DIGITS else int(value)


Loader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _mapping)
Loader.add_constructor('tag:yaml.org,2002:int', _int)


def load(path: Path) -> object:
    """PATH's document; raises OSError when it cannot be read, yaml.YAMLError when it does not parse."""
    loader = Loader(path.read_bytes())
    try:
        return loader.get_single_data()
    finally:
        loader.dispose()


def yaml_problem(exc: Exception) -> str:
    """EXC as one line, with the line it points at."""
    if isinstance(exc, yaml.reader.ReaderError):
        return f'unacceptable character at position {exc.position} ({exc.reason})'
    mark = getattr(exc, 'problem_mark', None)
    problem = getattr(exc, 'problem', None) or str(exc)
    return f'{problem} at line {mark.line + 1}' if mark is not None else problem


def entries(doc: object) -> list | None:
    """The entry list of a registry document, or None when DOC is not one."""
    if isinstance(doc, dict) and list(doc) == ['apps'] and isinstance(doc['apps'], list):
        return doc['apps']
    return None


def label(entry: dict, index: int) -> str:
    name = entry.get('name')
    who = name if isinstance(name, str) and name else f'#{index}'
    n = entry.get('n')
    return f'entry {who}' + (f' (n {n!r})' if n is not None else '')


def parse_port(value: object) -> tuple[int, str] | None:
    """VALUE as (number, protocol) when it is a number/protocol port, else None."""
    m = PORT.fullmatch(value) if isinstance(value, str) else None
    if m is None or not 1 <= int(m['number']) <= 65535:
        return None
    return int(m['number']), m['protocol']


def block(n: int) -> range:
    first = BLOCK_START + BLOCK_SIZE * n
    return range(first, first + BLOCK_SIZE)


def block_n(number: int) -> int | None:
    """The n whose block holds NUMBER, or None when no n that can be assigned does."""
    n = (number - BLOCK_START) // BLOCK_SIZE
    return n if FIRST <= n <= LAST and n not in EXCLUDED else None


def own_n(entry: dict) -> int | None:
    n = entry.get('n')
    return n if type(n) is int and FIRST <= n <= LAST and n not in EXCLUDED else None


def ports_of(entry: dict) -> list[tuple[int, str]]:
    """The entry's well-formed ports, each once, in its order."""
    ports = entry.get('ports')
    if not isinstance(ports, list):
        return []
    return list(dict.fromkeys(p for p in map(parse_port, ports) if p is not None))


def check_file(apps: list) -> list[str]:
    refusals = []
    owner_of_n: dict[int, str] = {}
    holder_of_name: dict[str, str] = {}
    for index, entry in enumerate(apps, 1):
        if not isinstance(entry, dict):
            refusals.append(f'entry #{index}: an entry must be a mapping')
            continue
        who = label(entry, index)
        refusals.extend(
            f'{who}: unknown key {key!r}; an entry holds n, name, repository, ports and retired'
            for key in entry
            if key not in KEYS
        )
        n = entry.get('n')
        retired = entry.get('retired') is True
        ports = entry.get('ports')
        if 'n' not in entry:
            if retired:
                refusals.append(
                    f'{who}: only an entry with an n is retired; '
                    'an image with no n leaves the file once it opens no port'
                )
            elif ports == []:
                refusals.append(f'{who}: an entry with no n holds no block, so it lists a port')
        elif n is None:
            refusals.append(
                f'{who}: n is empty; give the n, or leave n out for an image with no block'
            )
        elif isinstance(n, Overlong):
            refusals.append(f'{who}: n must be from {FIRST} to {LAST}')
        elif type(n) is not int:
            refusals.append(f'{who}: n must be a decimal integer')
        elif not FIRST <= n <= LAST:
            refusals.append(f'{who}: n must be from {FIRST} to {LAST}')
        elif n in EXCLUDED:
            refusals.append(
                f'{who}: n {n} is never assigned, because its block meets {EXCLUDED[n]}'
            )
        elif n in owner_of_n:
            refusals.append(f'{who}: n {n} already belongs to {owner_of_n[n]}; an n names one app')
        else:
            owner_of_n[n] = who
        name = entry.get('name')
        if name is None:
            refusals.append(f'{who}: name is missing')
        elif not isinstance(name, str) or not NAME.fullmatch(name):
            refusals.append(f'{who}: name must be lowercase letters and digits joined by hyphens')
        elif name in holder_of_name:
            refusals.append(
                f'{who}: the name {name} is already taken by {holder_of_name[name]}; '
                'a name belongs to one entry'
            )
        else:
            holder_of_name[name] = f'entry #{index}' + (f' (n {n!r})' if n is not None else '')
        repository = entry.get('repository')
        if repository is None:
            refusals.append(f'{who}: repository is missing')
        elif not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
            refusals.append(f'{who}: repository must be owner/name on GitHub')
        if 'retired' in entry and not isinstance(entry['retired'], bool):
            refusals.append(f'{who}: retired must be true or false')
        if ports is None:
            refusals.append(
                f'{who}: ports is missing; list each port the image listens on, or [] for none'
            )
        elif not isinstance(ports, list):
            refusals.append(f'{who}: ports must be a list, such as [9468/tcp]')
        else:
            seen = set()
            for port in ports:
                parsed = parse_port(port)
                if parsed is None:
                    refusals.append(
                        f'{who}: port {port!r} must be number/protocol, a number from 1 to 65535 '
                        'and tcp or udp, such as 9468/tcp'
                    )
                elif parsed in seen:
                    refusals.append(f'{who}: port {port} is listed twice')
                else:
                    seen.add(parsed)
            if retired and ports:
                refusals.append(f'{who}: a retired entry lists no ports')
    return refusals


def check_clashes(apps: list) -> list[str]:
    """A port number held twice, or held inside the block of another n."""
    refusals = []
    owner_of_n: dict[int, str] = {}
    for index, entry in enumerate(apps, 1):
        if isinstance(entry, dict) and own_n(entry) is not None:
            owner_of_n.setdefault(entry['n'], label(entry, index))
    holder: dict[int, str] = {}
    for index, entry in enumerate(apps, 1):
        if not isinstance(entry, dict):
            continue
        who = label(entry, index)
        mine = own_n(entry)
        for number in dict.fromkeys(number for number, _ in ports_of(entry)):
            n = block_n(number)
            if n is not None and n != mine:
                whose = (
                    f'which belongs to {owner_of_n[n]}'
                    if n in owner_of_n
                    else f'which the app that takes n {n} gets'
                )
                refusals.append(
                    f'{who}: port {number} is in the block of n {n} '
                    f'({block(n)[0]} to {block(n)[-1]}), {whose}; '
                    'an entry lists ports in its own block only'
                )
            if number in holder:
                refusals.append(
                    f'{who}: port {number} already belongs to {holder[number]}; '
                    'a port number belongs to one entry'
                )
            else:
                holder[number] = who
    return refusals


def cells(line: str) -> list[str]:
    return [c.strip() for c in line.strip().removeprefix('|').removesuffix('|').split('|')]


def tables(text: str) -> list[tuple[int, list[tuple[int, list[str]]]]]:
    """Each table headed App and Port outside a code block: its header's line and its rows."""
    found = []
    lines = text.splitlines()
    fence = None
    i = 0
    while i < len(lines):
        m = FENCE.match(lines[i])
        if m:
            mark = m['fence']
            if fence is None:
                fence = mark
            elif mark[0] == fence[0] and len(mark) >= len(fence):
                fence = None
        elif fence is None and TABLE_HEAD.match(lines[i].strip()):
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].lstrip().startswith('|'):
                rows.append((j + 1, cells(lines[j])))
                j += 1
            found.append((i + 1, rows))
            i = j
            continue
        i += 1
    return found


def shown(entry: dict) -> str:
    return ', '.join(f'{number}/{protocol}' for number, protocol in ports_of(entry))


def row_ports(row: list[str]) -> list[tuple[str, tuple[int, str] | None]]:
    """Each number the row shows past its App cell, as written, with the port it reads as.

    The port is None when the text cannot be read as exactly one port in its
    own code span, so a number written any other way fails rather than passing
    unread.
    """
    found = []
    for cell in row[1:]:
        for m in ROW_TOKEN.finditer(cell):
            if m['number'] is not None:
                found.append((m['number'], None))
                continue
            span = m['span']
            if span is None:
                continue
            port = SHOWN_PORT.fullmatch(span)
            if port and int(port['number']) <= 65535:
                found.append((f'`{span}`', (int(port['number']), port['protocol'] or 'tcp')))
            elif not SETTING_OFF.fullmatch(span) and any(
                t['number'] is not None for t in TEXT_TOKEN.finditer(span)
            ):
                found.append((f'`{span}`', None))
    return found


def check_table(apps: list, text: str) -> list[tuple[int | None, str]]:
    """The table's refusals, each with the page line it points at, or None for the whole table.

    APPS must be a registry check_file and check_clashes pass.
    """
    live: dict[str, list[dict]] = {}
    for entry in apps:
        if entry.get('retired') is not True:
            live.setdefault(entry['repository'].split('/', 1)[1], []).append(entry)
    found = tables(text)
    if not found:
        return [(None, 'the page holds no table whose first two columns are App and Port')]
    refusals: list[tuple[int | None, str]] = [
        (line, f'a second table headed App and Port, after the one at line {found[0][0]}')
        for line, _ in found[1:]
    ]
    row_of: dict[str, int] = {}
    for line, row in found[0][1]:
        app = row[0].strip('`')
        if app in row_of:
            refusals.append((line, f'{app} already has a row, at line {row_of[app]}'))
            continue
        row_of[app] = line
        entries = live.get(app, [])
        if len(entries) != 1:
            refusals.append(
                (
                    line,
                    (
                        f'{app} names {len(entries) or "no"} live entries of the registry; '
                        "a row names one image by its repository's name"
                    ),
                )
            )
            continue
        held = set(ports_of(entries[0]))
        for text_shown, port in row_ports(row):
            if port is None:
                refusals.append(
                    (
                        line,
                        (
                            f'{app} shows {text_shown}, which the check cannot read as one port; '
                            'write each port as its own code span, such as `9468` or `443/udp`, '
                            'and any other number in words'
                        ),
                    )
                )
            elif port not in held:
                refusals.append(
                    (
                        line,
                        (
                            f'{app} shows {text_shown}, a port its entry does not list; '
                            f'it lists {shown(entries[0]) or "none"}'
                        ),
                    )
                )
    refusals.extend(
        (None, f'the table has no row for {app}, whose entry lists {shown(entries[0])}')
        for app, entries in sorted(live.items())
        if app not in row_of and any(ports_of(e) for e in entries)
    )
    return refusals


def by_n(apps: list) -> dict[int, tuple[int, dict]]:
    """Each integer n to its first entry and that entry's position."""
    found: dict[int, tuple[int, dict]] = {}
    for index, entry in enumerate(apps, 1):
        if isinstance(entry, dict) and type(entry.get('n')) is int:
            found.setdefault(entry['n'], (index, entry))
    return found


def check_history(apps: list, base_apps: list) -> list[str]:
    refusals = []
    head = by_n(apps)
    base = by_n(base_apps)
    for n, (_, old) in sorted(base.items()):
        if n not in head:
            refusals.append(
                f'n {n} ({old.get("name")}) is in the base file and gone from this one; '
                'an entry stays with its n, marked retired: true once its app is retired'
            )
            continue
        index, new = head[n]
        same_name = new.get('name') == old.get('name')
        same_repository = new.get('repository') == old.get('repository')
        if old.get('retired') is True and not (same_name and same_repository):
            refusals.append(
                f'{label(new, index)}: n {n} ({old.get("name")}) is retired in the base file; '
                'a retired entry keeps its name and repository, and a new app takes the next free n'
            )
        elif not same_name and not same_repository:
            refusals.append(
                f'{label(new, index)}: n {n} was {old.get("name")} ({old.get("repository")}) '
                'in the base file, and an n is never reused; a rename keeps the name or the '
                'repository, and a new app takes the next free n'
            )
    n_of_base_name = {
        old['name']: n for n, (_, old) in base.items() if isinstance(old.get('name'), str)
    }
    for n, (index, new) in sorted(head.items()):
        name = new.get('name')
        was = n_of_base_name.get(name) if isinstance(name, str) else None
        if was is not None and was != n:
            refusals.append(
                f'{label(new, index)}: {name} had n {was} in the base file; an app keeps its n'
            )
    free = [k for k in range(FIRST, LAST + 1) if k not in EXCLUDED and k not in base]
    added = sorted(n for n in head if n not in base and FIRST <= n <= LAST and n not in EXCLUDED)
    for n, expected in zip(added, free, strict=False):
        if n != expected:
            index, new = head[n]
            refusals.append(
                f'{label(new, index)}: a new app takes the next free n, which is {expected}, not {n}'
            )
    return refusals


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path)
    parser.add_argument('--base', type=Path, help='the registry at the pull request base')
    parser.add_argument('--table', type=Path, help='a Markdown page whose ports table shows it')
    parser.add_argument('--github', action='store_true', help='also annotate each refusal')
    args = parser.parse_args(argv)

    base_apps = None
    if args.base is not None:
        try:
            base_apps = entries(load(args.base))
        except (OSError, yaml.YAMLError) as exc:
            wc.say(
                t'port registry: cannot read the base file {args.base}: {yaml_problem(exc)}',
                file=sys.stderr,
            )
            return 2
        if base_apps is None:
            wc.say(t'port registry: the base file {args.base} holds no apps list', file=sys.stderr)
            return 2
    page = None
    if args.table is not None:
        try:
            page = args.table.read_text()
        except (OSError, UnicodeDecodeError) as exc:
            wc.say(t'port registry: cannot read the page {args.table}: {exc}', file=sys.stderr)
            return 2
    try:
        apps = entries(load(args.file))
    except OSError as exc:
        wc.say(t'port registry: cannot read {args.file}: {exc}', file=sys.stderr)
        return 2
    except yaml.YAMLError as exc:
        refusals = [f'the file is not valid YAML: {yaml_problem(exc)}']
    else:
        if apps is None:
            refusals = ['the file must be a mapping whose one key, apps, holds the list of entries']
        else:
            refusals = check_file(apps) + check_clashes(apps)
            if base_apps is not None:
                refusals += check_history(apps, base_apps)
    # A page is compared only with a registry that passes, so each of its
    # refusals names a fault of the page.
    table_refusals = check_table(apps, page) if page is not None and not refusals else []

    if not refusals and not table_refusals:
        against = 'the base file' if base_apps is not None else 'no base file'
        shows = t', and the ports table in {args.table} shows it' if page is not None else t''
        wc.say(
            t'port registry: PASS, {len(apps)} entries in {args.file}, '
            t'checked against {against}{shows}'
        )
        return 0
    count = len(refusals) + len(table_refusals)
    where = args.file if refusals else args.table
    wc.say(t'port registry: FAIL, {count} refusal(s) in {where}:')
    for refusal in refusals:
        wc.say(t'  {refusal}')
        if args.github:
            print(wc.command('error', refusal, title='Port registry', file=args.file))
    for line, refusal in table_refusals:
        at = f'line {line}: ' if line is not None else ''
        wc.say(t'  {at}{refusal}')
        if args.github:
            print(wc.command('error', refusal, title='Ports table', file=args.table, line=line))
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
