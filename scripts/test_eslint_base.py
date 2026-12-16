"""The synced ESLint base loads @cplieger/ui's preset exactly where a project lists ui.

configs/eslint.config.base.mjs is synced beside every TypeScript project ts-ci
lints. A project whose package.json lists @cplieger/ui gets ui's recommended
rules from its own node_modules, a listed ui whose preset does not load fails
the run, and a project without ui imports nothing. The named blocks let an
exempt repo drop the preset and an app re-scope it. knip, as ts-ci runs it,
finds no ui dependency in a project that does not list ui.

The runs need ESLINT_VERSION, ESLINT_JS_VERSION, TYPESCRIPT_ESLINT_VERSION,
TYPESCRIPT6_VERSION and KNIP_VERSION, which self-ci.yaml's eslint-base job sets
(node and the npm registry too); without them the test skips.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / 'configs' / 'eslint.config.base.mjs'
VERSIONS = {
    'eslint': os.environ.get('ESLINT_VERSION', ''),
    '@eslint/js': os.environ.get('ESLINT_JS_VERSION', ''),
    'typescript-eslint': os.environ.get('TYPESCRIPT_ESLINT_VERSION', ''),
    'typescript': os.environ.get('TYPESCRIPT6_VERSION', '')
    and 'npm:@typescript/typescript6@' + os.environ['TYPESCRIPT6_VERSION'],
    'knip': os.environ.get('KNIP_VERSION', ''),
}

# ts-ci.yaml's knip step.
KNIP_ARGS = ('--include', 'cycles,unlisted,binaries,duplicates', '--no-config-hints')

# What a linted project lists for the base's own imports.
LINT_DEPS = {'eslint': '*', '@eslint/js': '*', 'typescript-eslint': '*'}

# A stand-in for @cplieger/ui/eslint: one rule that reports an identifier
# named `forbidden`, shaped as ui ships its plugin (configs.recommended names
# itself and carries the plugin).
STUB_PLUGIN = """
const rules = {
  "no-forbidden": {
    meta: { type: "problem", schema: [] },
    create: (context) => ({
      Identifier(node) {
        if (node.name === "forbidden") {
          context.report({ node, message: "forbidden" });
        }
      },
    }),
  },
};
const recommended = { name: "@cplieger/ui/recommended", rules: { "@cplieger/ui/no-forbidden": "error" } };
const plugin = { meta: { name: "@cplieger/ui" }, rules, configs: { recommended } };
recommended.plugins = { "@cplieger/ui": plugin };
export default plugin;
"""

DROP = """import base from "./eslint.config.base.mjs";

export default base.filter((c) => c.name !== "cplieger/ui-recommended");
"""

RESCOPE = """import base from "./eslint.config.base.mjs";

export default base.map((c) => (c.name === "cplieger/ui-recommended" ? { ...c, files: ["src/**/*.ts"] } : c));
"""

PLAIN = """import base from "./eslint.config.base.mjs";

export default base;
"""

SOURCE = 'export const forbidden = 1;\n'


@unittest.skipUnless(all(VERSIONS.values()), 'set the ESLint and TypeScript versions to lint')
class UiPreset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls.tmp.name)
        (cls.root / 'package.json').write_text('{"private": true}\n')
        specs = [f'{name}@{version}' for name, version in VERSIONS.items()]
        subprocess.run(
            ['npm', 'install', '--no-audit', '--no-fund', '--ignore-scripts', '--silent', *specs],
            cwd=cls.root,
            check=True,
        )
        cls.eslint = cls.root / 'node_modules' / '.bin' / 'eslint'
        cls.knip_bin = cls.root / 'node_modules' / '.bin' / 'knip'

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def project(self, name, *, deps=None, stub=True, config=PLAIN, files=None, manifest=True):
        """Writes one project under the shared install and returns its path."""
        d = self.root / name
        d.mkdir()
        shutil.copy(BASE, d / 'eslint.config.base.mjs')
        (d / 'eslint.config.mjs').write_text(config)
        if manifest:
            pkg = {'name': name, 'private': True, 'type': 'module', 'dependencies': deps or {}}
            (d / 'package.json').write_text(json.dumps(pkg))
        (d / 'tsconfig.json').write_text(
            json.dumps(
                {'compilerOptions': {'strict': True, 'module': 'esnext', 'target': 'es2022'}}
            )
        )
        for rel, text in (files or {'src/a.ts': SOURCE}).items():
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_text(text)
        if stub:
            ui = d / 'node_modules' / '@cplieger' / 'ui'
            (ui / 'src').mkdir(parents=True)
            (ui / 'package.json').write_text(
                json.dumps(
                    {
                        'name': '@cplieger/ui',
                        'type': 'module',
                        'exports': {'./eslint': './src/eslint.js'},
                    }
                )
            )
            (ui / 'src' / 'eslint.js').write_text(STUB_PLUGIN)
        return d

    def lint(self, d):
        """Runs ESLint in d; stdout becomes one `<file> <rule>` line per message."""
        run = subprocess.run(
            [str(self.eslint), '--format', 'json', '.'],
            cwd=d,
            capture_output=True,
            text=True,
            check=False,
        )
        if run.returncode in (0, 1):
            lines = [
                f'{Path(f["filePath"]).relative_to(d).as_posix()} {m.get("ruleId")}'
                for f in json.loads(run.stdout)
                for m in f['messages']
            ]
            run.stdout = '\n'.join(lines)
        return run

    def knip(self, d):
        return subprocess.run(
            [str(self.knip_bin), *KNIP_ARGS], cwd=d, capture_output=True, text=True, check=False
        )

    def test_knip_finds_no_ui_dependency_without_ui(self):
        run = self.knip(self.project('knip-plain', deps=LINT_DEPS, stub=False))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_knip_reads_the_base(self):
        # The control: an unlisted import of the base is reported, so the pass
        # above read the base rather than skipping it.
        deps = {k: v for k, v in LINT_DEPS.items() if k != 'typescript-eslint'}
        run = self.knip(self.project('knip-control', deps=deps, stub=False))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('typescript-eslint', run.stdout)
        self.assertIn('eslint.config.base.mjs', run.stdout)

    def test_without_ui_imports_nothing(self):
        # The stub is installed, so a rule that fired would prove an import.
        run = self.lint(self.project('plain'))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_without_a_manifest_imports_nothing(self):
        run = self.lint(self.project('jsr-only', manifest=False))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_listed_ui_runs_its_rules(self):
        for key in ('dependencies', 'devDependencies', 'peerDependencies'):
            with self.subTest(key=key):
                d = self.project(f'listed-{key}', deps={})
                pkg = json.loads((d / 'package.json').read_text())
                pkg[key] = {'@cplieger/ui': '1.0.0'}
                (d / 'package.json').write_text(json.dumps(pkg))
                run = self.lint(d)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn('@cplieger/ui/no-forbidden', run.stdout)

    def test_listed_ui_that_does_not_load_fails(self):
        run = self.lint(self.project('missing', deps={'@cplieger/ui': '1.0.0'}, stub=False))
        self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        self.assertIn(
            'package.json lists @cplieger/ui, but @cplieger/ui/eslint did not load', run.stderr
        )

    def test_exempt_repo_drops_the_preset(self):
        run = self.lint(self.project('dropped', deps={'@cplieger/ui': '1.0.0'}, config=DROP))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_app_rescopes_the_preset(self):
        d = self.project(
            'rescoped',
            deps={'@cplieger/ui': '1.0.0'},
            config=RESCOPE,
            files={'src/a.ts': SOURCE, 'other/b.ts': SOURCE},
        )
        run = self.lint(d)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('src/a.ts', run.stdout)
        self.assertNotIn('other/b.ts', run.stdout)


if __name__ == '__main__':
    unittest.main()
