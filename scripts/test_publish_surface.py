"""publish-surface.py's reading of `npm pack --json` and its JSR dry run's dev-build imports."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import subprocess
import tempfile
import unittest
import unittest.mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    'publish_surface', ROOT / 'actions' / 'publish-surface' / 'publish-surface.py'
)
publish_surface = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(publish_surface)
import test_https_fake as fake  # noqa: E402 - after the module sets sys.path

ENTRY = {
    'name': '@cplieger/ui',
    'version': '1.0.0',
    'filename': 'cplieger-ui-1.0.0.tgz',
    'files': [{'path': 'package.json'}, {'path': 'src/index.ts'}],
}


class PackEntry(unittest.TestCase):
    def test_npm_11_prints_a_list_of_entries(self):
        self.assertEqual(publish_surface.pack_entry(json.dumps([ENTRY])), ENTRY)

    def test_npm_12_prints_an_object_keyed_by_package_name(self):
        self.assertEqual(publish_surface.pack_entry(json.dumps({'@cplieger/ui': ENTRY})), ENTRY)

    def test_output_with_no_entry_is_refused(self):
        for stdout in ('[]', '{}', '"cplieger-ui-1.0.0.tgz"', '[1]'):
            with self.subTest(stdout=stdout), self.assertRaises(publish_surface.SurfaceError):
                publish_surface.pack_entry(stdout)

    def test_an_entry_without_its_file_list_is_refused(self):
        entry = {k: v for k, v in ENTRY.items() if k != 'files'}
        with self.assertRaisesRegex(publish_surface.SurfaceError, 'missing `files`'):
            publish_surface.pack_entry(json.dumps({'@cplieger/ui': entry}))

    def test_non_json_output_is_refused(self):
        with self.assertRaisesRegex(publish_surface.SurfaceError, 'non-JSON'):
            publish_surface.pack_entry('npm warn something\n')


JSR_VERSIONS = {'@cplieger/web-terminal-engine': ['5.3.0', '6.4.1', '6.5.0', '7.0.0']}


class JsrStableVersions(unittest.TestCase):
    """The JSR versions read goes through ghrest.request."""

    def jsr(self, reply):
        return fake.install(self, fake.Served(lambda _s: reply, 'jsr.io'))

    def test_the_non_yanked_stable_versions_are_read_with_a_user_agent(self):
        versions = {'1.0.0': {}, '1.1.0': {'yanked': True}, '1.2.0-dev.1': {}, '2.0.0': {}}
        peer = self.jsr(fake.Reply(200, {'versions': versions}))
        self.assertEqual(publish_surface.jsr_stable_versions('@cplieger/e'), ['1.0.0', '2.0.0'])
        [sent] = peer.sent
        self.assertEqual(sent.url, 'https://jsr.io/@cplieger/e/meta.json')
        self.assertEqual(sent.headers['user-agent'], 'cplieger-ci-publish-surface')

    def test_a_refusal_a_redirect_or_a_body_that_is_not_json_is_refused(self):
        listed = {'versions': {'1.0.0': {}}}
        for reply in (
            fake.Reply(403, listed),
            fake.Reply(302, listed, {'Location': 'https://elsewhere.example/'}),
            fake.Reply(200, b'<html>'),
            ConnectionRefusedError(),
        ):
            with self.subTest(reply=reply):
                peer = self.jsr(reply)
                with self.assertRaises(publish_surface.SurfaceError):
                    publish_surface.jsr_stable_versions('@cplieger/e')
                self.assertEqual(len(peer.connections), 1)


class DevImportSwaps(unittest.TestCase):
    def swap(self, imports):
        config = {'imports': dict(imports)}
        swaps = publish_surface.dev_import_swaps(config, JSR_VERSIONS.__getitem__)
        return config['imports'], swaps

    def test_a_first_party_dev_pin_moves_to_the_newest_stable_of_its_major(self):
        old = 'jsr:@cplieger/web-terminal-engine@^6.6.0-dev.1'
        imports, swaps = self.swap({'@cplieger/web-terminal-engine': old})
        new = 'jsr:@cplieger/web-terminal-engine@^6.5.0'
        self.assertEqual(imports, {'@cplieger/web-terminal-engine': new})
        self.assertEqual(swaps, {'@cplieger/web-terminal-engine': (old, new)})

    def test_stable_and_third_party_pins_are_untouched(self):
        imports = {
            '@cplieger/web-terminal-engine': 'jsr:@cplieger/web-terminal-engine@^6.0.0',
            '@std/assert': 'jsr:@std/assert@^1.1.0-dev.1',
            'lodash': 'npm:lodash@^4.17.21',
        }
        got, swaps = self.swap(imports)
        self.assertEqual((got, swaps), (imports, {}))

    def test_a_dev_pin_with_no_stable_of_its_major_is_refused(self):
        with self.assertRaisesRegex(publish_surface.SurfaceError, 'no stable'):
            self.swap({'e': 'jsr:@cplieger/web-terminal-engine@^8.0.0-dev.3'})

    def test_no_imports_object_swaps_nothing(self):
        for config in ({}, {'imports': []}):
            with self.subTest(config=config):
                self.assertEqual(publish_surface.dev_import_swaps(config, self.fail), {})


@unittest.mock.patch.dict(os.environ, {'JSR_VERSION': '9.9.9'})
class JsrShippedRestoresJsrJson(unittest.TestCase):
    def test_the_dry_run_sees_the_swap_and_the_file_is_restored(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = pathlib.Path(tmp)
            jsr = pkg / 'jsr.json'
            original = '{"name": "@o/p", "imports": {"e": "jsr:@cplieger/e@^6.6.0-dev.1"}}'
            jsr.write_text(original)
            seen = {}

            def fake_run(cmd, cwd, **_):
                seen['cmd'] = cmd
                seen['jsr'] = json.loads((cwd / 'jsr.json').read_text())
                out = f'file://{cwd.resolve()}/src/index.ts (1KB)'
                return subprocess.CompletedProcess(cmd, 0, out, '')

            with (
                unittest.mock.patch.object(publish_surface, 'run', fake_run),
                unittest.mock.patch.object(
                    publish_surface, 'jsr_stable_versions', lambda _: ['6.5.0']
                ),
                contextlib.redirect_stdout(io.StringIO()) as log,
            ):
                shipped = publish_surface.jsr_shipped(pkg)
            self.assertEqual(seen['cmd'][:3], ['npx', '--yes', 'jsr@9.9.9'])
            self.assertEqual(seen['jsr']['imports'], {'e': 'jsr:@cplieger/e@^6.5.0'})
            # A sibling's version of today is no reason to refuse the package.
            self.assertEqual(
                seen['jsr']['minimumDependencyAge'], {'age': 'P1D', 'exclude': ['jsr:@o/*']}
            )
            self.assertEqual(jsr.read_text(), original)
            self.assertEqual(shipped, {pathlib.Path('src/index.ts')})
            self.assertIn('^6.6.0-dev.1 -> jsr:@cplieger/e@^6.5.0', log.getvalue())

    def test_the_file_is_restored_where_no_import_was_swapped(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = pathlib.Path(tmp)
            original = '{"name": "@o/p"}'
            (pkg / 'jsr.json').write_text(original)
            done = subprocess.CompletedProcess([], 0, f'file://{pkg.resolve()}/src/a.ts (1KB)', '')
            with unittest.mock.patch.object(publish_surface, 'run', return_value=done):
                publish_surface.jsr_shipped(pkg)
            self.assertEqual((pkg / 'jsr.json').read_text(), original)


class BothReleasesWriteTheSameJsrJson(unittest.TestCase):
    def test_the_root_step_and_the_subpackage_script_run_one_line(self):
        root = pathlib.Path(__file__).parents[1]
        lines = [
            [
                line.strip()
                for line in (root / path).read_text().splitlines()
                if "f='jsr.json'" in line
            ]
            for path in ('.github/workflows/release.yaml', 'scripts/publish-subpackage.sh')
        ]
        self.assertEqual(len(lines[0]), 1)
        self.assertEqual(lines[0], lines[1])


@unittest.mock.patch.dict(os.environ, {'JSR_VERSION': '9.9.9'})
class JsrShippedFailsOnARefusedDryRun(unittest.TestCase):
    """jsr's own refusal fails the check, even after it listed its files."""

    def shipped(self, code: int, out: str, err: str = '') -> set[pathlib.Path]:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = pathlib.Path(tmp)
            (pkg / 'jsr.json').write_text('{}')
            listed = out.format(root=pkg.resolve())

            def fake_run(cmd, cwd, **_):
                return subprocess.CompletedProcess(cmd, code, listed, err)

            with unittest.mock.patch.object(publish_surface, 'run', fake_run):
                return publish_surface.jsr_shipped(pkg)

    def test_a_refusal_after_the_file_list_fails(self):
        with self.assertRaisesRegex(
            publish_surface.SurfaceError, r'(?s)refused.*exit 1.*invalid-external-import'
        ):
            self.shipped(
                1, 'file://{root}/src/index.ts (1KB)', 'error[invalid-external-import]: bad'
            )

    def test_a_refusal_with_no_file_list_names_the_refusal(self):
        with self.assertRaisesRegex(
            publish_surface.SurfaceError, r'(?s)refused.*missing-explicit-return-type'
        ):
            self.shipped(
                1,
                'Checking for slow types in the public API...',
                'error[missing-explicit-return-type]',
            )

    def test_a_clean_dry_run_returns_its_files(self):
        self.assertEqual(
            self.shipped(0, 'file://{root}/src/index.ts (1KB)'), {pathlib.Path('src/index.ts')}
        )


if __name__ == '__main__':
    unittest.main()


class JsrShippedNeedsAPinnedCli(unittest.TestCase):
    def test_an_unset_version_is_refused_before_the_cli_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            pkg = pathlib.Path(tmp)
            (pkg / 'jsr.json').write_text('{}')
            env = {k: v for k, v in os.environ.items() if k != 'JSR_VERSION'}
            with (
                unittest.mock.patch.dict(os.environ, env, clear=True),
                unittest.mock.patch.object(publish_surface, 'run', self.fail),
                self.assertRaisesRegex(publish_surface.SurfaceError, 'JSR_VERSION is unset'),
            ):
                publish_surface.jsr_shipped(pkg)


@unittest.mock.patch.dict(os.environ, {'JSR_VERSION': '9.9.9'})
class PrivatePackageGetsTheReleaseDryRun(unittest.TestCase):
    """release.yaml dry-runs a private jsr.json package on stable, so the check does too."""

    def check(self, code: int, *, jsr: bool = True) -> tuple[int, list]:
        with tempfile.TemporaryDirectory() as tmp:
            pkg = pathlib.Path(tmp)
            (pkg / 'package.json').write_text('{"name": "@o/priv", "private": true}')
            if jsr:
                (pkg / 'jsr.json').write_text('{}')
            calls = []

            def fake_run(cmd, cwd, **_):
                calls.append(cmd)
                out = f'file://{cwd.resolve()}/src/index.ts (1KB)'
                return subprocess.CompletedProcess(cmd, code, out, 'error[missing-license]')

            with (
                unittest.mock.patch.object(publish_surface, 'run', fake_run),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
                unittest.mock.patch('sys.argv', ['publish-surface.py', '--package-dir', str(pkg)]),
            ):
                rc = publish_surface.main()
            return rc, calls

    def test_a_refused_dry_run_fails(self):
        self.assertEqual(self.check(1)[0], 1)

    def test_an_accepted_dry_run_passes(self):
        rc, calls = self.check(0)
        self.assertEqual(
            (rc, [c[:4] for c in calls]), (0, [['npx', '--yes', 'jsr@9.9.9', 'publish']])
        )

    def test_without_jsr_json_nothing_runs(self):
        self.assertEqual(self.check(0, jsr=False), (0, []))
