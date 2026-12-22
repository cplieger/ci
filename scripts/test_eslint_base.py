"""The synced ESLint base: @cplieger/ui's preset loads exactly where a project lists ui, and a test's
promise that nothing observes fails through the project's tsconfig.test.json.

The runs need the *_VERSION pins self-ci.yaml's eslint-base job sets, plus node
and the npm registry. Without them the suite skips, unless ESLINT_BASE_REQUIRE=1
(that job) makes a missing pin fail.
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

# An async assertion that nothing awaits: it can settle after its test has ended.
FLOATING = (
    'interface Matchers {\n  toBe(expected: number): Promise<void>;\n}\n'
    'declare function check(actual: Promise<number>): { resolves: Matchers };\n'
    'check(Promise.resolve(1)).resolves.toBe(2);\n'
    'export {};\n'
)

# An async callback where forEach expects a void one: nothing awaits it.
MISUSED = 'export {};\n[1].forEach(async () => {\n  await Promise.resolve();\n});\n'

OBSERVED = (
    'function later(): Promise<void> {\n  return Promise.resolve();\n}\n'
    'export async function run(): Promise<void> {\n  await later();\n}\n'
    'export function chain(): Promise<void> {\n  return later();\n}\n'
)

# `void` marks a promise as dropped on purpose; in a test it still drops it.
VOIDED = 'export function later(): Promise<void> {\n  return Promise.resolve();\n}\nvoid later();\n'

# A thenable that is no Promise: checkThenables reads it as one.
THENABLE = (
    'export function later(): PromiseLike<void> {\n  return Promise.resolve();\n}\nlater();\n'
)

# Reported by the stylistic typed rules in source; tests keep every typed rule but the two off.
STYLE = 'export function pick(v: string | undefined): string {\n  return v as string;\n}\n'

# As the consumers keep them: tsconfig.json leaves tests out, tsconfig.test.json takes every file back in.
TEST_TSCONFIG = '{"extends": "./tsconfig.json", "include": ["**/*.ts"], "exclude": []}\n'


REQUIRE = os.environ.get('ESLINT_BASE_REQUIRE') == '1'


@unittest.skipUnless(all(VERSIONS.values()) or REQUIRE, 'set the lint and knip versions')
class UiPreset(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        missing = [name for name, version in VERSIONS.items() if not version]
        if missing:
            raise RuntimeError(f'ESLINT_BASE_REQUIRE=1 and no version set for {missing}')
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

    def project(
        self,
        name,
        *,
        deps=None,
        stub=True,
        config=PLAIN,
        files=None,
        manifest=True,
        test_tsconfig=TEST_TSCONFIG,
    ):
        """Writes one project under the shared install and returns its path; test_tsconfig=None writes none."""
        d = self.root / name
        d.mkdir()
        shutil.copy(BASE, d / 'eslint.config.base.mjs')
        (d / 'eslint.config.mjs').write_text(config)
        if manifest:
            pkg = {'name': name, 'private': True, 'type': 'module', 'dependencies': deps or {}}
            (d / 'package.json').write_text(json.dumps(pkg))
        (d / 'tsconfig.json').write_text(
            json.dumps(
                {
                    'compilerOptions': {'strict': True, 'module': 'esnext', 'target': 'es2022'},
                    'exclude': ['**/*.test.ts'],
                }
            )
        )
        if test_tsconfig is not None:
            (d / 'tsconfig.test.json').write_text(test_tsconfig)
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
        run.report = None
        if run.returncode in (0, 1):
            run.report = json.loads(run.stdout)
            lines = [
                f'{Path(f["filePath"]).relative_to(d).as_posix()} {m.get("ruleId")}'
                for f in run.report
                for m in f['messages']
            ]
            run.stdout = '\n'.join(lines)
        return run

    def knip(self, d):
        """Runs knip in d as ts-ci does in a package with a knip config."""
        (d / 'knip.jsonc').write_text('{}\n')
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
        self.assertRegex(run.stdout, r'(?m)^typescript-eslint\s+eslint\.config\.base\.mjs:\d+:\d+$')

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

    def test_floating_promise_in_a_test_fails(self):
        run = self.lint(self.project('floating', files={'src/a.test.ts': FLOATING}))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts @typescript-eslint/no-floating-promises')

    def test_misused_promise_in_a_test_fails(self):
        run = self.lint(self.project('misused', files={'src/a.test.ts': MISUSED}))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts @typescript-eslint/no-misused-promises')

    def test_every_test_glob_is_typed(self):
        # Each suffix at another depth: the project root, a nested directory, a tree beside src.
        files = {
            'a.test.ts': FLOATING,
            'src/x/y/a.fuzz.test.ts': FLOATING,
            'test/a.property.test.ts': FLOATING,
        }
        run = self.lint(self.project('globs', files=files))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            sorted(run.stdout.splitlines()),
            [f'{f} @typescript-eslint/no-floating-promises' for f in sorted(files)],
        )

    def test_floating_promise_fails_with_ui_listed(self):
        # The ui preset comes after the test block; it must leave the test's parser and rule on.
        d = self.project(
            'floating-ui', deps={'@cplieger/ui': '1.0.0'}, files={'src/a.test.ts': FLOATING}
        )
        run = self.lint(d)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts @typescript-eslint/no-floating-promises')

    def test_floating_promise_fails_with_ui_listed(self):
        # The ui preset comes after the test block; it must leave the test's parser and rule on.
        d = self.project(
            'floating-ui', deps={'@cplieger/ui': '1.0.0'}, files={'src/a.test.ts': FLOATING}
        )
        run = self.lint(d)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts @typescript-eslint/no-floating-promises')

    def test_voided_promise_in_a_test_fails(self):
        run = self.lint(self.project('voided', files={'src/a.test.ts': VOIDED}))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts @typescript-eslint/no-floating-promises')

    def test_thenable_in_a_test_fails(self):
        run = self.lint(self.project('thenable', files={'src/a.test.ts': THENABLE}))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts @typescript-eslint/no-floating-promises')

    def test_observed_promise_in_a_test_passes(self):
        run = self.lint(self.project('observed', files={'src/a.test.ts': OBSERVED}))
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_other_typed_rules_stay_off_in_tests(self):
        # The control: the same text in source is reported, so the test file's silence is the rule set's.
        files = {'src/a.ts': STYLE, 'src/a.test.ts': STYLE}
        run = self.lint(self.project('style', files=files))
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(
            run.stdout, 'src/a.ts @typescript-eslint/non-nullable-type-assertion-style'
        )

    def test_test_outside_the_test_tsconfig_fails(self):
        run = self.lint(
            self.project(
                'outside',
                files={'src/a.test.ts': OBSERVED, 'src/b.test.ts': OBSERVED},
                test_tsconfig='{"extends": "./tsconfig.json", "include": ["src/a.test.ts"], "exclude": []}\n',
            )
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/b.test.ts None')
        message = next(m['message'] for f in run.report for m in f['messages'])
        self.assertIn('not found in any of the provided project', message)

    def test_tests_without_a_test_tsconfig_fail(self):
        run = self.lint(
            self.project('untyped', files={'src/a.test.ts': OBSERVED}, test_tsconfig=None)
        )
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(run.stdout, 'src/a.test.ts None')
        (message,) = [m for f in run.report for m in f['messages']]
        self.assertTrue(message.get('fatal'), message)
        self.assertRegex(message['message'], r"Cannot read file '[^']*/tsconfig\.test\.json'")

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
