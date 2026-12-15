"""measurement.mint()'s eight invariants, one case per invariant, plus the record no hand can build.

Each case starts from one honest week (two attempts of two shards, one module,
one judged mutant identity) and breaks exactly one thing, so the reason a case
asserts is the reason its own breach produces. The last two cases assert that one
call collects every violated invariant and that Measurement's own constructor
refuses the same way mint() does.
"""

from __future__ import annotations

import pathlib
import sys
import unittest

SCRIPTS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))

import measurement  # noqa: E402

SHA = '0123456789abcdef0123456789abcdef01234567'
OTHER_SHA = 'fedcba9876543210fedcba9876543210fedcba98'
GRID = [
    {'repo': 'deadset-go', 'attempt': n, 'shard': i, 'shards': 2, 'sha': SHA}
    for n in (1, 2)
    for i in (1, 2)
]


def module_row(dir_: str = '.', killed: int = 2, lived: int = 1, **over: object) -> dict:
    row = {
        'dir': dir_,
        'mutants_total': killed + lived,
        'mutants_killed': killed,
        'mutants_lived': lived,
        'mutants_not_covered': 0,
        'mutants_not_viable': 0,
        'mutants_timed_out': 0,
        'mutants_run_timed_out': 0,
        'test_efficacy': 66.6667,
        'mutations_coverage': 100.0,
        'timeout_policy': 'suite-coef3',
    }
    return row | over


def artifact(
    attempt: int, shard: int, *, modules: list[dict] | None = None, **meta: object
) -> dict:
    name = f'a{attempt}{shard}.go'
    return {
        'meta': {'repo': 'deadset-go', 'attempt': str(attempt), 'shard': str(shard), 'shards': '2',
                 'sha': SHA} | meta,
        'result': {
            'modules': [module_row()] if modules is None else modules,
            'files': [
                {
                    'file_name': name,
                    'mutations': [
                        {'status': 'KILLED', 'line': 3, 'column': 5, 'type': 'ARITHMETIC_BASE'}
                    ],
                }
            ],
        },
    }  # fmt: skip


def week(**over: object) -> dict:
    """One honest week's mint() inputs, with OVER replacing whichever of them a case breaks."""
    return {
        'repo': 'deadset-go',
        'sha': SHA,
        'expected': ['.'],
        'refused': [],
        'grid': GRID,
        'artifacts': [artifact(n, i) for n in (1, 2) for i in (1, 2)],
        'observed': {'.': 'success'},
        'ledgers': {'.': {'passes': 1, 'rows': [(1, 'report')], 'cover': ('covered', 'set')}},
    } | over


class Honest(unittest.TestCase):
    def test_an_honest_week_mints_a_record_of_its_own_values(self):
        got = measurement.mint(**week())
        self.assertEqual(got.repo, 'deadset-go')
        self.assertEqual(got.sha, SHA)
        self.assertEqual(got.expected, frozenset({'.'}))
        self.assertEqual(got.grid, frozenset({('1', 1, 2), ('1', 2, 2), ('2', 1, 2), ('2', 2, 2)}))
        self.assertEqual(got.judged, {'.': 12})
        self.assertEqual(got.attempts, 2)

    def test_a_week_of_one_unsharded_attempt_mints_a_record(self):
        got = measurement.mint(
            **week(
                grid=[{'repo': 'deadset-go', 'attempt': 1}],
                artifacts=[
                    {'meta': {'attempt': '1', 'sha': SHA}, 'result': artifact(1, 1)['result']}
                ],
            )
        )
        self.assertEqual(got.grid, frozenset({('1', 1, 1)}))
        self.assertEqual((got.attempts, got.judged), (1, {'.': 3}))


class Invariants(unittest.TestCase):
    def refuse(self, **over: object) -> tuple[str, ...]:
        """The reasons mint() raises for a week OVER breaks, and nothing else."""
        with self.assertRaises(measurement.Unmeasured) as caught:
            measurement.mint(**week(**over))
        return caught.exception.reasons

    def test_r1_refuses_a_missing_a_repeated_and_an_unplanned_leg(self):
        kept = [artifact(1, 1), artifact(1, 2), artifact(2, 1)]
        self.assertIn(
            'attempt 2 shard 2 of 2 was planned and no artifact of it arrived.',
            self.refuse(artifacts=kept),
        )
        self.assertIn(
            'attempt 2 shard 1 of 2 arrived 2 times, so which of them ran is unknown.',
            self.refuse(artifacts=[*kept, artifact(2, 1), artifact(2, 2)]),
        )
        self.assertIn(
            'an artifact arrived for attempt 3 shard 1 of 2, which this week never planned.',
            self.refuse(artifacts=[*kept, artifact(2, 2), artifact(3, 1)]),
        )

    def test_r1_counts_no_attempt_whose_shard_never_arrived(self):
        reasons = self.refuse(artifacts=[artifact(1, 1), artifact(1, 2), artifact(2, 1)])
        self.assertEqual(
            [r for r in reasons if 'no artifact of it arrived' in r],
            ['attempt 2 shard 2 of 2 was planned and no artifact of it arrived.'],
        )

    def test_r2_refuses_an_artifact_of_another_commit_and_one_naming_none(self):
        arts = [artifact(n, i) for n in (1, 2) for i in (1, 2)]
        moved = [*arts[:3], artifact(2, 2, sha=OTHER_SHA)]
        self.assertIn(
            f'attempt 2 shard 2 of 2 records commit {OTHER_SHA}, not the {SHA} the plan job '
            'prepared.',
            self.refuse(artifacts=moved),
        )
        bare = dict(artifact(2, 2))
        bare['meta'] = {k: v for k, v in bare['meta'].items() if k != 'sha'}
        self.assertIn(
            f'attempt 2 shard 2 of 2 records commit None, not the {SHA} the plan job prepared.',
            self.refuse(artifacts=[*arts[:3], bare]),
        )

    def test_r3_refuses_an_extra_module_as_fatally_as_a_missing_one(self):
        extra = [
            artifact(n, i, modules=[module_row(), module_row('tools')])
            for n in (1, 2)
            for i in (1, 2)
        ]
        self.assertIn(
            'module `tools` reported a result and this week never expected it.',
            self.refuse(artifacts=extra),
        )
        self.assertIn(
            'module `tools` was expected and reported no result.',
            self.refuse(expected=['.', 'tools']),
        )

    def test_r4_refuses_a_module_whose_only_mutants_are_not_covered(self):
        rows = [
            artifact(n, i, modules=[module_row(killed=0, lived=0, mutants_not_covered=7)])
            for n in (1, 2)
            for i in (1, 2)
        ]
        # R4 answers per attempt: an attempt that judged none of a module's
        # mutants measured it in name only, whatever its siblings did.
        self.assertEqual(
            self.refuse(artifacts=rows),
            tuple(
                f'module `.` judged no mutant in attempt {n}, so its directory name is all that '
                'shows that attempt measured it.'
                for n in (1, 2)
            ),
        )

    def test_r4_refuses_a_counter_that_is_no_count(self):
        """Every counter the merge reports is required: a row missing one is no report.

        A module row whose own total or timed-out count is absent was not reported
        at all, and summing its two judged counters would publish that as a
        measured number.
        """
        for label, over in (
            ('a judged counter', {'mutants_lived': None}),
            ('the total', {'mutants_total': None}),
            ('the timed-out count', {'mutants_timed_out': None}),
            ('the run-timed-out count', {'mutants_run_timed_out': None}),
        ):
            with self.subTest(label):
                rows = [artifact(1, 1, modules=[module_row(**over)])]
                got = self.refuse(
                    artifacts=[rows[0], artifact(1, 2), artifact(2, 1), artifact(2, 2)]
                )
                self.assertTrue(
                    any(
                        r.startswith('module `.` of attempt 1 shard 1 of 2 counts ')
                        and r.endswith('which is unknown rather than zero.')
                        for r in got
                    ),
                    got,
                )

    def test_r5_keeps_each_refused_module_s_own_reason_and_refuses_a_string_list(self):
        reason = 'its go.mod is no regular file at the pinned commit'
        self.assertIn(
            f'module `tools` was refused before it ran, so this week measures less than the '
            f'repository: {reason}',
            self.refuse(refused=[{'dir': 'tools', 'reason': reason}]),
        )
        self.assertIn(
            "the refusal list reads ['tools'], not the {dir, reason} objects the plan job writes, "
            'so what this week left out cannot be named.',
            self.refuse(refused=['tools']),
        )

    def test_r5_escapes_a_measured_repository_s_own_directory_in_its_reason(self):
        reasons = self.refuse(refused=[{'dir': 'tools\n::error::x', 'reason': 'no go.mod'}])
        self.assertIn('module `tools\\n::error::x` was refused before it ran', reasons[0])
        self.assertNotIn('\n', reasons[0])

    def test_r6_refuses_a_module_the_host_never_saw_succeed(self):
        self.assertIn(
            'module `.` carries the host-observed status infrastructure, so no result of it is a '
            'measurement.',
            self.refuse(observed={'.': 'infrastructure'}),
        )
        self.assertIn(
            'module `.` carries the host-observed status None, so no result of it is a measurement.',
            self.refuse(observed={}),
        )

    def test_r6_refuses_a_mutant_identity_outside_every_observed_module(self):
        arts = [artifact(n, i, modules=[module_row('tools')]) for n in (1, 2) for i in (1, 2)]
        reasons = self.refuse(
            expected=['tools'],
            artifacts=arts,
            observed={'tools': 'success'},
            ledgers={'tools': {'passes': 1, 'rows': [(1, 'report')], 'cover': ('covered', 'set')}},
        )
        self.assertIn(
            'attempt 1 shard 1 of 2 judged mutants of `a11.go`, which belongs to no module whose '
            'run the host saw complete.',
            reasons,
        )

    def test_r7_refuses_two_outcomes_for_one_ordinal_and_an_ordinal_with_none(self):
        self.assertIn(
            "module `.` pass 1 reached 2 terminal outcome(s) ['report', 'unknown'], not the one a "
            'pass has.',
            self.refuse(
                ledgers={
                    '.': {
                        'passes': 1,
                        'rows': [(1, 'unknown'), (1, 'report')],
                        'cover': ('covered', 'set'),
                    }
                }
            ),
        )
        self.assertIn(
            "module `.` pass 1 reached 2 terminal outcome(s) ['report', 'report'], not the one a "
            'pass has.',
            self.refuse(
                ledgers={
                    '.': {
                        'passes': 1,
                        'rows': [(1, 'report'), (1, 'report')],
                        'cover': ('covered', 'set'),
                    }
                }
            ),
        )
        self.assertIn(
            'module `.` pass 2 reached 0 terminal outcome(s) [], not the one a pass has.',
            self.refuse(
                ledgers={'.': {'passes': 2, 'rows': [(1, 'report')], 'cover': ('covered', 'set')}}
            ),
        )

    def test_r7_refuses_a_pass_that_reached_no_measurement(self):
        self.assertIn(
            'module `.` pass 1 ended unknown, so the mutants of that pass were never judged.',
            self.refuse(
                ledgers={'.': {'passes': 1, 'rows': [(1, 'unknown')], 'cover': ('covered', 'set')}}
            ),
        )

    def test_r8_refuses_coverage_from_a_profile_no_grammar_parsed_whole(self):
        self.assertIn(
            'module `.` scored against a profile its run read as unparsable in mode set, so its '
            "coverage did not come from one Go's grammar parsed whole.",
            self.refuse(
                ledgers={
                    '.': {'passes': 1, 'rows': [(1, 'report')], 'cover': ('unparsable', 'set')}
                }
            ),
        )
        self.assertIn(
            'module `.` scored against a profile its run read as covered in mode paths, so its '
            "coverage did not come from one Go's grammar parsed whole.",
            self.refuse(
                ledgers={'.': {'passes': 1, 'rows': [(1, 'report')], 'cover': ('covered', 'paths')}}
            ),
        )

    def test_one_unmeasured_carries_every_violated_invariant_s_reason(self):
        reasons = self.refuse(
            artifacts=[artifact(1, 1), artifact(1, 2), artifact(2, 1, sha=OTHER_SHA)],
            observed={'.': 'none'},
            refused=[{'dir': 'tools', 'reason': 'no go.mod'}],
        )
        self.assertEqual(
            sum(
                1
                for want in (
                    'was planned and no artifact of it arrived',
                    f'records commit {OTHER_SHA}, not the {SHA} the plan job prepared',
                    'carries the host-observed status none',
                    'was refused before it ran',
                )
                if any(want in r for r in reasons)
            ),
            4,
            reasons,
        )


class HandBuilt(unittest.TestCase):
    def record(self, **over: object) -> measurement.Measurement:
        fields = {
            'repo': 'deadset-go',
            'sha': SHA,
            'expected': frozenset({'.'}),
            'grid': frozenset({('1', 1, 1)}),
            'judged': {'.': 3},
            'attempts': 1,
        }
        return measurement.Measurement(**(fields | over))

    def test_a_hand_built_record_violating_an_invariant_raises_unmeasured(self):
        self.record()
        for over, want in (
            ({'judged': {'.': 0}}, 'reports 0 judged mutant(s)'),
            ({'sha': 'HEAD'}, 'not a 40-hex commit'),
            ({'expected': frozenset()}, 'names no expected module'),
            ({'grid': frozenset()}, 'carries no planned grid'),
            ({'attempts': 2}, '2 attempt(s) were reconciled'),
            ({'judged': {'tools': 3}}, 'is not the expected module set'),
        ):
            with self.subTest(over=over), self.assertRaises(measurement.Unmeasured) as caught:
                self.record(**over)
            self.assertTrue(
                any(want in r for r in caught.exception.reasons), caught.exception.reasons
            )


if __name__ == '__main__':
    unittest.main()
