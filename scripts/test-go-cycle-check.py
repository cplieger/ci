#!/usr/bin/env python3
"""Pin scripts/go-cycle-check.py's verdicts against a stubbed go command.

Each case writes go.mod files into a scratch checkout, puts a fake `go` on PATH
that hands `go mod edit` to the real go and answers `go mod graph` from the
case's graph for the main module, runs the check as CI does (in the checkout,
with no argument) and compares its exit code, its error lines and the main
modules whose graph go was asked for, with the go line that graph was loaded
at. The fake refuses a call without GOWORK=off and -mod=mod. Each proxy case
runs the real go against a GOPROXY=file:// tree instead, so what go itself
loads (the unpruned graph, replace directives) is pinned too. No case needs
the network.

Run: python3 scripts/test-go-cycle-check.py     (exit 0 = pass)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECK = HERE / 'go-cycle-check.py'
STALL = 'stall'
FAKE_GO = """#!/usr/bin/env python3
import json, os, pathlib, re, shlex, sys, time
flags = shlex.split(os.environ.get('GOFLAGS', ''))
if os.environ.get('GOWORK') != 'off' or '-mod=mod' not in flags:
    sys.exit(f'unexpected call {sys.argv[1:]} with GOWORK={os.environ.get("GOWORK")}, GOFLAGS={flags}')
if sys.argv[1:3] == ['mod', 'edit']:
    delays = json.loads(pathlib.Path(os.environ['FAKE_GO_GRAPHS']).read_text())
    here = re.search(r'^module (\\S+)$', pathlib.Path('go.mod').read_text(), re.M)
    time.sleep(float(delays.get(f'{here and here[1]} {sys.argv[3]}', 0)))
    os.execve(os.environ['REAL_GO'], ['go', *sys.argv[1:]], {**os.environ, 'GOTOOLCHAIN': 'local'})
if sys.argv[1:] != ['mod', 'graph']:
    sys.exit(f'unexpected call {sys.argv[1:]}')
modfile = [f.removeprefix('-modfile=') for f in flags if f.startswith('-modfile=')]
text = pathlib.Path(modfile[-1] if modfile else 'go.mod').read_text()
go_line = re.search(r'^go (\\S+)$', text, re.M)
module = re.search(r'^module (\\S+)$', text, re.M)[1]
with open(os.environ['FAKE_GO_LOG'], 'a') as log:
    log.write(f'{module} go={go_line and go_line[1]}\\n')
graph = json.loads(pathlib.Path(os.environ['FAKE_GO_GRAPHS']).read_text()).get(module)
if graph is None or graph.startswith('go: '):
    sys.exit(graph or f'go: no graph for {module}')
if graph == 'stall':
    time.sleep(60)
if graph.startswith('slow:'):
    seconds, _, graph = graph.removeprefix('slow:').partition(':')
    time.sleep(float(seconds))
print(graph)
"""

STANDALONE = 'github.com/cplieger/forgeapi/v3'
REAL_GO = shutil.which('go')


def edges(*pairs: tuple[str, str]) -> str:
    return '\n'.join(f'{a} {b}' for a, b in pairs)


def back_line(where: str, path: str) -> str:
    return (
        f'::error file={where}::{where} has a module graph that requires github.com/cplieger/go '
        f'back through {STANDALONE}: {path}'
    )


def unread_line(where: str, message: str) -> str:
    return (
        f'::error file={where}::{where} has a module graph go cannot read, so nothing shows it '
        f'never requires github.com/cplieger/go back: {message}'
    )


# (name, owner, {go.mod path: text}, {main module: graph}, exit code, error lines, go calls,
#  {constant: value} overrides)
CASES = [
    (
        'a graph with no path back passes, and go loads it at go 1.16',
        'cplieger',
        {
            'jsonx/go.mod': f'module github.com/cplieger/go/jsonx\n\ngo 1.27.5\n\nrequire {STANDALONE} v3.0.0\n'
        },
        {
            'github.com/cplieger/go/jsonx': edges(
                ('github.com/cplieger/go/jsonx', f'{STANDALONE}@v3.0.0'),
                ('github.com/cplieger/go/jsonx', 'go@1.16'),
                (f'{STANDALONE}@v3.0.0', 'golang.org/x/text@v0.45.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/gox@v1.0.0'),
            )
        },
        0,
        [],
        ['github.com/cplieger/go/jsonx go=1.16'],
        {},
    ),
    (
        'a graph with a path back fails naming each path, and an in-repository path is not one',
        'cplieger',
        {
            'sse/go.mod': (
                'module github.com/cplieger/go/sse/v3\n\n'
                'require (\n'
                '\tgithub.com/cplieger/go/jsonx v1.2.0\n'
                f'\t{STANDALONE} v3.0.0 // indirect\n'
                ')\n'
            )
        },
        {
            'github.com/cplieger/go/sse/v3': edges(
                ('github.com/cplieger/go/sse/v3', 'github.com/cplieger/go/jsonx@v1.2.0'),
                ('github.com/cplieger/go/sse/v3', f'{STANDALONE}@v3.0.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/httpkit@v1.0.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/go/masked@v1.1.0'),
                ('github.com/cplieger/httpkit@v1.0.0', 'github.com/cplieger/go/jsonx@v1.2.0'),
                ('github.com/cplieger/go/jsonx@v1.2.0', 'github.com/cplieger/go/textsafe@v1.0.0'),
                ('github.com/cplieger/go/masked@v1.1.0', 'github.com/cplieger/go/jsonx@v1.2.0'),
            )
        },
        1,
        [
            back_line(
                'sse/go.mod',
                f'github.com/cplieger/go/sse/v3 -> {STANDALONE}@v3.0.0 -> '
                'github.com/cplieger/go/masked@v1.1.0',
            ),
            back_line(
                'sse/go.mod',
                f'github.com/cplieger/go/sse/v3 -> {STANDALONE}@v3.0.0 -> '
                'github.com/cplieger/httpkit@v1.0.0 -> github.com/cplieger/go/jsonx@v1.2.0',
            ),
        ],
        ['github.com/cplieger/go/sse/v3 go=1.16'],
        {},
    ),
    (
        "paths back through another owner's or a third-party module pass, and testdata is skipped",
        'escarcelle',
        {
            'go.mod': (
                'module github.com/escarcelle/go/root\n\n'
                'require (\n'
                '\tgithub.com/escarcelle/go/errcode v1.0.0\n'
                '\t"github.com/escarcelle/go" v1.0.0\n'
                '\tgithub.com/cplieger/forgeapi/v3 v3.0.0\n'
                '\tgolang.org/x/text v0.45.0\n'
                ')\n'
            ),
            'errcode/testdata/go.mod': 'module fixture\n\nrequire github.com/escarcelle/knell v1.0.0\n',
            'sealed/go.mod': 'module github.com/escarcelle/go/sealed\n\nrequire github.com/escarcelle/gox v1.0.0\n',
        },
        {
            'github.com/escarcelle/go/root': edges(
                ('github.com/escarcelle/go/root', 'github.com/escarcelle/go/errcode@v1.0.0'),
                ('github.com/escarcelle/go/root', 'github.com/escarcelle/go@v1.0.0'),
                ('github.com/escarcelle/go/root', 'github.com/cplieger/forgeapi/v3@v3.0.0'),
                ('github.com/escarcelle/go/root', 'golang.org/x/text@v0.45.0'),
                (
                    'github.com/cplieger/forgeapi/v3@v3.0.0',
                    'github.com/escarcelle/go/errcode@v1.0.0',
                ),
                ('golang.org/x/text@v0.45.0', 'github.com/escarcelle/go@v1.0.0'),
            ),
            'github.com/escarcelle/go/sealed': edges(
                ('github.com/escarcelle/go/sealed', 'github.com/escarcelle/gox@v1.0.0'),
                ('github.com/escarcelle/gox@v1.0.0', 'github.com/escarcelle/gopher@v1.0.0'),
            ),
        },
        0,
        [],
        ['github.com/escarcelle/go/root go=1.16', 'github.com/escarcelle/go/sealed go=1.16'],
        {},
    ),
    (
        'a go.mod go cannot parse fails naming the file',
        'cplieger',
        {
            'broken/go.mod': f'module github.com/cplieger/go/broken\n\nrequire (\n\t{STANDALONE} v3.0.0\n'
        },
        {},
        1,
        [
            (
                '::error file=broken/go.mod::broken/go.mod cannot be read by go, so its module graph '
                'is not checked: go: errors parsing go.mod:%0Ago.mod:5: '
                'syntax error (unterminated block started at go.mod:3:1)'
            )
        ],
        [],
        {},
    ),
    (
        'a graph go cannot read fails naming the go.mod',
        'cplieger',
        {
            'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.9.9\n',
            'b/go.mod': f'module github.com/cplieger/go/b\n\nrequire {STANDALONE} v3.9.9\n',
        },
        {
            f'github.com/cplieger/go/{d}': f'go: {STANDALONE}@v3.9.9: unknown revision v3.9.9'
            for d in ('a', 'b')
        },
        1,
        [
            unread_line(f'{d}/go.mod', f'go: {STANDALONE}@v3.9.9: unknown revision v3.9.9')
            for d in ('a', 'b')
        ],
        ['github.com/cplieger/go/a go=1.16', 'github.com/cplieger/go/b go=1.16'],
        {},
    ),
    (
        'a graph go does not answer for in time fails naming the go.mod',
        'cplieger',
        {'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n'},
        {'github.com/cplieger/go/a': STALL},
        1,
        [unread_line('a/go.mod', 'go did not answer within 1 s')],
        ['github.com/cplieger/go/a go=1.16'],
        {'GO_TIMEOUT': 1},
    ),
    (
        'graphs past the time budget fail unread, naming each go.mod',
        'cplieger',
        {
            'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n',
            'b/go.mod': 'module github.com/cplieger/go/b\n\nrequire github.com/cplieger/knell v1.0.0\n',
        },
        {'github.com/cplieger/go/a': STALL, 'github.com/cplieger/go/b': ''},
        1,
        # a's graph outlasts its 3 s, so b's go.mod is not read: 3 s no longer fit in the 5.
        [
            unread_line('a/go.mod', 'go did not answer within 3 s'),
            (
                '::error file=b/go.mod::b/go.mod cannot be read by go, so its module graph is not '
                "checked: the check's 5 s time budget ran out"
            ),
        ],
        ['github.com/cplieger/go/a go=1.16'],
        {'GO_TIMEOUT': 3, 'BUDGET': 5},
    ),
    (
        "a replacement directory's go.mod not read before the time budget runs out fails unread",
        'cplieger',
        {
            'a/go.mod': (
                'module github.com/cplieger/go/a\n\nrequire example.com/lib v1.0.0\n\n'
                'replace example.com/lib => ../b\n'
            ),
            'b/go.mod': 'module github.com/cplieger/go/b\n',
        },
        {
            'github.com/cplieger/go/a': 'slow:2.5:'
            + edges(('github.com/cplieger/go/a', 'example.com/lib@v1.0.0')),
            'github.com/cplieger/go/b': '',
        },
        1,
        # The graph answers after 2.5 s, so the 3 s module_line needs no longer fit in the 5.
        [
            (
                '::error file=a/go.mod::a/go.mod replaces example.com/lib@v1.0.0 with ../b, whose '
                'go.mod go cannot read, so nothing shows its module graph never requires '
                "github.com/cplieger/go back: the check's 5 s time budget ran out"
            ),
            (
                '::error file=b/go.mod::b/go.mod cannot be read by go, so its module graph is not '
                "checked: the check's 5 s time budget ran out"
            ),
        ],
        ['github.com/cplieger/go/a go=1.16'],
        {'GO_TIMEOUT': 3, 'BUDGET': 5},
    ),
    (
        'a graph whose go mod edit starts past the time budget fails unread, go not asked for it',
        'cplieger',
        {'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n'},
        {
            'github.com/cplieger/go/a': '',
            'github.com/cplieger/go/a -json': '2.5',
            'github.com/cplieger/go/a -go=1.16': '10',
        },
        1,
        [unread_line('a/go.mod', "the check's 5 s time budget ran out")],
        [],
        {'GO_TIMEOUT': 3, 'BUDGET': 5},
    ),
    (
        'a graph whose go mod graph starts past the time budget fails unread, go not asked for it',
        'cplieger',
        {'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n'},
        {'github.com/cplieger/go/a': '', 'github.com/cplieger/go/a -go=1.16': '2.5'},
        1,
        [unread_line('a/go.mod', "the check's 5 s time budget ran out")],
        [],
        {'GO_TIMEOUT': 3, 'BUDGET': 5},
    ),
    (
        'a go.mod not read before the time budget runs out fails unread, go never asked',
        'cplieger',
        {'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n'},
        {'github.com/cplieger/go/a': ''},
        1,
        [
            (
                '::error file=a/go.mod::a/go.mod cannot be read by go, so its module graph is not '
                "checked: the check's 2 s time budget ran out"
            )
        ],
        [],
        {'GO_TIMEOUT': 3, 'BUDGET': 2},
    ),
    (
        "a go.mod in a directory whose name starts with '-' is read",
        'cplieger',
        {'-cache/go.mod': f'module github.com/cplieger/go/cache\n\nrequire {STANDALONE} v3.0.0\n'},
        {
            'github.com/cplieger/go/cache': edges(
                ('github.com/cplieger/go/cache', f'{STANDALONE}@v3.0.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/go/jsonx@v1.2.0'),
            )
        },
        1,
        [
            back_line(
                '-cache/go.mod',
                f'github.com/cplieger/go/cache -> {STANDALONE}@v3.0.0 -> '
                'github.com/cplieger/go/jsonx@v1.2.0',
            )
        ],
        ['github.com/cplieger/go/cache go=1.16'],
        {},
    ),
    (
        'a requirement replaced by a directory outside the checkout fails naming the go.mod',
        'cplieger',
        {
            'a/go.mod': (
                f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n\n'
                f'replace {STANDALONE} v3.0.0 => ../../forgeapi\n'
            )
        },
        {},
        1,
        [
            (
                f'::error file=a/go.mod::a/go.mod replaces {STANDALONE}@v3.0.0 with ../../forgeapi, '
                'a directory outside the checkout, so nothing shows its module graph never requires '
                'github.com/cplieger/go back'
            )
        ],
        [],
        {},
    ),
    (
        'a replacement directory whose go.mod go cannot read fails naming the go.mod',
        'cplieger',
        {
            'a/go.mod': (
                'module github.com/cplieger/go/a\n\nrequire example.com/lib v1.0.0\n\n'
                'replace example.com/lib => ../empty\n'
            ),
            'empty/README': '',
        },
        {
            'github.com/cplieger/go/a': edges(
                ('github.com/cplieger/go/a', 'example.com/lib@v1.0.0'),
            )
        },
        1,
        [
            (
                '::error file=a/go.mod::a/go.mod replaces example.com/lib@v1.0.0 with ../empty, whose '
                'go.mod go cannot read, so nothing shows its module graph never requires '
                'github.com/cplieger/go back: go: open ../empty/go.mod: no such file or directory'
            )
        ],
        ['github.com/cplieger/go/a go=1.16'],
        {},
    ),
]

LEAF = 'github.com/cplieger/go/leaf'
CLEAN = 'github.com/cplieger/clean'
MIDDLE = 'github.com/cplieger/middle'
OLD = 'github.com/cplieger/go/old'
LIBUSER = 'github.com/cplieger/libuser'


def mod(module: str, *requires: str) -> str:
    """A go.mod at a pruning go version requiring each module@version of REQUIRES."""
    lines = [f'module {module}\n\ngo 1.22\n']
    lines += [f'require {r.replace("@", " ")}\n' for r in requires]
    return '\n'.join(lines)


PROXY = {
    f'{LEAF}@v1.0.0': mod(LEAF),
    f'{MIDDLE}@v1.0.0': mod(MIDDLE, f'{LEAF}@v1.0.0'),
    f'{MIDDLE}@v0.9.0': mod(MIDDLE),
    f'{CLEAN}@v1.0.0': mod(CLEAN),
    f'{CLEAN}@v1.1.0': mod(CLEAN, f'{LEAF}@v1.0.0'),
    f'{CLEAN}@v1.2.0': mod(CLEAN, f'{MIDDLE}@v0.9.0'),
    f'{STANDALONE}@v3.0.0': mod(STANDALONE, f'{MIDDLE}@v1.0.0'),
    f'{OLD}@v0.1.0': mod(OLD, f'{LEAF}@v1.0.0'),
    # A fork keeps the module line of what it forks.
    'example.com/fork@v1.0.0': mod(CLEAN, f'{LEAF}@v1.0.0'),
    'example.com/lib@v1.0.0': mod('example.com/lib'),
    'github.com/cplieger/libfork@v1.0.0': mod('example.com/lib', f'{LEAF}@v1.0.0'),
    f'{LIBUSER}@v1.0.0': mod(LIBUSER, 'example.com/lib@v1.0.0'),
}


def go_mod(name: str, *lines: str) -> str:
    return f'module github.com/cplieger/go/{name}\n\ngo 1.22\n\n' + ''.join(f'{x}\n' for x in lines)


def proxy_back(where: str, through: str, *nodes: str) -> str:
    return (
        f'::error file={where}::{where} has a module graph that requires github.com/cplieger/go '
        f'back through {through}: {" -> ".join(nodes)}'
    )


# (name, {go.mod path: text}, exit code, error lines), each run against PROXY.
PROXY_CASES = [
    (
        "a path back on a requirement's requirements counts, which only the unpruned graph holds",
        {'a/go.mod': go_mod('a', f'require {STANDALONE} v3.0.0')},
        1,
        [
            proxy_back(
                'a/go.mod',
                STANDALONE,
                'github.com/cplieger/go/a',
                f'{STANDALONE}@v3.0.0',
                f'{MIDDLE}@v1.0.0',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a replace with another version is checked at that version, one for another version is not',
        {
            'a/go.mod': go_mod(
                'a', f'require {CLEAN} v1.0.0', f'replace {CLEAN} => {CLEAN} v1.1.0'
            ),
            'b/go.mod': go_mod(
                'b', f'require {CLEAN} v1.0.0', f'replace {CLEAN} v0.9.0 => {CLEAN} v1.1.0'
            ),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                f'{CLEAN}@v1.0.0 (replaced by {CLEAN}@v1.1.0)',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        # The build compiles a module by the replacement's path: example.com/fork is third-party
        # whatever its go.mod's module line says.
        'a replace with a fork is checked by the path it builds',
        {
            'a/go.mod': go_mod(
                'a', f'require {CLEAN} v1.0.0', f'replace {CLEAN} v1.0.0 => example.com/fork v1.0.0'
            ),
            'b/go.mod': go_mod(
                'b',
                'require example.com/lib v1.0.0',
                'replace example.com/lib => github.com/cplieger/libfork v1.0.0',
            ),
        },
        1,
        [
            proxy_back(
                'b/go.mod',
                'github.com/cplieger/libfork',
                'github.com/cplieger/go/b',
                'example.com/lib@v1.0.0 (replaced by github.com/cplieger/libfork@v1.0.0)',
                f'{LEAF}@v1.0.0',
            ),
        ],
    ),
    (
        "a replace of a requirement's requirement applies to its graph",
        {
            'a/go.mod': go_mod(
                'a', f'require {CLEAN} v1.2.0', f'replace {MIDDLE} v0.9.0 => {MIDDLE} v1.0.0'
            ),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                f'{CLEAN}@v1.2.0',
                f'{MIDDLE}@v0.9.0 (replaced by {MIDDLE}@v1.0.0)',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a replace for one version wins over a later one for every version',
        {
            'a/go.mod': go_mod(
                'a',
                f'require {CLEAN} v1.0.0',
                f'replace {CLEAN} v1.0.0 => {CLEAN} v1.1.0',
                f'replace {CLEAN} => {CLEAN} v1.2.0',
            ),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                f'{CLEAN}@v1.0.0 (replaced by {CLEAN}@v1.1.0)',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a requirement replaced by a directory inside the checkout is checked from that directory',
        {
            'a/go.mod': go_mod(
                'a',
                f'require {STANDALONE} v3.0.0',
                f'replace {STANDALONE} => ../third_party/forgeapi',
            ),
            'third_party/forgeapi/go.mod': mod(STANDALONE, f'{LEAF}@v1.0.0'),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                STANDALONE,
                'github.com/cplieger/go/a',
                f'{STANDALONE}@v3.0.0 (replaced by ../third_party/forgeapi)',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a requirement replaced by a clean directory inside the checkout passes',
        {
            'a/go.mod': go_mod(
                'a', f'require {CLEAN} v1.0.0', f'replace {CLEAN} v1.0.0 => ../staged/clean'
            ),
            'staged/clean/go.mod': mod(CLEAN, f'{MIDDLE}@v0.9.0'),
        },
        0,
        [],
    ),
    (
        'a third-party requirement replaced by a first-party directory is checked from that directory',
        {
            'a/go.mod': go_mod(
                'a', 'require example.com/lib v1.0.0', 'replace example.com/lib => ../staged/clean'
            ),
            'staged/clean/go.mod': mod(CLEAN, f'{LEAF}@v1.0.0'),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                'example.com/lib@v1.0.0 (replaced by ../staged/clean)',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a third-party requirement replaced by a directory outside the checkout fails',
        {
            'a/go.mod': go_mod(
                'a', 'require example.com/lib v1.0.0', 'replace example.com/lib => ../../lib'
            ),
        },
        1,
        [
            (
                '::error file=a/go.mod::a/go.mod replaces example.com/lib with ../../lib, '
                'a directory outside the checkout, so nothing shows its module graph never requires '
                'github.com/cplieger/go back'
            )
        ],
    ),
    (
        'a third-party requirement replaced by a clean first-party directory passes',
        {
            'a/go.mod': go_mod(
                'a', 'require example.com/lib v1.0.0', 'replace example.com/lib => ../staged/clean'
            ),
            'staged/clean/go.mod': mod(CLEAN, f'{MIDDLE}@v0.9.0'),
        },
        0,
        [],
    ),
    (
        # go names the replacement by the path it replaces, so clean's requirement on leaf is an
        # edge from that node to itself.
        "a requirement under the repository's prefix replaced by another module is checked as that module",
        {'a/go.mod': go_mod('a', f'require {LEAF} v1.0.0', f'replace {LEAF} => {CLEAN} v1.1.0')},
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                f'{LEAF}@v1.0.0 (replaced by {CLEAN}@v1.1.0)',
                f'{LEAF}@v1.0.0 (replaced by {CLEAN}@v1.1.0)',
            )
        ],
    ),
    (
        "a requirement under the repository's prefix replaced by a clean module passes",
        {'a/go.mod': go_mod('a', f'require {LEAF} v1.0.0', f'replace {LEAF} => {CLEAN} v1.0.0')},
        0,
        [],
    ),
    (
        # go names the node by the path it replaces, so only the module it builds is under the
        # prefix.
        "a third-party requirement of another repository replaced by the repository's module fails",
        {
            'a/go.mod': go_mod(
                'a', f'require {LIBUSER} v1.0.0', f'replace example.com/lib => {LEAF} v1.0.0'
            )
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                LIBUSER,
                'github.com/cplieger/go/a',
                f'{LIBUSER}@v1.0.0',
                f'example.com/lib@v1.0.0 (replaced by {LEAF}@v1.0.0)',
            )
        ],
    ),
    (
        # go drops a requirement on an excluded version, but the next consumer without the
        # exclude still builds the path back.
        "an exclude of the repository's own module does not hide a path back",
        {
            'a/go.mod': go_mod(
                'a',
                f'require {STANDALONE} v3.0.0',
                f'exclude {LEAF} v1.0.0',
                f'exclude {CLEAN} v1.1.0',
            )
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                STANDALONE,
                'github.com/cplieger/go/a',
                f'{STANDALONE}@v3.0.0',
                f'{MIDDLE}@v1.0.0',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        "an exclude of another repository's module does not hide a path back",
        {
            'a/go.mod': go_mod(
                'a',
                f'require {STANDALONE} v3.0.0',
                f'exclude {CLEAN} v1.0.0',
                f'exclude {MIDDLE} v1.0.0',
            )
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                STANDALONE,
                'github.com/cplieger/go/a',
                f'{STANDALONE}@v3.0.0',
                f'{MIDDLE}@v1.0.0',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        "a replacement under the repository's prefix passes",
        {
            'a/go.mod': go_mod(
                'a',
                'require github.com/cplieger/go/b v1.0.0',
                'replace github.com/cplieger/go/b => ../b',
            ),
            'b/go.mod': go_mod('b', f'require {LEAF} v1.0.0'),
            'c/go.mod': go_mod(
                'c', 'require example.com/lib v1.0.0', f'replace example.com/lib => {LEAF} v1.0.0'
            ),
        },
        0,
        [],
    ),
    (
        'a directory replace under testdata is graphed, whatever its module line',
        {
            'a/go.mod': go_mod(
                'a',
                'require example.com/lib v1.0.0',
                'replace example.com/lib => ../testdata/hidden',
            ),
            'testdata/hidden/go.mod': mod('github.com/cplieger/go/hidden', f'{CLEAN}@v1.1.0'),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                'example.com/lib@v1.0.0 (replaced by ../testdata/hidden)',
                f'{CLEAN}@v1.1.0',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        "a go.mod's replace of a directory replacement's requirement applies to its graph",
        {
            'a/go.mod': go_mod(
                'a',
                'require example.com/lib v1.0.0',
                'replace example.com/lib => ../b',
                f'replace {CLEAN} v1.0.0 => {CLEAN} v1.1.0',
            ),
            'b/go.mod': go_mod('b', f'require {CLEAN} v1.0.0'),
        },
        1,
        [
            proxy_back(
                'a/go.mod',
                CLEAN,
                'github.com/cplieger/go/a',
                'example.com/lib@v1.0.0 (replaced by ../b)',
                f'{CLEAN}@v1.0.0 (replaced by {CLEAN}@v1.1.0)',
                f'{LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a directory replace between modules of the repository passes',
        {
            'chartdata/go.mod': go_mod('chartdata', f'require {LEAF} v1.0.0'),
            'chartdata/internal/gen/go.mod': go_mod(
                'chartdata/internal/gen',
                'require github.com/cplieger/go/chartdata v0.0.0',
                'replace github.com/cplieger/go/chartdata => ../..',
            ),
        },
        0,
        [],
    ),
    (
        # The build compiles go/old, a module of the repository, in clean's place, so no other
        # repository's code is on the path to leaf.
        'a first-party requirement replaced by a module of the repository passes',
        {'a/go.mod': go_mod('a', f'require {CLEAN} v1.0.0', f'replace {CLEAN} => {OLD} v0.1.0')},
        0,
        [],
    ),
]


# Runs the check with its constants replaced, which only an import can do.
WITH_OVERRIDES = """
import importlib.util, json, sys
sys.path.insert(0, sys.argv[1].rsplit('/', 1)[0])
spec = importlib.util.spec_from_file_location('check', sys.argv[1])
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)
for name, value in json.loads(sys.argv[2]).items():
    setattr(check, name, value)
sys.exit(check.wc.run_main(lambda: check.main([])))
"""


def write_checkout(tmp: str, files: dict[str, str]) -> Path:
    root = Path(tmp, 'checkout')
    for name, text in files.items():
        Path(root, name).parent.mkdir(parents=True, exist_ok=True)
        Path(root, name).write_text(text)
    return root


def error_lines(proc: subprocess.CompletedProcess[str], root: Path) -> list[str]:
    errors = [
        line.replace(str(root), '<root>')
        for line in proc.stdout.splitlines()
        if line.startswith('::')
    ]
    if proc.stderr:
        errors.append(f'stderr: {proc.stderr.strip()}')
    return errors


def run(
    owner: str, files: dict[str, str], graphs: dict[str, str], overrides: dict[str, int]
) -> tuple[int, list[str], list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        root = write_checkout(tmp, files)
        bin_dir = Path(tmp, 'bin')
        bin_dir.mkdir()
        Path(bin_dir, 'go').write_text(FAKE_GO)
        Path(bin_dir, 'go').chmod(0o755)
        Path(tmp, 'graphs.json').write_text(json.dumps(graphs))
        log = Path(tmp, 'calls.log')
        log.touch()
        env = {
            **os.environ,
            'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
            'GITHUB_REPOSITORY_OWNER': owner,
            'GITHUB_REPOSITORY': f'{owner}/go',
            'GOWORK': '',
            'REAL_GO': REAL_GO,
            'FAKE_GO_GRAPHS': str(Path(tmp, 'graphs.json')),
            'FAKE_GO_LOG': str(log),
        }
        command = [sys.executable, str(CHECK)]
        if overrides:
            command = [sys.executable, '-c', WITH_OVERRIDES, str(CHECK), json.dumps(overrides)]
        proc = subprocess.run(command, cwd=root, env=env, capture_output=True, text=True)
        return proc.returncode, error_lines(proc, root), log.read_text().splitlines()


def run_proxy(files: dict[str, str]) -> tuple[int, list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        root = write_checkout(tmp, files)
        for key, text in PROXY.items():
            module, version = key.split('@')
            at = Path(tmp, 'proxy', module, '@v')
            at.mkdir(parents=True, exist_ok=True)
            with Path(at, 'list').open('a') as versions:
                versions.write(f'{version}\n')
            Path(at, f'{version}.info').write_text(json.dumps({'Version': version}))
            Path(at, f'{version}.mod').write_text(text)
        env = {
            **os.environ,
            'GITHUB_REPOSITORY_OWNER': 'cplieger',
            'GITHUB_REPOSITORY': 'cplieger/go',
            'GOPROXY': Path(tmp, 'proxy').as_uri(),
            'GOSUMDB': 'off',
            'GOPRIVATE': '',
            'GONOPROXY': '',
            'GOFLAGS': '-mod=mod -modcacherw',
            'GOMODCACHE': str(Path(tmp, 'modcache')),
            'GOTOOLCHAIN': 'local',
        }
        proc = subprocess.run(
            [sys.executable, str(CHECK)], cwd=root, env=env, capture_output=True, text=True
        )
        return proc.returncode, error_lines(proc, root)


def report(name: str, got: tuple, want: tuple) -> bool:
    """Print NAME's verdict; GOT and WANT are (exit code, error lines[, go calls])."""
    if got == want:
        print(f'ok   {name}')
        return True
    print(f'FAIL {name}')
    print(f'  exit {got[0]}, want {want[0]}')
    print(f'  errors {json.dumps(got[1], indent=2)}\n  want {json.dumps(want[1], indent=2)}')
    if len(got) > 2:
        print(f'  go calls {got[2]}, want {want[2]}')
    return False


def main() -> int:
    if REAL_GO is None:
        raise SystemExit('test-go-cycle-check.py: no go on PATH to parse the go.mod files')
    failed = 0
    for name, owner, files, graphs, want_code, want_errors, want_calls, overrides in CASES:
        got = run(owner, files, graphs, overrides)
        failed += not report(name, got, (want_code, want_errors, want_calls))
    for name, files, want_code, want_errors in PROXY_CASES:
        failed += not report(name, run_proxy(files), (want_code, want_errors))
    total = len(CASES) + len(PROXY_CASES)
    print(f'{total - failed}/{total} cases passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
