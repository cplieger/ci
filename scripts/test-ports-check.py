#!/usr/bin/env python3
"""Pin the refusals of scripts/ports-check.py against the fixtures in scripts/testdata/ports.

Each case runs the check as CI does and compares its exit code and its refusal
lines. The history cases read valid.yaml as the pull request's base, and the
table cases check a page under tables/ against ports-valid.yaml.

Run: python3 scripts/test-ports-check.py     (exit 0 = pass)
"""

from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CHECK = HERE / 'ports-check.py'
FIXTURES = HERE / 'testdata' / 'ports'
BASE = FIXTURES / 'valid.yaml'
TABLES = FIXTURES / 'tables'
TABLE_REGISTRY = FIXTURES / 'ports-valid.yaml'

REUSED = (
    'and an n is never reused; a rename keeps the name or the repository, '
    'and a new app takes the next free n'
)
RETIRED = 'a retired entry keeps its name and repository, and a new app takes the next free n'
PORT_SHAPE = 'must be number/protocol, a number from 1 to 65535 and tcp or udp, such as 9468/tcp'
OWN_BLOCK = 'an entry lists ports in its own block only'
ONE_ENTRY = 'a port number belongs to one entry'
NO_ENTRY = "names no live entries of the registry; a row names one image by its repository's name"
UNREAD = (
    'which the check cannot read as one port; write each port as its own code span, '
    'such as `9468` or `443/udp`, and any other number in words'
)

# (fixture, checked against valid.yaml, expected exit code, expected refusal lines)
CASES = [
    ('valid.yaml', False, 0, []),
    ('valid.yaml', True, 0, []),
    ('reordered.yaml', True, 0, []),
    ('renamed.yaml', True, 0, []),
    ('unretired.yaml', True, 0, []),
    ('next-free.yaml', True, 0, []),
    ('ports-valid.yaml', False, 0, []),
    ('ports-valid.yaml', True, 0, []),
    (
        'duplicate-n.yaml',
        False,
        1,
        ['entry bravo (n 1): n 1 already belongs to entry alpha (n 1); an n names one app'],
    ),
    (
        'n-out-of-range.yaml',
        False,
        1,
        [
            'entry alpha (n 0): n must be from 1 to 78',
            'entry bravo (n 79): n must be from 1 to 78',
            'entry charlie (n -3): n must be from 1 to 78',
        ],
    ),
    (
        'n-excluded.yaml',
        False,
        1,
        [
            "entry alpha (n 21): n 21 is never assigned, because its block meets Gerrit's SSH port 29418",
            "entry bravo (n 61): n 61 is never assigned, because its block meets TP-Link Omada's 29810 to 29817",
        ],
    ),
    (
        'n-missing.yaml',
        False,
        1,
        [
            'entry alpha: an entry with no n holds no block, so it lists a port',
            'entry bravo: n is empty; give the n, or leave n out for an image with no block',
            (
                'entry charlie: only an entry with an n is retired; '
                'an image with no n leaves the file once it opens no port'
            ),
        ],
    ),
    (
        'n-not-integer.yaml',
        False,
        1,
        [
            "entry alpha (n '1'): n must be a decimal integer",
            'entry bravo (n 2.0): n must be a decimal integer',
            "entry charlie (n '03'): n must be a decimal integer",
            "entry delta (n '0x4'): n must be a decimal integer",
            'entry echo (n True): n must be a decimal integer',
        ],
    ),
    (
        'duplicate-name.yaml',
        False,
        1,
        [
            (
                'entry alpha (n 2): the name alpha is already taken by entry #1 (n 1); '
                'a name belongs to one entry'
            ),
            'entry wrapper: the name wrapper is already taken by entry #3; a name belongs to one entry',
        ],
    ),
    (
        'fields.yaml',
        False,
        1,
        [
            'entry Alpha (n 1): name must be lowercase letters and digits joined by hyphens',
            'entry Alpha (n 1): repository must be owner/name on GitHub',
            'entry Alpha (n 1): retired must be true or false',
            (
                "entry #2 (n 2): unknown key 'retierd'; "
                'an entry holds n, name, repository, ports and retired'
            ),
            'entry #2 (n 2): name is missing',
            'entry charlie (n 3): repository is missing',
        ],
    ),
    (
        'ports-fields.yaml',
        False,
        1,
        [
            'entry alpha (n 1): ports is missing; list each port the image listens on, or [] for none',
            'entry bravo (n 2): ports must be a list, such as [9468/tcp]',
            f'entry charlie (n 3): port 9468 {PORT_SHAPE}',
            f"entry charlie (n 3): port '0/tcp' {PORT_SHAPE}",
            f"entry charlie (n 3): port '65536/tcp' {PORT_SHAPE}",
            f"entry charlie (n 3): port '09468/tcp' {PORT_SHAPE}",
            f"entry charlie (n 3): port '9468/sctp' {PORT_SHAPE}",
            f"entry charlie (n 3): port ['9468/tcp'] {PORT_SHAPE}",
            'entry charlie (n 3): port 9469/tcp is listed twice',
            'entry delta (n 4): a retired entry lists no ports',
        ],
    ),
    (
        'ports-shared.yaml',
        False,
        1,
        [
            f'entry bravo (n 2): port 9468 already belongs to entry alpha (n 1); {ONE_ENTRY}',
            f'entry wrapper: port 9468 already belongs to entry alpha (n 1); {ONE_ENTRY}',
        ],
    ),
    (
        'ports-in-block.yaml',
        False,
        1,
        [
            (
                'entry bravo (n 2): port 29210 is in the block of n 1 (29210 to 29219), '
                f'which belongs to entry alpha (n 1); {OWN_BLOCK}'
            ),
            (
                'entry wrapper: port 29215 is in the block of n 1 (29210 to 29219), '
                f'which belongs to entry alpha (n 1); {OWN_BLOCK}'
            ),
            (
                'entry wrapper: port 29230 is in the block of n 3 (29230 to 29239), '
                f'which belongs to entry charlie (n 3); {OWN_BLOCK}'
            ),
            (
                'entry wrapper: port 29500 is in the block of n 30 (29500 to 29509), '
                f'which the app that takes n 30 gets; {OWN_BLOCK}'
            ),
        ],
    ),
    ('duplicate-key.yaml', False, 1, ["the file is not valid YAML: duplicate key 'n' at line 6"]),
    (
        'not-a-registry.yaml',
        False,
        1,
        ['the file must be a mapping whose one key, apps, holds the list of entries'],
    ),
    (
        'reassigned.yaml',
        True,
        1,
        [f'entry echo (n 2): n 2 was bravo (example/bravo) in the base file, {REUSED}'],
    ),
    (
        'removed.yaml',
        True,
        1,
        [
            (
                'n 3 (charlie) is in the base file and gone from this one; an entry stays with '
                'its n, marked retired: true once its app is retired'
            )
        ],
    ),
    (
        'retired-renamed.yaml',
        True,
        1,
        [f'entry newapp (n 3): n 3 (charlie) is retired in the base file; {RETIRED}'],
    ),
    (
        'out-of-turn.yaml',
        True,
        1,
        ['entry echo (n 6): a new app takes the next free n, which is 5, not 6'],
    ),
    (
        'name-list.yaml',
        True,
        1,
        ['entry #2 (n 2): name must be lowercase letters and digits joined by hyphens'],
    ),
    (
        'swapped.yaml',
        True,
        1,
        [
            f'entry bravo (n 1): n 1 was alpha (example/alpha) in the base file, {REUSED}',
            f'entry alpha (n 2): n 2 was bravo (example/bravo) in the base file, {REUSED}',
            'entry bravo (n 1): bravo had n 2 in the base file; an app keeps its n',
            'entry alpha (n 2): alpha had n 1 in the base file; an app keeps its n',
        ],
    ),
]

# (page under tables/, expected exit code, expected refusal lines), each against TABLE_REGISTRY
TABLE_CASES = [
    ('valid.md', 0, []),
    (
        'unknown-port.md',
        1,
        [
            (
                'line 3: alpha shows `9469`, a port its entry does not list; '
                'it lists 9468/tcp, 29211/tcp'
            ),
            'line 4: delta shows `9190/udp`, a port its entry does not list; it lists 9190/tcp',
        ],
    ),
    (
        'shown-numbers.md',
        1,
        [
            (
                'line 3: alpha shows `9470`, a port its entry does not list; '
                'it lists 9468/tcp, 29211/tcp'
            ),
            (
                'line 3: alpha shows `9999`, a port its entry does not list; '
                'it lists 9468/tcp, 29211/tcp'
            ),
            f'line 4: delta shows 9190, {UNREAD}',
            f'line 4: delta shows `09190`, {UNREAD}',
            f'line 4: delta shows `PORT=9191`, {UNREAD}',
            f'line 5: wrapper shows `:9738`, {UNREAD}',
            f'line 5: wrapper shows `80, 443`, {UNREAD}',
            f'line 5: wrapper shows `70000`, {UNREAD}',
            f'line 5: wrapper shows 9, {UNREAD}',
            f'line 5: wrapper shows 9443, {UNREAD}',
            f'line 5: wrapper shows `udp/9999`, {UNREAD}',
            f'line 5: wrapper shows `tcp/9738`, {UNREAD}',
            f'line 5: wrapper shows 8080, {UNREAD}',
            f'line 5: wrapper shows 9443, {UNREAD}',
            f'line 5: wrapper shows 9999, {UNREAD}',
            f'line 5: wrapper shows `HTTP/65535`, {UNREAD}',
            f'line 5: wrapper shows 9998, {UNREAD}',
            f'line 5: wrapper shows 9997, {UNREAD}',
        ],
    ),
    (
        'missing-app.md',
        1,
        [
            'the table has no row for delta, whose entry lists 9190/tcp',
            'the table has no row for wrapper, whose entry lists 80/tcp, 443/tcp, 443/udp, 29418/tcp',
        ],
    ),
    (
        'unknown-app.md',
        1,
        [
            f'line 4: echo {NO_ENTRY}',
            f'line 5: charlie {NO_ENTRY}',
            'line 6: alpha already has a row, at line 3',
        ],
    ),
    ('no-table.md', 1, ['the page holds no table whose first two columns are App and Port']),
    ('two-tables.md', 1, ['line 7: a second table headed App and Port, after the one at line 1']),
]

FAILURES: list[str] = []


def run(*args: str | Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHECK), *map(str, args)],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    )


def refusals(stdout: str) -> list[str]:
    """The refusal lines of the check's output, without the log prefix and indent."""
    return [line.removeprefix('-   ') for line in stdout.splitlines() if line.startswith('-   ')]


def check(name: str, *, ok: bool, detail: str = '') -> None:
    if ok:
        print(f'  PASS  {name}')
    else:
        print(f'  FAIL  {name}{": " + detail if detail else ""}')
        FAILURES.append(name)


def test_fixtures() -> None:
    for fixture, with_base, code, expected in CASES:
        args = [FIXTURES / fixture, *(['--base', BASE] if with_base else [])]
        got = run(*args)
        name = f'{fixture}{" against valid.yaml" if with_base else ""}'
        check(
            f'{name} exits {code} with {len(expected)} refusal(s)',
            ok=got.returncode == code and refusals(got.stdout) == expected,
            detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
        )


def test_tables() -> None:
    for page, code, expected in TABLE_CASES:
        got = run(TABLE_REGISTRY, '--table', TABLES / page)
        check(
            f'{page} against ports-valid.yaml exits {code} with {len(expected)} refusal(s)',
            ok=got.returncode == code and refusals(got.stdout) == expected,
            detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
        )
    got = run(FIXTURES / 'ports-shared.yaml', '--table', TABLES / 'unknown-app.md')
    check(
        'a registry that fails is reported alone, with no table refusal',
        ok=got.returncode == 1 and len(refusals(got.stdout)) == 2,
        detail=got.stdout,
    )
    check(
        'a missing page exits 2',
        ok=run(TABLE_REGISTRY, '--table', TABLES / 'no-such-page.md').returncode == 2,
    )


def test_registry() -> None:
    for args in (['ports.yaml'], ['ports.yaml', '--base', 'ports.yaml']):
        got = run(*args)
        check(f'the registry passes: {" ".join(args)}', ok=got.returncode == 0, detail=got.stdout)


def test_annotations() -> None:
    got = run(FIXTURES / 'duplicate-n.yaml', '--github')
    annotations = [line for line in got.stdout.splitlines() if line.startswith('::error ')]
    check(
        '--github writes one error annotation per refusal, on the file',
        ok=len(annotations) == 1 and f'file={FIXTURES / "duplicate-n.yaml"}' in annotations[0],
        detail=got.stdout,
    )
    page = TABLES / 'unknown-port.md'
    got = run(TABLE_REGISTRY, '--table', page, '--github')
    annotations = [line for line in got.stdout.splitlines() if line.startswith('::error ')]
    check(
        '--github annotates a table refusal on the page, at its line',
        ok=len(annotations) == 2 and f'file={page},line=3::' in annotations[0],
        detail=got.stdout,
    )


def test_unreadable() -> None:
    missing = FIXTURES / 'no-such-file.yaml'
    check('a missing file exits 2', ok=run(missing).returncode == 2)
    check(
        'a missing base exits 2',
        ok=run(FIXTURES / 'valid.yaml', '--base', missing).returncode == 2,
    )
    check(
        'a base that is not a registry exits 2',
        ok=run(FIXTURES / 'valid.yaml', '--base', FIXTURES / 'not-a-registry.yaml').returncode == 2,
    )


def test_malformed() -> None:
    # Written here, not committed: yamllint stops on a file that is not UTF-8.
    with tempfile.TemporaryDirectory() as tmp:
        not_utf8 = Path(tmp) / 'not-utf8.yaml'
        not_utf8.write_bytes(
            b'apps:\n  - n: 1\n    name: alpha\xff\n    repository: example/alpha\n'
        )
        got = run(not_utf8)
        check(
            'a file that is not UTF-8 exits 1 with one refusal',
            ok=got.returncode == 1
            and refusals(got.stdout)
            == [
                (
                    'the file is not valid YAML: unacceptable character at position 30 '
                    '(invalid start byte)'
                )
            ],
            detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
        )
        got = run(FIXTURES / 'valid.yaml', '--base', not_utf8)
        check('a base that is not UTF-8 exits 2', ok=got.returncode == 2, detail=got.stderr)
        long_n = Path(tmp) / 'long-n.yaml'
        long_n.write_text(
            f'apps:\n  - n: {"1" * 5000}\n    name: alpha\n    repository: example/alpha\n'
            '    ports: []\n'
        )
        got = run(long_n)
        check(
            'a 5000-digit n exits 1 as out of range',
            ok=got.returncode == 1
            and refusals(got.stdout) == ['entry alpha (n 111111111...): n must be from 1 to 78'],
            detail=f'exit {got.returncode}\n{got.stdout}{got.stderr}',
        )


def main() -> int:
    for t in (
        test_fixtures,
        test_tables,
        test_registry,
        test_annotations,
        test_unreadable,
        test_malformed,
    ):
        print(f'{t.__name__}:')
        t()
    print()
    if FAILURES:
        print(f'FAILED ({len(FAILURES)}): ' + ', '.join(FAILURES))
        return 1
    print('all ports-check checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
