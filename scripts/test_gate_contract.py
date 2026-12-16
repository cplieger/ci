"""The contract the governance audit relies on for the meta ci.yaml.

audit.py proves a repo's required gate from its committed caller, which calls
this ci.yaml at a commit on main. It reads only the inputs at that pin and
trusts the rest, because every commit on main passed this test: the caller's
`ci / validate` check is the job `validate` here, it runs whatever the jobs it
needs did, it needs at least one job, and it reads the result of each job it needs.
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path

import workflow_yaml

META = Path(__file__).resolve().parent.parent / '.github' / 'workflows' / 'ci.yaml'
RESULT = re.compile(r'\$\{\{\s*needs\.([A-Za-z0-9_-]+)\.result\s*\}\}')


def contract_problems(text):
    """Every way the workflow `text` breaks the contract; [] when it holds."""
    doc = workflow_yaml.load(text)
    on = doc.get('on') if isinstance(doc, dict) else None
    call = on.get('workflow_call') if isinstance(on, dict) else None
    jobs = doc.get('jobs') if isinstance(doc, dict) else None
    # A bare `workflow_call:` (an empty scalar) declares nothing.
    if call == '':
        call = {}
    if not isinstance(call, dict) or not isinstance(jobs, dict):
        return ['not a workflow_call with jobs']
    problems = []
    secrets = call.get('secrets') or {}
    if not isinstance(secrets, dict) or any(
        not isinstance(d, dict) or d.get('required', 'false') != 'false' for d in secrets.values()
    ):
        problems.append('a secret the standard call does not pass may be required')
    validate = jobs.get('validate')
    if not isinstance(validate, dict):
        return [*problems, 'no validate job']
    # The check is named `<caller job> / <job name>`: a name, a matrix or a nested
    # call would report it under another name.
    problems += [f'validate has {key}' for key in ('name', 'strategy', 'uses') if key in validate]
    if validate.get('if') != 'always()':
        # A job skipped because a job it needs failed reports success to a
        # required check.
        problems.append('validate does not run with if: always()')
    if 'runs-on' not in validate or not validate.get('steps'):
        problems.append('validate runs no steps')
    # Which jobs gate is ci's own design (a report-only job such as go-work is
    # left out, and the wiring tests pin each one); none at all gates nothing.
    needs = validate.get('needs')
    if not isinstance(needs, list) or not needs:
        problems.append('validate needs no job')
        needs = []
    read = set()
    for step in validate.get('steps') or []:
        for value in (step.get('env') or {}).values() if isinstance(step, dict) else ():
            read.update(RESULT.findall(value) if isinstance(value, str) else ())
    problems += [f'validate does not read the result of {job}' for job in sorted(set(needs) - read)]
    return problems


class GateContract(unittest.TestCase):
    def test_the_meta_ci_yaml_keeps_the_contract(self):
        self.assertEqual(contract_problems(META.read_text()), [])

    def test_each_broken_property_is_named(self):
        text = META.read_text()
        start = text.index('\n  validate:\n')
        head, tail = text[:start], text[start:]
        needs = next(line + '\n' for line in tail.splitlines() if line.startswith('    needs: '))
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
            (needs, '    needs: []\n', 'validate needs no job'),
            ('    if: always()\n', '    if: always()\n    uses: ./x.yaml\n', 'validate has uses'),
            (
                "    runs-on: ${{ inputs.runner || 'ubuntu-26.04' }}\n",
                '',
                'validate runs no steps',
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
                got = contract_problems(head + tail.replace(old, new))
                self.assertIn(want, got)
        secret = text.replace(
            '  workflow_call:\n',
            '  workflow_call:\n    secrets:\n      token:\n        required: true\n',
            1,
        )
        self.assertNotEqual(secret, text)
        self.assertIn(
            'a secret the standard call does not pass may be required', contract_problems(secret)
        )


if __name__ == '__main__':
    unittest.main()
