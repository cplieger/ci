"""gate_contract on the meta ci.yaml, the file every caller's pin points at."""

from __future__ import annotations

import unittest

import gate_contract
import workflow_yaml
from test_deadset_steps import META, Harness

AGGREGATE = 'Aggregate CI dispatch results'


def contract_problems(text):
    return gate_contract.problems(workflow_yaml.load(text))


class GateContract(unittest.TestCase):
    def test_the_meta_ci_yaml_keeps_the_contract(self):
        self.assertEqual(contract_problems(META.read_text()), [])

    def test_each_broken_property_is_named(self):
        text = META.read_text()
        start = text.index('\n  validate:\n')
        head, tail = text[:start], text[start:]
        needs = next(line + '\n' for line in tail.splitlines() if line.startswith('    needs: '))
        runs_on = next(
            line + '\n' for line in tail.splitlines() if line.startswith('    runs-on: ')
        )
        step = f'      - name: {AGGREGATE}\n'
        cases = [
            ('    if: always()\n', '', 'validate does not run with if: always()'),
            (
                '    if: always()\n',
                '    if: success()\n',
                'validate does not run with if: always()',
            ),
            ('    if: always()\n', '    if: always()\n    name: Validate\n', 'validate has name'),
            (
                '    if: always()\n',
                '    if: always()\n    strategy:\n      matrix:\n        a: [1]\n',
                'validate has strategy',
            ),
            ('    if: always()\n', '    if: always()\n    uses: ./x.yaml\n', 'validate has uses'),
            (
                '    if: always()\n',
                '    if: always()\n    continue-on-error: true\n',
                'validate has continue-on-error',
            ),
            (step, f'{step}        if: success()\n', 'a validate step has if or continue-on-error'),
            (
                step,
                f'{step}        continue-on-error: true\n',
                'a validate step has if or continue-on-error',
            ),
            (needs, '    needs: []\n', 'validate does not need a list of its own jobs'),
            (runs_on, '', 'validate runs no steps'),
            (
                '          MARKDOWN: ${{ needs.markdown.result }}\n',
                '          MARKDOWN: markdown-${{ needs.markdown.result }}\n',
                'validate does not read the result of markdown',
            ),
            (
                '          DETECT: ${{ needs.detect.result }}\n',
                '',
                'validate does not read the result of detect',
            ),
        ]
        for old, new, want in cases:
            with self.subTest(want=want, new=new):
                self.assertEqual(tail.count(old), 1, old)
                self.assertIn(want, contract_problems(head + tail.replace(old, new)))
        for cond in (
            '${{ always() }}',
            '${{always()}}',
            ' always() ',
            'always( )',
            '${{ always ( ) }}',
        ):
            with self.subTest(cond=cond):
                wrapped = head + tail.replace('    if: always()\n', f"    if: '{cond}'\n")
                self.assertEqual(contract_problems(wrapped), [])
        for old, new, want in (
            (needs, '    needs: [[detect]]\n', 'validate does not need a list of its own jobs'),
            (
                '    if: always()\n',
                '    if: [always()]\n',
                'validate does not run with if: always()',
            ),
            (
                '    if: always()\n',
                '    if: "always(\\x1c)"\n',
                'validate does not run with if: always()',
            ),
            (
                '    if: always()\n',
                '    if: "\\u00a0always()"\n',
                'validate does not run with if: always()',
            ),
        ):
            with self.subTest(malformed=new):
                self.assertIn(want, contract_problems(head + tail.replace(old, new)))
        listed = text.replace(
            '  workflow_call:\n',
            '  workflow_call:\n    secrets:\n      token:\n        required: []\n',
            1,
        )
        self.assertIn(
            'a secret the standard call does not pass may be required', contract_problems(listed)
        )
        secret = text.replace(
            '  workflow_call:\n',
            '  workflow_call:\n    secrets:\n      token:\n        required: true\n',
            1,
        )
        self.assertNotEqual(secret, text)
        self.assertIn(
            'a secret the standard call does not pass may be required', contract_problems(secret)
        )


class Aggregation(Harness):
    """The real aggregation step fails whenever any job validate needs failed."""

    def aggregate(self, failed: str | None = None, stable: str = 'false'):
        job = workflow_yaml.load(META.read_text())['jobs']['validate']
        step = next(s for s in job['steps'] if s.get('name') == AGGREGATE)
        keys = gate_contract.results_read(step)
        # Every other input says which kind of repo the step runs in (ci, go, a
        # two-branch repo, a sync target), and each makes more jobs count: all
        # true, so every job validate needs counts at once. STABLE alone makes fewer count.
        env = {k: 'true' for k in step['env'] if k not in keys.values() and k != 'CI_TOOLS'}
        env.update(dict.fromkeys(keys.values(), 'success'), STABLE=stable)
        if failed:
            env[keys[failed]] = 'failure'
        return self.run_body(step['run'], self.tmp, env), job['needs']

    def test_each_needed_job_s_failure_fails_validate(self):
        run, needs = self.aggregate()
        self.assertEqual(run.rc, 0, run.out)
        for job in needs:
            with self.subTest(job=job):
                run, _ = self.aggregate(job)
                self.assertNotEqual(run.rc, 0, run.out)


if __name__ == '__main__':
    unittest.main()

    def test_only_rules_of_style_do_not_count_on_a_stable_branch(self):
        _, needs = self.aggregate()
        passes = {job for job in needs if self.aggregate(job, stable='true')[0].rc == 0}
        self.assertEqual(passes, {'deadset', 'markdown', 'copy-of'})
