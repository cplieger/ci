#!/usr/bin/env python3
"""Pin scripts/go-cycle-check.py's verdicts against a stubbed go command.

Each case writes go.mod files into a scratch checkout, puts a fake `go` on PATH
that hands `go mod edit` to the real go and answers `go mod graph` from the
case's graphs, runs the check as CI does (in the checkout, with no argument)
and compares its exit code, its error lines and the scratch modules go was
asked about. The fake refuses a call without GOWORK=off. Each proxy case runs
the real go against a GOPROXY=file:// tree instead, so what go itself loads
(the unpruned graph, replace directives) is pinned too. No case needs the
network.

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
SCRATCH = 'go-cycle-check.invalid/scratch'
STALL = 'stall'
FAKE_GO = """#!/usr/bin/env python3
import json, os, pathlib, re, sys, time
if os.environ.get('GOWORK') != 'off':
    sys.exit(f'unexpected call {sys.argv[1:]} with GOWORK={os.environ.get("GOWORK")}')
if sys.argv[1:3] == ['mod', 'edit']:
    os.execve(os.environ['REAL_GO'], ['go', *sys.argv[1:]], {**os.environ, 'GOTOOLCHAIN': 'local'})
if sys.argv[1:] != ['mod', 'graph']:
    sys.exit(f'unexpected call {sys.argv[1:]}')
text = pathlib.Path('go.mod').read_text()
go_line = re.search(r'^go (\\S+)$', text, re.M)
module, version = re.search(r'^require (\\S+) (\\S+)$', text, re.M).groups()
with open(os.environ['FAKE_GO_LOG'], 'a') as log:
    log.write(f'{module}@{version} go={go_line and go_line[1]}\\n')
graph = json.loads(pathlib.Path(os.environ['FAKE_GO_GRAPHS']).read_text()).get(f'{module}@{version}')
if graph is None:
    sys.exit(f'go: {module}@{version}: unknown revision {version}')
if graph == 'stall':
    time.sleep(60)
print(graph)
"""

STANDALONE = 'github.com/cplieger/forgeapi/v3'
REAL_GO = shutil.which('go')


def edges(*pairs: tuple[str, str]) -> str:
    return '\n'.join(f'{a} {b}' for a, b in pairs)


def back_line(where: str, path: str) -> str:
    return (
        f'::error file={where}::{where} requires {STANDALONE}@v3.0.0, whose module graph '
        f'requires github.com/cplieger/go back: {path}'
    )


# A quoted require path go mod edit -json accepts; written into a go.mod as text, it would
# add a replace pointing the go repository's module at a local directory.
SNEAK = (
    'github.com/cplieger/sneak v1.0.0\nreplace github.com/cplieger/go/jsonx => ./z\n'
    'require github.com/cplieger/sneak'
)
SNEAK_LINE = SNEAK.replace('\n', '%0A')

PATH_BACK = edges(
    (SCRATCH, f'{STANDALONE}@v3.0.0'),
    (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/go/jsonx@v1.2.0'),
)

# (name, owner, {go.mod path: text}, {module@version: graph}, exit code, error lines, go calls,
#  {constant: value} overrides)
CASES = [
    (
        'a graph with no path back passes, and the scratch module gets no go line',
        'cplieger',
        {
            'jsonx/go.mod': f'module github.com/cplieger/go/jsonx\n\ngo 1.27.5\n\nrequire {STANDALONE} v3.0.0\n'
        },
        {
            f'{STANDALONE}@v3.0.0': edges(
                (SCRATCH, f'{STANDALONE}@v3.0.0'),
                (f'{STANDALONE}@v3.0.0', 'golang.org/x/text@v0.45.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/gox@v1.0.0'),
            )
        },
        0,
        [],
        [f'{STANDALONE}@v3.0.0 go=None'],
        {},
    ),
    (
        'a graph with a path back fails naming each path',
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
            f'{STANDALONE}@v3.0.0': edges(
                (SCRATCH, f'{STANDALONE}@v3.0.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/httpkit@v1.0.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/go/masked@v1.1.0'),
                ('github.com/cplieger/httpkit@v1.0.0', 'github.com/cplieger/go/jsonx@v1.2.0'),
                ('github.com/cplieger/go/jsonx@v1.2.0', 'github.com/cplieger/go/textsafe@v1.0.0'),
                ('github.com/cplieger/go/masked@v1.1.0', 'github.com/cplieger/go/jsonx@v1.2.0'),
            )
        },
        1,
        [
            back_line('sse/go.mod', f'{STANDALONE}@v3.0.0 -> github.com/cplieger/go/masked@v1.1.0'),
            back_line(
                'sse/go.mod',
                f'{STANDALONE}@v3.0.0 -> github.com/cplieger/httpkit@v1.0.0 -> '
                'github.com/cplieger/go/jsonx@v1.2.0',
            ),
        ],
        [f'{STANDALONE}@v3.0.0 go=None'],
        {},
    ),
    (
        'a requirement is read as go parses it, an attached paren and an escaped path included',
        'cplieger',
        {
            'paren/go.mod': f'module github.com/cplieger/go/paren\n\nrequire(\n\t{STANDALONE} v3.0.0\n)\n',
            'escaped/go.mod': (
                'module github.com/cplieger/go/escaped\n\n'
                'require "github.com\\x2fcplieger/forgeapi/v3" v3.0.0\n'
            ),
        },
        {f'{STANDALONE}@v3.0.0': PATH_BACK},
        1,
        [
            back_line(
                'escaped/go.mod', f'{STANDALONE}@v3.0.0 -> github.com/cplieger/go/jsonx@v1.2.0'
            ),
            back_line(
                'paren/go.mod', f'{STANDALONE}@v3.0.0 -> github.com/cplieger/go/jsonx@v1.2.0'
            ),
        ],
        [f'{STANDALONE}@v3.0.0 go=None'],
        {},
    ),
    (
        "requirements under the repository's own prefix, of other owners and in testdata are skipped",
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
            'github.com/escarcelle/gox@v1.0.0': edges(
                (SCRATCH, 'github.com/escarcelle/gox@v1.0.0'),
                ('github.com/escarcelle/gox@v1.0.0', 'github.com/escarcelle/gopher@v1.0.0'),
            )
        },
        0,
        [],
        ['github.com/escarcelle/gox@v1.0.0 go=None'],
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
                '::error file=broken/go.mod::broken/go.mod cannot be read by go, so its requirements '
                'are not checked: go: errors parsing broken/go.mod:%0Abroken/go.mod:5: '
                'syntax error (unterminated block started at broken/go.mod:3:1)'
            )
        ],
        [],
        {},
    ),
    (
        'a graph go cannot read fails naming the requirement',
        'cplieger',
        {
            'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.9.9\n',
            'b/go.mod': f'module github.com/cplieger/go/b\n\nrequire {STANDALONE} v3.9.9\n',
        },
        {},
        1,
        [
            f'::error file={d}/go.mod::{d}/go.mod requires {STANDALONE}@v3.9.9, whose module graph '
            'go cannot read, so nothing shows it never requires github.com/cplieger/go back: '
            f'go: {STANDALONE}@v3.9.9: unknown revision v3.9.9'
            for d in ('a', 'b')
        ],
        [f'{STANDALONE}@v3.9.9 go=None'],
        {},
    ),
    (
        'a graph go does not answer for in time fails naming the requirement',
        'cplieger',
        {'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n'},
        {f'{STANDALONE}@v3.0.0': STALL},
        1,
        [
            (
                f'::error file=a/go.mod::a/go.mod requires {STANDALONE}@v3.0.0, whose module graph '
                'go cannot read, so nothing shows it never requires github.com/cplieger/go back: '
                'go did not answer within 1 s'
            )
        ],
        [f'{STANDALONE}@v3.0.0 go=None'],
        {'GO_TIMEOUT': 1},
    ),
    (
        'graphs past the time budget fail unread, naming each requirement',
        'cplieger',
        {
            'a/go.mod': f'module github.com/cplieger/go/a\n\nrequire {STANDALONE} v3.0.0\n',
            'b/go.mod': 'module github.com/cplieger/go/b\n\nrequire github.com/cplieger/knell v1.0.0\n',
        },
        {f'{STANDALONE}@v3.0.0': STALL, 'github.com/cplieger/knell@v1.0.0': ''},
        1,
        [
            (
                f'::error file=a/go.mod::a/go.mod requires {STANDALONE}@v3.0.0, whose module graph '
                'go cannot read, so nothing shows it never requires github.com/cplieger/go back: '
                'go did not answer within 3 s'
            ),
            (
                '::error file=b/go.mod::b/go.mod requires github.com/cplieger/knell@v1.0.0, whose '
                'module graph go cannot read, so nothing shows it never requires '
                "github.com/cplieger/go back: the check's 5 s time budget ran out"
            ),
        ],
        [f'{STANDALONE}@v3.0.0 go=None'],
        {'GO_TIMEOUT': 3, 'BUDGET': 5},
    ),
    (
        'a required path go rejects fails naming it, so it cannot add directives to the scratch module',
        'cplieger',
        {
            'sneak/go.mod': (
                'module github.com/cplieger/go/sneak\n\n'
                f'require "{SNEAK.replace("\n", "\\n")}" v1.0.0\n'
            )
        },
        {},
        1,
        [
            (
                f'::error file=sneak/go.mod::sneak/go.mod requires {SNEAK_LINE}@v1.0.0, whose module '
                'graph go cannot read, so nothing shows it never requires github.com/cplieger/go back: '
                f'go: -require={SNEAK_LINE}@v1.0.0: invalid path: malformed import path '
                f'"{SNEAK.replace("\n", "\\n")}": invalid char \' \''
            )
        ],
        [],
        {},
    ),
    (
        "a go.mod in a directory whose name starts with '-' is read",
        'cplieger',
        {'-cache/go.mod': f'module github.com/cplieger/go/cache\n\nrequire {STANDALONE} v3.0.0\n'},
        {f'{STANDALONE}@v3.0.0': PATH_BACK},
        1,
        [back_line('-cache/go.mod', f'{STANDALONE}@v3.0.0 -> github.com/cplieger/go/jsonx@v1.2.0')],
        [f'{STANDALONE}@v3.0.0 go=None'],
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
        'a replacement directory whose go.mod go cannot read fails naming the requirement',
        'cplieger',
        {
            'a/go.mod': (
                'module github.com/cplieger/go/a\n\nrequire example.com/lib v1.0.0\n\n'
                'replace example.com/lib => ../empty\n'
            ),
            'empty/README': '',
        },
        {},
        1,
        [
            (
                '::error file=a/go.mod::a/go.mod requires example.com/lib@v1.0.0 => ../empty, whose '
                'module graph go cannot read, so nothing shows it never requires github.com/cplieger/go '
                'back: go: open <root>/empty/go.mod: no such file or directory'
            )
        ],
        [],
        {},
    ),
]

LEAF = 'github.com/cplieger/go/leaf'
CLEAN = 'github.com/cplieger/clean'
MIDDLE = 'github.com/cplieger/middle'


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
    # A fork keeps the module line of what it forks.
    'example.com/fork@v1.0.0': mod(CLEAN, f'{LEAF}@v1.0.0'),
    'example.com/lib@v1.0.0': mod('example.com/lib'),
    'github.com/cplieger/libfork@v1.0.0': mod('example.com/lib', f'{LEAF}@v1.0.0'),
}


def go_mod(name: str, *lines: str) -> str:
    return f'module github.com/cplieger/go/{name}\n\ngo 1.22\n\n' + ''.join(f'{x}\n' for x in lines)


def proxy_back(where: str, required: str, path: str) -> str:
    return (
        f'::error file={where}::{where} requires {required}, whose module graph '
        f'requires github.com/cplieger/go back: {path}'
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
                f'{STANDALONE}@v3.0.0',
                f'{STANDALONE}@v3.0.0 -> {MIDDLE}@v1.0.0 -> {LEAF}@v1.0.0',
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
                f'{CLEAN}@v1.0.0 => {CLEAN}@v1.1.0',
                f'{CLEAN}@v1.0.0 -> {LEAF}@v1.0.0',
            )
        ],
    ),
    (
        'a replace with a fork is checked, outside the owner or not',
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
                'a/go.mod',
                f'{CLEAN}@v1.0.0 => example.com/fork@v1.0.0',
                f'{CLEAN}@v1.0.0 -> {LEAF}@v1.0.0',
            ),
            proxy_back(
                'b/go.mod',
                'example.com/lib@v1.0.0 => github.com/cplieger/libfork@v1.0.0',
                f'example.com/lib@v1.0.0 -> {LEAF}@v1.0.0',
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
                f'{CLEAN}@v1.2.0',
                f'{CLEAN}@v1.2.0 -> {MIDDLE}@v0.9.0 -> {LEAF}@v1.0.0',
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
                f'{CLEAN}@v1.0.0 => {CLEAN}@v1.1.0',
                f'{CLEAN}@v1.0.0 -> {LEAF}@v1.0.0',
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
                f'{STANDALONE}@v3.0.0 => ../third_party/forgeapi',
                f'{STANDALONE}@v3.0.0 -> {LEAF}@v1.0.0',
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
                'example.com/lib@v1.0.0 => ../staged/clean',
                f'example.com/lib@v1.0.0 -> {LEAF}@v1.0.0',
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
                '::error file=a/go.mod::a/go.mod replaces example.com/lib@v1.0.0 with ../../lib, '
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
        "a requirement under the repository's prefix replaced by another module is checked as that module",
        {'a/go.mod': go_mod('a', f'require {LEAF} v1.0.0', f'replace {LEAF} => {CLEAN} v1.1.0')},
        1,
        [
            proxy_back(
                'a/go.mod', f'{LEAF}@v1.0.0 => {CLEAN}@v1.1.0', f'{LEAF}@v1.0.0 -> {LEAF}@v1.0.0'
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
