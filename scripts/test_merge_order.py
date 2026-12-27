"""An order to merge holds only for what was pushed before it."""

import contextlib
import io
import os
import unittest
import unittest.mock

import ghrest
import merge_order
from test_deadset_steps import META, load

EARLY, LATE = '2027-01-02T09:00:00Z', '2027-01-02T10:00:00Z'
ENV = {
    'EVENT_NAME': 'pull_request',
    'BASE_REF': 'dev',
    'REPOSITORY': 'cplieger/demo',
    'NUMBER': '7',
    'HEAD_REPO': 'cplieger/demo',
    'HEAD_REF': 'feat/a+b',
}


class Api:
    """GitHub's two answers; `lost` calls of the first are lost."""

    def __init__(self, order=None, push=None, lost=0):
        self.order, self.push, self.lost, self.calls = order, push, lost, []

    def send(self, method, path, body):
        self.calls.append((method, path, body['variables']))
        if self.lost:
            self.lost -= 1
            raise ghrest.ApiError(None, 'lost')
        return {'data': {'repository': {'pullRequest': {'autoMergeRequest': self.order}}}}

    def get(self, path):
        self.calls.append(('GET', path))
        return [self.push]


def ordered(at, by='User'):
    return {'enabledAt': at, 'enabledBy': {'__typename': by}}


def pushed(at, by='User'):
    return {'timestamp': at, 'actor': {'type': by}}


class MergeOrder(unittest.TestCase):
    def run_main(self, api, **env):
        out = io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, {**ENV, **env}),
            unittest.mock.patch.object(ghrest, 'Client', lambda: api),
            unittest.mock.patch.object(merge_order.time, 'sleep'),
            contextlib.redirect_stdout(out),
        ):
            return merge_order.main(), out.getvalue()

    def test_an_order_holds_only_for_an_earlier_push(self):
        for order, push, code in (
            (None, pushed(LATE), 0),
            (ordered(LATE), pushed(EARLY), 0),
            (ordered(EARLY), pushed(LATE), 1),
            (ordered(EARLY), pushed(EARLY), 1),
            # Renovate and the sync order and push for themselves.
            (ordered(EARLY, 'Bot'), pushed(LATE, 'Bot'), 0),
            # A person's commit on the App's ordered request.
            (ordered(EARLY, 'Bot'), pushed(LATE), 1),
            # The App's next version on a request a person ordered.
            (ordered(EARLY), pushed(LATE, 'Bot'), 1),
            # Accounts that are gone.
            ({'enabledAt': EARLY, 'enabledBy': None}, {'timestamp': LATE, 'actor': None}, 1),
        ):
            with self.subTest(order=order, push=push):
                got, out = self.run_main(Api(order, push))
                self.assertEqual(got, code, out)
                self.assertEqual('::error::' in out, bool(code))

    def test_it_asks_for_this_request_and_the_branch_it_comes_from(self):
        api = Api(ordered(LATE), pushed(EARLY))
        self.run_main(api, HEAD_REPO='someone/demo')
        self.assertEqual(
            api.calls,
            [
                ('POST', 'graphql', {'owner': 'cplieger', 'name': 'demo', 'number': 7}),
                ('GET', 'repos/someone/demo/activity?ref=refs%2Fheads%2Ffeat%2Fa%2Bb&per_page=1'),
            ],
        )

    def test_anything_but_a_request_into_dev_asks_nothing(self):
        for env in ({'EVENT_NAME': 'push', 'BASE_REF': '', 'NUMBER': ''}, {'BASE_REF': 'main'}):
            with self.subTest(**env):
                api = Api(ordered(EARLY), pushed(LATE))
                self.assertEqual(self.run_main(api, **env)[0], 0)
                self.assertEqual(api.calls, [])

    def test_a_lost_answer_is_asked_again_and_silence_never_passes(self):
        api = Api(ordered(EARLY), pushed(LATE), lost=3)
        self.assertEqual(self.run_main(api)[0], 1)
        with self.assertRaises(ghrest.ApiError):
            self.run_main(Api(lost=4))

    def test_the_last_job_runs_it_for_every_event(self):
        job = load(META)['jobs']['validate']
        step = job['steps'][-1]
        self.assertIn('scripts/merge_order.py', step['run'])
        self.assertNotIn('if', step)
        self.assertLessEqual(set(ENV), set(step['env']))


if __name__ == '__main__':
    unittest.main()
