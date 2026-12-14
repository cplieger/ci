#!/usr/bin/env python3
"""Refuse a go.mod whose module graph reaches another first-party repository that requires this one back.

Reads every go.mod under ROOT (default .), testdata excepted, through `go mod graph` in its own
directory, unpruned, with its replaces and every exclude but those of this repository's own
modules applied. Fails when a path from the main module reaches a module under
github.com/<GITHUB_REPOSITORY_OWNER>/ outside github.com/<GITHUB_REPOSITORY>, then a module of
this repository; when a replacement directory lies outside the checkout; and when go cannot
read a go.mod or a graph, or BUDGET runs out before it is read.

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
lazy from collections.abc import Callable

import owner
import workflow_commands as wc

GO_TIMEOUT = 120
# 8 minutes of the go-cycle job's 12, the other 4 left for its checkouts and setup, so the runner
# never cancels the job before every go.mod is named. No go call starts unless GO_TIMEOUT fits.
BUDGET = 480


class OutOfTimeError(Exception):
    """A graph not read because it might outlast BUDGET."""


GoError = subprocess.CalledProcessError | subprocess.TimeoutExpired | OutOfTimeError
GO_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired, OutOfTimeError)


def under(module: str, prefix: str) -> bool:
    return module == prefix or module.startswith(prefix + '/')


def go(*args: str, cwd: Path, deadline: float, flags: str = '') -> str:
    """`go ARGS`'s output, run with GOWORK=off and -mod=mod; a GoError when go fails or outlasts
    GO_TIMEOUT, or, go not asked, when GO_TIMEOUT no longer fits before DEADLINE."""
    if time.monotonic() + GO_TIMEOUT > deadline:
        raise OutOfTimeError
    return subprocess.run(
        ['go', *args],
        cwd=cwd,
        env={
            **os.environ,
            'GOWORK': 'off',
            'GOFLAGS': f'{os.environ.get("GOFLAGS", "")} -mod=mod {flags}',
        },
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


def go_mods(root: Path) -> list[Path]:
    found = []
    for directory, subdirs, files in os.walk(root):
        # The go tool ignores testdata, so a go.mod there is a fixture, not a module.
        subdirs[:] = sorted(d for d in subdirs if d not in {'testdata', '.git'})
        if 'go.mod' in files:
            found.append(Path(directory, 'go.mod'))
    return found


def module_line(directory: Path, go_mod: str, deadline: float) -> str:
    """The module path of GO_MOD, relative to DIRECTORY; '' when it has none."""
    parsed = json.loads(go('mod', 'edit', '-json', '--', go_mod, cwd=directory, deadline=deadline))
    return (parsed.get('Module') or {}).get('Path', '')


def module_graph(directory: Path, drops: list[str], deadline: float) -> str:
    """`go mod graph` of DIRECTORY's go.mod, unpruned, without the excludes DROPS names."""
    with tempfile.TemporaryDirectory() as scratch:
        copy = Path(scratch, 'go.mod')
        # `go mod graph -go=1.16` would report the graph as go 1.16, before graph pruning, loads
        # it (`go help mod graph`), but go refuses it for a go line of 1.21 or later
        # (LoadModGraph in cmd/go/internal/modload/buildlist.go). A copy with the go line
        # lowered, read through -modfile, loads that graph; go resolves the replace directories
        # against DIRECTORY and writes go.sum beside the copy. go drops a requirement on an
        # excluded version, so an exclude of this repository's own module would hide a path
        # back that the next consumer without it still builds.
        copy.write_text(
            go(
                'mod',
                'edit',
                '-go=1.16',
                '-toolchain=none',
                *(f'-dropexclude={drop}' for drop in drops),
                '-print',
                'go.mod',
                cwd=directory,
                deadline=deadline,
            )
        )
        return go('mod', 'graph', cwd=directory, deadline=deadline, flags=f"'-modfile={copy}'")


def read_graph(directory: Path, drops: list[str], deadline: float) -> str | GoError:
    """module_graph's answer or its GoError; OutOfTimeError, go not asked, once its two go calls'
    GO_TIMEOUTs no longer fit before DEADLINE."""
    if time.monotonic() + 2 * GO_TIMEOUT > deadline:
        return OutOfTimeError()
    try:
        return module_graph(directory, drops, deadline)
    except GO_ERRORS as err:
        return err


def paths_back(
    graph: str, builds: dict[str, str], elsewhere: Callable[[str], bool], prefix: str
) -> list[list[str]]:
    """The shortest path from the main module to each node under PREFIX that follows an ELSEWHERE node.

    BUILDS maps each node but the main module to the module it builds. A node is under PREFIX by
    its own path or by that module: a module elsewhere requiring this repository's path requires
    it back whatever the main module replaces that path with.
    """
    edges: dict[str, list[str]] = {}
    for line in graph.splitlines():
        ends = line.split()
        if len(ends) == 2:
            edges.setdefault(ends[0], []).append(ends[1])
    if not edges:
        return []
    start = (next(iter(edges)), False)
    parent: dict[tuple[str, bool], tuple[str, bool] | None] = {start: None}
    queue = deque([start])
    found: dict[str, list[str]] = {}
    while queue:
        state = queue.popleft()
        node, left = state
        for target in edges.get(node, ()):
            built = builds[target]
            # Checked before the visited test: go names a replaced node by the path it replaces,
            # so a replacement requiring that path back is an edge to the node itself.
            if left and (under(target.partition('@')[0], prefix) or under(built, prefix)):
                if target not in found:
                    path = [target]
                    at: tuple[str, bool] | None = state
                    while at is not None:
                        path.append(at[0])
                        at = parent[at]
                    found[target] = path[::-1]
                continue
            reached = (target, left or elsewhere(built))
            if reached not in parent:
                parent[reached] = state
                queue.append(reached)
    return list(found.values())


def check(path: Path, checkout: Path, first_party: str, prefix: str, deadline: float) -> list[str]:
    """What fails PATH's go.mod: each path back, and each go.mod or graph go cannot read."""

    def elsewhere(module: str) -> bool:
        return module.startswith(f'github.com/{first_party}/') and not under(module, prefix)

    try:
        parsed = json.loads(
            go('mod', 'edit', '-json', 'go.mod', cwd=path.parent, deadline=deadline)
        )
    except GO_ERRORS as err:
        return [f'cannot be read by go, so its module graph is not checked: {go_message(err)}']
    replaces: dict[tuple[str, str], dict[str, str]] = {}
    errors = []
    for replace in parsed.get('Replace') or ():
        old, new = replace['Old'], replace['New']
        replaces[old['Path'], old.get('Version', '')] = new
        directory = Path(path.parent, new['Path']).resolve()
        if not new.get('Version') and not directory.is_relative_to(checkout):
            at = f'@{old["Version"]}' if old.get('Version') else ''
            errors.append(
                f'replaces {old["Path"]}{at} with {new["Path"]}, a directory outside the '
                f'checkout, so nothing shows its module graph never requires {prefix} back'
            )
    if errors:
        return errors
    drops = [
        f'{exclude["Path"]}@{exclude["Version"]}'
        for exclude in parsed.get('Exclude') or ()
        if under(exclude['Path'], prefix)
    ]
    graph = read_graph(path.parent, drops, deadline)
    if not isinstance(graph, str):
        return [
            (
                f'has a module graph go cannot read, so nothing shows it never requires {prefix} '
                f'back: {go_message(graph)}'
            )
        ]
    builds: dict[str, str] = {}
    shown: dict[str, str] = {}
    for node in sorted({line.split()[1] for line in graph.splitlines() if len(line.split()) == 2}):
        module, _, version = node.partition('@')
        builds[node] = module
        # go's lookup (replacement in cmd/go/internal/modload/modfile.go). `go list -m -json all`
        # lists only each module's selected version, and `go list -m <path>@<version>` reports
        # no Replace, so neither labels the graph's other versions.
        new = replaces.get((module, version)) or replaces.get((module, ''))
        if new is None:
            continue
        if new.get('Version'):
            builds[node] = new['Path']
            shown[node] = f'{node} (replaced by {new["Path"]}@{new["Version"]})'
            continue
        shown[node] = f'{node} (replaced by {new["Path"]})'
        try:
            builds[node] = module_line(path.parent, str(Path(new['Path'], 'go.mod')), deadline)
        except GO_ERRORS as err:
            errors.append(
                f'replaces {node} with {new["Path"]}, whose go.mod go cannot read, so nothing '
                f'shows its module graph never requires {prefix} back: {go_message(err)}'
            )
    if errors:
        return errors
    for back in paths_back(graph, builds, elsewhere, prefix):
        through = next(builds[node] for node in back[1:] if elsewhere(builds[node]))
        errors.append(
            f'has a module graph that requires {prefix} back through {through}: '
            f'{" -> ".join(shown.get(node, node) for node in back)}'
        )
    return errors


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
    go_mod_paths = go_mods(root)
    failures = 0
    for path in go_mod_paths:
        where = path.relative_to(root).as_posix()
        for error in check(path, root.resolve(), first_party, prefix, deadline):
            failures += 1
            print(wc.command('error', f'{where} {error}', file=where))
    wc.say(t'{len(go_mod_paths)} go.mod module graph(s) checked, {failures} failure(s)')
    return 1 if failures else 0


if __name__ == '__main__':
    sys.exit(wc.run_main(lambda: main(sys.argv[1:])))
