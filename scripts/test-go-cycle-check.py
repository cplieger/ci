#!/usr/bin/env python3
"""Pin scripts/go-cycle-check.py's verdicts against a stubbed go command.

Each case writes go.mod files into a scratch checkout, puts a fake `go` on PATH
that answers `go mod graph` from the case's graphs, runs the check as CI does
and compares its exit code, its error lines and the scratch modules go was
asked about. The fake refuses a call without GOWORK=off.

Run: python3 scripts/test-go-cycle-check.py     (exit 0 = pass)
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECK = HERE / 'go-cycle-check.py'
SCRATCH = 'go-cycle-check.invalid/scratch'
FAKE_GO = """#!/usr/bin/env python3
import json, os, pathlib, re, sys
text = pathlib.Path('go.mod').read_text()
if sys.argv[1:] != ['mod', 'graph'] or os.environ.get('GOWORK') != 'off':
    sys.exit(f'unexpected call {sys.argv[1:]} with GOWORK={os.environ.get("GOWORK")}')
go_line = re.search(r'^go (\\S+)$', text, re.M)
module, version = re.search(r'^require (\\S+) (\\S+)$', text, re.M).groups()
with open(os.environ['FAKE_GO_LOG'], 'a') as log:
    log.write(f'{module}@{version} go={go_line and go_line[1]}\\n')
graph = json.loads(pathlib.Path(os.environ['FAKE_GO_GRAPHS']).read_text()).get(f'{module}@{version}')
if graph is None:
    sys.exit(f'go: {module}@{version}: unknown revision {version}')
print(graph)
"""

STANDALONE = 'github.com/cplieger/forgeapi/v3'


def edges(*pairs: tuple[str, str]) -> str:
    return '\n'.join(f'{a} {b}' for a, b in pairs)


# (name, owner, {go.mod path: text}, {module@version: graph}, exit code, error lines, go calls)
CASES = [
    (
        'a graph with no path back passes',
        'cplieger',
        {
            'jsonx/go.mod': f'module github.com/cplieger/go/jsonx\n\ngo 1.27.5\n\nrequire {STANDALONE} v3.0.0\n'
        },
        {
            f'{STANDALONE}@v3.0.0': edges(
                (SCRATCH, f'{STANDALONE}@v3.0.0'),
                (SCRATCH, 'go@1.27.5'),
                (f'{STANDALONE}@v3.0.0', 'golang.org/x/text@v0.45.0'),
                (f'{STANDALONE}@v3.0.0', 'github.com/cplieger/gox@v1.0.0'),
            )
        },
        0,
        [],
        [f'{STANDALONE}@v3.0.0 go=1.27.5'],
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
            (
                f'::error file=sse/go.mod::sse/go.mod requires {STANDALONE}@v3.0.0, whose module '
                'graph requires github.com/cplieger/go back: '
                f'{STANDALONE}@v3.0.0 -> github.com/cplieger/go/masked@v1.1.0'
            ),
            (
                f'::error file=sse/go.mod::sse/go.mod requires {STANDALONE}@v3.0.0, whose module '
                'graph requires github.com/cplieger/go back: '
                f'{STANDALONE}@v3.0.0 -> github.com/cplieger/httpkit@v1.0.0 -> '
                'github.com/cplieger/go/jsonx@v1.2.0'
            ),
        ],
        [f'{STANDALONE}@v3.0.0 go=None'],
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
    ),
]


def run(
    owner: str, files: dict[str, str], graphs: dict[str, str]
) -> tuple[int, list[str], list[str]]:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp, 'checkout')
        for name, text in files.items():
            Path(root, name).parent.mkdir(parents=True, exist_ok=True)
            Path(root, name).write_text(text)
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
            'FAKE_GO_GRAPHS': str(Path(tmp, 'graphs.json')),
            'FAKE_GO_LOG': str(log),
        }
        proc = subprocess.run(
            [sys.executable, str(CHECK), str(root)], env=env, capture_output=True, text=True
        )
        errors = [line for line in proc.stdout.splitlines() if line.startswith('::')]
        if proc.stderr:
            errors.append(f'stderr: {proc.stderr.strip()}')
        return proc.returncode, errors, log.read_text().splitlines()


def main() -> int:
    failed = 0
    for name, owner, files, graphs, want_code, want_errors, want_calls in CASES:
        code, errors, calls = run(owner, files, graphs)
        if (code, errors, calls) != (want_code, want_errors, want_calls):
            failed += 1
            print(f'FAIL {name}')
            print(f'  exit {code}, want {want_code}')
            print(
                f'  errors {json.dumps(errors, indent=2)}\n  want {json.dumps(want_errors, indent=2)}'
            )
            print(f'  go calls {calls}, want {want_calls}')
        else:
            print(f'ok   {name}')
    print(f'{len(CASES) - failed}/{len(CASES)} cases passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
