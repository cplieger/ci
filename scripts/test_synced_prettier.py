"""Every synced file Prettier reads passes `prettier --check` with the synced config.

A TypeScript consumer runs `npx prettier --check .` over its whole tree, synced
files included, with the `.prettierrc.json` the sync writes. A synced file that
Prettier would reformat turns every such consumer's CI red on the sync's own
pull request, which no consumer may fix, so it is refused here instead.

The Prettier run needs PRETTIER_VERSION, which self-tests.yaml's synced-prettier job
sets (node, npx and the npm registry too); without it only the static cases run.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import owner_fixture
import yaml

owner_fixture.set_context()

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location(
    'classify_repos', ROOT / 'scripts' / 'classify-repos.py'
)
classify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(classify)

CONFIG = 'configs/prettier.json'
# The suffixes Prettier formats without a plugin; it skips the rest of the synced set.
FORMATTED = {'.yml', '.yaml', '.json', '.mjs'}
VERSION = os.environ.get('PRETTIER_VERSION', '')


def formatted_sources() -> list[str]:
    """Every synced source path, from every group, whose format Prettier reads."""
    sources = {
        source for group in classify.every_group() for source, _dest in classify.pairs(group)
    }
    return sorted(s for s in sources if Path(s).suffix in FORMATTED)


class SyncedPrettier(unittest.TestCase):
    def test_the_set_covers_each_format(self):
        sources = formatted_sources()
        for expected in (
            '.github/workflow-templates/codeql.yml',
            'configs/gremlins.yaml',
            CONFIG,
            'configs/eslint.config.base.mjs',
        ):
            self.assertIn(expected, sources)

    def test_self_tests_runs_this_probe_on_one_release(self):
        job = yaml.safe_load((ROOT / '.github/workflows/self-tests.yaml').read_text())['jobs'][
            'synced-prettier'
        ]
        step = next(s for s in job['steps'] if 'test_synced_prettier' in s.get('run', ''))
        self.assertRegex(str(step['env']['PRETTIER_VERSION']), r'^\d+\.\d+\.\d+$')

    @unittest.skipUnless(VERSION, 'PRETTIER_VERSION is not set')
    def test_prettier_leaves_every_synced_file_unchanged(self):
        done = subprocess.run(
            [
                'npx',
                '--yes',
                f'prettier@{VERSION}',
                '--config',
                CONFIG,
                '--check',
                *formatted_sources(),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(
            done.returncode,
            0,
            f'prettier {VERSION} would reformat a synced file; run it with --write:\n'
            f'{done.stdout}{done.stderr}',
        )


if __name__ == '__main__':
    unittest.main()
