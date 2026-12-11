#!/usr/bin/env python3
"""Run publish-surface.py's JSR dry run with the jsr CLI its action.yml pins.

The fixture package has a slow type, an exported function with no return type,
which tsc accepts and JSR refuses: the dry run must fail on it and pass once
the return type is written. So a jsr pin bump that stops refusing fails here.

Run: python3 scripts/test-publish-surface-jsr.py     (exit 0 = pass; needs node, npx and the npm registry)
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import yaml

ACTION = Path(__file__).resolve().parent.parent / 'actions' / 'publish-surface'
_spec = importlib.util.spec_from_file_location('publish_surface', ACTION / 'publish-surface.py')
publish_surface = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publish_surface)

PINNED = next(
    step['env']['JSR_VERSION']
    for step in yaml.safe_load((ACTION / 'action.yml').read_text())['runs']['steps']
    if 'JSR_VERSION' in step.get('env', {})
)

SLOW_TYPE = 'export function answer() {\n  return 42;\n}\n'
FIXED = 'export function answer(): number {\n  return 42;\n}\n'


class PinnedJsrDryRun(unittest.TestCase):
    def setUp(self):
        self.pkg = Path(tempfile.mkdtemp(prefix='jsr-dry-run-'))
        self.addCleanup(shutil.rmtree, self.pkg, ignore_errors=True)
        (self.pkg / 'src').mkdir()
        manifest = {
            'name': '@cplieger/jsr-dry-run-fixture',
            'version': '0.0.0',
            'license': 'MIT',
            'exports': './src/index.ts',
        }
        (self.pkg / 'jsr.json').write_text(json.dumps(manifest))
        env = unittest.mock.patch.dict(os.environ, {'JSR_VERSION': str(PINNED)})
        env.start()
        self.addCleanup(env.stop)

    def test_a_slow_type_is_refused(self):
        (self.pkg / 'src' / 'index.ts').write_text(SLOW_TYPE)
        with self.assertRaisesRegex(
            publish_surface.SurfaceError, r'(?s)refused.*missing-explicit-return-type'
        ):
            publish_surface.jsr_shipped(self.pkg)

    def test_the_fixed_package_passes(self):
        (self.pkg / 'src' / 'index.ts').write_text(FIXED)
        shipped = publish_surface.jsr_shipped(self.pkg)
        self.assertIn(Path('src/index.ts'), shipped)


if __name__ == '__main__':
    unittest.main(verbosity=2)
