"""monthly.yaml starts one run a Thursday, the first in its list still owed this month.

The start job is replayed with a stub `gh` that answers each workflow's runs from a
fixture through the real jq, so the step's own query decides.
"""

from __future__ import annotations

import io
import json
import os
import pathlib
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr

import gh_stub
import workflow_replay
import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
WORKFLOWS = SCRIPTS.parent / '.github' / 'workflows'
MONTHLY = WORKFLOWS / 'monthly.yaml'
GO, WEB, LINKS = 'weekly-gremlins', 'weekly-stryker', 'weekly-links'
GH = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >>"$STUB_LOG"
case "$2" in
  */runs\?*)
    name=${2%%.yaml/*}
    name=${name##*/}
    [ "${FAIL:-}" != "$name" ] || { echo 'gh: Not Found (HTTP 404)' >&2; exit 1; }
    jq -r "$4" "$RUNS/$name.json" ;;
esac
"""
# The step runs on 21 January 2027.
DATE = '#!/usr/bin/env bash\nPATH=${PATH#*:} exec date -d 2027-01-21 "$@"\n'


def run(minutes: int, conclusion: str = 'failure', title: str = 'Monthly x') -> dict:
    end = f'2027-01-07T{8 + minutes // 60:02d}:{minutes % 60:02d}:00Z'
    return {
        'display_title': title,
        'conclusion': conclusion,
        'created_at': '2027-01-07T08:00:00Z',
        'run_started_at': '2027-01-07T08:00:00Z',
        'updated_at': end,
    }


FULL = run(600)
DECEMBER = {**FULL, 'created_at': '2026-12-31T08:00:00Z'}
# The hour of waiting for GitHub's request limit, and then red.
AT_ONCE = run(75)


class Monthly(unittest.TestCase):
    def start(
        self, runs: dict[str, list[dict]], december: tuple[str, ...] = (GO, WEB, LINKS), **env: str
    ) -> tuple[int, list[str]]:
        """The step's exit and the workflows it started, given this month's RUNS and
        the names that had a full run in DECEMBER."""
        tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / 'bin').mkdir()
        gh_stub.install(tmp / 'bin', GH)
        (tmp / 'bin' / 'date').write_text(DATE)
        (tmp / 'bin' / 'date').chmod(0o755)
        for name in (GO, WEB, LINKS):
            listed = runs.get(name, []) + [DECEMBER] * (name in december)
            (tmp / f'{name}.json').write_text(json.dumps({'workflow_runs': listed}))
        github = {'token': 't', 'ref_name': 'main', 'repository': 'cplieger/ci'}
        (tmp / 'ctx.json').write_text(json.dumps({'github': github}))
        (tmp / 'cwd').mkdir()
        (tmp / 'cwd' / 'scripts').symlink_to(SCRIPTS)
        argv = ['--workflow', str(MONTHLY), '--job', 'start', '--context', str(tmp / 'ctx.json')]
        argv += ['--cwd', str(tmp / 'cwd'), '--out', str(tmp / 'out.json')]
        environ = {
            'PATH': f'{tmp / "bin"}:{os.environ["PATH"]}',
            'STUB_LOG': str(tmp / 'log'),
            'RUNS': str(tmp),
            'GITHUB_REPOSITORY': 'cplieger/ci',
            **env,
        }
        with unittest.mock.patch.dict(os.environ, environ), redirect_stderr(io.StringIO()):
            rc = workflow_replay.main(argv)
        calls = (tmp / 'log').read_text().splitlines()
        self.assertEqual(
            sum('.yaml/runs?' in c for c in calls),
            sum('.yaml/runs?branch=main&' in c for c in calls),
        )
        started = [c for c in calls if '/dispatches' in c]
        for call in started:
            self.assertTrue(call.endswith('.yaml/dispatches -f ref=main'), call)
        return rc, [pathlib.PurePath(c.split('.yaml')[0]).name for c in started]

    def test_each_thursday_starts_the_next_run_the_month_still_owes(self):
        for runs, want in (
            ({}, [GO]),
            ({GO: [FULL]}, [WEB]),
            ({GO: [FULL], WEB: [run(3, 'success')]}, [LINKS]),
            ({GO: [FULL], WEB: [FULL], LINKS: [FULL]}, []),
        ):
            with self.subTest(runs=list(runs)):
                self.assertEqual(self.start(runs), (0, want))

    def test_a_start_that_failed_at_once_comes_again_after_the_others(self):
        self.assertEqual(self.start({GO: [AT_ONCE]}), (0, [WEB]))
        self.assertEqual(self.start({GO: [AT_ONCE], WEB: [FULL], LINKS: [FULL]}), (0, [GO]))
        self.assertEqual(self.start({GO: [FULL, AT_ONCE], WEB: [FULL], LINKS: [FULL]}), (0, []))

    def test_a_run_limited_to_some_repositories_is_not_the_month_s_run(self):
        self.assertEqual(self.start({GO: [run(600, 'success', 'Monthly x (access)')]}), (0, [GO]))

    def test_a_run_last_month_never_had_turns_it_red_until_it_had_its_turn(self):
        self.assertEqual(self.start({GO: [FULL]}, december=(GO, LINKS)), (1, [WEB]))
        self.assertEqual(self.start({GO: [FULL], WEB: [AT_ONCE]}, december=(GO,)), (1, [LINKS]))
        self.assertEqual(self.start({GO: [FULL], WEB: [FULL]}, december=(GO, LINKS)), (0, [LINKS]))

    def test_a_listing_that_cannot_be_read_starts_nothing_and_fails(self):
        self.assertEqual(self.start({}, FAIL=WEB), (1, []))

    def test_every_run_it_starts_marks_a_limited_run_in_its_title_and_has_no_schedule(self):
        for name in (GO, WEB, LINKS):
            with self.subTest(name):
                workflow = yaml.safe_load((WORKFLOWS / f'{name}.yaml').read_text())
                # YAML reads the key `on` as true.
                self.assertEqual(set(workflow[True]), {'workflow_dispatch'})
                self.assertIn("inputs.only && format(' ({0})', inputs.only)", workflow['run-name'])
                self.assertEqual(
                    workflow['jobs']['notify']['with']['watched-minutes'],
                    '${{ inputs.only && 30 || 0 }}',
                )


if __name__ == '__main__':
    unittest.main()
