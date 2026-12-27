"""scripts/run-tests.sh runs every file it is given and fails when one of them failed."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / 'run-tests.sh'
CASE = 'import unittest\n\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        {}\n'


class RunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def run_files(self, files):
        for name, text in files.items():
            (self.tmp / name).write_text(text)
        return subprocess.run(
            ['bash', str(SCRIPT), *(str(self.tmp / name) for name in files)],
            env={**os.environ, 'TMPDIR': str(self.tmp)},
            capture_output=True,
            text=True,
            check=False,
        )

    def test_all_kinds_of_file_run(self):
        run = self.run_files(
            {
                'a.sh': 'echo from-shell\n',
                'test-b.py': 'print("from-python")\n',
                'test_c.py': CASE.format('print("from-unittest")'),
            }
        )
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        for word in ('from-shell', 'from-python', 'Ran 1 test in', 'all 3 test files passed'):
            self.assertIn(word, run.stdout)

    def test_one_failure_fails_the_run_and_the_others_still_run(self):
        for bad in (
            {'z.sh': 'exit 3\n'},
            {'z.sh': 'exit 255\n'},
            {'z.sh': 'kill -9 $$\n'},
            {'test-z.py': 'raise SystemExit(1)\n'},
            {'test_z.py': CASE.format('print("line\\n" * 9); self.fail()')},
            # A file whose tests discovery no longer finds is no passed file.
            {'test_z.py': 'x = 1\n'},
        ):
            with self.subTest(bad=bad):
                others = {f'ok{i}.sh': f'echo ran-{i}  # {"x" * i}\n' for i in range(9)}
                run = self.run_files({**bad, **others})
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                for i in range(9):
                    self.assertIn(f'ran-{i}\n', run.stdout)
                self.assertRegex(run.stdout, rf'::error::\S+/{next(iter(bad))} failed with exit ')
                self.assertNotIn('test files passed', run.stdout)

    def test_a_missing_file_or_an_empty_list_fails(self):
        for args in ([], [str(self.tmp / 'gone.sh')]):
            with self.subTest(args=args):
                run = subprocess.run(['bash', str(SCRIPT), *args], capture_output=True, check=False)
                self.assertEqual(run.returncode, 1, run.stdout)


if __name__ == '__main__':
    unittest.main()
