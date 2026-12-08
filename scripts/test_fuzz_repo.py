"""fuzz-repo.yaml fuzzes the calling repository's own tree and files its own issues.

Each case replays one of its jobs with scripts/workflow_replay.py: the plan job
over a real tree through scripts/fuzz-plan.sh, one shard with a stub `go`, and the
report job with a stub tracker transport. The weekly run's own jobs are replayed in
test_schedule_token_scope.py, and both run the same two scripts.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr

SCRIPTS = pathlib.Path(__file__).resolve().parent
WORKFLOW = SCRIPTS.parent / '.github' / 'workflows' / 'fuzz-repo.yaml'

_spec = importlib.util.spec_from_file_location('workflow_replay', SCRIPTS / 'workflow_replay.py')
workflow_replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow_replay)

# Two targets in one package, the first of which writes a reproducer. $4 is
# -fuzztime, so the log also carries the budget the shard ran with.
GO_STUB = """#!/usr/bin/env bash
printf 'go %s %s %s\\n' "$1" "$2" "${4:-}" >>"$STUB_LOG"
case "$1 $2" in
  "list ./...") echo example.com/x ;;
  "list -f") echo "$PWD" ;;
  "test -list") printf 'FuzzA\\nFuzzB\\n' ;;
  "test -run=^\\$")
    echo 'Failing input written to testdata/fuzz/FuzzA/abc'
    exit 1 ;;
esac
"""
# The transport the report job calls: it records what was filed and closed, and
# answers `list` with the issues the case says are open.
TRACKER_STUB = """import pathlib, sys
a = sys.argv[1:]
mode, here = a[a.index('--mode') + 1], pathlib.Path(__file__).parent
if mode == 'recur':
    title = a[a.index('--title') + 1]
    body = pathlib.Path(a[a.index('--body-file') + 1]).read_text()
    with open(here / 'filed.md', 'a') as f:
        f.write(f'{title}\\n{body}')
    print(a[a.index('--repo') + 1])
elif mode == 'list':
    print((here / 'open.tsv').read_text(), end='')
elif mode == 'close-when-clean':
    with open(here / 'closed.txt', 'a') as f:
        f.write(a[a.index('--title') + 1] + '\\n')
"""


class FuzzRepo(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.tmp / 'cwd'
        self.cwd.mkdir()
        self.temp = self.tmp / 'runner-temp'
        self.temp.mkdir()

    def write(self, files: dict[str, str]) -> None:
        for rel, body in files.items():
            (self.cwd / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.cwd / rel).write_text(body)

    def ci_source(self, *names: str, tracker: bool = False) -> pathlib.Path:
        """A ci source holding only NAMES, so no replayed step reaches the real transport."""
        root = self.tmp / 'ci'
        (root / 'scripts').mkdir(parents=True, exist_ok=True)
        for name in names:
            (root / 'scripts' / name).symlink_to(SCRIPTS / name)
        if tracker:
            (root / 'scripts' / 'tracker_issue.py').write_text(TRACKER_STUB)
        return root

    def replay(
        self,
        job: str,
        *,
        actions_root: pathlib.Path | None = None,
        matrix: dict | None = None,
        skip: tuple[str, ...] = (),
        needs: dict | None = None,
        **env: str,
    ) -> tuple[int, dict, list[str]]:
        context = {
            'github': {
                'repository': 'cplieger/x',
                'sha': 'f00d',
                'server_url': 'https://github.com',
                'run_id': '7',
            },
            'runner': {'temp': str(self.temp)},
            'secrets': {'CI_SCHEDULE': 'tok'},
            'inputs': {'runner': ''},
            'matrix': matrix or {},
            'needs': needs or {},
        }
        (self.tmp / 'ctx.json').write_text(json.dumps(context))
        argv = ['--workflow', str(WORKFLOW), '--job', job]
        argv += ['--context', str(self.tmp / 'ctx.json'), '--cwd', str(self.cwd)]
        argv += ['--out', str(self.tmp / 'out.json')]
        argv += ['--actions-root', str(actions_root or SCRIPTS.parent)]
        for name in skip:
            argv += ['--skip', name]
        log = self.tmp / 'stub.log'
        with (
            unittest.mock.patch.dict(os.environ, {'STUB_LOG': str(log), **env}),
            redirect_stderr(io.StringIO()),
        ):
            rc = workflow_replay.main(argv)
        result = json.loads((self.tmp / 'out.json').read_text())
        return rc, result, log.read_text().splitlines() if log.exists() else []

    def test_the_plan_job_sizes_every_module_of_the_calling_repository(self):
        self.write(
            {
                'go.mod': 'module example.com/x\n\ngo 1.26\n',
                'x_test.go': 'package x\nfunc FuzzA(f *testing.F) {}\n',
                'm/go.mod': 'module example.com/x/m\n\ngo 1.26\n',
                'm/m.go': 'package m\n',
                'm/m_test.go': 'package m\nfunc FuzzM(f *testing.F) {}\n',
                'n/go.mod': 'module example.com/x/n\n\ngo 1.26\n',
                'n/n.go': 'package n\n',
            }
        )
        root = self.ci_source('fuzz-plan.sh', 'go-units.sh', 'gha-log.sh')
        rc, result, _ = self.replay('plan', actions_root=root)
        self.assertEqual(rc, 0, result.get('failed'))
        outputs = result['steps']['plan']['outputs']
        self.assertEqual(
            json.loads(outputs['shard_matrix']),
            [
                {'dir': '.', 'slug': 'root', 'shard': 0, 'shards': 1, 'time': 120},
                {'dir': 'm', 'slug': 'm', 'shard': 0, 'shards': 1, 'time': 120},
            ],
        )
        # A module with no fuzz target is sized out, and the report job downloads
        # exactly the names the shards above upload.
        self.assertEqual(outputs['artifacts'], '{fuzz-findings-root-shard0,fuzz-findings-m-shard0}')

    def test_a_shard_fuzzes_its_own_share_and_records_the_finding(self):
        self.write(
            {
                'go.mod': 'module example.com/x\n\ngo 1.26\n',
                'x_test.go': 'package x\nfunc FuzzA(f *testing.F) {}\n',
                'testdata/fuzz/FuzzA/abc': 'x',
            }
        )
        bindir = self.tmp / 'bin'
        bindir.mkdir()
        (bindir / 'go').write_text(GO_STUB)
        (bindir / 'go').chmod(0o755)
        root = self.ci_source('fuzz-run.sh', 'gha-log.sh')
        rc, result, log = self.replay(
            'fuzz',
            actions_root=root,
            matrix={'dir': '.', 'slug': 'root', 'shard': 0, 'shards': 2, 'time': 120},
            needs={
                'plan': {
                    'result': 'success',
                    'outputs': {'shard_matrix': '[{"dir": "."}]'},
                }
            },
            skip=('Set up Go', 'Upload shard findings'),
            PATH=f'{bindir}:{os.environ["PATH"]}',
        )
        self.assertEqual(rc, 0, result.get('failed'))
        # Shard 0 of 2 takes the first of the module's two targets, at the budget
        # its row carries, with the module built against its own go.mod.
        self.assertEqual(
            log,
            [
                'go list ./... ',
                'go test -list example.com/x',
                'go test -run=^$ -fuzztime=120s',
                'go list -f example.com/x',
            ],
        )
        finding = (self.temp / 'findings.txt').read_text().splitlines()
        self.assertEqual(finding, ['FuzzA|abc|testdata/fuzz/FuzzA/abc|1|eA==|.'])
        self.assertEqual((self.temp / 'broken.txt').read_text(), '')

    def report(
        self, line: str, files: dict[str, str], open_titles: tuple[str, ...]
    ) -> pathlib.Path:
        """Replays the report job on LINE's finding; returns the stub's own directory."""
        self.write({'go.mod': 'module example.com/x\n\ngo 1.26\n', **files})
        (self.temp / 'shard-findings' / 'a').mkdir(parents=True)
        (self.temp / 'shard-findings' / 'a' / 'findings.txt').write_text(
            line + '\n' if line else ''
        )
        root = self.ci_source('fuzz-report.sh', 'go-units.sh', 'gha-log.sh', tracker=True)
        (root / 'scripts' / 'open.tsv').write_text(''.join(f'1\t{t}\n' for t in open_titles))
        rc, result, _ = self.replay(
            'report',
            actions_root=root,
            skip=("Download this run's shard findings",),
            needs={'plan': {'result': 'success', 'outputs': {'artifacts': 'x'}}},
        )
        self.assertEqual(rc, 0, result.get('failed'))
        return root / 'scripts'

    def test_the_report_job_files_each_finding_against_the_calling_repository(self):
        stub = self.report('FuzzA|abc|testdata/fuzz/FuzzA/abc|1|eA==|.', {}, ())
        filed = (stub / 'filed.md').read_text()
        self.assertTrue(filed.startswith('[fuzz] FuzzA regression — abc\n'), filed)
        self.assertIn('**Target**: `FuzzA`', filed)
        self.assertIn('**Found in**: https://github.com/cplieger/x/actions/runs/7', filed)
        self.assertNotIn('Module', filed)

    def test_a_committed_seed_closes_its_own_issue(self):
        titles = ('[fuzz] FuzzA regression — abc', '[fuzz] FuzzB regression — def')
        stub = self.report('', {'testdata/fuzz/FuzzA/abc': 'seed'}, titles)
        self.assertEqual((stub / 'closed.txt').read_text(), '[fuzz] FuzzA regression — abc\n')


if __name__ == '__main__':
    unittest.main()
