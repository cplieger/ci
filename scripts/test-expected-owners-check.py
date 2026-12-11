#!/usr/bin/env python3
"""Pin the refusals of scripts/expected-owners-check.py on broken copies of configs/expected-owners.json.

Each case edits a copy of the committed file, runs the check as CI does and
compares its exit code and its refusal lines. A case edits the first row or
rows it appends, never a named committed row, so a reviewed row change keeps
every case valid.

Run: python3 scripts/test-expected-owners-check.py     (exit 0 = pass)
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECK = HERE / 'expected-owners-check.py'
FILE = HERE.parent / 'configs' / 'expected-owners.json'
REAL = json.loads(FILE.read_text())
FIELDS = ', '.join(REAL['doc']['fields'])
FAILURES: list[str] = []


FIRST = f'row #1 ({REAL["repos"][0]["repo"]})'
ALLOWED = REAL['doc']['combinations']['allowed']
NEW = {
    'repo_id': None,
    'decision': 'canary',
    'expected_owner': 'personal',
    'state': 'not-created',
    'position': 'first',
    'renames_to': None,
}


def who(index: int, repo: str) -> str:
    """The label the check gives row INDEX, counted from 1, named REPO."""
    return f'row #{index} ({repo})'


def appended(document: dict, *rows: dict) -> list[str]:
    """Append ROWS to DOCUMENT, each NEW unless it says otherwise, and return their labels."""
    labels = []
    for extra in rows:
        document['repos'].append({'repo': extra['repo'], **NEW, **extra})
        labels.append(who(len(document['repos']), extra['repo']))
    return labels


def added(*rows: dict) -> list[str]:
    """The labels appended() gives ROWS on a copy of the committed file."""
    return appended(copy.deepcopy(REAL), *rows)


def run(path: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, CHECK, path, *extra], capture_output=True, text=True, check=False
    )


def refusals(stdout: str) -> list[str]:
    return [line.removeprefix('-   ') for line in stdout.splitlines() if line.startswith('-   ')]


def check(name: str, *, ok: bool, detail: str = '') -> None:
    print(f'  {"PASS" if ok else "FAIL"}: {name}')
    if not ok:
        FAILURES.append(name)
        if detail:
            print('    ' + detail.replace('\n', '\n    '))


def expect(name: str, text: str, code: int, lines: list[str]) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'expected-owners.json'
        path.write_text(text)
        got = run(path)
    check(
        name,
        ok=got.returncode == code and refusals(got.stdout) == lines,
        detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
    )


def edited(name: str, edit, lines: list[str]) -> None:
    """Run the check on a copy of the committed file that EDIT changed; no LINES means it must pass."""
    document = copy.deepcopy(REAL)
    edit(document)
    expect(name, json.dumps(document, indent=2), 1 if lines else 0, lines)


def test_committed() -> None:
    got = run(FILE)
    check(
        'the committed file passes with every row counted',
        ok=got.returncode == 0
        and got.stdout.strip() == f'- expected owners: PASS, {len(REAL["repos"])} rows in {FILE}',
        detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
    )


def test_parse() -> None:
    text = FILE.read_text()
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'cut.json'
        path.write_text(text[: len(text) // 2])
        got = run(path)
    lines = refusals(got.stdout)
    check(
        'a file cut short exits 1 as not valid JSON',
        ok=got.returncode == 1
        and len(lines) == 1
        and lines[0].startswith('the file is not valid JSON: '),
        detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
    )
    expect(
        'a row repeating a key exits 1',
        re.sub(r'^( +"repo": ".*",)$', r'\1\n\1', text, count=1, flags=re.MULTILINE),
        1,
        ["the file is not valid JSON: duplicate key 'repo'"],
    )
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'not-utf8.json'
        path.write_bytes(FILE.read_bytes().replace(b'"repo": "', b'"repo": "\xff', 1))
        got = run(path)
    lines = refusals(got.stdout)
    check(
        'a file that is not UTF-8 exits 1 as not valid JSON',
        ok=got.returncode == 1 and len(lines) == 1 and 'invalid start byte' in lines[0],
        detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
    )
    check('a missing file exits 2', ok=run(HERE / 'no-such-file.json').returncode == 2)


def test_top_level() -> None:
    top = ['the file must be an object holding exactly doc and repos']
    edited('a third top-level key exits 1', lambda d: d.update(extra=1), top)
    edited('a file without repos exits 1', lambda d: d.pop('repos'), top)
    edited(
        'repos that are not a list exit 1',
        lambda d: d.update(repos={}),
        ['repos must be a list of rows'],
    )
    edited(
        'a row that is not an object exits 1',
        lambda d: d['repos'].append('ci'),
        [f'row #{len(REAL["repos"]) + 1}: a row must be an object'],
    )


def test_doc() -> None:
    edited(
        'a doc without fields exits 1',
        lambda d: d['doc'].pop('fields'),
        ['doc must be an object whose fields object defines each row field'],
    )
    edited(
        'a field with neither values nor type exits 1',
        lambda d: d['doc']['fields']['state'].pop('values'),
        ['doc.fields.state must hold about and either values or type'],
    )
    edited(
        'a field with no about text exits 1',
        lambda d: d['doc']['fields']['state'].pop('about'),
        ['doc.fields.state must be an object with an about text'],
    )
    edited(
        'an empty values list exits 1',
        lambda d: d['doc']['fields']['state'].update(values=[]),
        ['doc.fields.state.values must be a non-empty list'],
    )
    edited(
        'an unknown type exits 1',
        lambda d: d['doc']['fields']['repo'].update(type=['text']),
        ['doc.fields.repo.type must list one or more of string, integer and null'],
    )


def test_fields() -> None:
    edited(
        'a row missing a field doc defines exits 1',
        lambda d: d['repos'][0].pop('position'),
        [f'{FIRST}: position is missing'],
    )
    edited(
        'a row holding a field doc does not define exits 1',
        lambda d: d['repos'][0].update(owner='cplieger'),
        [f"{FIRST}: unknown field 'owner'; doc.fields defines {FIELDS}"],
    )
    edited(
        'a field doc gains is required of every row',
        lambda d: d['doc']['fields'].update(owner={'about': 'x', 'type': ['string']}),
        [f'{who(i, r["repo"])}: owner is missing' for i, r in enumerate(REAL['repos'], 1)],
    )


def test_enums() -> None:
    edited(
        'an enum value doc does not list exits 1',
        lambda d: d['repos'][0].update(state='gone'),
        [f"{FIRST}: state 'gone' is not one of doc.fields.state.values"],
    )
    edited(
        'an enum value of the wrong JSON type exits 1',
        lambda d: d['repos'][0].update(position=False),
        [f'{FIRST}: position False is not one of doc.fields.position.values'],
    )
    dropped = REAL['repos'][0]['decision']

    def drop(d: dict) -> None:
        d['doc']['fields']['decision']['values'].remove(dropped)
        d['doc']['combinations']['allowed'] = [e for e in ALLOWED if e.get('decision') != dropped]
        for rule in d['doc']['combinations']['null_when'].values():
            if dropped in rule.get('decision', []):
                rule['decision'].remove(dropped)

    edited(
        'a value doc stops listing fails every row holding it',
        drop,
        [
            f'{who(i, r["repo"])}: decision {dropped!r} is not one of doc.fields.decision.values'
            for i, r in enumerate(REAL['repos'], 1)
            if r['decision'] == dropped
        ],
    )

    def new_value(d: dict) -> None:
        d['doc']['fields']['state']['values'].append('paused')
        d['doc']['combinations']['allowed'].append(
            {
                **ALLOWED[0],
                'decision': d['repos'][0]['decision'],
                'expected_owner': d['repos'][0]['expected_owner'],
                'state': 'paused',
            }
        )
        d['repos'][0].update(state='paused', repo_id=1)

    edited('a value doc starts listing passes', new_value, [])


def test_types() -> None:
    edited(
        'a repo_id written as text exits 1',
        lambda d: d['repos'][0].update(repo_id='1'),
        [f"{FIRST}: repo_id '1' is not doc.fields.repo_id.type"],
    )
    edited(
        'a repo that is null exits 1',
        lambda d: d['repos'][0].update(repo=None),
        ['row #1: repo None is not doc.fields.repo.type'],
    )


def test_unique() -> None:
    def pair(name: str, first: dict, second: dict, refusal: str | None) -> None:
        """Append FIRST and SECOND; REFUSAL is the line refusing SECOND against FIRST, None that both pass."""
        one, two = added(first, second)
        edited(
            name,
            lambda d: appended(d, first, second),
            [refusal.format(one=one, two=two)] if refusal else [],
        )

    pair('two rows with a null repo_id pass', {'repo': 'x-one'}, {'repo': 'x-two'}, None)
    pair(
        'two rows sharing a repo_id exit 1',
        {'repo': 'x-one', 'repo_id': 1, 'state': 'waiting'},
        {'repo': 'x-two', 'repo_id': 1, 'state': 'waiting'},
        '{two}: repo_id 1 already belongs to {one}',
    )
    pair(
        'two rows sharing a repo exit 1',
        {'repo': 'x-one'},
        {'repo': 'x-one'},
        '{two}: repo x-one already names {one}',
    )
    pair(
        'a repo differing only in case exits 1',
        {'repo': 'x-one'},
        {'repo': 'X-One'},
        '{two}: repo X-One already names {one}',
    )
    pair(
        'a repo naming cplieger as its owner exits 1 beside the bare name',
        {'repo': 'x-one'},
        {'repo': 'cplieger/x-one'},
        '{two}: repo cplieger/x-one already names {one}',
    )
    pair(
        'one name under two owners passes',
        {'repo': 'x-one'},
        {'repo': 'escarcelle/x-one'},
        None,
    )
    pair(
        'a renames_to naming another row exits 1',
        {'repo': 'x-one'},
        {'repo': 'x-two', 'renames_to': 'x-one'},
        '{two}: renames_to x-one is the repo of {one}',
    )
    edited(
        'a renames_to changing only the case of its own repo passes',
        lambda d: appended(d, {'repo': 'x-one', 'renames_to': 'X-One'}),
        [],
    )
    edited(
        'a renames_to naming its own repo under cplieger/ passes',
        lambda d: appended(d, {'repo': 'x-one', 'renames_to': 'cplieger/x-one'}),
        [],
    )
    pair(
        "a bare renames_to naming a row under the renaming row's owner exits 1",
        {'repo': 'escarcelle/x-one'},
        {'repo': 'escarcelle/x-two', 'renames_to': 'X-ONE'},
        '{two}: renames_to X-ONE is the repo of {one}',
    )
    pair(
        'a bare renames_to passes beside the name under another owner',
        {'repo': 'x-one'},
        {'repo': 'escarcelle/x-two', 'renames_to': 'x-one'},
        None,
    )
    pair(
        'two rows renaming to one name exit 1',
        {'repo': 'x-one', 'renames_to': 'x-shared'},
        {'repo': 'x-two', 'renames_to': 'x-shared'},
        '{two}: renames_to x-shared is also the renames_to of {one}',
    )
    pair(
        'two renames_to differing only in case exit 1',
        {'repo': 'x-one', 'renames_to': 'x-shared'},
        {'repo': 'x-two', 'renames_to': 'X-Shared'},
        '{two}: renames_to X-Shared is also the renames_to of {one}',
    )

    def untyped(d: dict) -> None:
        d['repos'][0].update(repo=None, renames_to='x-shared')
        appended(d, {'repo': 'x-one', 'renames_to': 'x-shared'})

    (last,) = added({'repo': 'x-one'})
    edited(
        'a renames_to collision is refused beside a repo of the wrong type',
        untyped,
        [
            'row #1: repo None is not doc.fields.repo.type',
            f'{last}: renames_to x-shared is also the renames_to of row #1',
        ],
    )


def test_combinations_doc() -> None:
    def combinations(name: str, edit, line: str) -> None:
        edited(name, lambda d: edit(d['doc']['combinations']), [line])

    where = 'doc.combinations'
    edited(
        'a doc without combinations exits 1',
        lambda d: d['doc'].pop('combinations'),
        [f'{where} must be an object holding an about text, allowed and null_when'],
    )
    combinations(
        'an empty allowed list exits 1',
        lambda c: c.update(allowed=[]),
        f'{where}.allowed must be a non-empty list of non-empty objects',
    )
    combinations(
        'an allowed entry holding other fields than the first exits 1',
        lambda c: c['allowed'][1].pop('state'),
        f'{where}.allowed[1] must hold exactly the fields allowed[0] holds: {", ".join(ALLOWED[0])}',
    )
    combinations(
        'an allowed entry holding a value doc.fields does not list exits 1',
        lambda c: c['allowed'][0].update(state='gone'),
        f"{where}.allowed[0]: state 'gone' is not one of doc.fields.state.values",
    )
    combinations(
        'an allowed entry naming a field with no values exits 1',
        lambda c: c.update(allowed=[{'repo': 'x-one'}]),
        f'{where}.allowed[0]: repo is not a doc.fields field with values',
    )
    combinations(
        'a null_when that is not an object exits 1',
        lambda c: c.update(null_when=[]),
        f'{where}.null_when must be an object',
    )
    combinations(
        'a null_when naming a field that cannot be null exits 1',
        lambda c: c['null_when'].update(decision={'state': ['stays']}),
        f'{where}.null_when.decision: decision is not a doc.fields field that allows null',
    )
    combinations(
        'a null_when rule with no values exits 1',
        lambda c: c['null_when'].update(position={'decision': []}),
        f'{where}.null_when.position must map one field to a non-empty list of its values',
    )
    combinations(
        'a null_when rule holding a value doc.fields does not list exits 1',
        lambda c: c['null_when'].update(position={'decision': ['keep']}),
        f"{where}.null_when.position: decision 'keep' is not one of doc.fields.decision.values",
    )


def test_combinations() -> None:
    def row(name: str, extra: dict, line: str | None) -> None:
        """Append one row, NEW with EXTRA; LINE is its refusal with {who} for its label, None that it passes."""
        (label,) = added({'repo': 'x-one', **extra})
        edited(
            name,
            lambda d: appended(d, {'repo': 'x-one', **extra}),
            [line.format(who=label)] if line else [],
        )

    def unlisted(decision: str, state: str, owner: str) -> str:
        return (
            f'{{who}}: decision {decision!r}, state {state!r}, expected_owner {owner!r}'
            ' is not a combination doc.combinations.allowed lists'
        )

    moved = {'repo_id': 1, 'decision': 'transfer', 'position': 'middle'}
    stays = {'repo_id': 1, 'state': 'stays', 'expected_owner': 'personal', 'position': None}
    null_id = (
        '{who}: repo_id is null, which doc.combinations.null_when.repo_id allows only'
        " when state is one of 'not-created'"
    )
    row(
        'stay with expected_owner moving exits 1',
        {**stays, 'decision': 'stay', 'expected_owner': 'moving'},
        unlisted('stay', 'stays', 'moving'),
    )
    row(
        'state waiting with expected_owner org exits 1',
        {**moved, 'state': 'waiting', 'expected_owner': 'org'},
        unlisted('transfer', 'waiting', 'org'),
    )
    row(
        'state moved with expected_owner personal exits 1',
        {**moved, 'state': 'moved', 'expected_owner': 'personal'},
        unlisted('transfer', 'moved', 'personal'),
    )
    row(
        'state in-cut with expected_owner org exits 1',
        {**moved, 'state': 'in-cut', 'expected_owner': 'org'},
        unlisted('transfer', 'in-cut', 'org'),
    )
    row(
        'decision diverge-org with state waiting exits 1',
        {**moved, 'decision': 'diverge-org', 'state': 'waiting', 'expected_owner': 'org'},
        unlisted('diverge-org', 'waiting', 'org'),
    )
    row(
        'state created with a decision other than diverge-org exits 1',
        {**moved, 'state': 'created', 'expected_owner': 'org'},
        unlisted('transfer', 'created', 'org'),
    )
    row(
        'decision copy with state waiting exits 1',
        {**stays, 'decision': 'copy', 'state': 'waiting'},
        unlisted('copy', 'waiting', 'personal'),
    )
    row(
        'decision transfer with state not-created exits 1',
        {'decision': 'transfer', 'position': 'middle'},
        unlisted('transfer', 'not-created', 'personal'),
    )
    row(
        'decision transfer with a null repo_id exits 1',
        {**moved, 'repo_id': None, 'state': 'waiting', 'expected_owner': 'personal'},
        null_id,
    )
    row(
        'state not-created with a repo_id exits 1',
        {'repo_id': 1},
        "{who}: repo_id 1 must be null when state is 'not-created'",
    )
    for decision in ('stay', 'copy'):
        row(
            f'decision {decision} with a position exits 1',
            {**stays, 'decision': decision, 'position': 'early'},
            f"{{who}}: position 'early' must be null when decision is {decision!r}",
        )
    row(
        'decision transfer with a null position exits 1',
        {**moved, 'state': 'waiting', 'expected_owner': 'personal', 'position': None},
        '{who}: position is null, which doc.combinations.null_when.position allows only'
        " when decision is one of 'copy', 'stay'",
    )

    def every(d: dict) -> None:
        nulls = d['doc']['combinations']['null_when']
        for index, entry in enumerate(ALLOWED):
            extra = {'repo': f'x-{index}', 'repo_id': index + 1, 'position': 'late', **entry}
            for field, rule in nulls.items():
                ((trigger, values),) = rule.items()
                if extra[trigger] in values:
                    extra[field] = None
            appended(d, extra)

    edited('a row in each allowed combination passes', every, [])

    def listing(d: dict) -> None:
        d['doc']['combinations']['allowed'].append(
            {
                **ALLOWED[0],
                'decision': 'transfer',
                'state': 'not-created',
                'expected_owner': 'personal',
            }
        )
        appended(d, {'repo': 'x-one', 'decision': 'transfer'})

    edited('a combination doc starts allowing passes', listing, [])

    def unnulled(d: dict) -> None:
        d['doc']['combinations']['null_when'].pop('position')
        appended(d, {'repo': 'x-one', **stays, 'decision': 'stay', 'position': 'early'})

    edited('a field doc drops from null_when may hold a value', unnulled, [])


def test_annotations() -> None:
    document = copy.deepcopy(REAL)
    document['repos'][0]['state'] = 'gone'
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'expected-owners.json'
        path.write_text(json.dumps(document))
        got = run(path, '--github')
    annotations = [line for line in got.stdout.splitlines() if line.startswith('::error ')]
    check(
        '--github writes one error annotation per refusal, on the file',
        ok=len(annotations) == 1 and f'file={path}' in annotations[0],
        detail=got.stdout,
    )


def main() -> int:
    for t in (
        test_committed,
        test_parse,
        test_top_level,
        test_doc,
        test_fields,
        test_enums,
        test_types,
        test_unique,
        test_combinations_doc,
        test_combinations,
        test_annotations,
    ):
        print(f'{t.__name__}:')
        t()
    print()
    if FAILURES:
        print(f'FAILED ({len(FAILURES)}): ' + ', '.join(FAILURES))
        return 1
    print('all expected-owners checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
