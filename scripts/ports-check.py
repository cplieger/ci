#!/usr/bin/env python3
"""Refuse a ports.yaml that breaks the rules of the cplieger apps' port registry.

The rules on FILE alone: every entry holds an integer n from 1 to 78 that is
not 21 or 61, a name and a repository; no two entries share an n or a name.
With --base, the registry the pull request's base holds, an n stays with its
app: every n the base holds is still in FILE, the entry at that n keeps its
name or its repository, a retired entry keeps both, no name moves to another
n, and the n values new in FILE are the lowest ones the base leaves free.

Exit 0 passes, 1 lists the refusals, 2 means FILE or the base cannot be read.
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
KEYS = ('n', 'name', 'repository', 'retired')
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


def check_file(apps: list) -> list[str]:
    refusals = []
    owner_of_n: dict[int, str] = {}
    n_of_name: dict[str, object] = {}
    for index, entry in enumerate(apps, 1):
        if not isinstance(entry, dict):
            refusals.append(f'entry #{index}: an entry must be a mapping')
            continue
        who = label(entry, index)
        refusals.extend(
            f'{who}: unknown key {key!r}; an entry holds n, name, repository and retired'
            for key in entry
            if key not in KEYS
        )
        n = entry.get('n')
        if n is None:
            refusals.append(f'{who}: n is missing')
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
        elif name in n_of_name:
            refusals.append(
                f'{who}: the name {name} is already taken by the entry with n {n_of_name[name]!r}; '
                'a name belongs to one entry'
            )
        else:
            n_of_name[name] = n
        repository = entry.get('repository')
        if repository is None:
            refusals.append(f'{who}: repository is missing')
        elif not isinstance(repository, str) or not REPOSITORY.fullmatch(repository):
            refusals.append(f'{who}: repository must be owner/name on GitHub')
        if 'retired' in entry and not isinstance(entry['retired'], bool):
            refusals.append(f'{who}: retired must be true or false')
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
            refusals = check_file(apps)
            if base_apps is not None:
                refusals += check_history(apps, base_apps)

    if not refusals:
        against = 'the base file' if base_apps is not None else 'no base file'
        wc.say(
            t'port registry: PASS, {len(apps)} entries in {args.file}, checked against {against}'
        )
        return 0
    wc.say(t'port registry: FAIL, {len(refusals)} refusal(s) in {args.file}:')
    for refusal in refusals:
        wc.say(t'  {refusal}')
        if args.github:
            print(wc.command('error', refusal, title='Port registry', file=args.file))
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
