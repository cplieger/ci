#!/usr/bin/env python3
"""Fail while GitHub is ordered to merge an older version of this pull request.

GitHub switches auto-merge off when somebody without write access pushes to the pull
request, and leaves it on for everybody else, so a commit pushed after the order would
merge unreviewed. The last job of ci.yaml runs this on a pull request into `dev`: it
passes when auto-merge is off, when it was switched on after the newest push, and when
an App both switched it on and pushed, which is how Renovate and the sync work.

Environment: EVENT_NAME, BASE_REF, REPOSITORY, NUMBER, HEAD_REPO, HEAD_REF.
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


def order(api, repository, number):
    """(when auto-merge was switched on, whether an App did it), or None while it is off."""
    owner, name = repository.split('/')
    body = {'query': ORDER, 'variables': {'owner': owner, 'name': name, 'number': number}}
    for attempt in range(1, READS + 1):
        try:
            # ghrest never resends a POST, which may have applied; this one only reads.
            answer = api.send('POST', 'graphql', body)
            break
        except ghrest.ApiError:
            if attempt == READS:
                raise
            time.sleep(2**attempt)
    found = answer['data']['repository']['pullRequest']['autoMergeRequest']
    return found and (found['enabledAt'], (found['enabledBy'] or {}).get('__typename') == 'Bot')


def newest_push(api, repository, branch):
    """(when the branch was last pushed, whether an App did it)."""
    ref = quote(f'refs/heads/{branch}', safe='')
    [push] = api.get(f'repos/{repository}/activity?ref={ref}&per_page=1')
    return push['timestamp'], (push['actor'] or {}).get('type') == 'Bot'


def problem(standing, push):
    """Why the order does not hold for the newest push, or None."""
    if not standing:
        return None
    (ordered, by_app), (pushed, app_pushed) = standing, push
    # Both are GitHub's UTC times to the second in one format; the same second is no proof.
    if ordered > pushed or (by_app and app_pushed):
        return None
    return (
        f'auto-merge was switched on at {ordered}, before the newest push at {pushed}: have the '
        'new commit reviewed, switch auto-merge off and on again, and rerun this job'
    )


def main():
    env = os.environ
    if (env['EVENT_NAME'], env['BASE_REF']) != ('pull_request', 'dev'):
        print('no pull request into dev: nothing to check')
        return 0
    api = ghrest.Client()
    standing = order(api, env['REPOSITORY'], int(env['NUMBER']))
    why = standing and problem(standing, newest_push(api, env['HEAD_REPO'], env['HEAD_REF']))
    if why:
        print(workflow_commands.command('error', why))
        return 1
    print('no order to merge an older version stands')
    return 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
