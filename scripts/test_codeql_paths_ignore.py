"""CodeQL analyzes no fixture tree, and detection drops a language only fixtures hold.

codeql.yaml keeps its ignore globs in CODEQL_PATHS_IGNORE, one per line. The
config step renders them as CodeQL's paths-ignore list, and the detect step
excludes the same globs before it decides which languages hold code.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / '.github' / 'workflows' / 'codeql.yaml'
GLOBS = ['**/fixtures/**', '**/testdata/**']


def load() -> dict:
    return yaml.safe_load(WORKFLOW.read_text())


def step(job: str, name: str) -> dict:
    (found,) = [s for s in load()['jobs'][job]['steps'] if s.get('name') == name]
    return found


def bash(script: str, env: dict, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ['bash', '--norc', '--noprofile', '-c', script],
        capture_output=True,
        text=True,
        check=False,
        cwd=cwd,
        env={'PATH': os.environ['PATH'], **env},
    )


class PathsIgnore(unittest.TestCase):
    def test_the_globs_are_fixtures_and_testdata(self):
        self.assertEqual(load()['env']['CODEQL_PATHS_IGNORE'].splitlines(), GLOBS)

    def test_the_config_step_renders_every_glob(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'output'
            env = {
                'CODEQL_PATHS_IGNORE': load()['env']['CODEQL_PATHS_IGNORE'],
                'GITHUB_OUTPUT': str(out),
            }
            proc = bash(step('analyze', 'Write the CodeQL config')['run'], env, Path(tmp))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            lines = out.read_text().splitlines()
            self.assertEqual(
                (lines[0], lines[-1]), ('config<<CODEQL_CONFIG_END', 'CODEQL_CONFIG_END')
            )
            self.assertEqual(json.loads('\n'.join(lines[1:-1])), {'paths-ignore': GLOBS})

    def test_init_reads_the_rendered_config(self):
        init = step('analyze', 'Initialize CodeQL')
        self.assertEqual(init['with']['config'], '${{ steps.config.outputs.config }}')

    def test_detection_skips_both_fixture_trees(self):
        run = step(
            'detect',
            next(
                s['name']
                for s in load()['jobs']['detect']['steps']
                if 'present=' in s.get('run', '')
            ),
        )
        lines = run['run'].splitlines()
        start = next(i for i, line in enumerate(lines) if line.strip().startswith('excludes=()'))
        end = next(i for i, line in enumerate(lines) if line.strip().startswith('langs=$(jq -cn'))
        probe = '\n'.join(
            [
                'set -euo pipefail',
                *(line.strip() for line in lines[start:end]),
                'printf "%s\\n" "${present}"',
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            for rel in ('main.go', 'web/testdata/a.ts', 'x/fixtures/b.py'):
                (repo / rel).parent.mkdir(parents=True, exist_ok=True)
                (repo / rel).write_text('x\n')
            subprocess.run(['git', 'init', '-q'], cwd=repo, check=True)
            subprocess.run(['git', 'add', '-A'], cwd=repo, check=True)
            proc = bash(probe, {'CODEQL_PATHS_IGNORE': load()['env']['CODEQL_PATHS_IGNORE']}, repo)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout), ['actions', 'go'])


if __name__ == '__main__':
    unittest.main()
