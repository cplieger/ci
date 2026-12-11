"""CodeQL skips a pull request that changes only dependency files.

The synced codeql.yml and this repository's self-codeql.yml carry the same
paths-ignore list on their pull_request trigger, and neither filters a push or
a dispatch, so the merged change is always analyzed.
"""

from __future__ import annotations

import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FILES = (
    ROOT / '.github' / 'workflow-templates' / 'codeql.yml',
    ROOT / '.github' / 'workflows' / 'self-codeql.yml',
)
DEPENDENCY_FILES = [
    'go.mod',
    'go.sum',
    '**/go.mod',
    '**/go.sum',
    'package.json',
    'package-lock.json',
    '**/package.json',
    '**/package-lock.json',
    'jsr.json',
    '**/jsr.json',
    'Dockerfile',
    '**/Dockerfile',
]
FILTERS = ('paths', 'paths-ignore')


def triggers(path: Path) -> dict:
    # PyYAML reads the bare `on` key as True.
    return yaml.safe_load(path.read_text())[True]


class CodeqlTriggersTest(unittest.TestCase):
    def test_pull_request_ignores_exactly_the_dependency_files(self) -> None:
        for path in FILES:
            with self.subTest(workflow=path.name):
                pr = triggers(path)['pull_request']
                self.assertEqual(pr.get('paths-ignore'), DEPENDENCY_FILES)
                self.assertNotIn('paths', pr)

    def test_push_and_dispatch_carry_no_path_filter(self) -> None:
        for path in FILES:
            on = triggers(path)
            for event in ('push', 'workflow_dispatch'):
                with self.subTest(workflow=path.name, event=event):
                    self.assertIn(event, on)
                    spec = on[event] or {}
                    for key in FILTERS:
                        self.assertNotIn(key, spec)


if __name__ == '__main__':
    unittest.main()
