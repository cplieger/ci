"""sqlite-libc.sh against small modules named like modernc's, served from a folder."""

from __future__ import annotations

import os
import pathlib
import subprocess
import tempfile
import unittest
import zipfile

HERE = pathlib.Path(__file__).resolve().parent
SQLITE, LIBC, OTHER = 'modernc.org/sqlite', 'modernc.org/libc', 'example.com/other'


class SqliteLibc(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = pathlib.Path(tmp.name)
        self.app = self.dir / 'app'
        self.app.mkdir()
        self.serve(LIBC, 'v1.80.1')
        self.serve(LIBC, 'v1.83.5')
        self.serve(SQLITE, 'v1.64.0', {LIBC: 'v1.80.1'})

    def serve(self, path: str, version: str, needs: dict[str, str] | None = None) -> None:
        """Puts a module on the folder's proxy; its one package imports what it needs."""
        at = self.dir / 'proxy' / path / '@v'
        at.mkdir(parents=True, exist_ok=True)
        mod = f'module {path}\n\ngo 1.26\n' + ''.join(
            f'\nrequire {p} {v}\n' for p, v in (needs or {}).items()
        )
        source = f'package {path.rpartition("/")[2]}\n' + ''.join(
            f'\nimport _ "{p}"\n' for p in needs or {}
        )
        (at / f'{version}.info').write_text(f'{{"Version": "{version}"}}')
        (at / f'{version}.mod').write_text(mod)
        with zipfile.ZipFile(at / f'{version}.zip', 'w') as zf:
            zf.writestr(f'{path}@{version}/go.mod', mod)
            zf.writestr(f'{path}@{version}/x.go', source)

    def go(self, *args: str) -> None:
        subprocess.run(['go', *args], cwd=self.app, env=self.env(), check=True, capture_output=True)

    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            'GOPROXY': (self.dir / 'proxy').as_uri(),
            'GONOSUMDB': '*',
            'GOFLAGS': '-modcacherw',
            'GOWORK': 'off',
            'GOTOOLCHAIN': 'local',
            'GOMODCACHE': str(self.dir / 'cache'),
        }

    def check(self, *imports: str, get: tuple[str, ...] = (), test_only: bool = False):
        """An app importing `imports`, after `go get` of each of `get`; the script's result."""
        (self.app / 'go.mod').write_text('module example.com/app\n\ngo 1.26\n')
        body = 'package app\n' + ''.join(f'\nimport _ "{p}"\n' for p in imports)
        (self.app / 'app.go').write_text('package app\n' if test_only else body)
        if test_only:
            (self.app / 'app_test.go').write_text(body)
        for spec in get:
            self.go('get', spec)
        self.go('mod', 'tidy')
        return subprocess.run(
            ['bash', str(HERE / 'sqlite-libc.sh')],
            cwd=self.app,
            env=self.env(),
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_pair_sqlite_names_passes(self):
        done = self.check(SQLITE, get=(f'{SQLITE}@v1.64.0',))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('sqlite v1.64.0 runs on the libc it names, v1.80.1', done.stdout)

    def test_a_module_without_sqlite_passes_though_it_uses_libc(self):
        done = self.check(LIBC, get=(f'{LIBC}@v1.83.5',))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn('builds without modernc.org/sqlite', done.stdout)

    def test_a_raised_libc_fails_naming_both_versions(self):
        for test_only in (False, True):
            with self.subTest(test_only=test_only):
                done = self.check(
                    SQLITE, get=(f'{SQLITE}@v1.64.0', f'{LIBC}@v1.83.5'), test_only=test_only
                )
                self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
                self.assertIn('::error::modernc.org/sqlite v1.64.0 needs', done.stdout)
                self.assertIn(
                    'modernc.org/libc v1.80.1, and this module builds it with v1.83.5', done.stdout
                )

    def test_another_module_that_asks_for_a_newer_libc_fails(self):
        self.serve(OTHER, 'v1.0.0', {LIBC: 'v1.83.5'})
        done = self.check(SQLITE, OTHER, get=(f'{SQLITE}@v1.64.0', f'{OTHER}@v1.0.0'))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)

    def test_a_replaced_libc_of_the_same_version_fails(self):
        self.check(SQLITE, get=(f'{SQLITE}@v1.64.0',))
        self.go('mod', 'edit', f'-replace={LIBC}@v1.80.1={LIBC}@v1.83.5')
        self.go('mod', 'tidy')
        done = subprocess.run(
            ['bash', str(HERE / 'sqlite-libc.sh')],
            cwd=self.app,
            env=self.env(),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('a replacement of v1.80.1', done.stdout)

    def test_a_sqlite_that_names_no_libc_fails_instead_of_passing_unchecked(self):
        self.serve(SQLITE, 'v1.99.0', {})
        done = self.check(SQLITE, LIBC, get=(f'{SQLITE}@v1.99.0', f'{LIBC}@v1.80.1'))
        self.assertEqual(done.returncode, 1, done.stdout + done.stderr)
        self.assertIn('names no modernc.org/libc', done.stdout)


if __name__ == '__main__':
    unittest.main()
