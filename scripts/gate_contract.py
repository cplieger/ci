"""The structural contract a called ci.yaml keeps for its caller's check from
the `validate` job: the check keeps its name, the job runs after any failure of
the jobs it needs, no step condition can turn it green, and a step reads each
of those jobs' results. These are what the check failing on a failed job rests
on; whether the aggregation step then fails is shown by ci's own test, which
runs it. The audit applies the contract to the callee at each pin a caller
names; ci's own test applies it to ci.yaml.
"""

import re

# Whitespace between expression tokens: the ASCII set, as YAML gives a scalar.
_WS = r'[ \t\r\n]*'
# How the aggregation step reads a job it needs: the env value is that result
# and nothing else.
RESULT = re.compile(rf'\$\{{\{{{_WS}needs\.([A-Za-z0-9_-]+)\.result{_WS}\}}\}}')
YAML_FALSE = {'false', 'False', 'FALSE'}
# `always()`, bare or in an expression wrapper, as GitHub accepts a job's `if`.
_CALL = rf'always{_WS}\({_WS}\)'
ALWAYS = re.compile(rf'{_WS}(\$\{{\{{{_WS}{_CALL}{_WS}\}}\}}|{_CALL}){_WS}')


def results_read(step):
    """job id -> the env key whose value, in a validate step, is exactly that
    job's result expression."""
    env = step.get('env')
    if not isinstance(env, dict):
        return {}
    return {
        match.group(1): key
        for key, value in env.items()
        if isinstance(value, str) and (match := RESULT.fullmatch(value))
    }


def problems(doc):
    """Every way the parsed workflow `doc` (workflow_yaml.load's result) breaks
    the contract, [] when it holds. A line names a field or a job id of the
    callee, which is ci's own public file."""
    on = doc.get('on') if isinstance(doc, dict) else None
    call = on.get('workflow_call') if isinstance(on, dict) else None
    jobs = doc.get('jobs') if isinstance(doc, dict) else None
    if call == '':
        call = {}  # a bare `workflow_call:` declares nothing
    if not isinstance(call, dict) or not isinstance(jobs, dict):
        return ['not a workflow_call with jobs']
    found = []
    secrets = call.get('secrets') or {}
    if not isinstance(secrets, dict) or any(
        not isinstance(d, dict)
        or not isinstance(d.get('required', 'false'), str)
        or d.get('required', 'false') not in YAML_FALSE
        for d in secrets.values()
    ):
        found.append('a secret the standard call does not pass may be required')
    validate = jobs.get('validate')
    if not isinstance(validate, dict):
        return [*found, 'no validate job']
    # Without a name the check is `<caller job> / validate`, after the job id; a
    # name, a matrix or a nested call can report it under another one.
    found += [
        f'validate has {key}'
        for key in ('name', 'strategy', 'uses', 'continue-on-error')
        if key in validate
    ]
    cond = validate.get('if')
    if not (isinstance(cond, str) and ALWAYS.fullmatch(cond)):
        # A job skipped because a job it needs failed reports success to a
        # required check.
        found.append('validate does not run with if: always()')
    steps = validate.get('steps')
    if (
        'runs-on' not in validate
        or not isinstance(steps, list)
        or not steps
        or not all(isinstance(step, dict) for step in steps)
    ):
        return [*found, 'validate runs no steps']
    if any('if' in step or 'continue-on-error' in step for step in steps):
        found.append('a validate step has if or continue-on-error')
    # Which jobs gate is ci's own design (a report-only job is left out); none
    # at all gates nothing.
    needs = validate.get('needs')
    if (
        not isinstance(needs, list)
        or not needs
        or not all(isinstance(n, str) and n in jobs for n in needs)
    ):
        return [*found, 'validate does not need a list of its own jobs']
    read = {job for step in steps for job in results_read(step)}
    found += [f'validate does not read the result of {job}' for job in needs if job not in read]
    return found
