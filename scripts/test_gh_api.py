"""gh-api.sh: every shell GitHub API call goes through ghrest.py's one retry policy."""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import ghrest

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
HELPER = SCRIPTS / 'gh-api.sh'
# A shell `gh api` call, or a Python one through subprocess, outside ghrest.py.
SHELL_CALL = re.compile(r'(?<![\w-])gh\s+api\b')
PYTHON_CALL = re.compile(r"""['"]gh['"],\s*['"]api['"]""")


def code_lines(path: pathlib.Path):
    for n, line in enumerate(path.read_text().splitlines(), 1):
        if not line.lstrip().startswith('#'):
            yield n, line


def tracked(*patterns: str) -> list[pathlib.Path]:
    out = subprocess.run(
        ['git', 'ls-files', '-z', '--', *patterns],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [ROOT / p for p in out.split('\0') if p]


def is_test(path: pathlib.Path) -> bool:
    return path.name.startswith(('test_', 'test-')) or path.name == 'gh_stub.py'


class OneStance(unittest.TestCase):
    def test_no_shell_calls_gh_api_but_ghrest(self):
        hits = []
        for path in tracked('*.sh', '.github/workflows/*.yaml', 'actions/*.yml', 'actions/*.yaml'):
            if is_test(path):
                continue
            hits += [
                f'{path.relative_to(ROOT)}:{n}'
                for n, line in code_lines(path)
                if SHELL_CALL.search(line)
            ]
        self.assertEqual(hits, [], 'call gh_api or gh_walk (scripts/gh-api.sh) instead')

    def test_no_python_calls_gh_api_but_ghrest(self):
        hits = []
        for path in tracked('*.py'):
            if is_test(path) or path.name == 'ghrest.py':
                continue
            hits += [
                f'{path.relative_to(ROOT)}:{n}'
                for n, line in code_lines(path)
                if PYTHON_CALL.search(line)
            ]
        self.assertEqual(hits, [], 'call ghrest.Client instead')

    def test_the_shell_decision_loop_takes_ghrest_s_tries_and_backoff(self):
        text = HELPER.read_text()
        self.assertIn(f'GH_TRIES={ghrest.TRIES}\n', text)
        self.assertIn(f'GH_BACKOFF={ghrest.BACKOFF}\n', text)
        self.assertEqual(ghrest.Client().tries, ghrest.TRIES)


class Shell(unittest.TestCase):
    def sh(self, body: str) -> subprocess.CompletedProcess:
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / 'sleep').write_text('#!/bin/sh\necho "sleep $*" >&2\n')
        (tmp / 'sleep').chmod(0o755)
        return subprocess.run(
            ['bash', '-euo', 'pipefail', '-c', f'. "{HELPER}"\n{body}'],
            env={**os.environ, 'PATH': f'{tmp}:{os.environ["PATH"]}', 'READBACK_SLEEP': ''},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_gh_again_decides_again_on_1_with_the_backoff_and_stops_on_anything_else(self):
        res = self.sh(
            'n=0; f() { n=$((n + 1)); [ "$n" -ge 3 ] || return 1; }; gh_again f; echo "n=$n"'
        )
        self.assertEqual((res.returncode, res.stdout.splitlines()[-1]), (0, 'n=3'))
        self.assertEqual(re.findall(r'sleep \S+', res.stderr), ['sleep 2', 'sleep 4'])
        self.assertIn('::warning::f attempt 1/4 failed', res.stdout + res.stderr)
        res = self.sh('rc=0; gh_again sh -c "exit 2" || rc=$?; echo "rc=$rc"')
        self.assertEqual(res.stdout.strip().splitlines()[-1], 'rc=2')
        self.assertNotIn('sleep', res.stderr)

    def test_gh_again_gives_up_after_ghrest_s_tries(self):
        res = self.sh(
            'n=0; f() { n=$((n + 1)); return 1; }; rc=0; gh_again f || rc=$?; echo "rc=$rc n=$n"'
        )
        self.assertTrue(res.stdout.endswith('rc=1 n=4\n'), res.stdout)
        self.assertEqual(re.findall(r'sleep \S+', res.stderr), ['sleep 2', 'sleep 4', 'sleep 8'])
        self.assertIn('::error::f failed after 4 attempts', res.stdout)

    def test_gh_unsettled_names_the_refusals_worth_deciding_again(self):
        for text, again in (
            ('ghrest.py: POST repos/o/r/git/refs: HTTP 422 Reference already exists', True),
            ('ghrest.py: POST repos/o/r/git/refs: HTTP 409 Conflict', True),
            ('ghrest.py: POST repos/o/r/git/refs: HTTP 502 Bad Gateway', True),
            ('ghrest.py: POST repos/o/r/git/refs: no HTTP response (unexpected EOF)', True),
            ('ghrest.py: POST repos/o/r/git/refs: HTTP 403 Resource not accessible', False),
            ('ghrest.py: POST repos/o/r/git/refs: HTTP 401 Bad credentials', False),
        ):
            with self.subTest(text):
                tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())) / 'err'
                tmp.write_text(text + '\n')
                self.assertEqual(self.sh(f'gh_unsettled "{tmp}"').returncode == 0, again)


if __name__ == '__main__':
    unittest.main()
