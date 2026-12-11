#!/usr/bin/env python3
"""Refuse a configs/expected-owners.json whose shape breaks its own doc object.

FILE is a JSON object holding doc and repos. doc.fields defines each row
field: an about text and either values (the field's enum) or type (a list of
string, integer and null). doc.combinations lists the combinations of enum
values a row may hold (allowed, entries sharing one set of fields) and the
fields that are null exactly when another field holds one of a list of values
(null_when). Every row holds exactly the fields doc.fields defines, each with
a value its definition allows, in a combination doc.combinations allows; no
two rows share a repo_id (null aside) or a repo, and no row renames to another
row's repo or to the name another row renames to, so a repository has one row.
Names compare as repositories: a repo without an owner is under cplieger, a
renames_to without one is under its row's owner, and case does not count.

Exit 0 passes, 1 lists the refusals, 2 means FILE cannot be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import workflow_commands as wc

TYPES = {'string': str, 'integer': int, 'null': type(None)}


class DuplicateKeyError(ValueError):
    """A JSON object repeats a key, which json.loads would resolve silently to the last value."""


def _object(pairs: list[tuple[str, object]]) -> dict:
    seen = {}
    for key, value in pairs:
        if key in seen:
            raise DuplicateKeyError(f'duplicate key {key!r}')
        seen[key] = value
    return seen


def same(a: object, b: object) -> bool:
    """A and B are equal JSON values of the same type, so true is not 1 and 1 is not 1.0."""
    return type(a) is type(b) and a == b


def check_doc(doc: object) -> tuple[dict, list[str]]:
    """The field definitions doc.fields holds, and the refusals of a malformed one."""
    fields = doc.get('fields') if isinstance(doc, dict) else None
    if not isinstance(fields, dict) or not fields:
        return {}, ['doc must be an object whose fields object defines each row field']
    refusals = []
    for name, spec in fields.items():
        where = f'doc.fields.{name}'
        if not isinstance(spec, dict) or not isinstance(spec.get('about'), str):
            refusals.append(f'{where} must be an object with an about text')
        elif set(spec) == {'about', 'values'}:
            if not isinstance(spec['values'], list) or not spec['values']:
                refusals.append(f'{where}.values must be a non-empty list')
        elif set(spec) == {'about', 'type'}:
            kinds = spec['type']
            if not isinstance(kinds, list) or not kinds or not all(k in TYPES for k in kinds):
                refusals.append(f'{where}.type must list one or more of string, integer and null')
        else:
            refusals.append(f'{where} must hold about and either values or type')
    return fields, refusals


def listed(fields: dict, where: str, field: str, value: object) -> list[str]:
    """The refusal of WHERE naming FIELD with VALUE, unless FIELD is an enum field listing VALUE."""
    spec = fields.get(field)
    if 'values' not in (spec or {}):
        return [f'{where}: {field} is not a doc.fields field with values']
    if not allowed(spec, value):
        return [f'{where}: {field} {value!r} is not one of doc.fields.{field}.values']
    return []


def check_combinations(fields: dict, combinations: object) -> list[str]:
    """The refusals of a doc.combinations malformed or naming what doc.fields does not define."""
    where = 'doc.combinations'
    if (
        not isinstance(combinations, dict)
        or set(combinations) != {'about', 'allowed', 'null_when'}
        or not isinstance(combinations['about'], str)
    ):
        return [f'{where} must be an object holding an about text, allowed and null_when']
    refusals = []
    entries = combinations['allowed']
    if (
        not isinstance(entries, list)
        or not entries
        or not all(isinstance(e, dict) and e for e in entries)
    ):
        refusals.append(f'{where}.allowed must be a non-empty list of non-empty objects')
    else:
        keys = list(entries[0])
        for index, entry in enumerate(entries):
            at = f'{where}.allowed[{index}]'
            if set(entry) != set(keys):
                refusals.append(
                    f'{at} must hold exactly the fields allowed[0] holds: {", ".join(keys)}'
                )
            for field, value in entry.items():
                refusals.extend(listed(fields, at, field, value))
    null_when = combinations['null_when']
    if not isinstance(null_when, dict):
        return [*refusals, f'{where}.null_when must be an object']
    for field, rule in null_when.items():
        at = f'{where}.null_when.{field}'
        if field not in fields or not allowed(fields[field], None):
            refusals.append(f'{at}: {field} is not a doc.fields field that allows null')
        trigger, values = (
            next(iter(rule.items())) if isinstance(rule, dict) and len(rule) == 1 else ('', None)
        )
        if not isinstance(values, list) or not values:
            refusals.append(f'{at} must map one field to a non-empty list of its values')
            continue
        for value in values:
            refusals.extend(listed(fields, at, trigger, value))
    return refusals


def check_combination(who: str, row: dict, valid: set[str], combinations: dict) -> list[str]:
    """The refusals of ROW, labelled WHO, against COMBINATIONS; a field outside VALID is refused already."""
    refusals = []
    entries = combinations['allowed']
    keys = list(entries[0])
    if valid.issuperset(keys) and not any(all(same(row[k], e[k]) for k in keys) for e in entries):
        held = ', '.join(f'{k} {row[k]!r}' for k in keys)
        refusals.append(f'{who}: {held} is not a combination doc.combinations.allowed lists')
    for field, rule in combinations['null_when'].items():
        ((trigger, values),) = rule.items()
        if field not in valid or trigger not in valid:
            continue
        held = row[trigger]
        if any(same(held, v) for v in values):
            if row[field] is not None:
                refusals.append(
                    f'{who}: {field} {row[field]!r} must be null when {trigger} is {held!r}'
                )
        elif row[field] is None:
            refusals.append(
                f'{who}: {field} is null, which doc.combinations.null_when.{field} allows only'
                f' when {trigger} is one of {", ".join(map(repr, values))}'
            )
    return refusals


def repository(name: str, owner: str) -> tuple[str, str]:
    """The (owner, name) NAME denotes, under OWNER when NAME carries none; casefolded, as GitHub ignores case."""
    found, slash, rest = name.partition('/')
    if slash:
        owner, name = found, rest
    return owner.casefold(), name.casefold()


def allowed(spec: dict, value: object) -> bool:
    if 'values' in spec:
        return any(same(value, v) for v in spec['values'])
    return any(type(value) is TYPES[k] for k in spec['type'])


def check_rows(fields: dict, combinations: dict, repos: list) -> list[str]:
    refusals = []
    row_of_id: dict[int, str] = {}
    row_of_repo: dict[tuple[str, str], str] = {}
    row_of_target: dict[tuple[str, str], tuple[str, str]] = {}
    for index, row in enumerate(repos, 1):
        if not isinstance(row, dict):
            refusals.append(f'row #{index}: a row must be an object')
            continue
        name = row.get('repo')
        who = f'row #{index} ({name})' if isinstance(name, str) and name else f'row #{index}'
        refusals.extend(f'{who}: {field} is missing' for field in fields if field not in row)
        refusals.extend(
            f'{who}: unknown field {field!r}; doc.fields defines {", ".join(fields)}'
            for field in row
            if field not in fields
        )
        valid = set()
        for field, spec in fields.items():
            if field not in row:
                continue
            if allowed(spec, row[field]):
                valid.add(field)
            else:
                rule = 'one of doc.fields.{0}.values' if 'values' in spec else 'doc.fields.{0}.type'
                refusals.append(f'{who}: {field} {row[field]!r} is not {rule.format(field)}')
        refusals.extend(check_combination(who, row, valid, combinations))
        repo_id = row.get('repo_id')
        if type(repo_id) is int:
            if repo_id in row_of_id:
                refusals.append(f'{who}: repo_id {repo_id} already belongs to {row_of_id[repo_id]}')
            else:
                row_of_id[repo_id] = who
        owner = 'cplieger'
        if isinstance(name, str):
            key = repository(name, owner)
            owner = key[0]
            if key in row_of_repo:
                refusals.append(f'{who}: repo {name} already names {row_of_repo[key]}')
            else:
                row_of_repo[key] = who
        target = row.get('renames_to')
        if isinstance(target, str):
            moved = repository(target, owner)
            if moved in row_of_target:
                refusals.append(
                    f'{who}: renames_to {target} is also the renames_to of {row_of_target[moved][0]}'
                )
            else:
                row_of_target[moved] = who, target
    for moved, (who, target) in row_of_target.items():
        if moved in row_of_repo and row_of_repo[moved] != who:
            refusals.append(f'{who}: renames_to {target} is the repo of {row_of_repo[moved]}')
    return refusals


def check(document: object) -> tuple[int, list[str]]:
    """The number of rows DOCUMENT holds, and its refusals."""
    if not isinstance(document, dict) or set(document) != {'doc', 'repos'}:
        return 0, ['the file must be an object holding exactly doc and repos']
    repos = document['repos']
    if not isinstance(repos, list):
        return 0, ['repos must be a list of rows']
    fields, refusals = check_doc(document['doc'])
    combinations = document['doc'].get('combinations') if not refusals else None
    if not refusals:
        refusals = check_combinations(fields, combinations)
    if refusals:
        return len(repos), refusals
    return len(repos), check_rows(fields, combinations, repos)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', type=Path)
    parser.add_argument('--github', action='store_true', help='also annotate each refusal')
    args = parser.parse_args(argv)

    try:
        raw = args.file.read_bytes()
    except OSError as exc:
        wc.say(t'expected owners: cannot read {args.file}: {exc}', file=sys.stderr)
        return 2
    rows = 0
    try:
        document = json.loads(raw.decode(), object_pairs_hook=_object)
    except (UnicodeDecodeError, ValueError) as exc:
        refusals = [f'the file is not valid JSON: {exc}']
    else:
        rows, refusals = check(document)

    if not refusals:
        wc.say(t'expected owners: PASS, {rows} rows in {args.file}')
        return 0
    wc.say(t'expected owners: FAIL, {len(refusals)} refusal(s) in {args.file}:')
    for refusal in refusals:
        wc.say(t'  {refusal}')
        if args.github:
            print(wc.command('error', refusal, title='Expected owners', file=args.file))
    return 1


if __name__ == '__main__':
    raise SystemExit(main(sys.argv[1:]))
