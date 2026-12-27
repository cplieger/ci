#!/usr/bin/env python3
"""Fail while GitHub is ordered to merge an older version of this pull request.

GitHub switches auto-merge off when somebody without write access pushes to the pull
request, and leaves it on for everybody else, so a commit pushed after the order would
merge unreviewed. The last job of ci.yaml runs this on a pull request into `dev`: it
passes when auto-merge is off, when it was switched on after the newest push, and when
an App switched it on and only Apps pushed since, as Renovate and the sync do.

Environment: EVENT_NAME, BASE_REF, REPOSITORY, NUMBER, HEAD_REPO, HEAD_REF, HEAD_SHA.
"""

import os
import sys
import time
from urllib.parse import quote

import ghrest
import workflow_commands

ORDER = """query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) { pullRequest(number: $number) {
    autoMergeRequest { enabledAt enabledBy { __typename } }
  } }
}"""
READS = 4


def answered(read):
    """read()'s answer. It is asked again when GitHub gives none or an unusable one, and
    the last failure is raised: no answer never passes for "no order"."""
    for attempt in range(1, READS):
        try:
            return read()
        except (ghrest.ApiError, LookupError, TypeError, ValueError) as err:
            workflow_commands.say(t'asked GitHub in vain ({err}), once more in {2**attempt} s')
        time.sleep(2**attempt)
    return read()


def order(api, repository, number):
    """(when auto-merge was switched on, whether an App did it), or None while it is off."""
    owner, name = repository.split('/')
    body = {'query': ORDER, 'variables': {'owner': owner, 'name': name, 'number': number}}
    answer = api.send('POST', 'graphql', body)
    if answer.get('errors'):
        raise ValueError(answer['errors'])
    found = answer['data']['repository']['pullRequest']['autoMergeRequest']
    return found and (found['enabledAt'], (found['enabledBy'] or {}).get('__typename') == 'Bot')


def pushes(api, repository, branch, head):
    """(when, whether by an App) for the branch's pushes, newest first, `head`'s before all."""
    ref = quote(f'refs/heads/{branch}', safe='')
    rows = api.get(f'repos/{repository}/activity?ref={ref}&per_page=100')
    if rows[0]['after'] != head:
        raise ValueError(f'the newest push GitHub lists is {rows[0]["after"]}, not {head}')
    return [(row['timestamp'], (row['actor'] or {}).get('type') == 'Bot') for row in rows]


def problem(standing, pushed):
    """Why the order does not hold for every push since, or None."""
    ordered, by_app = standing
    # Both are GitHub's UTC times to the second in one format; the same second is no proof.
    for at, app in pushed:
        if at >= ordered and not (by_app and app):
            return (
                f'auto-merge was switched on at {ordered} and a commit was pushed at {at}: have '
                'the newest commit reviewed, switch auto-merge off and on again, rerun this job'
            )
    return None


def main():
    env = os.environ
    if (env['EVENT_NAME'], env['BASE_REF']) != ('pull_request', 'dev'):
        print('no pull request into dev: nothing to check')
        return 0
    api = ghrest.Client()
    standing = answered(lambda: order(api, env['REPOSITORY'], int(env['NUMBER'])))
    why = standing and problem(
        standing,
        answered(lambda: pushes(api, env['HEAD_REPO'], env['HEAD_REF'], env['HEAD_SHA'])),
    )
    if why:
        print(workflow_commands.command('error', why))
        return 1
    print('no order to merge an older version stands')
    return 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
