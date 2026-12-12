#!/usr/bin/env python3
"""Which of a set of in-repo Go modules each module of a repository reaches.

Reads one `<dir> TAB <required dir>` edge per line on stdin, with MOD_DIRS and
TARGET_MODS as newline-separated module directories in the environment. Prints a JSON
object mapping each module directory that reaches a target module over those edges,
directly or through another module, to the sorted list of the targets it reaches, itself
excluded. A module reaching no target is left out.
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
    targets = set(dirs(os.environ.get('TARGET_MODS', '')))
    edges: dict[str, set[str]] = {}
    for line in dirs(sys.stdin.read()):
        consumer, _, required = line.partition('\t')
        if consumer.strip() and required.strip():
            edges.setdefault(consumer.strip(), set()).add(required.strip())
    reach = {}
    for d in dirs(os.environ.get('MOD_DIRS', '')):
        hits = sorted(reachable(edges, d) & targets)
        if hits:
            reach[d] = hits
    print(json.dumps(reach, sort_keys=True, separators=(',', ':')))


if __name__ == '__main__':
    main()
