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


def who(index: int, repo: str) -> str:
    """The label the check gives row INDEX, counted from 1, named REPO."""
    return f'row #{index} ({repo})'


def appended(document: dict, *rows: dict) -> list[str]:
    """Append ROWS to DOCUMENT, each a valid row with a null repo_id unless it says otherwise, and return their labels."""
    labels = []
    for extra in rows:
        document['repos'].append({**REAL['repos'][0], 'repo_id': None, 'renames_to': None, **extra})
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
    edited(
        'a value doc stops listing fails every row holding it',
        lambda d: d['doc']['fields']['decision']['values'].remove(dropped),
        [
            f'{who(i, r["repo"])}: decision {dropped!r} is not one of doc.fields.decision.values'
            for i, r in enumerate(REAL['repos'], 1)
            if r['decision'] == dropped
        ],
    )

    def new_value(d: dict) -> None:
        d['doc']['fields']['state']['values'].append('paused')
        d['repos'][0]['state'] = 'paused'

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
        {'repo': 'x-one', 'repo_id': 1},
        {'repo': 'x-two', 'repo_id': 1},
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
