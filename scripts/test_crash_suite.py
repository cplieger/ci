"""crash-suite.yaml checks a call's legs, then runs each as root, whole or recorded and sharded.

Each case replays one job with scripts/workflow_replay.py, stub `sudo`, `modprobe`, `go`,
`tar` and `zstd` binaries and the artifact steps skipped: the plan's matrices and
refusals, then a `suite`, `record` or `replay` job on one matrix entry, down to the
crashload argv, the pack and unpack, and the exit code and annotations. A record and its
replays share one runner temp directory, where the skipped steps leave the file. Each
leg-argument case must fail on a copy that word-splits or joins the arguments.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import pathlib
import re
import tempfile
import unittest
import unittest.mock
from contextlib import redirect_stderr

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
WORKFLOW = SCRIPTS.parent / '.github' / 'workflows' / 'crash-suite.yaml'

_spec = importlib.util.spec_from_file_location('workflow_replay', SCRIPTS / 'workflow_replay.py')
workflow_replay = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(workflow_replay)

# Each stub logs its name and arguments as one tab-separated line in one write, so
# the two sides of a pipe cannot interleave within a line.
LOG = 'printf -v rest "\\t%s" "$@"; printf "%s%s\\n" "$(basename "$0")" "$rest" >>"$STUB_LOG"\n'
SUDO_STUB = f'#!/usr/bin/env bash\n{LOG}exec "$@"\n'
MODPROBE_STUB = f'#!/usr/bin/env bash\n{LOG}'
# `go env GOTOOLCHAIN` answers as setup-go leaves it; crashload itself logs where it
# ran, prints one annotation of each kind and exits $GO_RC.
ERROR_LINE = '::error file=suite.go::the dm-log-writes replay lost a write'
NOTICE_LINE = '::notice::crash suite: 12 of 12 scenarios ran'
GO_STUB = f"""#!/usr/bin/env bash
if [ "$1 $2" = "env GOTOOLCHAIN" ]; then echo local; exit 0; fi
{LOG}printf 'pwd\\t%s\\nGOWORK\\t%s\\n' "$PWD" "$GOWORK" >>"$STUB_LOG"
echo '{ERROR_LINE}'
echo '{NOTICE_LINE}'
exit "$GO_RC"
"""
# Packing writes a line naming the directory it packs; unpacking logs the directory
# it unpacks into and what reached it, so a record's replay shows the round trip.
TAR_STUB = f"""#!/usr/bin/env bash
{LOG}dir= prev=
for a in "$@"; do [ "$prev" = -C ] && dir=$a; prev=$a; done
case " $* " in
*" -cf - "*) printf 'files of %s\\n' "$dir" ;;
*" -xf - "*) printf 'unpacked\\t%s\\t%s\\n' "$dir" "$(cat)" >>"$STUB_LOG" ;;
esac
"""
ZSTD_STUB = f"""#!/usr/bin/env bash
{LOG}if [ "$1" = -dc ]; then sed 's/^zstd: //' "$2"; else sed 's/^/zstd: /'; fi
"""
STUBS = {
    'sudo': SUDO_STUB,
    'modprobe': MODPROBE_STUB,
    'go': GO_STUB,
    'tar': TAR_STUB,
    'zstd': ZSTD_STUB,
}

PLAN_STEP = 'Plan the legs'
RUN_STEP = {
    'suite': 'Run the crash suite',
    'record': 'Record the leg',
    'replay': 'Replay the shard',
}
SKIP = ['Set up Go', 'Upload the record', 'Download the record']
CALL_ID = 4242
READ_ARGS = 'mapfile -t args <"$RUNNER_TEMP/crash-suite-args"'
PASS_ARGS = '"${args[@]}"'
MODULES = ['modprobe', '-a', 'dm-log-writes', 'dm-mod', 'loop']
SHARDED = {'legs': '[]', 'sharded-legs': '[["-seed","1"],["-seed","2"]]', 'shards': 3}


def load(workflow: pathlib.Path = WORKFLOW) -> dict:
    return yaml.safe_load(workflow.read_text())


def defaults() -> dict:
    """The inputs a call that sets none gets; PyYAML reads the `on` key as True."""
    wf = load()
    inputs = (wf.get('on') or wf[True])['workflow_call']['inputs']
    return {k: v.get('default') for k, v in inputs.items()}


def mutant(path: pathlib.Path, old: str, new: str) -> pathlib.Path:
    """A copy of the workflow with `old` replaced by `new` in each of the three jobs."""
    text = WORKFLOW.read_text()
    if text.count(old) != 3:
        raise AssertionError(f'{old!r} is not in crash-suite.yaml exactly three times')
    path.write_text(text.replace(old, new))
    return path


class CrashSuite(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cwd = self.tmp / 'cwd'
        (self.cwd / 'v2').mkdir(parents=True)
        self.temp = self.tmp / 'runner-temp'
        self.temp.mkdir()
        self.bindir = self.tmp / 'bin'
        self.bindir.mkdir()
        for name, body in STUBS.items():
            (self.bindir / name).write_text(body)
            (self.bindir / name).chmod(0o755)
        self.path = f'{self.bindir}:{os.environ["PATH"]}'
        self.split = mutant(
            self.tmp / 'split.yaml',
            READ_ARGS,
            'read -r -a args <<<"$(tr \'\\n\' \' \' <"$RUNNER_TEMP/crash-suite-args")"',
        )
        self.joined = mutant(self.tmp / 'joined.yaml', PASS_ARGS, '"${args[*]}"')

    def run_job(
        self,
        name: str,
        inputs: dict,
        go_rc: int = 0,
        workflow: pathlib.Path = WORKFLOW,
        **contexts,
    ) -> tuple[int, dict, list[list[str]]]:
        """Replays job `name` of a call with `inputs` on module v2; its rc, result and stub calls."""
        context = {
            'github': {'repository': 'cplieger/x', 'sha': 'f00d'},
            'inputs': {**defaults(), 'working-directory': 'v2', **inputs},
            'job': {'check_run_id': CALL_ID},
            **contexts,
        }
        (self.tmp / 'ctx.json').write_text(json.dumps(context))
        log = self.tmp / 'stub.log'
        log.unlink(missing_ok=True)
        argv = ['--workflow', str(workflow), '--job', name]
        argv += ['--context', str(self.tmp / 'ctx.json'), '--cwd', str(self.cwd)]
        argv += ['--out', str(self.tmp / 'out.json'), '--runner-temp', str(self.temp)]
        for step in SKIP:
            argv += ['--skip', step]
        env = {'STUB_LOG': str(log), 'GO_RC': str(go_rc), 'PATH': self.path}
        with unittest.mock.patch.dict(os.environ, env), redirect_stderr(io.StringIO()):
            rc = workflow_replay.main(argv)
        result = json.loads((self.tmp / 'out.json').read_text())
        calls = [line.split('\t') for line in log.read_text().splitlines()] if log.exists() else []
        return rc, result, calls

    def step_log(self, result: dict, step: str) -> str:
        return (self.temp / f'log-{result["ran"].index(step)}.txt').read_text()

    def plan(self, **inputs) -> dict:
        """The plan job's outputs for a call with `inputs`, as GitHub hands them on."""
        rc, result, calls = self.run_job('plan', inputs)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(calls, [])
        return result['outputs']

    def run_entry(self, job: str, inputs: dict, entry: dict, **kw) -> tuple[int, dict, list]:
        """Replays `job` on one entry of the matrix the plan built for `inputs`."""
        outputs = self.plan(**inputs)
        needs = {'plan': {'result': 'success', 'outputs': outputs}}
        if job == 'replay':
            needs['record'] = {'result': 'success'}
        return self.run_job(job, inputs, needs=needs, matrix=entry, **kw)

    def entry(self, job: str, inputs: dict, i: int = 0) -> dict:
        return json.loads(self.plan(**inputs)[job])[i]

    # ── What each job runs ────────────────────────────────────────────────────

    def as_root(self, *argv: str) -> list[list[str]]:
        # Root gets the PATH setup-go built, so its `go` is the stub, and the
        # toolchain choice setup-go made.
        env = ['env', f'PATH={self.path}', 'GOTOOLCHAIN=local', 'GOWORK=off']
        return [['sudo', *env, *argv], list(argv)]

    def crashload(self, *argv: str) -> list[list[str]]:
        go = ['go', 'run', './internal/crashload', *argv]
        return [*self.as_root(*go), ['pwd', str(self.cwd / 'v2')], ['GOWORK', 'off']]

    def assert_suite_ran(self, calls: list, work: str, args: tuple = ()) -> None:
        self.assertEqual(
            calls, [['sudo', *MODULES], MODULES, *self.crashload('suite', '-work', work, *args)]
        )

    def assert_recorded(self, calls: list, work: str, args: tuple = ()) -> None:
        """Loaded the modules, recorded into <work>/record, then packed that directory."""
        record = f'{work}/record'
        ran = [
            ['sudo', *MODULES],
            MODULES,
            *self.crashload('record', '-work', work, '-out', record, *args),
        ]
        self.assertEqual(calls[: len(ran)], ran)
        pack = ['tar', '--sparse', '-C', record, '-cf', '-', '.']
        self.assertEqual(
            sorted(calls[len(ran) :]), sorted([['sudo', *pack], pack, ['zstd', '-3', '-T0']])
        )

    def assert_replayed(
        self, calls: list, work: str, artifact: str, shard: str, args: tuple = ()
    ) -> None:
        """Loaded the modules, unpacked the record into <work>/record, then replayed shard `shard`."""
        record = f'{work}/record'
        made = ['install', '-d', '-m', '0700', '--', work, record]
        ran = [['sudo', *MODULES], MODULES, ['sudo', *made]]
        self.assertEqual(calls[: len(ran)], ran)
        here = self.cwd / 'v2' / work
        self.assertEqual(
            [oct(d.stat().st_mode & 0o777) for d in (here, here / 'record')], ['0o700'] * 2
        )
        unpack = ['tar', '--sparse', '-xf', '-', '-C', record]
        self.assertEqual(
            sorted(calls[len(ran) : len(ran) + 4]),
            sorted(
                [
                    ['zstd', '-dc', str(self.temp / artifact)],
                    ['sudo', *unpack],
                    unpack,
                    ['unpacked', record, f'files of {record}'],
                ]
            ),
        )
        self.assertEqual(
            calls[len(ran) + 4 :],
            self.crashload('replay', '-work', work, '-in', record, '-shard', shard, *args),
        )

    def test_every_directory_a_job_makes_is_made_at_0700(self):
        # crashload checks the directories it is handed as private.
        runs = [s.get('run', '') for job in load()['jobs'].values() for s in job['steps']]
        lines = [ln.strip() for run in runs for ln in run.splitlines()]
        lines = [ln for ln in lines if not ln.startswith('#')]
        makes = [ln for ln in lines if re.search(r'\bmkdir\b|\binstall\s+-d\b', ln)]
        self.assertTrue(makes)
        self.assertEqual([ln for ln in makes if ' -m 0700 ' not in ln], [])

    # ── The plan ──────────────────────────────────────────────────────────────

    def test_a_default_call_plans_one_suite_leg_and_no_record_or_replay(self):
        self.assertEqual(
            self.plan(),
            {
                'legs': '[[]]',
                'record': '[]',
                'replay': '[]',
                'max-parallel': '256',
                'retention-days': '1',
            },
        )

    def test_a_sharded_call_plans_one_record_and_shards_replays_per_leg(self):
        plan = self.plan(legs='[]', **{'sharded-legs': '[["-seed","1"],["-seed","2"]]'}, shards=2)
        self.assertEqual(json.loads(plan['legs']), [])

        def leg(seed: str, index: int) -> dict:
            return {
                'leg': ['-seed', seed],
                'index': index,
                'count': 2,
                'artifact': f'crash-record-{CALL_ID}-{index}.tar.zst',
            }

        self.assertEqual(
            json.loads(plan['record']),
            [{'name': 'record -seed 1', **leg('1', 0)}, {'name': 'record -seed 2', **leg('2', 1)}],
        )
        self.assertEqual(
            json.loads(plan['replay']),
            [
                {'name': f'replay -seed {seed} {i}/2', 'shard': i, 'shards': 2, **leg(seed, index)}
                for index, seed in enumerate(('1', '2'))
                for i in (1, 2)
            ],
        )

    def test_a_mixed_call_plans_its_whole_legs_beside_its_sharded_ones(self):
        plan = self.plan(legs='[["-controls-only"]]', **{'sharded-legs': '[[]]'}, shards=3)
        self.assertEqual(json.loads(plan['legs']), [['-controls-only']])
        sharded = {
            'leg': [],
            'index': 0,
            'count': 1,
            'artifact': f'crash-record-{CALL_ID}-0.tar.zst',
        }
        self.assertEqual(json.loads(plan['record']), [{'name': 'record', **sharded}])
        self.assertEqual(
            json.loads(plan['replay']),
            [{'name': f'replay {i}/3', 'shard': i, 'shards': 3, **sharded} for i in (1, 2, 3)],
        )

    def test_shards_needs_no_value_when_nothing_is_sharded(self):
        self.assertEqual(self.plan(shards=1)['replay'], '[]')

    def test_max_parallel_caps_each_matrix_and_0_plans_no_cap(self):
        declared = (load().get('on') or load()[True])['workflow_call']['inputs']['max-parallel']
        self.assertEqual((declared['type'], declared['default']), ('number', 0))
        jobs = load()['jobs']
        for cap, planned in ((0, 256), (1, 1), (4, 4), (256, 256)):
            outputs = self.plan(**SHARDED, **{'max-parallel': cap})
            scope = workflow_replay.Scope({'needs': {'plan': {'outputs': outputs}}}, {}, [])
            for job in RUN_STEP:
                with self.subTest(cap=cap, job=job):
                    text = jobs[job]['strategy']['max-parallel']
                    expr = workflow_replay.WHOLE_EXPR.fullmatch(text).group(1)
                    self.assertEqual(scope.evaluate(expr), planned)

    def test_the_plan_asks_a_retention_that_lasts_until_the_last_replay_can_start(self):
        two_by_six = {'legs': '[]', 'sharded-legs': '[["-seed","1"],["-seed","2"]]', 'shards': 6}
        cases = (
            ({**SHARDED}, '1'),
            ({**SHARDED, 'max-parallel': 6}, '1'),
            ({**SHARDED, 'max-parallel': 1}, '2'),
            ({**two_by_six, 'max-parallel': 4, 'timeout-minutes': 300}, '2'),
            ({**two_by_six, 'max-parallel': 2, 'timeout-minutes': 300}, '3'),
            ({**two_by_six, 'max-parallel': 1, 'timeout-minutes': 300}, '4'),
            ({'sharded-legs': '[[]]', 'shards': 3, 'max-parallel': 1, 'timeout-minutes': 720}, '2'),
            ({'sharded-legs': '[[]]', 'shards': 4, 'max-parallel': 1, 'timeout-minutes': 720}, '3'),
            # Two more record waves first.
            (
                {
                    'sharded-legs': '[[],[],[]]',
                    'shards': 2,
                    'max-parallel': 1,
                    'timeout-minutes': 720,
                },
                '5',
            ),
            # Neither wave count may round down: three record and eight replay waves.
            (
                {
                    'sharded-legs': json.dumps([[]] * 5),
                    'shards': 3,
                    'max-parallel': 2,
                    'timeout-minutes': 180,
                },
                '3',
            ),
            ({'legs': json.dumps([[]] * 9), 'max-parallel': 1, 'timeout-minutes': 300}, '1'),
        )
        for inputs, days in cases:
            with self.subTest(inputs=inputs):
                self.assertEqual(self.plan(**inputs)['retention-days'], days)

    def test_the_matrix_limit_holds_at_256_jobs(self):
        self.assertEqual(len(json.loads(self.plan(legs=json.dumps([[]] * 256))['legs'])), 256)
        replay = self.plan(legs='[]', **{'sharded-legs': '[[],[]]'}, shards=128)['replay']
        self.assertEqual(len(json.loads(replay)), 256)

    REFUSED = (
        ({'legs': 'nope'}, 'legs is not JSON'),
        ({'legs': '{}'}, 'legs is an object, not an array'),
        ({'legs': '[[], "-seed"]'}, 'legs[1] is a string, not an array'),
        ({'legs': '[[], ["-seed", 1]]'}, 'legs[1][1] is a number, not a string'),
        ({'legs': '[[], ["-seed", ""]]'}, 'legs[1][1] is empty'),
        ({'legs': json.dumps([[], ['-label', 'two\nlines']])}, 'legs[1][1] holds a newline or NUL'),
        ({'legs': json.dumps([[], ['-label', 'a\x00b']])}, 'legs[1][1] holds a newline or NUL'),
        ({'sharded-legs': '[', 'shards': 2}, 'sharded-legs is not JSON'),
        ({'sharded-legs': '"-seed"', 'shards': 2}, 'sharded-legs is a string, not an array'),
        ({'sharded-legs': '[null]', 'shards': 2}, 'sharded-legs[0] is a null, not an array'),
        (
            {'sharded-legs': '[["-seed", true]]', 'shards': 2},
            'sharded-legs[0][1] is a boolean, not a string',
        ),
        ({'sharded-legs': '[["-seed", ""]]', 'shards': 2}, 'sharded-legs[0][1] is empty'),
        (
            {'sharded-legs': json.dumps([['a\nb']]), 'shards': 2},
            'sharded-legs[0][0] holds a newline or NUL',
        ),
        ({'legs': '[]'}, 'legs and sharded-legs are both empty'),
        ({'legs': '[]', 'sharded-legs': '[]', 'shards': 4}, 'legs and sharded-legs are both empty'),
        ({'sharded-legs': '[[]]'}, 'shards is 0, not an integer of at least 2'),
        ({'sharded-legs': '[[]]', 'shards': 1}, 'shards is 1, not an integer of at least 2'),
        ({'sharded-legs': '[[]]', 'shards': 2.5}, 'shards is 2.5, not an integer of at least 2'),
        ({'max-parallel': -1}, 'max-parallel is -1, not an integer from 0 to 256'),
        ({'max-parallel': 1.5}, 'max-parallel is 1.5, not an integer from 0 to 256'),
        ({'max-parallel': 257}, 'max-parallel is 257, not an integer from 0 to 256'),
        ({'max-parallel': ''}, 'max-parallel is , not an integer from 0 to 256'),
        ({'timeout-minutes': 0}, 'timeout-minutes is 0, not an integer of at least 1'),
        ({'timeout-minutes': -120}, 'timeout-minutes is -120, not an integer of at least 1'),
        ({'timeout-minutes': 1.5}, 'timeout-minutes is 1.5, not an integer of at least 1'),
        ({'legs': json.dumps([[]] * 257)}, 'legs make 257 jobs, over the 256 jobs one matrix runs'),
        (
            {'sharded-legs': '[[],[]]', 'shards': 129},
            'sharded-legs and shards make 258 jobs, over the 256 jobs one matrix runs',
        ),
        # Refused before any matrix is built, so a huge count costs nothing.
        (
            {'sharded-legs': '[[]]', 'shards': 10**9},
            'sharded-legs and shards make 1000000000 jobs, over the 256 jobs one matrix runs',
        ),
    )

    def test_a_sharded_call_with_no_check_run_id_is_refused_and_a_default_one_is_not(self):
        rc, result, calls = self.run_job('plan', {'sharded-legs': '[[]]', 'shards': 2}, job={})
        self.assertEqual(rc, 1)
        self.assertEqual(calls, [])
        self.assertEqual(
            self.step_log(result, PLAN_STEP),
            '::error::the job context carries no check_run_id to name the record artifact\n',
        )
        rc, result, _ = self.run_job('plan', {}, job={})
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(result['outputs']['record'], '[]')

    def test_a_rerun_plan_names_every_record_artifact_anew(self):
        # A whole-run rerun gives plan a new check run id, so its replays never
        # download an earlier attempt's record.
        rc, result, _ = self.run_job('plan', SHARDED, job={'check_run_id': CALL_ID + 1})
        self.assertEqual(rc, 0, result.get('failed'))
        for job in ('record', 'replay'):
            self.assertEqual(
                {e['artifact'] for e in json.loads(result['outputs'][job])},
                {f'crash-record-{CALL_ID + 1}-{i}.tar.zst' for i in (0, 1)},
            )

    def test_a_bad_call_is_refused_by_the_plan_naming_what_is_wrong(self):
        for inputs, why in self.REFUSED:
            with self.subTest(inputs=inputs):
                rc, result, calls = self.run_job('plan', inputs)
                self.assertEqual(rc, 1)
                self.assertIn(f'step {PLAN_STEP!r} exited 1', result['failed'])
                self.assertEqual(calls, [])
                self.assertEqual(self.step_log(result, PLAN_STEP), f'::error::{why}\n')

    # ── Which jobs run ────────────────────────────────────────────────────────

    def needs(self, outputs: dict, record: str) -> dict:
        return {'plan': {'result': 'success', 'outputs': outputs}, 'record': {'result': record}}

    def test_a_default_call_runs_the_suite_job_as_before_and_no_record_or_replay(self):
        outputs = self.plan()
        (leg,) = json.loads(outputs['legs'])
        rc, result, calls = self.run_job(
            'suite',
            {},
            needs=self.needs(outputs, 'skipped'),
            matrix={'leg': leg},
            strategy={'job-index': 0, 'job-total': 1},
        )
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'))
        name = load()['jobs']['suite']['name']
        self.assertEqual(
            workflow_replay.Scope({'matrix': {'leg': leg}}, {}, []).render(name), 'suite'
        )
        for job, record in (('record', 'success'), ('replay', 'skipped')):
            with self.subTest(job=job):
                _, result, calls = self.run_job(job, {}, needs=self.needs(outputs, record))
                self.assertTrue(result['skipped'])
                self.assertEqual(calls, [])

    def test_a_call_that_shards_every_leg_runs_no_suite_job(self):
        inputs = {'legs': '[]', 'sharded-legs': '[[]]', 'shards': 2}
        _, result, calls = self.run_job(
            'suite', inputs, needs=self.needs(self.plan(**inputs), 'success')
        )
        self.assertTrue(result['skipped'])
        self.assertEqual(calls, [])

    def test_a_failed_record_still_starts_its_replays_and_a_refused_call_starts_none(self):
        workflow, outputs = load(), self.plan(**SHARDED)
        for plan, record, runs in (
            ('success', 'success', True),
            ('success', 'failure', True),
            ('failure', 'skipped', False),
        ):
            with self.subTest(plan=plan, record=record):
                needs = {
                    'plan': {'result': plan, 'outputs': outputs if plan == 'success' else {}},
                    'record': {'result': record},
                }
                self.assertIs(
                    workflow_replay.job_condition(workflow, 'replay', {'needs': needs}, []), runs
                )

    def test_a_record_or_replay_job_is_named_by_its_matrix_entry(self):
        jobs = load()['jobs']
        for job in ('record', 'replay'):
            with self.subTest(job=job):
                entry = {'name': f'{job} -seed 1'}
                self.assertEqual(
                    workflow_replay.Scope({'matrix': entry}, {}, []).render(jobs[job]['name']),
                    entry['name'],
                )

    # ── The suite job ─────────────────────────────────────────────────────────

    def run_suite(
        self,
        work_dir: str,
        go_rc: int = 0,
        leg: object = None,
        index: int = 0,
        total: int = 1,
        workflow=WORKFLOW,
    ):
        legs = [[] if leg is None else leg] * total
        return self.run_job(
            'suite',
            {'work-dir': work_dir},
            go_rc,
            workflow,
            needs=self.needs({'legs': json.dumps(legs), 'record': '[]', 'replay': '[]'}, 'skipped'),
            matrix={'leg': legs[index]},
            strategy={'job-index': index, 'job-total': total},
        )

    def test_a_failing_suite_fails_the_job_with_its_annotations_intact(self):
        rc, result, calls = self.run_suite('', go_rc=3)
        self.assertEqual(rc, 1)
        self.assertIn("step 'Run the crash suite' exited 3", result['failed'])
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'))
        self.assertEqual(
            self.step_log(result, RUN_STEP['suite']).splitlines(), [ERROR_LINE, NOTICE_LINE]
        )

    def test_a_passing_suite_passes_the_job_in_a_relative_work_dir(self):
        rc, result, calls = self.run_suite('rel/work')
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_suite_ran(calls, 'rel/work')
        self.assertEqual(
            self.step_log(result, RUN_STEP['suite']).splitlines(), [ERROR_LINE, NOTICE_LINE]
        )

    def test_each_leg_gets_its_own_index_on_a_caller_set_work_dir(self):
        _, _, calls = self.run_suite('rel/work', index=2, total=3)
        self.assert_suite_ran(calls, 'rel/work-2')
        _, _, calls = self.run_suite('', index=2, total=3)
        self.assert_suite_ran(calls, str(self.temp / 'crash-suite'))

    # ── The record and replay jobs ────────────────────────────────────────────

    def test_a_record_job_records_its_leg_and_packs_the_record_for_upload(self):
        entry = self.entry('record', SHARDED, 1)
        rc, result, calls = self.run_entry('record', SHARDED, entry)
        self.assertEqual(rc, 0, result.get('failed'))
        work = str(self.temp / 'crash-suite')
        self.assert_recorded(calls, work, ('-seed', '2'))
        self.assertEqual(
            (self.temp / entry['artifact']).read_text(), f'zstd: files of {work}/record\n'
        )
        self.assertEqual(result['ran'][-1], 'Upload the record (skipped)')

    def test_the_skipped_artifact_steps_upload_and_download_the_file_the_jobs_use(self):
        jobs = load()['jobs']
        for inputs, days in (({**SHARDED}, '1'), ({**SHARDED, 'max-parallel': 1}, '2')):
            entry = self.entry('replay', inputs, 4)
            contexts = {
                'matrix': entry,
                'runner': {'temp': str(self.temp)},
                'needs': {'plan': {'outputs': self.plan(**inputs)}},
            }
            scope = workflow_replay.Scope(contexts, {}, [])

            def step(job: str, name: str, scope=scope) -> dict:
                (found,) = [s for s in jobs[job]['steps'] if s.get('name') == name]
                return {k: scope.render(v) for k, v in found['with'].items()}

            with self.subTest(inputs=inputs):
                self.assertEqual(
                    step('record', 'Upload the record'),
                    {
                        'name': entry['artifact'],
                        'path': str(self.temp / entry['artifact']),
                        'archive': 'false',
                        'retention-days': days,
                        'overwrite': 'true',
                        'if-no-files-found': 'error',
                    },
                )
                self.assertEqual(
                    step('replay', 'Download the record'),
                    {'name': entry['artifact'], 'path': str(self.temp)},
                )

    def test_a_replay_job_unpacks_its_leg_s_record_and_replays_its_shard(self):
        work = str(self.temp / 'crash-suite')
        record = self.entry('record', SHARDED, 1)
        self.run_entry('record', SHARDED, record)
        entry = self.entry('replay', SHARDED, 4)
        self.assertEqual(entry['artifact'], record['artifact'])
        rc, result, calls = self.run_entry('replay', SHARDED, entry)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_replayed(calls, work, entry['artifact'], '2/3', ('-seed', '2'))

    def test_a_sharded_leg_gets_its_own_index_on_a_caller_set_work_dir(self):
        inputs = {**SHARDED, 'work-dir': 'rel/work'}
        rc, result, calls = self.run_entry('record', inputs, self.entry('record', inputs, 1))
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_recorded(calls, 'rel/work-1', ('-seed', '2'))
        entry = self.entry('replay', inputs, 3)
        rc, result, calls = self.run_entry('replay', inputs, entry)
        self.assertEqual(rc, 0, result.get('failed'))
        self.assert_replayed(calls, 'rel/work-1', entry['artifact'], '1/3', ('-seed', '2'))
        # One sharded leg keeps the caller's directory as given.
        inputs = {'sharded-legs': '[[]]', 'shards': 2, 'work-dir': 'rel/work'}
        _, _, calls = self.run_entry('record', inputs, self.entry('record', inputs))
        self.assert_recorded(calls, 'rel/work')

    def test_a_failing_record_fails_the_job_before_it_packs_anything(self):
        rc, result, calls = self.run_entry(
            'record', SHARDED, self.entry('record', SHARDED), go_rc=3
        )
        self.assertEqual(rc, 1)
        self.assertIn("step 'Record the leg' exited 3", result['failed'])
        work = str(self.temp / 'crash-suite')
        ran = [
            ['sudo', *MODULES],
            MODULES,
            *self.crashload('record', '-work', work, '-out', f'{work}/record', '-seed', '1'),
        ]
        self.assertEqual(calls, ran)
        self.assertEqual(
            self.step_log(result, RUN_STEP['record']).splitlines(), [ERROR_LINE, NOTICE_LINE]
        )

    def test_a_failing_replay_fails_the_job_with_its_annotations_intact(self):
        entry = self.entry('replay', SHARDED)
        (self.temp / entry['artifact']).write_text('zstd: files of a record\n')
        rc, result, _ = self.run_entry('replay', SHARDED, entry, go_rc=3)
        self.assertEqual(rc, 1)
        self.assertIn("step 'Replay the shard' exited 3", result['failed'])
        self.assertEqual(
            self.step_log(result, RUN_STEP['replay']).splitlines(), [ERROR_LINE, NOTICE_LINE]
        )

    # ── Leg arguments, on each job ────────────────────────────────────────────

    def check_leg(self, job: str, leg: list[str], workflow: pathlib.Path) -> None:
        """Runs `leg` on `job` of `workflow` and fails unless crashload got exactly its words."""
        work = str(self.temp / 'crash-suite')
        if job == 'suite':
            rc, result, calls = self.run_suite('', leg=leg, workflow=workflow)
            self.assertEqual(rc, 0, result.get('failed'))
            self.assert_suite_ran(calls, work, tuple(leg))
            return
        inputs = {'legs': '[]', 'sharded-legs': json.dumps([leg]), 'shards': 2}
        entry = self.entry(job, inputs, 1 if job == 'replay' else 0)
        if job == 'replay':
            (self.temp / entry['artifact']).write_text(f'zstd: files of {work}/record\n')
        rc, result, calls = self.run_entry(job, inputs, entry, workflow=workflow)
        self.assertEqual(rc, 0, result.get('failed'))
        if job == 'record':
            self.assert_recorded(calls, work, tuple(leg))
        else:
            self.assert_replayed(calls, work, entry['artifact'], '2/2', tuple(leg))

    LEGS = (
        ('default', [], 'joined'),
        ('words', ['-seed', '1'], 'joined'),
        ('space', ['-label', 'two words'], 'split'),
    )

    def test_each_job_hands_crashload_exactly_its_leg_s_words(self):
        for job in RUN_STEP:
            for label, leg, _ in self.LEGS:
                with self.subTest(job=job, case=label):
                    self.check_leg(job, leg, WORKFLOW)

    def test_each_leg_case_fails_on_a_copy_that_splits_or_joins_the_arguments(self):
        for job in RUN_STEP:
            for label, leg, copy in self.LEGS:
                workflow = getattr(self, copy)
                with (
                    self.subTest(job=job, case=label, copy=workflow.name),
                    self.assertRaises(AssertionError),
                ):
                    self.check_leg(job, leg, workflow)


if __name__ == '__main__':
    unittest.main()
