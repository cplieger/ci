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
    'HEAD_SHA': 'b' * 40,
}


class Api:
    """GitHub's two answers; before each, the `first` ones, an exception raised."""

    def __init__(self, order=None, *pushes, first=()):
        self.order, self.pushes, self.first, self.calls = order, list(pushes), list(first), []

    def answer(self, usual):
        got = self.first.pop(0) if self.first else usual
        if isinstance(got, Exception):
            raise got
        return got

    def send(self, method, path, body):
        self.calls.append((method, path, body['variables']))
        return self.answer(
            {'data': {'repository': {'pullRequest': {'autoMergeRequest': self.order}}}}
        )

    def get(self, path):
        self.calls.append(('GET', path))
        return self.answer(self.pushes)


def ordered(at, by='User'):
    return {'enabledAt': at, 'enabledBy': {'__typename': by}}


def pushed(at, by='User', after='b' * 40):
    return {'timestamp': at, 'actor': {'type': by}, 'after': after}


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
            (
                {'enabledAt': EARLY, 'enabledBy': None},
                {'timestamp': LATE, 'actor': None, 'after': 'b' * 40},
                1,
            ),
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
                ('GET', 'repos/someone/demo/activity?ref=refs%2Fheads%2Ffeat%2Fa%2Bb&per_page=100'),
            ],
        )

    def test_anything_but_a_request_into_dev_asks_nothing(self):
        for env in ({'EVENT_NAME': 'push', 'BASE_REF': '', 'NUMBER': ''}, {'BASE_REF': 'main'}):
            with self.subTest(**env):
                api = Api(ordered(EARLY), pushed(LATE))
                self.assertEqual(self.run_main(api, **env)[0], 0)
                self.assertEqual(api.calls, [])

    def test_an_app_s_push_does_not_cover_a_person_s_before_it(self):
        app, person = pushed(LATE, 'Bot'), pushed('2027-01-02T09:30:00Z', after='a' * 40)
        first = pushed('2027-01-02T08:00:00Z', after='c' * 40)
        self.assertEqual(self.run_main(Api(ordered(EARLY, 'Bot'), app, person, first))[0], 1)
        self.assertEqual(self.run_main(Api(ordered(EARLY, 'Bot'), app, first))[0], 0)

    def test_an_unusable_answer_is_asked_again(self):
        broken = {'data': {'repository': None}, 'errors': [{'message': 'timeout'}]}
        lost = ghrest.ApiError(None, 'lost')
        good = {'data': {'repository': {'pullRequest': {'autoMergeRequest': ordered(EARLY)}}}}
        stale = [pushed('2027-01-02T08:00:00Z', after='a' * 40)]
        api = Api(ordered(EARLY), pushed(LATE), first=[lost, broken, good, [], stale])
        self.assertEqual(self.run_main(api)[0], 1)
        self.assertEqual(len(api.calls), 6)

    def test_silence_never_passes_for_no_order(self):
        for first in (
            [ghrest.ApiError(None, 'lost')] * 4,
            [{'data': {'repository': {'pullRequest': {'autoMergeRequest': None}}}, 'errors': ['x']}]
            * 4,
        ):
            with self.subTest(first=first), self.assertRaises((ghrest.ApiError, ValueError)):
                self.run_main(Api(first=first))

    def test_the_last_job_runs_it_for_every_event(self):
        job = load(META)['jobs']['validate']
        step = job['steps'][-1]
        self.assertIn('scripts/merge_order.py', step['run'])
        self.assertNotIn('if', step)
        self.assertLessEqual(set(ENV), set(step['env']))


if __name__ == '__main__':
    unittest.main()
