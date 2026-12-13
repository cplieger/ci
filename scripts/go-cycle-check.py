#!/usr/bin/env python3
"""Refuse a first-party module requirement whose module graph requires this repository back.

Every go.mod under ROOT (default .) is read with `go mod edit -json`. Each
requirement of a module under github.com/<owner>/, the owner
GITHUB_REPOSITORY_OWNER names, outside the repository's own prefix
github.com/<GITHUB_REPOSITORY> gets a scratch module requiring its pinned
version, and that module's `go mod graph`, run with GOWORK=off, must hold no
module under the prefix. The scratch go.mod has no go line, so go loads it with
go 1.16 semantics and the graph is the unpruned closure of the requirement's own
requirements. Requirements of other owners are not checked. A go.mod go cannot
parse, and a graph go cannot read (a network failure, a version the proxy cannot
serve, no answer within GO_TIMEOUT), fail the check with go's message, and so
does each graph not yet read once less than GO_TIMEOUT of BUDGET remains.

Exit 0 passes, 1 lists each path back and each unreadable go.mod or graph.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from collections import deque
from pathlib import Path

import owner
import workflow_commands as wc

SCRATCH = 'go-cycle-check.invalid/scratch'
GO_TIMEOUT = 120
# Inside the go-cycle job's timeout-minutes (10), so the runner never cancels the job before
# every requirement is named.
BUDGET = 480


class OutOfTimeError(Exception):
    """A graph not read because it might outlast BUDGET."""


GoError = subprocess.CalledProcessError | subprocess.TimeoutExpired | OutOfTimeError


def under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + '/')


def go(*args: str, cwd: str | None = None) -> str:
    """`go ARGS`'s output, run with GOWORK=off; a GoError when go fails or outlasts GO_TIMEOUT."""
    return subprocess.run(
        ['go', *args],
        cwd=cwd,
        env={**os.environ, 'GOWORK': 'off'},
        capture_output=True,
        text=True,
        check=True,
        timeout=GO_TIMEOUT,
    ).stdout


def go_message(err: GoError) -> str:
    if isinstance(err, OutOfTimeError):
        return f"the check's {BUDGET} s time budget ran out"
    if isinstance(err, subprocess.TimeoutExpired):
        return f'go did not answer within {GO_TIMEOUT} s'
    return err.stderr.strip() or f'go exited {err.returncode}'


def requirements(path: Path) -> list[tuple[str, str]]:
    """PATH's (module, version) requirements as go parses them."""
    return [
        (r['Path'], r['Version'])
        for r in json.loads(go('mod', 'edit', '-json', '--', str(path))).get('Require') or ()
    ]


def go_mods(root: Path) -> list[Path]:
    found = []
    for directory, subdirs, files in os.walk(root):
        # The go tool ignores testdata, so a go.mod there is a fixture, not a module.
        subdirs[:] = sorted(d for d in subdirs if d not in {'testdata', '.git'})
        if 'go.mod' in files:
            found.append(Path(directory, 'go.mod'))
    return found


def module_graph(module: str, version: str) -> str:
    with tempfile.TemporaryDirectory() as scratch:
        Path(scratch, 'go.mod').write_text(f'module {SCRATCH}\n')
        # go validates the path and version here; written into go.mod as text, a path
        # holding a newline would add directives.
        go('mod', 'edit', f'-require={module}@{version}', cwd=scratch)
        return go('mod', 'graph', cwd=scratch)


def read_graph(module: str, version: str, deadline: float) -> str | GoError:
    """module_graph's answer or its GoError; OutOfTimeError, go not asked, once GO_TIMEOUT no longer fits before DEADLINE."""
    if time.monotonic() + GO_TIMEOUT > deadline:
        return OutOfTimeError()
    try:
        return module_graph(module, version)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        return err


def paths_back(graph: str, prefix: str) -> list[list[str]]:
    """The shortest path from the scratch module to each first node under PREFIX on a branch, scratch left out."""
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
            if target in parent:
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
    deadline = time.monotonic() + BUDGET
    root = Path(argv[0] if argv else '.')
    try:
        first_party = owner.context_owner()
        repository = owner.check_repository(
            os.environ.get('GITHUB_REPOSITORY', ''), 'GITHUB_REPOSITORY', first_party
        )
    except owner.OwnerError as err:
        raise SystemExit(f'go-cycle-check.py: {err}') from None
    prefix = f'github.com/{repository}'
    graphs: dict[tuple[str, str], str | GoError] = {}
    checked = 0
    failures = 0
    for path in go_mods(root):
        where = path.relative_to(root).as_posix()
        try:
            requires = requirements(path)
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
            failures += 1
            print(
                wc.command(
                    'error',
                    f'{where} cannot be read by go, so its requirements are not checked: '
                    f'{go_message(err)}',
                    file=where,
                )
            )
            continue
        for module, version in requires:
            if not module.startswith(f'github.com/{first_party}/') or under(module, prefix):
                continue
            checked += 1
            key = (module, version)
            if key not in graphs:
                graphs[key] = read_graph(*key, deadline)
            graph = graphs[key]
            if not isinstance(graph, str):
                failures += 1
                print(
                    wc.command(
                        'error',
                        f'{where} requires {module}@{version}, whose module graph go cannot '
                        f'read, so nothing shows it never requires {prefix} back: '
                        f'{go_message(graph)}',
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
