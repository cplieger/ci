#!/usr/bin/env python3
"""Refuse a first-party module requirement whose module graph requires this repository back.

Every go.mod under ROOT (default .) is read. Each requirement of a module under
github.com/<owner>/, the owner GITHUB_REPOSITORY_OWNER names, outside the
repository's own prefix github.com/<GITHUB_REPOSITORY> gets a scratch module
requiring its pinned version, and that module's `go mod graph`, run with
GOWORK=off, must hold no module under the prefix. Requirements of other owners
are not checked. A graph go cannot read (a network failure, a version the proxy
cannot serve) fails the check, naming the requirement and go's message.

Exit 0 passes, 1 lists each path back and each unreadable graph.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections import deque
from pathlib import Path

import owner
import workflow_commands as wc

# The go tool builds no module from these trees: it ignores testdata, and the
# others hold vendored copies.
SKIPPED_DIRS = frozenset({'testdata', 'vendor', 'node_modules'})
SCRATCH = 'go-cycle-check.invalid/scratch'


def under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + '/')


def read_go_mod(path: Path) -> tuple[str | None, list[tuple[str, str]]]:
    """PATH's go version, None without a go line, and its (module, version) requirements."""
    go_version = None
    requires = []
    block = None
    for line in path.read_text().splitlines():
        words = [w.strip('"') for w in line.split('//', 1)[0].split()]
        if block is not None:
            if words == [')']:
                block = None
            elif block == 'require' and len(words) >= 2:
                requires.append((words[0], words[1]))
        elif len(words) == 2 and words[1] == '(':
            block = words[0]
        elif len(words) == 2 and words[0] == 'go':
            go_version = words[1]
        elif len(words) >= 3 and words[0] == 'require':
            requires.append((words[1], words[2]))
    return go_version, requires


def go_mods(root: Path) -> list[Path]:
    found = []
    for directory, subdirs, files in os.walk(root):
        subdirs[:] = sorted(d for d in subdirs if d not in SKIPPED_DIRS and d != '.git')
        if 'go.mod' in files:
            found.append(Path(directory, 'go.mod'))
    return found


def module_graph(module: str, version: str, go_version: str | None) -> str:
    """`go mod graph` of a scratch module requiring MODULE@VERSION at GO_VERSION;
    CalledProcessError when go fails."""
    go_line = f'go {go_version}\n\n' if go_version else ''
    with tempfile.TemporaryDirectory() as scratch:
        Path(scratch, 'go.mod').write_text(
            f'module {SCRATCH}\n\n{go_line}require {module} {version}\n'
        )
        return subprocess.run(
            ['go', 'mod', 'graph'],
            cwd=scratch,
            env={**os.environ, 'GOWORK': 'off'},
            capture_output=True,
            text=True,
            check=True,
        ).stdout


def paths_back(graph: str, prefix: str) -> list[list[str]]:
    """The shortest path from the scratch module to each node under PREFIX, scratch left out."""
    edges: dict[str, list[str]] = {}
    for line in graph.splitlines():
        ends = line.split()
        if len(ends) == 2:
            edges.setdefault(ends[0], []).append(ends[1])
    parent: dict[str, str] = {}
    queue = deque([SCRATCH])
    found = []
    while queue:
        node = queue.popleft()
        for target in edges.get(node, ()):
            if target in parent or target == SCRATCH:
                continue
            parent[target] = node
            if not under(target.partition('@')[0], prefix):
                queue.append(target)
                continue
            path = [target]
            while parent[path[-1]] != SCRATCH:
                path.append(parent[path[-1]])
            found.append(path[::-1])
    return found


def main(argv: list[str]) -> int:
    root = Path(argv[0] if argv else '.')
    try:
        first_party = owner.context_owner()
        repository = owner.check_repository(
            os.environ.get('GITHUB_REPOSITORY', ''), 'GITHUB_REPOSITORY', first_party
        )
    except owner.OwnerError as err:
        raise SystemExit(f'go-cycle-check.py: {err}') from None
    prefix = f'github.com/{repository}'
    graphs: dict[tuple[str, str, str | None], str | subprocess.CalledProcessError] = {}
    checked = 0
    failures = 0
    for path in go_mods(root):
        where = path.relative_to(root).as_posix()
        go_version, requires = read_go_mod(path)
        for module, version in requires:
            if not module.startswith(f'github.com/{first_party}/') or under(module, prefix):
                continue
            checked += 1
            key = (module, version, go_version)
            if key not in graphs:
                try:
                    graphs[key] = module_graph(*key)
                except subprocess.CalledProcessError as err:
                    graphs[key] = err
            graph = graphs[key]
            if isinstance(graph, subprocess.CalledProcessError):
                failures += 1
                print(
                    wc.command(
                        'error',
                        f'{where} requires {module}@{version}, whose module graph go cannot '
                        f'read, so nothing shows it never requires {prefix} back: '
                        f'{graph.stderr.strip() or f"go exited {graph.returncode}"}',
                        file=where,
                    )
                )
                continue
            for back in paths_back(graph, prefix):
                failures += 1
                print(
                    wc.command(
                        'error',
                        f'{where} requires {module}@{version}, whose module graph requires '
                        f'{prefix} back: {" -> ".join(back)}',
                        file=where,
                    )
                )
    wc.say(t'{checked} first-party requirement(s) outside {prefix} checked, {failures} failure(s)')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(wc.run_main(lambda: main(sys.argv[1:])))
