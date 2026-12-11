#!/usr/bin/env python3
"""The go.work each Go module of a repository needs on a pull request that changes a module it requires.

Reads one `<dir> TAB <required dir>` edge per line on stdin, with MOD_DIRS and
CHANGED_MODS as newline-separated module directories in the environment. Prints a JSON
object mapping each unchanged module directory that reaches a changed module over those
edges, directly or through another module, to its workspace: the space-separated
directories to pass to `go work init`, its own first. A changed module, or one reaching no
changed one, is left out, so its leg builds against the versions its go.mod names, as the
push of the same change does.
"""

from __future__ import annotations

import json
import os
import sys


def dirs(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip()]


def reachable(edges: dict[str, set[str]], start: str) -> set[str]:
    """Every module reachable from start over the edges, start itself excluded."""
    seen: set[str] = set()
    queue = list(edges.get(start, ()))
    while queue:
        node = queue.pop()
        if node in seen:
            continue
        seen.add(node)
        queue.extend(edges.get(node, ()))
    return seen - {start}


def main() -> None:
    changed = set(dirs(os.environ.get('CHANGED_MODS', '')))
    edges: dict[str, set[str]] = {}
    for line in dirs(sys.stdin.read()):
        consumer, _, required = line.partition('\t')
        if consumer.strip() and required.strip():
            edges.setdefault(consumer.strip(), set()).add(required.strip())
    workspaces = {}
    for d in dirs(os.environ.get('MOD_DIRS', '')):
        if d in changed:
            continue
        heads = sorted(reachable(edges, d) & changed)
        if heads:
            workspaces[d] = ' '.join([d, *heads])
    print(json.dumps(workspaces, sort_keys=True, separators=(',', ':')))


if __name__ == '__main__':
    main()
