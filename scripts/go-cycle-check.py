#!/usr/bin/env python3
"""Refuse a first-party module requirement whose module graph requires this repository back.

Every go.mod under ROOT (default .) is read with `go mod edit -json`, and each
requirement is resolved through its replace directives before it is judged. A
replaced requirement is checked when the module it builds, the replacement's path
or the replacement directory's module line, is outside the repository's prefix
github.com/<GITHUB_REPOSITORY>, whatever path it replaces. A requirement with no
replace is checked when it is a module under github.com/<owner>/ (the owner
GITHUB_REPOSITORY_OWNER names) outside that prefix. A checked requirement gets a
scratch module requiring its pinned version under that go.mod's replace
directives, and that module's `go mod graph`, run with GOWORK=off, must reach no
module under the prefix past the requirement itself. The scratch go.mod has no go
line, so go loads it with go 1.16 semantics and the graph is unpruned. A
replacement directory outside the checkout is not read and fails. A path back
through a third-party module is out of scope: tidy lists a module whose packages
build as // indirect, and indirect requirements are checked. A go.mod go cannot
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
# Inside the go-cycle job's timeout-minutes, so the runner never cancels the job before every
# requirement is named.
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


def read_go_mod(path: Path) -> tuple[list[tuple[str, str, tuple[str, str] | str]], tuple[str, ...]]:
    """PATH's requirements as go parses them, and its replace directives as `go mod edit` arguments.

    Each requirement is (module, version, target): target is the module@version or the directory, as
    written, a replace directive puts in its place, or (module, version) when none does.
    """
    parsed = json.loads(go('mod', 'edit', '-json', '--', str(path)))
    targets: dict[tuple[str, str | None], tuple[str, str] | str] = {}
    replaces = []
    for replace in parsed.get('Replace') or ():
        old, new = replace['Old'], replace['New']
        if new.get('Version'):
            targets[old['Path'], old.get('Version')] = (new['Path'], new['Version'])
            spelled = f'{new["Path"]}@{new["Version"]}'
        else:
            targets[old['Path'], old.get('Version')] = new['Path']
            # The scratch module sits elsewhere, so a relative directory must not stay relative.
            spelled = str(Path(path.parent, new['Path']).resolve())
        at = f'@{old["Version"]}' if old.get('Version') else ''
        replaces.append((bool(at), f'-replace={old["Path"]}{at}={spelled}'))
    # `go help mod edit`: a -replace without @v drops the replaces for specific versions before it.
    replaces.sort(key=lambda replace: replace[0])
    requires = []
    for require in parsed.get('Require') or ():
        module, version = require['Path'], require['Version']
        # go prefers the directive naming the required version over one naming every version.
        target = targets.get((module, version), targets.get((module, None), (module, version)))
        requires.append((module, version, target))
    return requires, tuple(spelled for _, spelled in replaces)


def directory_module(directory: Path) -> str:
    """The module line of DIRECTORY's go.mod, '' when it has none; a GoError when go cannot read it."""
    parsed = json.loads(go('mod', 'edit', '-json', '--', str(directory / 'go.mod')))
    return (parsed.get('Module') or {}).get('Path', '')


def go_mods(root: Path) -> list[Path]:
    found = []
    for directory, subdirs, files in os.walk(root):
        # The go tool ignores testdata, so a go.mod there is a fixture, not a module.
        subdirs[:] = sorted(d for d in subdirs if d not in {'testdata', '.git'})
        if 'go.mod' in files:
            found.append(Path(directory, 'go.mod'))
    return found


def module_graph(module: str, version: str, replaces: tuple[str, ...]) -> str:
    with tempfile.TemporaryDirectory() as scratch:
        Path(scratch, 'go.mod').write_text(f'module {SCRATCH}\n')
        # go validates the paths and versions here; written into go.mod as text, a path
        # holding a newline would add directives.
        go('mod', 'edit', f'-require={module}@{version}', *replaces, cwd=scratch)
        return go('mod', 'graph', cwd=scratch)


def read_graph(
    module: str, version: str, replaces: tuple[str, ...], deadline: float
) -> str | GoError:
    """module_graph's answer or its GoError; OutOfTimeError, go not asked, once GO_TIMEOUT no longer fits before DEADLINE."""
    if time.monotonic() + GO_TIMEOUT > deadline:
        return OutOfTimeError()
    try:
        return module_graph(module, version, replaces)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        return err


def paths_back(graph: str, prefix: str) -> list[list[str]]:
    """The shortest path from the requirement to each first node under PREFIX on a branch, scratch left out.

    The requirement counts only when the graph reaches it again: go names it by the path it replaces,
    which can be under PREFIX.
    """
    edges: dict[str, list[str]] = {}
    for line in graph.splitlines():
        ends = line.split()
        if len(ends) == 2:
            edges.setdefault(ends[0], []).append(ends[1])
    requirements = edges.get(SCRATCH, [])
    parent: dict[str, str] = {}
    queue = deque(requirements)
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
            path = [target, node]
            while path[-1] not in requirements:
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
    checkout = root.resolve()

    def elsewhere(module: str) -> bool:
        return module.startswith(f'github.com/{first_party}/') and not under(module, prefix)

    graphs: dict[tuple[str, str, tuple[str, ...]], str | GoError] = {}
    checked = 0
    failures = 0
    for path in go_mods(root):
        where = path.relative_to(root).as_posix()
        try:
            requires, replaces = read_go_mod(path)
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
        for module, version, target in requires:
            required = f'{module}@{version}'
            graph: str | GoError | None = None
            if isinstance(target, str):
                directory = Path(path.parent, target).resolve()
                if not directory.is_relative_to(checkout):
                    failures += 1
                    print(
                        wc.command(
                            'error',
                            f'{where} replaces {required} with {target}, a directory outside the '
                            f'checkout, so nothing shows its module graph never requires {prefix} back',
                            file=where,
                        )
                    )
                    continue
                required += f' => {target}'
                try:
                    built = directory_module(directory)
                except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
                    built, graph = '', err
                if under(built, prefix):
                    continue
            elif target != (module, version):
                if under(target[0], prefix):
                    continue
                required += f' => {target[0]}@{target[1]}'
            elif not elsewhere(module):
                continue
            checked += 1
            if graph is None:
                key = (module, version, replaces)
                if key not in graphs:
                    graphs[key] = read_graph(*key, deadline)
                graph = graphs[key]
            if not isinstance(graph, str):
                failures += 1
                print(
                    wc.command(
                        'error',
                        f'{where} requires {required}, whose module graph go cannot '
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
                        f'{where} requires {required}, whose module graph requires '
                        f'{prefix} back: {" -> ".join(back)}',
                        file=where,
                    )
                )
    wc.say(
        t'{checked} requirement(s) building a module outside {prefix} checked, {failures} failure(s)'
    )
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(wc.run_main(lambda: main(sys.argv[1:])))
