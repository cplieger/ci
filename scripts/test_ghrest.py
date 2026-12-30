"""ghrest.py: the `gh api -i` parse and the retry policy, over an injected `run`."""

from __future__ import annotations

import ast
import base64
import contextlib
import http.client
import io
import itertools
import json
import math
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import urllib.request
from datetime import UTC, datetime
from pathlib import Path

import ghrest
import test_https_fake as fake

SCRIPTS = Path(__file__).resolve().parent

NOW = 1_800_000_000
API = 'https://api.github.com/'


def reply(
    status: int, body=b'', headers: dict | None = None, nxt: str | None = None
) -> subprocess.CompletedProcess:
    """What `gh api -i` prints for one response: the status line ends in LF and
    each header in CRLF, as gh 2.96 writes them. `nxt` is an API path this page
    advertises as its next, which is the only thing that continues a listing."""
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    head = f'HTTP/2.0 {status} Reason\n'
    if nxt is not None:
        head += f'Link: <https://api.github.com/{nxt}>; rel="next"\r\n'
    head += ''.join(f'{k}: {v}\r\n' for k, v in (headers or {}).items())
    rc = 0 if 200 <= status < 300 else 1
    return subprocess.CompletedProcess(['gh'], rc, (head + '\r\n').encode() + body, b'')


class Script:
    """A `run` that answers each call with the next reply (an exception is raised)."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, args, stdin=None, timeout=None):
        self.calls.append((list(args), stdin, timeout))
        value = self.replies.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


def client(*replies, **kw):
    sleeps = []
    run = Script(*replies)
    c = ghrest.Client(run=run, sleep=sleeps.append, now=lambda: NOW, **kw)
    return c, run, sleeps


class Served:
    """A `run` that answers the reply recorded for the URL it is asked for and
    refuses any other with gh's exit 22, so a reader that rebuilt a page number
    instead of requesting the advertised target fails rather than being served
    the page it guessed."""

    def __init__(self, replies: dict[str, subprocess.CompletedProcess]):
        self.replies = replies
        self.calls = []

    def __call__(self, args, stdin=None, timeout=None):
        url = args[-1]
        self.calls.append(url)
        if url not in self.replies:
            return subprocess.CompletedProcess(
                ['gh'], 22, b'HTTP/2.0 404 Reason\r\n\r\n{"message": "Not Found"}', b''
            )
        return self.replies[url]


def served(replies, **kw):
    run = Served(replies)
    return ghrest.Client(run=run, sleep=lambda _s: None, now=lambda: NOW, **kw), run


class LinuxOnly(unittest.TestCase):
    def test_no_gh_is_started_on_windows(self):
        """Its real gh would answer in place of a test's stub."""
        with (
            unittest.mock.patch.object(ghrest, 'WINDOWS', new=True),
            unittest.mock.patch.object(ghrest.subprocess, 'run') as run,
            self.assertRaisesRegex(RuntimeError, 'Linux only'),
        ):
            ghrest.run_process(['api', 'user'])
        run.assert_not_called()


class Parse(unittest.TestCase):
    def test_the_status_headers_and_body_are_read(self):
        resp = ghrest.parse(reply(200, {'a': 1}, {'X-RateLimit-Remaining': '7'}).stdout)
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.headers['x-ratelimit-remaining'], '7')
        self.assertEqual(json.loads(resp.body), {'a': 1})

    def test_no_status_line_is_no_response(self):
        self.assertIsNone(ghrest.parse(b'error connecting to api.github.com\n'))


class Request(unittest.TestCase):
    def test_a_200_json_body_is_returned(self):
        c, run, sleeps = client(reply(200, {'name': 'ci'}))
        self.assertEqual(c.get('repos/cplieger/ci'), {'name': 'ci'})
        self.assertEqual(run.calls, [(['api', '-i', 'repos/cplieger/ci'], None, None)])
        self.assertEqual(sleeps, [])

    def test_a_404_raises_not_found_without_a_retry(self):
        c, run, sleeps = client(reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError) as caught:
            c.get('repos/cplieger/x')
        self.assertEqual(caught.exception.status, 404)
        self.assertTrue(caught.exception.definitive)
        self.assertEqual((len(run.calls), sleeps), (1, []))
        c, _, _ = client(reply(404))
        self.assertIsNone(c.get_or_none('repos/cplieger/x'))

    def test_absence_is_a_404_and_never_an_empty_success(self):
        """A 2xx with no body or a JSON null is a malformed answer, not a
        resource that is missing; only the 404 reads as None."""
        for body in (b'', b'  \n', b'null'):
            with self.subTest(body=body):
                c, run, _ = client(reply(200, body))
                with self.assertRaisesRegex(ghrest.ApiError, 'answered no body') as caught:
                    c.get_or_none('repos/o/a/contents/f?ref=main')
                self.assertNotIsInstance(caught.exception, ghrest.NotFoundError)
                self.assertEqual(len(run.calls), 1)
        c, _, _ = client(reply(200, {'sha': 'a'}))
        self.assertEqual(c.get_or_none('repos/o/a/contents/f'), {'sha': 'a'})
        c, _, _ = client(reply(200, []))
        self.assertEqual(c.get_or_none('repos/o/a/labels'), [])
        c, _, _ = client(reply(200, b''))
        self.assertIsNone(c.get('repos/o/a/empty'))

    def test_a_get_500_is_retried_after_two_seconds(self):
        c, run, sleeps = client(reply(500), reply(200, [1]))
        self.assertEqual(c.get('p'), [1])
        self.assertEqual((len(run.calls), sleeps), (2, [2]))

    def test_a_persistent_5xx_backs_off_2_4_8_then_raises(self):
        c, run, sleeps = client(*(reply(502) for _ in range(4)))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.request('PATCH', 'p', {'x': 1})
        self.assertEqual((caught.exception.status, len(run.calls), sleeps), (502, 4, [2, 4, 8]))
        self.assertFalse(caught.exception.definitive)

    def test_a_post_5xx_is_not_retried(self):
        c, run, sleeps = client(reply(502), reply(201, {}))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.send('POST', 'repos/cplieger/x/issues', {'title': 't'})
        self.assertEqual((caught.exception.status, len(run.calls), sleeps), (502, 1, []))

    def test_a_transport_failure_is_retried_on_get_and_not_on_post(self):
        lost = subprocess.CompletedProcess(['gh'], 1, b'', b'dial tcp: i/o timeout')
        c, run, sleeps = client(lost, reply(200, {}))
        self.assertEqual(c.get('p'), {})
        self.assertEqual(sleeps, [2])
        c, run, sleeps = client(lost, reply(201, {}))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.send('POST', 'p', {})
        self.assertIsNone(caught.exception.status)
        self.assertIn('dial tcp: i/o timeout', str(caught.exception))
        self.assertEqual((len(run.calls), sleeps), (1, []))

    def test_a_timeout_on_every_attempt_raises_timeout(self):
        expired = subprocess.TimeoutExpired(['gh'], 10)
        c, run, sleeps = client(*(expired for _ in range(4)), timeout=10)
        with self.assertRaises(ghrest.RequestTimeoutError):
            c.get('p')
        self.assertEqual(run.calls[0][2], 10)
        self.assertEqual(sleeps, [2, 4, 8])

    def test_a_403_that_is_not_a_rate_limit_raises_at_once(self):
        c, run, sleeps = client(reply(403, {'message': 'Resource not accessible'}))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.get('p')
        self.assertTrue(caught.exception.definitive)
        self.assertIn('HTTP 403 Resource not accessible', str(caught.exception))
        self.assertEqual((len(run.calls), sleeps), (1, []))

    def test_a_422_names_the_validation_codes(self):
        body = {'message': 'Validation Failed', 'errors': [{'code': 'already_exists'}]}
        c, _, _ = client(reply(422, body))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.send('POST', 'repos/cplieger/x/labels', {'name': 'y'})
        self.assertIn('Validation Failed (already_exists)', str(caught.exception))

    def test_a_200_body_that_is_not_json_is_an_error_that_is_not_definitive(self):
        c, _, _ = client(reply(200, b'<html>maintenance</html>'))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.get('p')
        self.assertFalse(caught.exception.definitive)

    def test_send_passes_the_json_body_on_stdin(self):
        c, run, _ = client(reply(200, {'number': 3}))
        self.assertEqual(c.send('PATCH', 'repos/cplieger/x/issues/3', {'body': 'b'}), {'number': 3})
        args, stdin, _ = run.calls[0]
        self.assertEqual(
            args, ['api', '-i', '-X', 'PATCH', 'repos/cplieger/x/issues/3', '--input', '-']
        )
        self.assertEqual(json.loads(stdin), {'body': 'b'})
        c, run, _ = client(reply(204))
        self.assertIsNone(c.send('DELETE', 'repos/cplieger/x/git/refs/heads/b'))
        self.assertEqual(run.calls[0][1], None)

    def test_headers_are_passed(self):
        c, run, _ = client(reply(200, b'\x00zip'))
        resp = c.request('GET', 'a/zip', headers=('Accept: application/octet-stream',))
        self.assertEqual(resp.body, b'\x00zip')
        self.assertEqual(
            run.calls[0][0], ['api', '-i', '-H', 'Accept: application/octet-stream', 'a/zip']
        )
        c, run, _ = client(reply(404))
        self.assertIsNone(c.get_or_none('a/x', ('Accept: application/json',)))
        self.assertEqual(run.calls[0][0], ['api', '-i', '-H', 'Accept: application/json', 'a/x'])

    def test_a_delete_retried_past_a_5xx_reads_its_404_as_the_deletion(self):
        c, run, sleeps = client(reply(502), reply(404, {'message': 'Not Found'}))
        resp = c.request('DELETE', 'p/versions/9')
        self.assertEqual((resp.status, len(run.calls), sleeps), (404, 2, [2]))

    def test_a_delete_whose_response_was_lost_after_it_left_reads_its_404_as_the_deletion(self):
        """gh's words for a reply lost after the request was sent: the DELETE reached
        GitHub, so the 404 the retry meets is this call's own work."""
        for loss in (
            b'unexpected EOF',
            b'read: connection reset by peer',
            b'http2: server sent GOAWAY',
        ):
            with self.subTest(loss=loss):
                lost = subprocess.CompletedProcess(['gh'], 1, b'', loss)
                c, run, _ = client(lost, reply(404, {'message': 'Not Found'}))
                self.assertEqual(c.request('DELETE', 'p/versions/9').status, 404)
                self.assertEqual(len(run.calls), 2)

    def test_a_delete_that_never_dialled_raises_on_a_later_404(self):
        """A connection never established transmitted nothing, so a 404 on the next
        attempt is a wrong id and not a confirmation. The last three spell a
        connect-phase failure with the same words a lost reply uses: the phase and not
        the words decides, or a reset GitHub never saw is read as a deletion."""
        for failure in (
            b'dial tcp 140.82.121.6:443: i/o timeout',
            b'lookup api.github.com: no such host',
            b'proxyconnect tcp: dial tcp: connect: connection refused',
            b'tls: handshake failure',
            b'x509: certificate signed by unknown authority',
            b'dial tcp 140.82.121.6:443: connect: connection reset by peer',
            b'proxyconnect tcp: read: connection reset by peer',
            b'tls: first record does not look like a TLS handshake: EOF',
        ):
            with self.subTest(failure=failure):
                lost = subprocess.CompletedProcess(['gh'], 1, b'', failure)
                c, _, _ = client(lost, reply(404, {'message': 'Not Found'}))
                with self.assertRaises(ghrest.NotFoundError):
                    c.request('DELETE', 'p/versions/9')

    def test_a_delete_whose_failure_says_nothing_raises_on_a_later_404(self):
        lost = subprocess.CompletedProcess(['gh'], 1, b'', b'something went sideways')
        c, _, _ = client(lost, reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError):
            c.request('DELETE', 'p/versions/9')

    def test_a_delete_that_never_launched_raises_on_a_later_404(self):
        c, _, _ = client(OSError('gh: no such file'), reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError):
            c.request('DELETE', 'p/versions/9')

    def test_a_delete_refused_by_a_rate_limit_returns_control_after_the_cooldown(self):
        """A write that waited out a cooldown is a new decision: ghrest honours the
        wait and hands the call back rather than replaying the DELETE, so the caller
        re-reads eligibility before resubmitting."""
        limited = reply(429, {'message': 'x'}, {'Retry-After': '5'})
        c, run, sleeps = client(limited, reply(204))
        with self.assertRaises(ghrest.WriteDeferredError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertEqual((len(run.calls), sleeps), (1, [5]))
        self.assertTrue(caught.exception.rate_limited)
        self.assertFalse(caught.exception.definitive)

    def test_a_delete_refused_on_its_last_attempt_also_returns_control(self):
        """The refusal that ends the retry budget is the same new decision as the first
        one: three attempts reached GitHub and may have applied the write, so the
        cooldown is taken and the call hands back what it knows instead of asserting a
        deletion that did not happen."""
        c, run, sleeps = client(
            reply(500),
            reply(500),
            reply(500),
            reply(429, {'message': 'x'}, {'Retry-After': '5'}),
        )
        with self.assertRaises(ghrest.WriteDeferredError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertEqual((len(run.calls), sleeps), (4, [2, 4, 8, 5]))
        self.assertTrue(caught.exception.transmitted)

    def test_a_write_our_own_timeout_killed_may_have_been_applied(self):
        """gh was killed with the request in flight, so whether GitHub applied it is
        unknown and not settled as a no: the retry's 404 is this call's own deletion,
        the same read a reply lost after the request left earns."""
        expired = subprocess.TimeoutExpired(['gh'], 10)
        c, run, sleeps = client(expired, reply(404, {'message': 'Not Found'}), timeout=10)
        self.assertEqual(c.request('DELETE', 'p/versions/9').status, 404)
        self.assertEqual((len(run.calls), sleeps), (2, [2]))

    def test_a_timeout_on_every_attempt_carries_that_the_write_may_have_applied(self):
        """The flag asks whether the write may have been applied, which a process we
        killed mid-request leaves open; its caller owns the unknown outcome."""
        expired = subprocess.TimeoutExpired(['gh'], 10)
        c, _, _ = client(*(expired for _ in range(4)), timeout=10)
        with self.assertRaises(ghrest.RequestTimeoutError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertTrue(caught.exception.transmitted)

    def test_a_rate_limited_put_is_still_replayed_after_its_cooldown(self):
        """The rule is the DELETE's: a PUT asks for a state, which the retry restates."""
        limited = reply(429, {'message': 'x'}, {'Retry-After': '5'})
        c, run, sleeps = client(limited, reply(200, {'ok': True}))
        self.assertEqual(c.send('PUT', 'p', {}), {'ok': True})
        self.assertEqual((len(run.calls), sleeps), (2, [5]))

    def test_send_reads_a_retried_deletes_404_as_no_body(self):
        c, _, _ = client(reply(502), reply(404, {'message': 'Not Found'}))
        self.assertIsNone(c.send('DELETE', 'repos/cplieger/x/git/refs/heads/b'))

    def test_a_first_attempt_404_on_a_delete_still_raises(self):
        c, run, sleeps = client(reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError):
            c.request('DELETE', 'p/versions/9')
        self.assertEqual((len(run.calls), sleeps), (1, []))

    def test_a_404_after_a_rate_limit_wait_alone_still_raises(self):
        """A wait applied nothing, so the 404 the retry meets is the resource's own
        absence. A DELETE never reaches this arm: the client hands the write back to
        its caller after the cooldown instead of replaying it."""
        limited = reply(429, {'message': 'x'}, {'Retry-After': '5'})
        c, _, sleeps = client(limited, reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError):
            c.request('PUT', 'p/versions/9')
        self.assertEqual(sleeps, [5])

    def test_a_retried_get_still_raises_on_a_404(self):
        c, _, _ = client(reply(500), reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError):
            c.get('p')


class RateLimit(unittest.TestCase):
    def test_an_exhausted_primary_limit_waits_for_its_reset(self):
        limited = reply(
            403,
            {'message': 'API rate limit exceeded for user ID 1.'},
            {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(NOW + 30)},
        )
        c, run, sleeps = client(limited, reply(200, {}))
        self.assertEqual(c.get('p'), {})
        self.assertEqual((len(run.calls), sleeps), (2, [30]))

    def test_a_reset_beyond_the_cap_raises_naming_the_reset_time(self):
        reset = NOW + 3600
        limited = reply(
            403, {'message': 'x'}, {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': str(reset)}
        )
        c, run, sleeps = client(limited, reply(200, {}))
        with self.assertRaises(ghrest.ApiError) as caught:
            c.get('p')
        self.assertIn(ghrest.utc(reset), str(caught.exception))
        self.assertIn('600s wait cap', str(caught.exception))
        self.assertEqual(caught.exception.reset, reset)
        self.assertFalse(caught.exception.definitive)
        self.assertEqual((len(run.calls), sleeps), (1, []))

    def test_retry_after_is_honoured_on_a_429(self):
        c, _, sleeps = client(
            reply(429, {'message': 'slow down'}, {'Retry-After': '5'}), reply(200, 1)
        )
        self.assertEqual(c.get('p'), 1)
        self.assertEqual(sleeps, [5])

    def test_a_secondary_limit_without_timing_headers_waits_a_minute(self):
        body = {'message': 'You have exceeded a secondary rate limit.'}
        c, _, sleeps = client(reply(403, body), reply(200, {}))
        self.assertEqual(c.get('p'), {})
        self.assertEqual(sleeps, [ghrest.SECONDARY_WAIT])

    def test_a_persisting_secondary_limit_without_timing_waits_twice_as_long_each_time(self):
        limited = reply(403, {'message': 'You have exceeded a secondary rate limit.'})
        paused = []
        c, run, sleeps = client(limited, limited, limited, limited, pause=paused.append)
        with self.assertRaises(ghrest.ApiError) as caught:
            c.get('p')
        wait = ghrest.SECONDARY_WAIT
        self.assertEqual((len(run.calls), sleeps), (4, [wait, 2 * wait, 4 * wait]))
        self.assertEqual(paused, [wait, 2 * wait, 4 * wait, 8 * wait])
        self.assertIn(ghrest.utc(NOW + 8 * wait), str(caught.exception))
        # Timing headers name the wait themselves, however many refusals came first.
        timed = reply(429, {'message': 'x'}, {'Retry-After': '5'})
        c, _, sleeps = client(limited, timed, reply(200, {}))
        self.assertEqual(c.get('p'), {})
        self.assertEqual(sleeps, [wait, 5])

    def test_a_rate_limited_post_is_retried(self):
        limited = reply(403, {'message': 'x'}, {'Retry-After': '3'})
        c, run, sleeps = client(limited, reply(201, {'number': 9}))
        self.assertEqual(c.send('POST', 'repos/cplieger/x/issues', {}), {'number': 9})
        self.assertEqual((len(run.calls), sleeps), (2, [3]))

    def test_the_wait_cap_is_shared_by_every_retry_of_one_call(self):
        limited = reply(429, {'message': 'x'}, {'Retry-After': '400'})
        c, run, sleeps = client(limited, limited, reply(200, {}))
        with self.assertRaises(ghrest.ApiError):
            c.get('p')
        self.assertEqual((len(run.calls), sleeps), (2, [400]))

    def test_each_wait_is_reported_to_pause_before_it_is_taken(self):
        events = []
        limited = reply(429, {'message': 'x'}, {'Retry-After': '5'})
        run = Script(limited, reply(200, {}))
        c = ghrest.Client(
            run=run,
            sleep=lambda s: events.append(('sleep', s)),
            now=lambda: NOW,
            pause=lambda s: events.append(('pause', s)),
        )
        self.assertEqual(c.get('p'), {})
        self.assertEqual(events, [('pause', 5), ('sleep', 5)])

    def test_a_refusal_the_call_gives_up_on_is_still_reported_to_pause(self):
        over_cap = reply(429, {'message': 'x'}, {'Retry-After': '700'})
        last = reply(429, {'message': 'x'}, {'Retry-After': '30'})
        for name, replies, tries, want in (
            ('over the cap', [over_cap], 4, [700]),
            ('the last attempt', [last], 1, [30]),
        ):
            with self.subTest(name):
                paused = []
                c, run, sleeps = client(*replies, pause=paused.append, tries=tries)
                with self.assertRaises(ghrest.ApiError) as caught:
                    c.get('p')
                self.assertTrue(caught.exception.rate_limited)
                self.assertEqual((paused, sleeps, len(run.calls)), (want, [], 1))

    def test_a_rate_limit_refusal_never_says_the_request_may_have_applied(self):
        """A refusal applied nothing, so the error it raises leaves `transmitted` clear.
        The flag decides whether a later 404 can confirm a write, and a caller reading
        it off a refusal would credit itself with a deletion GitHub never made."""
        limited = reply(429, {'message': 'x'}, {'Retry-After': '1'})
        c, run, sleeps = client(limited, limited, limited, limited)
        with self.assertRaises(ghrest.ApiError) as caught:
            c.get('p')
        self.assertFalse(caught.exception.transmitted)
        self.assertEqual((len(run.calls), sleeps), (4, [1, 1, 1]))

    def test_the_transmitted_flag_follows_what_github_answered(self):
        """One meaning across every arm: only an answer that may have applied the
        request sets the flag. A 5xx may have, and an answer GitHub chose instead of
        acting on it did not."""
        for status, may_have_applied in ((404, False), (422, False), (503, True)):
            with self.subTest(status=status):
                c, run, _ = client(reply(status, {'message': 'x'}))
                with self.assertRaises(ghrest.ApiError) as caught:
                    c.request('POST', 'p')
                self.assertIs(caught.exception.transmitted, may_have_applied)
                self.assertEqual(len(run.calls), 1)

    def test_a_last_attempt_cooldown_past_the_wait_cap_is_refused_rather_than_taken(self):
        """`max_wait` bounds every wait of a call, the attempt limit's included: the
        hour-long cooldown a 30-minute job cannot hold is refused with nothing slept,
        so the caller reports inside its job instead of being killed with its work
        unwritten."""
        failed = reply(500, {'message': 'Internal Server Error'})
        hour = reply(429, {'message': 'x'}, {'Retry-After': '3600'})
        c, run, sleeps = client(failed, failed, failed, hour, max_wait=600)
        with self.assertRaises(ghrest.ApiError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertNotIsInstance(caught.exception, ghrest.WriteDeferredError)
        self.assertIn('past the 600s wait cap', str(caught.exception))
        self.assertEqual((len(run.calls), sleeps), (4, [2, 4, 8]))
        self.assertTrue(caught.exception.transmitted)

    def test_an_over_cap_refusal_of_a_delete_defers_nothing_and_waits_nothing(self):
        """The cap is the authority on waiting, so the refusal past it takes no
        cooldown and hands back no second decision: the caller reads a rate-limited
        failure, re-reads nothing and resubmits nothing. The pacer still learns when
        the limit lifts, so the threads beside it hold."""
        paused = []
        hour = reply(429, {'message': 'x'}, {'Retry-After': '3600'})
        c, run, sleeps = client(hour, max_wait=600, pause=paused.append)
        with self.assertRaises(ghrest.ApiError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertNotIsInstance(caught.exception, ghrest.WriteDeferredError)
        self.assertTrue(caught.exception.rate_limited)
        self.assertEqual((len(run.calls), sleeps, paused), (1, [], [3600]))


class RunClock(unittest.TestCase):
    """A client given a deadline weighs it before every attempt, page and retry."""

    def test_the_subprocess_gets_at_most_the_time_the_run_has_left(self):
        clock, timeouts = [0.0], []

        def run(args, stdin=None, timeout=None):
            timeouts.append(timeout)
            clock[0] += 40
            return reply(200, {})

        d = ghrest.Deadline(100, lambda s: None, lambda: clock[0])
        c = ghrest.Client(run=run, deadline=d, now=lambda: NOW)
        c.get('p')
        c.get('p')
        self.assertEqual(timeouts, [100, 60])

    def test_the_client_timeout_still_caps_a_call_the_deadline_leaves_room_for(self):
        clock, timeouts = [0.0], []

        def run(args, stdin=None, timeout=None):
            timeouts.append(timeout)
            return reply(200, {})

        d = ghrest.Deadline(900, lambda s: None, lambda: clock[0])
        ghrest.Client(run=run, deadline=d, now=lambda: NOW, timeout=30).get('p')
        self.assertEqual(timeouts, [30])

    def test_a_call_that_hangs_cannot_outlive_the_run(self):
        """The hung GET of #1096: gh is given the remaining time, so the run reaches
        its own out-of-time exit instead of being killed by the job's timeout."""
        clock = [0.0]

        def run(args, stdin=None, timeout=None):
            clock[0] += timeout
            raise subprocess.TimeoutExpired(['gh'], timeout)

        d = ghrest.Deadline(30, lambda s: None, lambda: clock[0])
        c = ghrest.Client(run=run, deadline=d, now=lambda: NOW)
        with self.assertRaises(ghrest.DeadlineError):
            c.get('p')
        self.assertLessEqual(clock[0], 30)

    def test_a_hang_on_the_last_attempt_takes_the_out_of_time_exit(self):
        """The hang lands on the attempt the clock sized, so the time it had left is
        spent when it is killed. The clock and not the resource ended the call, so it
        leaves as this run's out-of-time exit carrying what the earlier attempts
        reached, rather than as a timeout filed against one request."""
        clock, timeouts = [0.0], []

        def run(args, stdin=None, timeout=None):
            timeouts.append(timeout)
            if len(timeouts) < 4:
                clock[0] += 3
                return reply(502, {'message': 'Bad gateway'})
            clock[0] += timeout
            raise subprocess.TimeoutExpired(['gh'], timeout)

        d = ghrest.Deadline(100, lambda s: None, lambda: clock[0])
        c = ghrest.Client(run=run, deadline=d, now=lambda: NOW)
        with self.assertRaises(ghrest.DeadlineError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertTrue(caught.exception.transmitted)
        self.assertIn('100s run deadline passed', str(caught.exception))
        self.assertEqual(len(timeouts), 4, timeouts)
        self.assertLessEqual(d.left(), 0)

    def test_successive_full_pages_reach_the_deadline_rather_than_the_cap(self):
        clock, calls = [0.0], []

        def run(args, stdin=None, timeout=None):
            calls.append(args[-1])
            clock[0] += 40
            return reply(200, [0, 1], nxt=f'p?after=c{len(calls)}')

        d = ghrest.Deadline(100, lambda s: None, lambda: clock[0])
        c = ghrest.Client(run=run, deadline=d, now=lambda: NOW)
        with self.assertRaises(ghrest.DeadlineError):
            c.pages('p', per_page=2, cap=50)
        self.assertEqual(len(calls), 3, calls)

    def test_a_cooldown_past_the_deadline_takes_the_out_of_time_exit(self):
        """The last attempt's refusal is weighed before the attempt-limit raise, so an
        hour-long cooldown stops the run instead of being filed against this call."""
        clock, slept, paused = [0.0], [], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds

        short = reply(429, {'message': 'x'}, {'Retry-After': '1'})
        hour = reply(429, {'message': 'x'}, {'Retry-After': '3600'})
        d = ghrest.Deadline(900, sleep, lambda: clock[0])
        c = ghrest.Client(
            run=Script(short, short, short, hour),
            deadline=d,
            now=lambda: NOW,
            pause=paused.append,
            max_wait=math.inf,
        )
        with self.assertRaises(ghrest.DeadlineError):
            c.get('p')
        self.assertEqual((slept, paused), ([1, 1, 1], [1, 1, 1, 3600]))

    def test_a_last_attempt_cooldown_on_a_read_is_weighed_and_not_slept(self):
        """No attempt follows the last one, so its cooldown is weighed against the clock
        instead of being spent: one the run has room for leaves the allowance to its
        other work, and one it has no room for ends the call out of time. Either way the
        read is over, so sleeping it buys the call nothing."""
        short = reply(429, {'message': 'x'}, {'Retry-After': '1'})
        hour = reply(429, {'message': 'x'}, {'Retry-After': '3600'})
        for total, expected, rate_limited in (
            (7200, ghrest.ApiError, True),
            (3600, ghrest.DeadlineError, False),
        ):
            with self.subTest(total=total):
                clock, slept = [0.0], []

                def sleep(seconds, clock=clock, slept=slept):
                    slept.append(seconds)
                    clock[0] += seconds

                d = ghrest.Deadline(total, sleep, lambda clock=clock: clock[0])
                c = ghrest.Client(
                    run=Script(short, short, short, hour),
                    deadline=d,
                    now=lambda: NOW,
                    max_wait=math.inf,
                )
                with self.assertRaises(expected) as caught:
                    c.get('p')
                self.assertEqual(caught.exception.rate_limited, rate_limited)
                self.assertIs(type(caught.exception) is ghrest.DeadlineError, not rate_limited)
                self.assertEqual(slept, [1, 1, 1])
                self.assertEqual(d.left(), total - 3)

    def test_a_backoff_past_the_deadline_takes_the_out_of_time_exit(self):
        clock, slept = [0.0], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds

        d = ghrest.Deadline(3, sleep, lambda: clock[0])
        c = ghrest.Client(run=Script(*(reply(502) for _ in range(4))), deadline=d, now=lambda: NOW)
        with self.assertRaises(ghrest.DeadlineError):
            c.get('p')
        self.assertEqual(slept, [2])

    def test_the_run_clock_refuses_a_wait_it_has_no_room_for(self):
        d = ghrest.Deadline(10, lambda s: None, lambda: 0.0)
        with self.assertRaises(ghrest.DeadlineError) as caught:
            d.wait(30)
        self.assertFalse(caught.exception.rate_limited)
        self.assertIsNone(caught.exception.status)

    def test_a_retry_waking_exactly_at_the_deadline_takes_the_out_of_time_exit(self):
        """The wait that lands on zero is taken and the attempt behind it is refused.
        The two comparisons have to agree: either one off by a boundary hands the
        subprocess a timeout of 0, and the run files a timeout against whichever call
        was holding the clock instead of its own out-of-time exit."""
        clock, slept, timeouts = [0.0], [], []

        def sleep(seconds):
            slept.append(seconds)
            clock[0] += seconds

        def run(args, stdin=None, timeout=None):
            timeouts.append(timeout)
            return reply(429, {'message': 'x'}, {'Retry-After': '10'})

        d = ghrest.Deadline(10, sleep, lambda: clock[0])
        c = ghrest.Client(run=run, deadline=d, now=lambda: NOW, max_wait=math.inf)
        with self.assertRaises(ghrest.DeadlineError):
            c.get('p')
        self.assertEqual((slept, timeouts), ([10], [10]))

    def test_a_write_the_clock_cut_off_carries_whether_it_may_have_applied(self):
        """Ruling 3 at the clock, both directions: the deadline error says whether an
        attempt reached GitHub, because the caller owns the outcome of a write already
        sent and must not word it as one that did not happen."""
        for failure, may_have_applied in (
            (reply(500), True),
            (subprocess.CompletedProcess(['gh'], 1, b'', b'dial tcp: i/o timeout'), False),
        ):
            with self.subTest(may_have_applied=may_have_applied):
                d = ghrest.Deadline(3, lambda s: None, lambda: 0.0)
                c, run, _ = client(failure, failure, deadline=d)
                with self.assertRaises(ghrest.DeadlineError) as caught:
                    c.request('DELETE', 'p/versions/9')
                self.assertIs(caught.exception.transmitted, may_have_applied)
                self.assertEqual(len(run.calls), 2)

    def test_an_attempt_the_clock_cannot_finish_is_refused_before_it_starts(self):
        """The floor is the clock's, not the subprocess's: gh handed less than its own
        round trip is killed inside it having reached nothing, and its TimeoutExpired
        would still say the write may have been sent. So the attempt is never launched,
        and the refusal names what one attempt needs."""
        clock = [0.0]
        d = ghrest.Deadline(100, lambda s: None, lambda: clock[0])
        c, run, _ = client(reply(200, {}), deadline=d)
        clock[0] = 100 - ghrest.MIN_ATTEMPT_SECS / 2
        with self.assertRaises(ghrest.DeadlineError) as caught:
            c.get('p')
        self.assertFalse(caught.exception.transmitted)
        self.assertIn(
            f'under the {ghrest.MIN_ATTEMPT_SECS:g}s one attempt needs', str(caught.exception)
        )
        self.assertEqual(run.calls, [], 'nothing is launched that cannot finish')

    def test_a_write_the_clock_had_no_room_to_send_is_not_reported_as_sent(self):
        """The boundary attempt a sweep running up against its clock makes: the retry
        would be handed a few hundred milliseconds, be killed inside gh's startup and
        come back as possibly sent, paging a human to reconcile a write that never
        left. The floor refuses it instead, so the out-of-time exit carries the
        transmission the attempts actually made."""
        clock, launched = [0.0], []

        def sleep(seconds):
            clock[0] += seconds

        def run(args, stdin=None, timeout=None):
            launched.append(timeout)
            if len(launched) == 1:
                clock[0] += 100 - 2 - ghrest.MIN_ATTEMPT_SECS / 2
                return subprocess.CompletedProcess(['gh'], 1, b'', b'dial tcp: i/o timeout')
            raise subprocess.TimeoutExpired(['gh'], timeout)

        d = ghrest.Deadline(100, sleep, lambda: clock[0])
        c = ghrest.Client(run=run, deadline=d, now=lambda: NOW)
        with self.assertRaises(ghrest.DeadlineError) as caught:
            c.request('DELETE', 'p/versions/9')
        self.assertFalse(caught.exception.transmitted)
        self.assertEqual(len(launched), 1, launched)

    def test_a_client_with_no_deadline_is_bounded_by_nothing_new(self):
        c, run, sleeps = client(reply(500), reply(200, [1]))
        self.assertEqual(c.get('p'), [1])
        self.assertEqual((run.calls[0][2], sleeps), (None, [2]))


class Deletions(unittest.TestCase):
    """The one answer every handler of a deletion reads, in place of each deciding for
    itself from `rate_limited`, `transmitted` and the exception type."""

    def test_every_cause_prices_the_work_it_leaves(self):
        """What a deletion owes is read off its cause and never passed in, so no
        consumer can call a refusal a completed deletion, and a cause cannot be added
        without pricing what it leaves. `credited` is narrower than owing nothing:
        only this run's own write counts as a deletion it made."""
        priced = {
            ghrest.DELETED: (False, True),
            ghrest.ALREADY_GONE: (False, False),
            ghrest.WITHDRAWN: (False, False),
            ghrest.REFUSED: (True, False),
            ghrest.HELD: (True, False),
            ghrest.MOVED: (True, False),
            ghrest.UNKNOWN: (True, False),
        }
        for cause, (owed, credited) in priced.items():
            with self.subTest(cause=cause):
                deletion = ghrest.Deletion(cause, 'why')
                self.assertEqual((deletion.owed, deletion.credited), (owed, credited))
        self.assertEqual(
            set(ghrest.DELETION_OWED),
            {cause for cause, (owed, _) in priced.items() if owed},
            'a cause outside this table would be read as owing nothing',
        )

    def test_a_refusal_is_classified_by_what_it_could_have_applied(self):
        """An attempt that reached GitHub leaves an outcome nothing here reads, whatever
        else the refusal was; a cooldown the client handed back held the write; any other
        refusal GitHub answered applied nothing. The detail carries the refusal's own
        words, so the handler reporting it never re-words the error."""
        cases = (
            (ghrest.ApiError(None, 'the reply was lost', transmitted=True), ghrest.UNKNOWN),
            (
                ghrest.WriteDeferredError(
                    429, 'held after a send', rate_limited=True, transmitted=True
                ),
                ghrest.UNKNOWN,
            ),
            (
                ghrest.WriteDeferredError(429, 'the cooldown is over', rate_limited=True),
                ghrest.HELD,
            ),
            (ghrest.ApiError(429, 'rate limited until noon', rate_limited=True), ghrest.REFUSED),
            (ghrest.ApiError(403, 'forbidden'), ghrest.REFUSED),
        )
        for err, cause in cases:
            with self.subTest(error=str(err)):
                deletion = ghrest.deletion_refused(err)
                self.assertEqual(deletion.cause, cause)
                self.assertEqual(deletion.detail, str(err))
                self.assertTrue(deletion.owed, 'every refusal leaves work')


class Links(unittest.TestCase):
    """The Link parser against RFC 8288 sections 3 to 3.3, and the URL check every
    page request passes. Every expected value comes from the RFC or from gh's
    source, not from the parser."""

    def nxt(self, field, url=f'{API}repos/o/a/tags?per_page=100&page=1'):
        return ghrest.next_link({'link': field}, url)

    def test_a_relation_is_a_token_in_a_space_separated_list(self):
        for field, want in (
            ('<https://api.github.com/x?page=2>; rel="next"', f'{API}x?page=2'),
            ('<https://api.github.com/x?page=2>; rel=next', f'{API}x?page=2'),
            ('<https://api.github.com/x?page=2>; rel = "next"', f'{API}x?page=2'),
            ('<https://api.github.com/x?page=2>; type="text/json"; rel=next', f'{API}x?page=2'),
            ('<https://api.github.com/x?page=2>; rel="last next"', f'{API}x?page=2'),
            ('<https://api.github.com/x?page=2>; rel="next last"', f'{API}x?page=2'),
            ('<https://api.github.com/x?page=2>; rel="nextish"', None),
            ('<https://api.github.com/x?page=2>; rel="prefetch"', None),
        ):
            with self.subTest(field):
                self.assertEqual(self.nxt(field), want)

    def test_a_relation_written_with_no_value_is_metadata_that_cannot_be_read(self):
        """RFC 9110 section 5.6.6: a parameter written with `=` carries a token or
        a quoted string, and a `rel` must name a relation (RFC 8288 section 3.3).
        Either read as no relation would answer a listing that ended."""
        for field in (
            '<?after=t2>; rel=',
            '<?after=t2>; rel="next" ; rel=',
            '<?after=t2>; rel=""',
            '<?after=t2>; rel=" "',
            '<?after=t2>; rel=ne"xt',
            '<?after=t2>; type=; rel=next',
        ):
            with self.subTest(field), self.assertRaises(ghrest.LinkError):
                self.nxt(field)

    def test_only_the_first_rel_of_one_entry_counts(self):
        """RFC 8288 section 3.3: later rel parameters of an entry are ignored."""
        self.assertEqual(
            self.nxt('<https://api.github.com/x?page=2>; rel="next"; rel="prev"'),
            f'{API}x?page=2',
        )
        self.assertIsNone(self.nxt('<https://api.github.com/x?page=2>; rel="prev"; rel="next"'))

    def test_a_relative_target_is_resolved_against_the_response_url(self):
        """RFC 8288 section 3.1. Passing it on unresolved asked `gh` for
        `?page=2` at the API root, losing the collection."""
        self.assertEqual(self.nxt('<?page=2>; rel=next'), f'{API}repos/o/a/tags?page=2')
        self.assertEqual(self.nxt('<v2?page=2>; rel=next'), f'{API}repos/o/a/v2?page=2')

    def test_two_spellings_of_one_next_page_are_one_page(self):
        """Targets are compared once resolved and validated, so a relative and an
        absolute spelling of one URL are not two conflicting next pages."""
        field = (
            '<?after=t2>; rel=next, <https://API.github.com:443/repos/o/a/tags?after=t2>; rel=next'
        )
        self.assertEqual(self.nxt(field), f'{API}repos/o/a/tags?after=t2')

    def test_an_entry_with_an_anchor_describes_another_context(self):
        self.assertIsNone(self.nxt('<https://api.github.com/x?page=2>; rel=next; anchor="#f"'))

    def test_entries_from_repeated_field_lines_are_one_field(self):
        """RFC 9110 section 5.3: repeated field lines are comma-joined, so a
        rel=next on the second line is not overwritten by it."""
        out = (
            b'HTTP/2.0 200 R\n'
            b'Link: <https://api.github.com/x?page=9>; rel="last"\r\n'
            b'Link: <https://api.github.com/x?page=2>; rel="next"\r\n\r\n[]'
        )
        resp = ghrest.parse(out)
        self.assertEqual(ghrest.next_link(resp.headers, f'{API}x?page=1'), f'{API}x?page=2')

    def test_metadata_that_cannot_be_read_is_not_a_listing_that_ended(self):
        for field in (
            '<https://api.github.com/x?page=2>; rel="next',
            '<https://api.github.com/x?page=2; rel=next',
            'https://api.github.com/x?page=2; rel=next',
            '<https://api.github.com/a?page=2>; rel=next, <https://api.github.com/b?page=3>; rel=next',
        ):
            with self.subTest(field), self.assertRaises(ghrest.LinkError):
                self.nxt(field)

    def test_a_target_that_is_no_url_is_a_link_error(self):
        """CPython's urlsplit raises ValueError on an unmatched IPv6 bracket, which
        an `except ApiError` arm would not see."""
        for field in ('<https://[::1>; rel=next', '<https://[::1/x>; rel=next'):
            with self.subTest(field), self.assertRaises(ghrest.LinkError):
                self.nxt(field)

    def test_a_next_page_off_the_api_base_is_refused(self):
        """A response header must not choose where the next request, and this
        run's credential, goes: `gh api` takes an absolute URL as the request URL.
        https://github.com/cli/cli/blob/v2.96.0/pkg/cmd/api/http.go"""
        for field in (
            '<https://evil.example/repos/o/a/tags?page=2>; rel=next',
            '<https://evil.example/api/v3/repos/o/a/tags?page=2>; rel=next',
            '<https://api.github.com.evil.example/x?page=2>; rel=next',
            '<//evil.example/x?page=2>; rel=next',
            '<http://api.github.com/x?page=2>; rel=next',
            '<https://user:pw@api.github.com/x?page=2>; rel=next',
            '<ftp://api.github.com/x?page=2>; rel=next',
            '<https://api.github.com:8443/x?page=2>; rel=next',
        ):
            with self.subTest(field), self.assertRaises(ghrest.LinkError):
                self.nxt(field)

    def test_a_target_whose_path_spells_a_url_is_refused(self):
        """A path that still spells a URL below the base holds an empty segment,
        which a hop that collapses slashes reads as another request."""
        for field in (
            '<https://api.github.com/https://evil.example/x>; rel=next',
            '</https://evil.example/x>; rel=next',
        ):
            with (
                self.subTest(field),
                self.assertRaisesRegex(ghrest.LinkError, 'ambiguous path segment'),
            ):
                self.nxt(field)
        base = 'https://ghes.example/api/v3/'
        headers = {'link': '<https://ghes.example/api/v3/https://evil.example/x>; rel=next'}
        with self.assertRaises(ghrest.LinkError):
            ghrest.next_link(headers, f'{base}repos/o/a/tags', base)

    def test_a_query_is_opaque_and_kept_as_spelled(self):
        """gh sends an argument holding '://' verbatim, so a URL inside the query
        is cursor text and not a destination; repeated parameters keep their
        order, since the server may read them by position.
        https://github.com/cli/cli/blob/v2.96.0/pkg/cmd/api/http.go"""
        for query in ('page=2&u=https://evil.example/x', 'a=2&a=1', 'after=Y3Vy%3D', 'q=a%2Fb'):
            with self.subTest(query):
                self.assertEqual(
                    self.nxt(f'<https://api.github.com/x?{query}>; rel=next'), f'{API}x?{query}'
                )

    def test_a_target_with_a_gh_placeholder_is_refused(self):
        """gh expands `{owner}`, `{repo}`, `{branch}` and their colon forms in its
        endpoint argument, an absolute URL's included, so a URL holding one is not
        the URL gh would send:
        https://github.com/cli/cli/blob/v2.96.0/pkg/cmd/api/api.go"""
        for target in (
            'https://api.github.com/repos/{owner}/{repo}/tags?after=t2',
            'https://api.github.com/repos/o/a/tags?after={branch}',
            'https://api.github.com/repos/o/a/tags?after=x:repo',
            'https://api.github.com/repos/:owner/a/tags',
            'https://api.github.com/repos/o/a/tags?after={x}',
        ):
            with (
                self.subTest(target),
                self.assertRaisesRegex(ghrest.LinkError, 'placeholder'),
            ):
                self.nxt(f'<{target}>; rel=next')

    def test_a_leading_dash_in_the_path_is_no_flag_for_an_absolute_url(self):
        """gh's last argument is now the absolute URL, which opens with `https:`."""
        self.assertEqual(
            self.nxt('<https://api.github.com/-x?page=2>; rel=next'), f'{API}-x?page=2'
        )

    def test_a_target_resolving_to_the_api_root_is_not_the_end_of_the_listing(self):
        """A target that strips to an empty path is no page request, and None is
        the only answer meaning the listing ended."""
        for field in ('<https://api.github.com/>; rel=next', '</>; rel=next'):
            with (
                self.subTest(field),
                self.assertRaisesRegex(ghrest.LinkError, 'not a page request'),
            ):
                self.nxt(field)
        with self.assertRaisesRegex(ghrest.LinkError, 'is outside'):
            self.nxt('<https://api.github.com>; rel=next')

    def test_an_ambiguous_path_segment_is_refused_without_decoding(self):
        """urljoin removes no dot segment from an absolute target, and a hop that
        decodes escapes, strips `;` parameters or treats a backslash as a
        separator can read a path under the base as one above it. The path is
        refused on any of those characters rather than on one decoding of them:
        https://www.rfc-editor.org/rfc/rfc3986.html#section-3.3"""
        base = 'https://ghes.example/api/v3/'
        for target in (
            'https://ghes.example/api/v3/../../etc?page=2',
            'https://ghes.example/api/v3/repos/o/a/../../evil',
            'https://ghes.example/api/v3/%2e%2e/%2e%2e/evil',
            'https://ghes.example/api/v3/%2E%2e/evil',
            'https://ghes.example/api/v3/./repos/o/a/tags?page=2',
            'https://ghes.example/api/v3/..;/x',
            'https://ghes.example/api/v3/%2e%2e%2f%2e%2e%2fevil',
            'https://ghes.example/api/v3/repos%2fo',
            'https://ghes.example/api/v3/repos\\..\\x',
            'https://ghes.example/api/v3/repos//o',
        ):
            with self.subTest(target), self.assertRaises(ghrest.LinkError):
                ghrest.next_link({'link': f'<{target}>; rel=next'}, f'{base}repos/o/a/tags', base)
        kept = {'link': '<https://ghes.example/api/v3/repos/o/a.b/tags?page=2>; rel=next'}
        self.assertEqual(
            ghrest.next_link(kept, f'{base}repos/o/a.b/tags', base),
            f'{base}repos/o/a.b/tags?page=2',
        )

    def test_a_fragment_is_refused(self):
        """A fragment is never sent, so a URL carrying one is not the one gh
        requests; an empty `#` delimiter counts."""
        for target in (
            'https://api.github.com/repos/o/a/tags?page=2#f',
            'https://api.github.com/repos/o/a/tags?page=2#',
        ):
            with self.subTest(target), self.assertRaisesRegex(ghrest.LinkError, 'fragment'):
                self.nxt(f'<{target}>; rel=next')

    def test_the_authority_is_one_host_however_it_is_spelled(self):
        """RFC 9110 section 4.2.3: the host is case-insensitive and https's
        default port is 443, so neither spelling is a different forge, and the
        URL handed on carries the base's own spelling."""
        for field in (
            '<https://API.GITHUB.COM/x?page=2>; rel=next',
            '<https://api.github.com:443/x?page=2>; rel=next',
            '<HTTPS://API.GITHUB.COM:443/x?page=2>; rel=next',
        ):
            with self.subTest(field):
                self.assertEqual(self.nxt(field), f'{API}x?page=2')

    def test_a_ghes_base_accepts_only_its_own_origin_and_base_path(self):
        base = 'https://ghes.example/api/v3/'
        headers = {'link': '<https://ghes.example/api/v3/repos/o/a/tags?page=2>; rel=next'}
        self.assertEqual(
            ghrest.next_link(headers, f'{base}repos/o/a/tags', base),
            f'{base}repos/o/a/tags?page=2',
        )
        off_path = {'link': '<https://ghes.example/elsewhere/repos/o/a?page=2>; rel=next'}
        with self.assertRaises(ghrest.LinkError):
            ghrest.next_link(off_path, f'{base}repos/o/a/tags', base)

    def test_a_ghes_graphql_path_is_requested_as_spelled(self):
        """gh rewrites only the bare argument `graphql` to its GraphQL endpoint and
        sends an argument holding '://' verbatim, so the absolute URL the walker
        validated is the one requested:
        https://github.com/cli/cli/blob/v2.96.0/pkg/cmd/api/http.go"""
        base = 'https://ghes.example/api/v3/'
        headers = {'link': '<https://ghes.example/api/v3/graphql>; rel=next'}
        got = ghrest.next_link(headers, f'{base}repos/o/a/tags', base)
        self.assertEqual(got, 'https://ghes.example/api/v3/graphql')
        c, run, _ = client(reply(200, []))
        with unittest.mock.patch.dict('os.environ', {'GITHUB_API_URL': base}):
            c.request('GET', got)
        self.assertEqual(run.calls[0][0][-1], got)

    def test_the_configured_forge_is_the_base(self):
        self.assertEqual(ghrest.api_base({}), 'https://api.github.com/')
        self.assertEqual(
            ghrest.api_base({'GITHUB_API_URL': 'https://ghes.example/api/v3'}),
            'https://ghes.example/api/v3/',
        )

    def test_a_request_for_an_absolute_url_off_the_base_sends_nothing(self):
        """No caller can hand gh a URL the walker would refuse."""
        for url in (
            'https://evil.example/x',
            'https://api.github.com/repos/{owner}/x',
            'https://api.github.com/x#f',
        ):
            with self.subTest(url):
                c, run, _ = client(reply(200, []))
                with self.assertRaises(ghrest.LinkError):
                    c.request('GET', url)
                self.assertEqual(run.calls, [])

    def test_the_cli_has_walk_as_its_one_command(self):
        """A next page is validated inside the walk (Walk), never handed back
        for a caller to request."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(ghrest.main(['next-link', f'{API}x?page=1']), 2)
        self.assertIn('usage: ghrest.py walk', err.getvalue())


class Continuations(unittest.TestCase):
    """A next page is the listing the walk was asked for, or nothing is taken
    from it."""

    FIRST = f'{API}repos/o/a/issues?state=open&labels=x&per_page=100&page=1'

    def walk(self, *pages, repo=None):
        """The walk of `FIRST` whose pages advertise each of `pages` in turn,
        the last ending the listing; `repo` is what `repos/o/a` answers."""
        replies, url = {}, self.FIRST
        for nxt in pages:
            replies[url] = reply(200, [len(replies)], nxt=nxt)
            url = f'{API}{nxt}'
        replies[url] = reply(200, [len(replies)])
        if repo is not None:
            replies[f'{API}repos/o/a'] = reply(200, repo)
        c, run = served(replies)
        return lambda: c.pages('repos/o/a/issues?state=open&labels=x'), run

    def test_another_repositorys_collection_is_refused(self):
        for nxt in (
            'repos/o/b/issues?state=open&labels=x&page=2',
            'repos/o/a/pulls?state=open&labels=x&page=2',
            'repos/o/a/issues/1?state=open&labels=x&page=2',
            'user/repos?state=open&labels=x&page=2',
        ):
            with self.subTest(nxt):
                walk, run = self.walk(nxt)
                with self.assertRaisesRegex(ghrest.LinkError, 'another listing'):
                    walk()
                self.assertEqual(run.calls, [self.FIRST])

    def test_a_dropped_changed_or_added_filter_is_refused(self):
        for nxt in (
            'repos/o/a/issues?state=open&page=2',
            'repos/o/a/issues?state=all&labels=x&page=2',
            'repos/o/a/issues?state=open&labels=x&labels=y&page=2',
            'repos/o/a/issues?state=open&labels=x&sort=created&page=2',
        ):
            with self.subTest(nxt):
                walk, run = self.walk(nxt)
                with self.assertRaisesRegex(ghrest.LinkError, 'changes the listing filters'):
                    walk()
                self.assertEqual(run.calls, [self.FIRST])

    def test_cursors_and_a_filter_respelled_are_the_same_listing(self):
        walk, run = self.walk(
            'repos/o/a/issues?labels=x&state=open&per_page=50&page=2',
            'repos/O/A/issues?state=open&labels=%78&after=Y3Vy',
        )
        self.assertEqual(walk(), [0, 1, 2])
        self.assertEqual(len(run.calls), 3)

    def test_the_repository_alias_is_followed_once_its_id_is_this_repositorys(self):
        walk, run = self.walk(
            'repositories/7/issues?state=open&labels=x&page=2',
            'repositories/7/issues?state=open&labels=x&page=3',
            repo={'id': 7, 'full_name': 'o/a'},
        )
        self.assertEqual(walk(), [0, 1, 2])
        self.assertEqual(run.calls.count(f'{API}repos/o/a'), 1)

    def test_an_alias_naming_another_repository_is_refused(self):
        walk, run = self.walk('repositories/8/issues?state=open&labels=x&page=2', repo={'id': 7})
        with self.assertRaisesRegex(ghrest.LinkError, 'names id 8, not 7'):
            walk()
        self.assertNotIn(f'{API}repositories/8/issues?state=open&labels=x&page=2', run.calls)

    def test_an_alias_is_refused_when_the_repository_answers_no_integer_id(self):
        for repo in ({'id': True}, {'id': '7'}, {'id': 7.0}, {}, [7], b''):
            with self.subTest(repo=repo):
                walk, _ = self.walk('repositories/7/issues?state=open&labels=x&page=2', repo=repo)
                with self.assertRaisesRegex(ghrest.LinkError, 'answered no id'):
                    walk()

    def test_an_alias_spelled_off_the_rest_of_the_path_is_refused(self):
        for nxt in (
            'repositories/07/issues?state=open&labels=x&page=2',
            'repositories/7/pulls?state=open&labels=x&page=2',
            'repositories/7?state=open&labels=x&page=2',
            'repositories/x/issues?state=open&labels=x&page=2',
        ):
            with self.subTest(nxt):
                walk, run = self.walk(nxt, repo={'id': 7})
                with self.assertRaisesRegex(ghrest.LinkError, 'another listing'):
                    walk()
                self.assertEqual(run.calls, [self.FIRST])

    def test_since_is_a_cursor_only_on_the_listings_that_page_on_it(self):
        for path in ('users', 'organizations', 'repositories'):
            with self.subTest(path):
                c, _ = served(
                    {
                        f'{API}{path}?per_page=100&page=1': reply(
                            200, [0], nxt=f'{path}?per_page=100&since=46'
                        ),
                        f'{API}{path}?per_page=100&since=46': reply(200, [1]),
                    }
                )
                self.assertEqual(c.pages(path), [0, 1])
        for asked, nxt in (
            ('p?since=2020', 'p?since=2021&page=2'),
            (
                'repos/o/a/issues?state=open',
                'repos/o/a/issues?state=open&since=2999-01-01T00:00:00Z',
            ),
            ('users/u/repos', 'users/u/repos?since=46'),
        ):
            with self.subTest(asked):
                first = f'{API}{asked}{"&" if "?" in asked else "?"}per_page=100&page=1'
                c, run = served({first: reply(200, [0], nxt=nxt)})
                with self.assertRaisesRegex(ghrest.LinkError, 'changes the listing filters'):
                    c.pages(asked)
                self.assertEqual(run.calls, [first])

    def test_a_continuation_changing_before_is_refused(self):
        for asked, nxt in (
            ('notifications?before=2020', 'notifications?before=2019&page=2'),
            ('user/repos', 'user/repos?before=2020-01-01T00:00:00Z&page=2'),
            ('repos/o/a/activity', 'repos/o/a/activity?before=Y3Vy'),
        ):
            with self.subTest(asked):
                first = f'{API}{asked}{"&" if "?" in asked else "?"}per_page=100&page=1'
                c, run = served({first: reply(200, [0], nxt=nxt)})
                with self.assertRaisesRegex(ghrest.LinkError, 'changes the listing filters'):
                    c.pages(asked)
                self.assertEqual(run.calls, [first])

    def test_an_owner_listing_is_followed_under_its_id_alias(self):
        for path, owner, nxt in (
            ('users/torvalds/repos', 'users/torvalds', 'user/1024025/repos?page=2'),
            ('orgs/github/repos', 'orgs/github', 'organizations/1024025/repos?page=2'),
        ):
            with self.subTest(path):
                c, run = served(
                    {
                        f'{API}{path}?per_page=100&page=1': reply(200, [0], nxt=nxt),
                        f'{API}{nxt}': reply(200, [1]),
                        f'{API}{owner}': reply(200, {'id': 1024025}),
                    }
                )
                self.assertEqual(c.pages(path), [0, 1])
                self.assertEqual(run.calls.count(f'{API}{owner}'), 1)

    def test_an_owner_alias_naming_another_id_or_listing_is_refused(self):
        for path, owner, nxt, why in (
            ('users/u/repos', 'users/u', 'user/8/repos?page=2', 'names id 8, not 7'),
            ('orgs/o/repos', 'orgs/o', 'organizations/8/repos?page=2', 'names id 8, not 7'),
            ('users/u/repos', 'users/u', 'organizations/7/repos?page=2', 'another listing'),
            ('users/u/repos', 'users/u', 'user/7/packages?page=2', 'another listing'),
            ('orgs/o/repos', 'orgs/o', 'organizations/07/repos?page=2', 'another listing'),
        ):
            with self.subTest(nxt):
                first = f'{API}{path}?per_page=100&page=1'
                c, run = served(
                    {first: reply(200, [0], nxt=nxt), f'{API}{owner}': reply(200, {'id': 7})}
                )
                with self.assertRaisesRegex(ghrest.LinkError, why):
                    c.pages(path)
                self.assertNotIn(f'{API}{nxt}', run.calls)

    def test_an_owner_name_in_another_case_is_the_same_listing(self):
        c, _ = served(
            {
                f'{API}users/u/repos?per_page=100&page=1': reply(
                    200, [0], nxt='users/U/repos?page=2'
                ),
                f'{API}users/U/repos?page=2': reply(200, [1]),
            }
        )
        self.assertEqual(c.pages('users/u/repos'), [0, 1])


class Runs(unittest.TestCase):
    """Workflow-run searches GitHub serves only their first 1000 results of."""

    PATH = 'repos/o/a/actions/runs?branch=main&status=completed'
    FIRST = f'{API}{PATH}&per_page=100&page=1'

    def listing(self, pages, total):
        """A served walk whose pages hold `pages` (lists of runs), each page
        but the last advertising the next by cursor."""
        replies, url = {}, self.FIRST
        for n, runs in enumerate(pages):
            more = n + 1 < len(pages)
            nxt = f'{self.PATH}&after=c{n + 1}' if more else None
            replies[url] = reply(200, {'total_count': total, 'workflow_runs': runs}, nxt=nxt)
            url = f'{API}{nxt}'
        return served(replies)

    def test_a_run_on_page_one_stops_the_walk_there(self):
        c, run = self.listing([[{'id': 1}, {'id': 2}, {'id': 3}], [{'id': 4}]], total=5000)
        self.assertEqual(c.runs(self.PATH, stop=lambda r: r['id'] == 2), [{'id': 1}, {'id': 2}])
        self.assertEqual(run.calls, [self.FIRST])

    def test_a_listing_ending_below_the_ceiling_is_the_whole_answer(self):
        c, run = self.listing([[{'id': n} for n in range(100)], [{'id': 100}]], total=101)
        self.assertEqual(len(c.runs(self.PATH, stop=lambda r: False)), 101)
        self.assertEqual(len(run.calls), 2)

    def test_a_saturated_search_without_its_answer_is_inconclusive(self):
        full = [[{'id': p * 100 + n} for n in range(100)] for p in range(10)]
        for total in (1000, 4321):
            with self.subTest(total=total):
                c, run = self.listing(full, total=total)
                with self.assertRaisesRegex(ghrest.SearchCeilingError, '1000-result'):
                    c.runs(self.PATH, stop=lambda r: False)
                self.assertEqual(len(run.calls), 10)
        c, _ = self.listing([[{'id': 1}]], total=1000)
        with self.assertRaises(ghrest.SearchCeilingError):
            c.runs(self.PATH)
        c, _ = self.listing(full, total=1000)
        self.assertEqual(c.runs(self.PATH, stop=lambda r: r['id'] == 999)[-1], {'id': 999})

    def test_a_page_that_is_not_the_run_envelope_raises(self):
        for body in (
            [],
            {'workflow_runs': []},
            {'total_count': True, 'workflow_runs': []},
            {'total_count': '1', 'workflow_runs': []},
            {'total_count': 1, 'workflow_runs': {}},
            {'total_count': 1, 'workflow_runs': [1]},
        ):
            with self.subTest(body=body):
                c, _ = served({self.FIRST: reply(200, body)})
                with self.assertRaisesRegex(ghrest.ApiError, 'the page is not'):
                    c.runs(self.PATH, stop=lambda r: True)


class Walk(unittest.TestCase):
    """`ghrest.py walk`, the traversal the shell scripts and workflows read."""

    PATH = 'repos/o/r/x'
    FIRST = f'{API}repos/o/r/x?per_page=100&page=1'
    NEXT = f'{API}repositories/1/x?page=2'
    REPO = f'{API}repos/o/r'

    @staticmethod
    def raw(body, nxt=None):
        """A page whose Link field gives the next target unquoted (`rel=next`),
        a spelling RFC 8288 allows."""
        link = f'Link: <{nxt}>; rel=next\r\n' if nxt else ''
        out = f'HTTP/2.0 200 OK\n{link}\r\n'.encode() + json.dumps(body).encode()
        return subprocess.CompletedProcess(['gh'], 0, out, b'')

    def run_walk(self, replies, *argv, clock=None):
        """`ghrest.py walk PATH *argv` against `replies`, the repository
        answering id 1 so the `repositories/1` continuation is its own."""
        run = Served({self.REPO: reply(200, {'id': 1}), **replies})

        def make(deadline):
            if deadline is not None and clock is not None:
                deadline.now = clock
                deadline.started = clock()
            return ghrest.Client(run=run, sleep=lambda _s: None, deadline=deadline)

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ghrest.main(['walk', *argv], make=make)
        return rc, out.getvalue(), err.getvalue(), run.calls

    def test_every_page_is_read_and_each_item_printed_once_the_walk_ended(self):
        replies = {
            self.FIRST: self.raw([{'id': 1, 'name': 'a b'}], self.NEXT),
            self.NEXT: self.raw([{'id': 2}]),
        }
        rc, out, err, calls = self.run_walk(replies, self.PATH)
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, '{"id":1,"name":"a b"}\n{"id":2}\n')
        self.assertEqual(calls, [self.FIRST, self.REPO, self.NEXT])

    def test_a_failed_later_page_prints_nothing_and_exits_2(self):
        rc, out, err, _ = self.run_walk({self.FIRST: self.raw([{'id': 1}], self.NEXT)}, self.PATH)
        self.assertEqual((rc, out), (2, ''))
        self.assertIn('HTTP 404', err)

    def test_a_limit_met_on_page_one_never_reads_page_two(self):
        first = f'{API}{self.PATH}?per_page=2&page=1'
        replies = {first: self.raw([{'id': 1}, {'id': 2}], self.NEXT)}
        rc, out, err, calls = self.run_walk(replies, self.PATH, '--per-page', '2', '--limit', '1')
        self.assertEqual(rc, 0, err)
        self.assertEqual(out, '{"id":1}\n')
        self.assertEqual(calls, [first])
        rc, out, _, _ = self.run_walk(replies, self.PATH, '--per-page', '2', '--limit', '3')
        self.assertEqual((rc, out), (2, ''))

    def test_a_keyed_walk_refuses_a_page_that_is_not_its_envelope(self):
        good = {self.FIRST: self.raw({'hooks': [{'id': 1}]})}
        rc, out, err, _ = self.run_walk(good, self.PATH, '--key', 'hooks')
        self.assertEqual((rc, out), (0, '{"id":1}\n'), err)
        for body in ([{'id': 1}], {'hooks': {}}, {}):
            with self.subTest(body):
                replies = {self.FIRST: self.raw(body)}
                rc, out, err, _ = self.run_walk(replies, self.PATH, '--key', 'hooks')
                self.assertEqual((rc, out), (2, ''))
                self.assertIn("is not an object with a 'hooks' list", err)
        rc, out, err, _ = self.run_walk({self.FIRST: self.raw({'hooks': []})}, self.PATH)
        self.assertEqual((rc, out), (2, ''))
        self.assertIn('is not a list', err)

    def test_an_unusable_next_page_prints_nothing(self):
        replies = {self.FIRST: self.raw([{'id': 1}], 'https://evil.example/x?page=2')}
        rc, out, err, calls = self.run_walk(replies, self.PATH)
        self.assertEqual((rc, out), (2, ''))
        self.assertIn('outside https://api.github.com/', err)
        self.assertEqual(calls, [self.FIRST])

    def test_a_listing_past_its_cap_prints_nothing(self):
        replies = {self.FIRST: self.raw([{'id': 1}], self.NEXT)}
        rc, out, err, _ = self.run_walk(replies, self.PATH, '--cap', '1')
        self.assertEqual((rc, out), (2, ''))
        self.assertIn('1 pages did not reach the end', err)

    def test_a_walk_that_ends_past_its_deadline_prints_nothing(self):
        ticks = iter([0.0, 0.0, 1.0, 9.0])
        rc, out, err, calls = self.run_walk(
            {self.FIRST: self.raw([{'id': 1}])},
            self.PATH,
            '--deadline',
            '5',
            clock=lambda: next(ticks),
        )
        self.assertEqual((rc, out), (2, ''))
        self.assertIn('deadline passed', err)
        self.assertEqual(calls, [self.FIRST])

    def test_a_page_ending_before_the_stop_time_is_the_last_read(self):
        old = {'id': 1, 'updated_at': '2026-01-01T00:00:00Z'}
        new = {'id': 1, 'updated_at': '2026-06-01T00:00:00Z'}
        floor = str(datetime(2026, 3, 1, tzinfo=UTC).timestamp())
        argv = (self.PATH, '--stop-before', 'updated_at', floor)
        rc, out, err, calls = self.run_walk({self.FIRST: self.raw([new, old], self.NEXT)}, *argv)
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(out.splitlines()), 2)
        self.assertEqual(calls, [self.FIRST])
        replies = {self.FIRST: self.raw([old, new], self.NEXT), self.NEXT: self.raw([])}
        rc, out, err, calls = self.run_walk(replies, *argv)
        self.assertEqual(rc, 0, err)
        self.assertEqual(calls, [self.FIRST, self.REPO, self.NEXT])

    def test_a_last_item_without_the_stop_time_fails_the_walk(self):
        floor = str(datetime(2026, 3, 1, tzinfo=UTC).timestamp())
        for last in (
            {'id': 1},
            {'updated_at': 5},
            {'updated_at': 'soon'},
            {'updated_at': '2026-01-01T00:00:00'},
            'x',
        ):
            with self.subTest(last):
                replies = {self.FIRST: self.raw([last], self.NEXT)}
                rc, out, err, _ = self.run_walk(
                    replies, self.PATH, '--stop-before', 'updated_at', floor
                )
                self.assertEqual((rc, out), (2, ''))
                self.assertIn('no ISO 8601 updated_at to stop at', err)
        rc, _, err, _ = self.run_walk({}, self.PATH, '--stop-before', 'updated_at', 'soon')
        self.assertEqual(rc, 2)
        self.assertIn("'soon' is not an epoch time", err)

    def test_a_walk_the_deadline_leaves_room_for_answers(self):
        rc, out, err, _ = self.run_walk({self.FIRST: self.raw([1])}, self.PATH, '--deadline', '60')
        self.assertEqual((rc, out), (0, '1\n'), err)

    def test_a_bad_invocation_reads_nothing(self):
        for argv in ([], ['x', '--cap', '0'], ['x', '--limit', '0'], ['x', '--cap', 'n']):
            with self.subTest(argv):
                rc, out, _, calls = self.run_walk({}, *argv)
                self.assertEqual((rc, out, calls), (2, '', []))

    def test_a_run_search_prints_every_run_of_every_page(self):
        nxt = f'{API}repositories/1/x?after=c1'
        replies = {
            self.FIRST: self.raw({'total_count': 2, 'workflow_runs': [{'id': 1}]}, nxt),
            nxt: self.raw({'total_count': 2, 'workflow_runs': [{'id': 2}]}),
        }
        rc, out, err, calls = self.run_walk(replies, self.PATH, '--runs')
        self.assertEqual((rc, out), (0, '{"id":1}\n{"id":2}\n'), err)
        self.assertEqual(calls, [self.FIRST, self.REPO, nxt])

    def test_a_run_search_at_the_ceiling_prints_nothing(self):
        for total in (1000, 1001):
            with self.subTest(total=total):
                page = self.raw({'total_count': total, 'workflow_runs': [{'id': 1}]})
                rc, out, err, _ = self.run_walk({self.FIRST: page}, self.PATH, '--runs')
                self.assertEqual((rc, out), (2, ''))
                self.assertIn('1000-result search ceiling', err)
        rc, out, err, _ = self.run_walk(
            {self.FIRST: self.raw({'workflow_runs': []})}, self.PATH, '--runs'
        )
        self.assertEqual((rc, out), (2, ''))
        self.assertIn('not a workflow-run listing', err)

    def test_a_run_search_takes_no_option_that_would_end_it_early(self):
        for extra in (
            ['--key', 'workflow_runs'],
            ['--cap', '1'],
            ['--limit', '1'],
            ['--stop-before', 'created_at', '0'],
        ):
            with self.subTest(extra):
                rc, out, err, calls = self.run_walk({}, self.PATH, '--runs', *extra)
                self.assertEqual((rc, out, calls), (2, '', []))
                self.assertIn('--runs reads a whole run search', err)


class Pages(unittest.TestCase):
    def test_a_short_page_advertising_a_next_page_is_followed(self):
        """Five items plus a valid next link on a request for 100 is a prefix of
        the listing, not the whole of it: the page size GitHub answers is its
        own business and only its Link header ends the listing. The second page
        is served only at the opaque target the first advertised, so following
        it is what passes."""
        c, run = served(
            {
                f'{API}p?per_page=100&page=1': reply(200, [0, 1, 2, 3, 4], nxt='p?after=t2'),
                f'{API}p?after=t2': reply(200, [5, 6]),
            }
        )
        self.assertEqual(c.pages('p'), [0, 1, 2, 3, 4, 5, 6])
        self.assertEqual(run.calls, [f'{API}p?per_page=100&page=1', f'{API}p?after=t2'])

    def test_full_pages_to_the_cap_with_no_next_link_are_the_whole_listing(self):
        """Exactly `cap` full pages that advertise no next page have ended, so
        the cap is not met: 1,000 items in ten full pages is a complete read."""
        pages = {f'{API}p?per_page=100&page=1': reply(200, [0] * 100, nxt='p?after=t1')}
        for n in range(1, 9):
            pages[f'{API}p?after=t{n}'] = reply(200, [n] * 100, nxt=f'p?after=t{n + 1}')
        pages[f'{API}p?after=t9'] = reply(200, [9] * 100)
        c, run = served(pages)
        self.assertEqual(len(c.pages('p', per_page=100, cap=10)), 1000)
        self.assertEqual(len(run.calls), 10)
        self.assertEqual(run.calls[-1], f'{API}p?after=t9')

    def test_a_page_past_the_cap_is_a_visible_failure(self):
        c, run, _ = client(*(reply(200, [0, 1], nxt=f'p?per_page=2&page={n}') for n in (2, 3)))
        with self.assertRaises(ghrest.PageCapError) as caught:
            c.pages('p', per_page=2, cap=2)
        self.assertIn('2 pages did not reach the end', str(caught.exception))
        self.assertEqual(len(run.calls), 2)

    def test_no_next_link_ends_the_listing_on_the_first_page(self):
        c, run, _ = client(reply(200, list(range(100))))
        self.assertEqual(c.pages('user/repos?affiliation=owner'), list(range(100)))
        self.assertEqual(len(run.calls), 1)

    def test_a_stop_predicate_ends_the_read_without_meeting_the_cap(self):
        c, run, _ = client(reply(200, {'check_runs': [1, 2, 3]}, nxt='p?per_page=100&page=2'))
        self.assertEqual(c.pages('p', key='check_runs', cap=1, stop=lambda n: n == 3), [1, 2])
        self.assertEqual(run.calls[0][0][-1], f'{API}p?per_page=100&page=1')

    def test_a_repeated_target_is_refused_rather_than_walked_again(self):
        here = 'p?per_page=100&page=1'
        c, run, _ = client(reply(200, [0], nxt=here))
        with self.assertRaises(ghrest.LinkError) as caught:
            c.pages('p')
        self.assertIn('already read', str(caught.exception))
        self.assertEqual(len(run.calls), 1)
        c, run, _ = client(
            reply(200, [0], nxt='p?after=a'),
            reply(200, [1], nxt='p?after=b'),
            reply(200, [2], nxt='p?after=a'),
        )
        with self.assertRaises(ghrest.LinkError):
            c.pages('p')
        self.assertEqual(len(run.calls), 3)

    def test_reordered_parameters_are_two_pages_and_not_a_cycle(self):
        """A server may read repeated or opaque parameters by position, so the
        cycle check compares URLs as spelled."""
        c, run = served(
            {
                f'{API}p?per_page=100&page=1': reply(200, [0], nxt='p?after=1&after=2'),
                f'{API}p?after=1&after=2': reply(200, [1], nxt='p?after=2&after=1'),
                f'{API}p?after=2&after=1': reply(200, [2]),
            }
        )
        self.assertEqual(c.pages('p'), [0, 1, 2])
        self.assertEqual(run.calls[1:], [f'{API}p?after=1&after=2', f'{API}p?after=2&after=1'])

    def test_a_cap_below_one_reads_nothing_and_raises(self):
        """A walk that may read no page cannot answer a listing, so it is refused
        rather than answered as an empty one."""
        for cap in (0, -1):
            with self.subTest(cap=cap):
                c, run, _ = client(reply(200, [0]))
                with self.assertRaises(ValueError):
                    c.pages('p', cap=cap)
                with self.assertRaises(ValueError):
                    list(c.page_responses('p', cap=cap))
                self.assertEqual(run.calls, [])

    def test_every_request_the_walk_makes_is_an_absolute_url_on_the_base(self):
        """The first page included, so gh is never handed a path it would expand
        placeholders in or route by its own configured host."""
        c, run = served(
            {
                f'{API}repos/o/a/tags?per_page=100&page=1': reply(
                    200, [0], nxt='repositories/7/tags?after=c'
                ),
                f'{API}repos/o/a': reply(200, {'id': 7}),
                f'{API}repositories/7/tags?after=c': reply(200, [1]),
            }
        )
        self.assertEqual(c.pages('repos/o/a/tags'), [0, 1])
        self.assertTrue(all(u.startswith(API) for u in run.calls))
        for path in ('repos/{owner}/{repo}/tags', 'repos/o/:repo/tags', '//evil.example/x', '../x'):
            with self.subTest(path):
                c, run = served({})
                with self.assertRaises(ghrest.LinkError):
                    c.pages(path)
                self.assertEqual(run.calls, [])

    def test_an_unusable_next_target_fails_the_read(self):
        out = b'HTTP/2.0 200 R\nLink: <https://evil.example/p?page=2>; rel="next"\r\n\r\n[0]'
        c, run, _ = client(subprocess.CompletedProcess(['gh'], 0, out, b''))
        with self.assertRaises(ghrest.LinkError):
            c.pages('p')
        self.assertEqual(len(run.calls), 1)

    def test_a_failed_later_page_is_not_the_end_of_the_listing(self):
        c, _, _ = client(
            reply(200, [0], nxt='p?per_page=100&page=2'),
            *(reply(403, {'message': 'Resource not accessible'}) for _ in range(1)),
        )
        with self.assertRaises(ghrest.ApiError) as caught:
            c.pages('p')
        self.assertEqual(caught.exception.status, 403)

    def test_a_page_that_is_not_a_list_raises(self):
        c, _, _ = client(reply(200, {'message': 'x'}))
        with self.assertRaises(ghrest.ApiError):
            c.pages('p')

    def test_page_responses_hands_each_page_to_its_own_reader(self):
        c, _ = served(
            {
                f'{API}p?per_page=100&page=1': reply(200, [0], nxt='p?after=t2'),
                f'{API}p?after=t2': reply(200, [1, 2]),
            }
        )
        seen = [(url, json.loads(resp.body)) for url, resp in c.page_responses('p')]
        self.assertEqual(seen, [(f'{API}p?per_page=100&page=1', [0]), (f'{API}p?after=t2', [1, 2])])

    def test_a_short_page_advertising_a_next_link_is_followed(self):
        """RFC 8288's Link header, not the page size, says where a listing ends: GHCR
        answers 30 of 100 and still carries rel="next"."""
        link = {'Link': '<https://api.github.com/p?per_page=100&page=2>; rel="next"'}
        c, run, _ = client(reply(200, list(range(30)), link), reply(200, [30, 31]))
        self.assertEqual(c.pages('p'), list(range(32)))
        self.assertEqual(
            [a[-1] for a, _, _ in run.calls],
            [f'{API}p?per_page=100&page=1', f'{API}p?per_page=100&page=2'],
        )

    def test_a_next_link_whose_page_is_gone_raises_rather_than_truncating(self):
        """A short page with a next link whose page 2 answers 404 is a listing that
        truncated mid-read, on both paths."""
        link = {'Link': '<https://api.github.com/p?per_page=100&page=2>; rel="next"'}
        for missing_ok in (False, True):
            with self.subTest(missing_ok=missing_ok):
                c, run, _ = client(reply(200, list(range(30)), link), reply(404, {'message': 'x'}))
                with self.assertRaises(ghrest.NotFoundError):
                    c.pages('p', missing_ok=missing_ok)
                self.assertEqual(len(run.calls), 2)

    def test_a_next_link_keeps_its_query(self):
        nxt = 'https://api.github.com/p?per_page=100&page=2&after=Y3Vyc29y'
        c, run, _ = client(
            reply(200, [1], {'Link': f'<{nxt}>; rel="prev", <{nxt}>; rel="next"'}), reply(200, [])
        )
        self.assertEqual(c.pages('p', per_page=1), [1])
        self.assertEqual(run.calls[1][0][-1], f'{API}p?per_page=100&page=2&after=Y3Vyc29y')

    def test_a_next_link_off_the_api_host_raises_rather_than_being_followed(self):
        """A response header cannot pick the host gh sends GH_TOKEN to, and a listing
        that quietly ended on a link it refused would be reported as a complete one.
        An `/api/v3/` path does not make a host an API root: gh resolves against its
        own configured host, so cutting the prefix off would send the page there."""
        for nxt in (
            'https://uploads.github.com/p?page=2',
            '//uploads.github.com/p?page=2',
            'https://github.example.invalid/api/v3/p?page=2',
        ):
            with self.subTest(nxt=nxt):
                c, run, _ = client(
                    reply(200, [1], {'Link': f'<{nxt}>; rel="next"'}), reply(200, [])
                )
                with self.assertRaises(ghrest.LinkError) as caught:
                    c.pages('p', per_page=1)
                self.assertIn('outside', str(caught.exception))
                self.assertEqual(len(run.calls), 1)

    def test_the_cap_still_bounds_a_listing_that_keeps_advertising_a_next_link(self):
        c, run, _ = client(*(reply(200, [0], nxt=f'p?after=c{n}') for n in range(3)))
        with self.assertRaises(ghrest.PageCapError) as caught:
            c.pages('p', per_page=100, cap=2)
        self.assertIn('2 pages did not reach the end', str(caught.exception))
        self.assertEqual(len(run.calls), 2)

    def test_a_stop_predicate_still_ends_a_page_that_advertises_more(self):
        link = {'Link': '<https://api.github.com/p?page=2>; rel="next"'}
        c, run, _ = client(reply(200, [1, 2, 3], link))
        self.assertEqual(c.pages('p', stop=lambda n: n == 3), [1, 2])
        self.assertEqual(len(run.calls), 1)

    def test_a_keyed_listing_accepts_only_its_envelope(self):
        """A listing GitHub documents as an object holding a named list answers
        that object on every page, so a bare list, an object missing the list or
        holding something else there is a failed read and not an empty page."""
        for body in ([], [1], {}, {'artifacts': {}}, {'artifacts': None}, {'other': []}):
            with self.subTest(body=body):
                c, _, _ = client(reply(200, body))
                with self.assertRaisesRegex(
                    ghrest.ApiError, "not an object with a 'artifacts' list"
                ):
                    c.pages('p', key='artifacts')

    def test_a_bare_list_continuation_of_a_keyed_listing_raises(self):
        c, run = served(
            {
                f'{API}p?per_page=100&page=1': reply(
                    200, {'workflow_runs': [{'status': 'completed'}]}, nxt='p?after=c2'
                ),
                f'{API}p?after=c2': reply(200, []),
            }
        )
        with self.assertRaisesRegex(ghrest.ApiError, f'GET {API}p\\?after=c2: the page is not'):
            c.pages('p', key='workflow_runs')
        self.assertEqual(len(run.calls), 2)

    def test_an_unkeyed_listing_accepts_only_a_list(self):
        for body in ({}, {'items': []}, 'x', None):
            with self.subTest(body=body):
                c, _, _ = client(reply(200, body))
                with self.assertRaisesRegex(ghrest.ApiError, 'the page is not a list'):
                    c.pages('p')

    def test_a_malformed_row_fails_the_page_before_any_of_it_is_taken(self):
        """`row` is checked over the whole page first, so a stop predicate that
        would hold before the bad row still sees nothing of the page."""
        ok = {'name': 'a', 'fork': False}
        c, _ = served(
            {
                f'{API}p?per_page=100&page=1': reply(200, {'repositories': [ok]}, nxt='p?after=c2'),
                f'{API}p?after=c2': reply(
                    200, {'repositories': [ok, {'name': 'canary-private', 'fork': 'no'}]}
                ),
            }
        )

        def row(r):
            return isinstance(r.get('name'), str) and type(r.get('fork')) is bool

        stopped = []
        with self.assertRaises(ghrest.ApiError) as caught:
            c.pages('p', key='repositories', row=row, stop=lambda r: stopped.append(r) and False)
        # The row is named by its position: a caller prints the message publicly.
        self.assertEqual(
            caught.exception.args,
            (f'GET {API}p?after=c2: the page holds a malformed row (item 2)',),
        )
        self.assertEqual(stopped, [ok])
        c, _ = served({f'{API}p?per_page=100&page=1': reply(200, {'repositories': [ok]})})
        self.assertEqual(c.pages('p', key='repositories', row=row), [ok])

    def test_a_falsy_malformed_row_fails_the_page_too(self):
        def row(r):
            return isinstance(r, dict) and isinstance(r.get('name'), str)

        for bad in ({}, None, 0, '', []):
            with self.subTest(bad=bad):
                c, _, _ = client(reply(200, {'repositories': [{'name': 'a'}, bad]}))
                with self.assertRaisesRegex(ghrest.ApiError, 'the page holds a malformed row'):
                    c.pages('p', key='repositories', row=row)

    def test_a_keyed_page_and_a_stop_predicate(self):
        c, run, _ = client(reply(200, {'check_runs': [1, 2, 3]}))
        self.assertEqual(c.pages('p', key='check_runs', stop=lambda n: n == 3), [1, 2])
        self.assertEqual(run.calls[0][0][-1], f'{API}p?per_page=100&page=1')

    def test_an_empty_page_body_raises_whether_or_not_absence_was_asked_for(self):
        """json_of answers None for a 2xx page carrying no bytes, which is a read that
        failed and not the end of the listing. Only a 404 answers absence, so the
        opt-in reads an empty body as the failure it is too."""
        for missing_ok in (False, True):
            with self.subTest(missing_ok=missing_ok):
                c, _, _ = client(reply(200, b''))
                with self.assertRaises(ghrest.ApiError) as caught:
                    c.pages('users/cplieger/packages/container/ci/versions', missing_ok=missing_ok)
                self.assertIn('the page is not a list', str(caught.exception))

    def test_a_404_is_a_listing_that_is_not_there_when_absence_is_asked_for(self):
        """None, not []: a caller that must tell a package gone since the enumeration
        from one holding no versions has only the empty list otherwise."""
        c, run, _ = client(reply(404, {'message': 'Not Found'}))
        path = 'users/cplieger/packages/container/gone/versions'
        self.assertIsNone(c.pages(path, missing_ok=True))
        self.assertEqual(len(run.calls), 1)

    def test_absence_cannot_be_asked_for_positionally(self):
        """`missing_ok` is keyword-only, so a parameter inserted before it can never
        turn a caller's positional argument into the opt-in: release_maintenance.pages
        forwards `path, key, per_page, cap, stop` positionally."""
        c, _, _ = client(reply(404, {'message': 'Not Found'}))
        with self.assertRaises(TypeError):
            c.pages('p', None, 100, 10, None, None)

    def test_a_404_raises_unless_the_call_asked_for_absence(self):
        c, _, _ = client(reply(404, {'message': 'Not Found'}))
        with self.assertRaises(ghrest.NotFoundError):
            c.pages('repos/cplieger/ci/pulls?state=open')

    def test_a_404_on_a_later_page_raises_rather_than_truncating_the_listing(self):
        c, run, _ = client(
            reply(200, [1, 2], nxt='p?after=c2'), reply(404, {'message': 'Not Found'})
        )
        with self.assertRaises(ghrest.NotFoundError):
            c.pages('p', per_page=2, missing_ok=True)
        self.assertEqual(len(run.calls), 2)


class ApiVerb(unittest.TestCase):
    """`ghrest.py api`: one gh api call under Client's policy, its outcome an exit code."""

    def run_api(self, *replies, argv=('repos/o/r',), stdin=None):
        run, sleeps = Script(*replies), []
        out, err = io.BytesIO(), io.StringIO()
        wrapper = io.TextIOWrapper(out)
        with (
            unittest.mock.patch.object(ghrest.sys, 'stdout', wrapper),
            contextlib.redirect_stderr(err),
        ):
            rc = ghrest.api(list(argv), run=run, sleep=sleeps.append, stdin=stdin)
        wrapper.flush()
        printed = out.getvalue()
        wrapper.detach()
        return rc, printed, err.getvalue(), run.calls, sleeps

    def test_the_method_and_endpoint_are_the_ones_gh_sends(self):
        for argv, want in (
            (['repos/o/r'], ('GET', 'repos/o/r', False)),
            (
                ['-X', 'delete', 'repos/o/r/git/refs/tags/v1'],
                ('DELETE', 'repos/o/r/git/refs/tags/v1', False),
            ),
            (
                ['repos/o/r/git/refs', '-f', 'ref=x', '-f', 'sha=y'],
                ('POST', 'repos/o/r/git/refs', False),
            ),
            (['--method=PUT', 'x', '--input', '-'], ('PUT', 'x', True)),
            (['x', '--jq', '.a', '-H', 'Accept: y'], ('GET', 'x', False)),
        ):
            with self.subTest(argv):
                self.assertEqual(ghrest.api_request(argv), want)
        for argv in (['--paginate', 'x'], ['-i', 'x'], ['--silent', 'x'], ['x', 'y'], ['-f'], []):
            with self.subTest(argv), self.assertRaises(ValueError):
                ghrest.api_request(argv)

    def test_a_2xx_prints_gh_s_output_and_a_5xx_read_is_tried_again(self):
        rc, out, err, calls, sleeps = self.run_api(reply(502), reply(200, b'main\n'))
        self.assertEqual((rc, out, err), (0, b'main\n', ''))
        self.assertEqual([c[0] for c in calls], [['api', '-i', 'repos/o/r']] * 2)
        self.assertEqual(sleeps, [2])

    def test_a_404_exits_4_and_any_other_refusal_2_naming_it(self):
        rc, out, err, *_ = self.run_api(reply(404, {'message': 'Not Found'}))
        self.assertEqual((rc, out), (4, b''))
        self.assertEqual(err, 'ghrest.py: GET repos/o/r: HTTP 404 Not Found\n')
        rc, out, err, calls, _ = self.run_api(reply(403, {'message': 'Forbidden'}))
        self.assertEqual((rc, out, len(calls)), (2, b'', 1))
        self.assertIn('HTTP 403 Forbidden', err)

    def test_a_post_is_never_resent(self):
        rc, _, err, calls, sleeps = self.run_api(
            reply(502), argv=('repos/o/r/statuses/c', '-f', 'state=success')
        )
        self.assertEqual((rc, len(calls), sleeps), (2, 1, []))
        self.assertIn('POST repos/o/r/statuses/c: HTTP 502', err)

    def test_a_deferred_delete_exits_3_and_a_confirmed_one_prints_nothing(self):
        limited = reply(429, headers={'retry-after': '5'})
        rc, _, err, calls, sleeps = self.run_api(limited, argv=('-X', 'DELETE', 'repos/o/r/x'))
        self.assertEqual((rc, len(calls), sleeps), (3, 1, [5]))
        self.assertIn('read what may be deleted again first', err)
        rc, out, _, calls, _ = self.run_api(
            reply(502), reply(404), argv=('-X', 'DELETE', 'repos/o/r/x')
        )
        self.assertEqual((rc, out, len(calls)), (0, b'', 2))

    def test_a_2xx_gh_could_not_read_fails(self):
        bad = subprocess.CompletedProcess(
            ['gh'], 1, b'HTTP/2.0 200 OK\r\n\r\n<html>', b'jq: parse error'
        )
        rc, out, err, *_ = self.run_api(bad, argv=('repos/o/r', '--jq', '.a'))
        self.assertEqual((rc, out), (2, b''))
        self.assertIn('HTTP 200, unread (jq: parse error)', err)

    def test_a_body_on_stdin_is_sent_as_read(self):
        rc, _, _, calls, _ = self.run_api(
            reply(200), argv=('-X', 'PUT', 'x', '--input', '-'), stdin=io.BytesIO(b'{"a":1}')
        )
        self.assertEqual((rc, calls[0][1]), (0, b'{"a":1}'))

    def test_an_error_line_cannot_open_a_workflow_command(self):
        rc, _, err, *_ = self.run_api(
            reply(403, {'message': 'x\n::error::y ##[error]z'}), argv=('repos/o/r',)
        )
        self.assertEqual(rc, 2)
        self.assertEqual(len(err.splitlines()), 1)
        self.assertNotIn('##[', err)


class Direct(unittest.TestCase):
    """DirectClient: the same policy over request(), which takes a 3xx as the
    answer and never follows it."""

    def setUp(self):
        env = unittest.mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for name in ('GH_TOKEN', 'GITHUB_TOKEN', 'GITHUB_API_URL'):
            os.environ.pop(name, None)

    def test_a_redirect_is_the_failed_answer_and_is_never_followed(self):
        for method, status in itertools.product(
            ('GET', 'PATCH', 'POST'), (301, 302, 303, 307, 308)
        ):
            with self.subTest(method=method, status=status):
                stub = fake.Stub(
                    fake.Reply(
                        status, {'message': 'Moved'}, {'Location': f'{API}repositories/2/issues/1'}
                    ),
                    fake.Reply(200, {'id': 2}),
                )
                c = fake.client(self, stub)
                body = None if method == 'GET' else {'state': 'closed'}
                with self.assertRaises(ghrest.ApiError) as caught:
                    c.request(method, 'repositories/1/issues/1', body)
                self.assertEqual(caught.exception.status, status)
                self.assertIn('a 3xx answer, which is never followed', str(caught.exception))
                self.assertEqual([s.path for s in stub.sent], ['repositories/1/issues/1'])
                self.assertEqual(len(stub.connections), 1)

    def test_a_redirect_s_body_is_never_read(self):
        stub = fake.Stub(fake.Reply(301, fake.Stream(AssertionError('read')), {'Location': API}))
        with self.assertRaises(ghrest.ApiError) as caught:
            fake.client(self, stub).get('repositories/1')
        self.assertEqual(caught.exception.status, 301)

    def test_a_body_too_long_or_too_slow_or_lost_keeps_its_status(self):
        with unittest.mock.patch.object(ghrest, 'MAX_BODY', 8):
            stub = fake.Stub(fake.Reply(200, {'id': 1, 'name': 'long enough'}))
            with self.assertRaises(ghrest.ApiError) as caught:
                fake.client(self, stub).get('repositories/1')
            self.assertEqual((caught.exception.status, caught.exception.transmitted), (200, True))
            self.assertEqual(len(stub.sent), 1)
        clock = itertools.count(0, 100)
        stub = fake.Stub(fake.Reply(201, {'number': 1}))
        with self.assertRaises(ghrest.ApiError) as caught:
            fake.client(self, stub, clock=lambda: next(clock)).send(
                'POST', 'repositories/1/issues', {}
            )
        self.assertEqual((caught.exception.status, caught.exception.transmitted), (201, True))
        stub = fake.Stub(fake.Reply(201, fake.Stream(b'{"num', ConnectionResetError())))
        with self.assertRaises(ghrest.ApiError) as caught:
            fake.client(self, stub).send('POST', 'repositories/1/issues', {})
        self.assertEqual((caught.exception.status, caught.exception.transmitted), (201, True))
        self.assertIn('its body was lost (ConnectionResetError)', str(caught.exception))

    def test_a_late_end_of_body_is_past_the_budget_too(self):
        stub = fake.Stub(fake.Reply(200, b''))
        clock = itertools.count(0, 100)
        with self.assertRaises(ghrest.ApiError) as caught:
            fake.client(self, stub, clock=lambda: next(clock)).get('repositories/1')
        self.assertEqual(caught.exception.status, 200)

    def test_a_body_read_never_asks_past_the_cap(self):
        asked = []
        read1 = http.client.HTTPResponse.read1

        def counted(resp, n=-1):
            asked.append(n)
            return read1(resp, n)

        stub = fake.Stub(fake.Reply(200, b'x' * 20))
        with (
            unittest.mock.patch.object(ghrest, 'MAX_BODY', 8),
            unittest.mock.patch.object(http.client.HTTPResponse, 'read1', counted),
            self.assertRaises(ghrest.ApiError),
        ):
            fake.client(self, stub, tries=1).get('repositories/1')
        self.assertEqual(asked, [9])

    def test_a_body_cut_short_of_its_length_is_lost_not_empty(self):
        stub = fake.Stub(fake.Reply(201, fake.Stream(b'{}'), {'Content-Length': '5'}))
        with self.assertRaises(ghrest.ApiError) as caught:
            fake.client(self, stub).send('POST', 'repositories/1/issues', {})
        self.assertEqual((caught.exception.status, caught.exception.transmitted), (201, True))
        self.assertIn('its body was lost (IncompleteRead)', str(caught.exception))

    def test_a_rate_limit_whose_body_is_lost_is_still_a_rate_limit(self):
        stub = fake.Stub(fake.Reply(429, fake.Stream(ConnectionResetError()), {'Retry-After': '1'}))
        with self.assertRaises(ghrest.ApiError) as caught:
            fake.client(self, stub, tries=1).get('repositories/1')
        self.assertTrue(caught.exception.rate_limited)
        self.assertEqual(caught.exception.wait, 1)

    def test_the_direct_client_takes_no_handler_and_holds_no_transport(self):
        for kw in ({'handlers': ()}, {'https': object()}, {'opener': object()}):
            with self.subTest(kw=kw), self.assertRaises(TypeError):
                ghrest.DirectClient(**kw)
        held = vars(ghrest.DirectClient(token='k'))
        transports = (urllib.request.OpenerDirector, urllib.request.BaseHandler, ssl.SSLContext)
        self.assertEqual([k for k, v in held.items() if isinstance(v, transports)], [])

    def test_each_connection_verifies_and_prints_nothing(self):
        stub = fake.Stub(fake.Reply(200, {}))
        fake.client(self, stub).get('repositories/1')
        (conn,) = stub.connections
        self.assertEqual((conn.host, conn.port, conn.timeout), ('api.github.com', 443, 60))
        self.assertEqual(
            (conn.context.verify_mode, conn.context.check_hostname, conn.context.keylog_filename),
            (ssl.CERT_REQUIRED, True, None),
        )
        self.assertEqual(conn.debuglevel, 0)

    def test_an_answer_hook_that_raises_ends_the_call_unretried_with_its_status(self):
        def hook(*_a):
            raise ghrest.ApiError(None, 'hook')

        stub = fake.Stub(fake.Reply(201, {}), fake.Reply(201, {}))
        c = fake.client(self, stub, after_attempt=hook)
        with self.assertRaises(ghrest.HookError) as caught:
            c.send('PATCH', 'repositories/1', {})
        self.assertEqual(caught.exception.status, 201)
        self.assertEqual(len(stub.sent), 1)

    def test_a_refusal_s_cooldown_is_held_before_the_answer_hook_runs(self):
        pauses = []

        def hook(*_a):
            raise ValueError('hook')

        stub = fake.Stub(fake.Reply(429, {}, {'Retry-After': '7'}))
        c = fake.client(self, stub, after_attempt=hook, pause=pauses.append)
        with self.assertRaises(ghrest.HookError) as caught:
            c.send('PATCH', 'repositories/1', {})
        self.assertEqual((pauses, caught.exception.status), ([7], 429))

    def test_the_answer_hook_hears_the_status_when_reading_the_answer_fails(self):
        seen = []
        stub = fake.Stub(fake.Reply(422, {}))
        c = fake.client(self, stub, after_attempt=lambda *a: seen.append(a[3]))
        with (
            unittest.mock.patch.object(ghrest, 'error_detail', side_effect=ValueError('x')),
            self.assertRaises(ValueError),
        ):
            c.send('PATCH', 'repositories/1', {})
        self.assertEqual(seen, [422])

    def test_each_write_attempt_hands_its_status_to_the_answer_hook(self):
        seen = []
        stub = fake.Stub(fake.Reply(502, {}), fake.Reply(201, {'id': 1}), fake.Reply(200, {}))
        c = fake.client(self, stub, after_attempt=lambda *a: seen.append(a))
        self.assertEqual(c.send('PATCH', 'repositories/1/issues/2', {}), {'id': 1})
        c.get('repositories/1')
        self.assertEqual(
            seen,
            [
                ('PATCH', 'repositories/1/issues/2', 1, 502),
                ('PATCH', 'repositories/1/issues/2', 2, 201),
            ],
        )

    def test_a_write_attempt_with_no_answer_hands_none_to_the_answer_hook(self):
        seen = []
        stub = fake.Stub(ConnectionResetError(), fake.Reply(201, {}))
        c = fake.client(self, stub, after_attempt=lambda *a: seen.append(a))
        c.send('PATCH', 'repositories/1', {})
        self.assertEqual([a[2:] for a in seen], [(1, None), (2, 201)])

    def test_an_expired_deadline_or_a_refused_path_runs_no_write_hook(self):
        calls = []
        clock = itertools.count(0, 10)
        deadline = ghrest.Deadline(5, now=lambda: next(clock))
        stub = fake.Stub(fake.Reply(200, {}))
        c = fake.client(self, stub, deadline=deadline, before_write=lambda *a: calls.append(a))
        with self.assertRaises(ghrest.DeadlineError):
            c.send('PATCH', 'repositories/1', {})
        self.assertEqual((calls, stub.sent), ([], []))
        clock = itertools.count(0, 10)
        deadline = ghrest.Deadline(5, now=lambda: next(clock))
        c = fake.client(self, stub, deadline=deadline, after_attempt=lambda *a: calls.append(a))
        with self.assertRaises(ghrest.DeadlineError):
            c.send('PATCH', 'repositories/1', {})
        c = fake.client(self, stub, after_attempt=lambda *a: calls.append(a))
        with self.assertRaises(ghrest.ApiError):
            c.send('PATCH', 'repositories/1/../2', {})
        self.assertEqual((calls, stub.sent), ([], []))

    def test_a_gh_answer_of_304_keeps_its_own_diagnostic(self):
        c = ghrest.Client(run=lambda *_a: reply(304), sleep=lambda _s: None, now=lambda: NOW)
        with self.assertRaises(ghrest.ApiError) as caught:
            c.get('repos/o/r')
        self.assertEqual(caught.exception.status, 304)
        self.assertTrue(str(caught.exception).startswith('GET repos/o/r: HTTP 304'))
        self.assertNotIn('3xx answer', str(caught.exception))

    def test_a_path_that_leaves_the_api_root_is_refused_unsent(self):
        stub = fake.Stub()
        c = fake.client(self, stub, tries=1)
        for path in (
            'repositories/1/issues/../../2/issues',
            'repositories/1/issues/./3',
            'repositories//1',
            'repositories/1/issues/%2e%2e/x',
            'repositories/1/issues/%2F',
            'repositories/1\\x',
            'repositories/1#x',
            'repositories/1;x/issues',
        ):
            with self.subTest(path), self.assertRaises(ghrest.ApiError):
                c.send('PATCH', path, {})
        self.assertEqual(stub.sent, [])

    def test_only_github_s_api_origin_is_sent_to_and_before_any_token(self):
        stub = fake.Stub()
        asked = []
        c = fake.client(self, stub, token=None, run=lambda *a: asked.append(a))
        for base in ('https://github.example/api/v3/', 'https://api.github.com.example/'):
            with (
                self.subTest(base),
                unittest.mock.patch.dict(os.environ, {'GITHUB_API_URL': base, 'GH_TOKEN': 'k'}),
                self.assertRaises(ghrest.ApiError),
            ):
                c.get('repositories/1')
        self.assertEqual((stub.sent, asked, c.token), ([], [], None))

    def test_each_request_carries_the_token_and_the_api_headers(self):
        stub = fake.Stub(fake.Reply(201, {'number': 3}))
        c = fake.client(self, stub)
        self.assertEqual(c.send('POST', 'repositories/1/issues', {'title': 't'}), {'number': 3})
        [sent] = stub.sent
        self.assertEqual(
            (sent.method, sent.path, sent.body), ('POST', 'repositories/1/issues', {'title': 't'})
        )
        self.assertEqual(
            {
                k: sent.headers[k]
                for k in ('authorization', 'accept', 'x-github-api-version', 'content-type')
            },
            {
                'authorization': 'Bearer test-key',
                'accept': 'application/vnd.github+json',
                'x-github-api-version': '2022-11-28',
                'content-type': 'application/json',
            },
        )
        self.assertTrue(sent.headers['user-agent'])

    def test_the_token_is_gh_s_own_and_an_unusable_one_sends_nothing(self):
        asked = []

        def gh(args, stdin=None, timeout=None):
            asked.append(args)
            return subprocess.CompletedProcess(args, 0, b'from-gh\n', b'')

        for env, want in (
            ({'GH_TOKEN': 'one', 'GITHUB_TOKEN': 'two'}, 'Bearer one'),
            ({'GITHUB_TOKEN': 'two'}, 'Bearer two'),
            ({}, 'Bearer from-gh'),
        ):
            with self.subTest(env=env), unittest.mock.patch.dict(os.environ, env):
                stub = fake.Stub(fake.Reply(200, {}))
                c = fake.client(self, stub, token=None, run=gh)
                c.get('repositories/1')
                self.assertEqual(stub.sent[0].headers['authorization'], want)
        self.assertEqual(asked, [['auth', 'token', '--hostname', 'github.com']])
        for token in ('', 'a b', 'a\nb', 'caf\u00e9'):
            with (
                self.subTest(token=token),
                unittest.mock.patch.dict(os.environ, {'GH_TOKEN': token}),
            ):
                failed = subprocess.CompletedProcess([], 1, b'', b'')
                stub = fake.Stub()
                c = fake.client(self, stub, token=None, run=lambda *_a, out=failed: out)
                with self.assertRaises(ghrest.ApiError) as caught:
                    c.get('repositories/1')
                self.assertEqual(str(caught.exception), 'no usable GitHub token: set GH_TOKEN')
                self.assertEqual(stub.sent, [])

    def test_a_write_is_checked_before_each_attempt_and_a_refusal_sends_nothing(self):
        order = []
        stub = fake.Stub(fake.Reply(502, {}), fake.Reply(200, {'state': 'closed'}))
        answer = stub.answer
        stub.answer = lambda sent: order.append('sent') or answer(sent)
        c = fake.client(self, stub, before_write=lambda *a: order.append(a))
        self.assertEqual(c.send('PATCH', 'repositories/1/issues/2', {}), {'state': 'closed'})
        self.assertEqual(
            order,
            [
                ('PATCH', 'repositories/1/issues/2', 1),
                'sent',
                ('PATCH', 'repositories/1/issues/2', 2),
                'sent',
            ],
        )

        class RefusedError(Exception):
            pass

        def refuse(*_a):
            raise RefusedError

        stub = fake.Stub(fake.Reply(200, {}))
        c = fake.client(self, stub, before_write=refuse)
        c.get('repositories/1')
        with self.assertRaises(RefusedError):
            c.send('POST', 'repositories/1/labels', {})
        self.assertEqual([s.method for s in stub.sent], ['GET'])

        calls = []

        def refuse_once(*a):
            calls.append(a)
            raise ghrest.ApiError(None, 'refused by the hook')

        stub = fake.Stub(fake.Reply(200, {}))
        with self.assertRaises(ghrest.ApiError):
            fake.client(self, stub, before_write=refuse_once).send('PATCH', 'repositories/1', {})
        self.assertEqual((len(calls), stub.sent), (1, []), 'a hook refusal is never retried')

    def test_a_transport_failure_says_whether_the_request_may_have_left(self):
        for label, failure, cls, transmitted in (
            ('name lookup', socket.gaierror('x'), ghrest.ApiError, False),
            ('refused', ConnectionRefusedError(), ghrest.ApiError, False),
            ('certificate', ssl.SSLCertVerificationError(), ghrest.ApiError, False),
            ('tls after the handshake', ssl.SSLError(), ghrest.ApiError, True),
            ('reset while sending', ConnectionResetError(), ghrest.ApiError, True),
            ('read timeout', fake.Late(TimeoutError()), ghrest.RequestTimeoutError, True),
            ('lost reply', fake.Late(http.client.RemoteDisconnected('x')), ghrest.ApiError, True),
        ):
            with self.subTest(label):
                stub = fake.Stub(failure)
                with self.assertRaises(cls) as caught:
                    fake.client(self, stub).send('POST', 'repositories/1/issues', {})
                self.assertIs(caught.exception.transmitted, transmitted)
                self.assertIsNone(caught.exception.status)
                self.assertNotIn('api.github.com', str(caught.exception))
                self.assertEqual(len(stub.sent), 1, 'a POST is never retried')

    def test_a_listing_follows_its_link_on_the_api_base(self):
        first = f'{API}repositories/1/issues?state=open&per_page=100&page=2'
        stub = fake.Stub(
            fake.Reply(200, [{'number': 1}], {'Link': f'<{first}>; rel="next"'}),
            fake.Reply(200, [{'number': 2}]),
        )
        rows = fake.client(self, stub).pages('repositories/1/issues?state=open')
        self.assertEqual(rows, [{'number': 1}, {'number': 2}])
        self.assertEqual(stub.sent[1].path, 'repositories/1/issues?state=open&per_page=100&page=2')

    def test_an_api_base_that_is_not_https_or_a_gh_command_line_is_refused(self):
        stub = fake.Stub()
        with (
            unittest.mock.patch.dict(os.environ, {'GITHUB_API_URL': 'http://api.example/'}),
            self.assertRaises(ghrest.ApiError),
        ):
            fake.client(self, stub, tries=1).get('repositories/1')
        with self.assertRaises(TypeError):
            fake.client(self, stub).call('GET', 'x', ['api', '-i', 'x'], None)
        self.assertEqual(stub.sent, [])


# Set before ghrest is imported: a key log path that cannot be opened, the
# class-wide debug level and an unverified process default, none of which may
# reach a connection.
HOSTILE_START = """
import http.client, json, ssl, sys
http.client.HTTPSConnection.debuglevel = 1
ssl._create_default_https_context = ssl._create_unverified_context
sys.path.insert(0, sys.argv[1])
import ghrest
import test_https_fake as fake

peer = fake.Stub(fake.Reply(200, {'ok': True}))
with peer.patch():
    resp = ghrest.request('GET', 'https://api.github.com/x', timeout=5)
(conn,) = peer.connections
ctx = conn.context
print(json.dumps([resp.status, ctx.verify_mode == ssl.CERT_REQUIRED, ctx.check_hostname,
                  ctx.keylog_filename, conn.debuglevel]))
"""


# A proxy read from the environment at import: where each connection goes, its
# tunnel, and what each request carried; or the error a malformed one gives.
PROXIED = """
import json, sys
sys.path.insert(0, sys.argv[1])
import ghrest
import test_https_fake as fake

peer = fake.Served(lambda sent: fake.Reply(200, {}), 'api.github.com', 'direct.example')
out = {}
with peer.patch():
    try:
        ghrest.request('GET', 'https://api.github.com/x', headers={'Authorization': 'Bearer t'}, timeout=5)
        ghrest.request('GET', 'https://direct.example/x', timeout=5)
    except ghrest.ApiError as err:
        out['error'] = str(err)
out['connections'] = [[c.host, c.port, c.tunnel] for c in peer.connections]
out['sent'] = [sorted(s.headers) for s in peer.sent]
print(json.dumps(out))
"""


class FakeContract(unittest.TestCase):
    """The HTTPS fake fails a test whose peer answers with another shape or is asked
    for a host it does not serve, whatever the code under test does with the error."""

    def failures(self, peer, url, expected):
        """The failures of a test that sends `url` to `peer` and swallows `expected`."""

        class Inner(unittest.TestCase):
            def test_it(self):
                fake.install(self, peer)
                with contextlib.suppress(expected):
                    ghrest.request('GET', url, timeout=5)

        result = unittest.TestResult()
        Inner('test_it').run(result)
        self.assertEqual(result.errors, [])
        return [text for _test, text in result.failures]

    def test_an_answer_that_is_not_a_reply_fails_the_test(self):
        class Disguised:
            @property
            def __class__(self):
                raise RuntimeError('an answer that hides its class')

        for answer in ((200, {}), Disguised()):
            with self.subTest(answer=type(answer).__name__):
                [failure] = self.failures(fake.Stub(answer), f'{API}x', TypeError)
                self.assertIn('an answer that is not a Reply, a Late or an exception', failure)

    def test_a_request_to_a_host_the_peer_does_not_serve_fails_the_test(self):
        [failure] = self.failures(fake.Stub(), 'https://elsewhere.example/x', ghrest.ApiError)
        self.assertIn('a request to elsewhere.example, which the peer does not serve', failure)

    def test_a_fault_fails_a_patch_left_by_an_exception(self):
        def fault_then_fail():
            with contextlib.suppress(ghrest.ApiError):
                ghrest.request('GET', 'https://elsewhere.example/x', timeout=5)
            raise KeyError('the test failed elsewhere')

        peer, left = fake.Stub(), None
        try:
            with peer.patch():
                fault_then_fail()
        except (fake.PeerFaultError, KeyError) as err:
            left = err
        self.assertIsInstance(left, fake.PeerFaultError)
        self.assertIn('elsewhere.example', str(left))
        self.assertIsInstance(left.__context__, KeyError)

    def test_an_interrupt_stays_an_interrupt_with_the_fault_noted(self):
        def fault_then_stop():
            with contextlib.suppress(ghrest.ApiError):
                ghrest.request('GET', 'https://elsewhere.example/x', timeout=5)
            raise KeyboardInterrupt

        peer, left = fake.Stub(), None
        try:
            with peer.patch():
                fault_then_stop()
        except (fake.PeerFaultError, KeyboardInterrupt) as err:
            left = err
        self.assertIsInstance(left, KeyboardInterrupt)
        self.assertIn('elsewhere.example', ' '.join(left.__notes__))

    def test_a_reply_is_answered(self):
        fake.install(self, fake.Stub(fake.Reply(200, {'ok': True})))
        resp = ghrest.request('GET', f'{API}x', timeout=5)
        self.assertEqual((resp.status, json.loads(resp.body)), (200, {'ok': True}))


class Requests(unittest.TestCase):
    """request(): every HTTP request a ci script sends itself."""

    def test_no_process_default_or_key_log_reaches_a_connection(self):
        env = {**os.environ, 'SSLKEYLOGFILE': '/nonexistent-dir/keys.log'}
        done = subprocess.run(
            [sys.executable, '-c', HOSTILE_START, str(SCRIPTS)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [200, True, True, None, 0])

    def test_a_redirect_to_another_host_carries_nothing_there(self):
        token = 'Bearer canary-token'
        elsewhere = {'Location': 'https://elsewhere.example/collect'}
        for method in ('GET', 'HEAD', 'POST', 'PUT', 'PATCH'):
            with self.subTest(method):
                peer = fake.install(self, fake.Stub(fake.Reply(302, b'', elsewhere)))
                resp = ghrest.request(
                    method, f'{API}x', headers={'Authorization': token}, timeout=5
                )
                self.assertEqual(resp.status, 302)
                (conn,) = peer.connections
                self.assertEqual((conn.host, conn.port), ('api.github.com', 443))
                self.assertEqual([s.headers['authorization'] for s in peer.sent], [token])

    def test_a_url_that_is_not_https_is_refused_before_any_connection(self):
        peer = fake.install(self, fake.Stub())
        for url in ('http://api.github.com/x', 'ftp://api.github.com/x', 'file:///etc/passwd'):
            with self.subTest(url), self.assertRaises(ValueError):
                ghrest.request('GET', url, timeout=5)
        self.assertEqual(peer.connections, [])

    def proxied(self, proxy):
        env = {k: v for k, v in os.environ.items() if not k.lower().endswith('_proxy')}
        env.update(https_proxy=proxy, no_proxy='direct.example')
        done = subprocess.run(
            [sys.executable, '-c', PROXIED, str(SCRIPTS)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertNotIn('proxy-canary', done.stdout + done.stderr)
        return json.loads(done.stdout)

    def test_a_proxy_tunnels_with_its_own_credential_and_no_proxy_goes_direct(self):
        got = self.proxied('http://user:proxy-canary@proxy.example:3128')
        basic = 'Basic ' + base64.b64encode(b'user:proxy-canary').decode()
        self.assertEqual(
            got['connections'],
            [
                ['proxy.example', 3128, ['api.github.com', None, {'Proxy-Authorization': basic}]],
                ['direct.example', 443, None],
            ],
        )
        self.assertIn('authorization', got['sent'][0])
        self.assertNotIn('proxy-authorization', got['sent'][0])

    def test_a_malformed_proxy_is_refused_without_its_credential(self):
        got = self.proxied('http:/user:proxy-canary@proxy.example:3128')
        self.assertEqual(got['connections'], [])
        self.assertEqual(got['error'], 'GET https://api.github.com/x: not sent (ValueError)')

    def test_a_head_answer_s_length_and_a_chunked_body_are_read_as_sent(self):
        fake.install(self, fake.Stub(fake.Reply(200, b'', {'Content-Length': '1234'})))
        self.assertEqual(ghrest.request('HEAD', f'{API}x', timeout=5).body, b'')
        chunked = fake.Stream(b'4\r\nabcd\r\n2\r\nef\r\n0\r\n\r\n')
        fake.install(self, fake.Stub(fake.Reply(200, chunked, {'Transfer-Encoding': 'chunked'})))
        self.assertEqual(ghrest.request('GET', f'{API}x', timeout=5).body, b'abcdef')

    def test_the_time_limit_counts_from_the_request_not_the_body(self):
        now = [0.0]

        def answer(_sent):
            now[0] = 61.0
            return fake.Reply(200, fake.Stream(AssertionError('a body read past the time limit')))

        fake.install(self, fake.Served(answer, 'api.github.com'))
        with self.assertRaises(ghrest.ApiError) as caught:
            ghrest.request('GET', f'{API}x', timeout=60, clock=lambda: now[0])
        self.assertEqual(caught.exception.status, 200)

    def test_an_error_status_keeps_its_fields_when_its_body_is_lost(self):
        peer = fake.install(
            self,
            fake.Stub(fake.Reply(503, fake.Stream(ConnectionResetError()), {'Retry-After': '3'})),
        )
        resp = ghrest.request('GET', f'{API}x', timeout=5)
        self.assertEqual((resp.status, resp.headers['retry-after'], resp.body), (503, '3', b''))
        self.assertEqual(len(peer.sent), 1)


# What the shipped Python may import or run to send a request itself.
SENDERS = ('urllib.request', 'http.client')
RAW_CLIENTS = frozenset({'curl', 'wget'})


def tracked_python(root: Path) -> list[str]:
    """The tracked *.py of the repository at `root`; AssertionError when git
    cannot list them or lists none, so the census never passes over nothing."""
    done = subprocess.run(
        ['git', '-C', str(root), 'ls-files', '-z', '*.py'], capture_output=True, check=False
    )
    if done.returncode != 0:
        raise AssertionError(f'git ls-files failed in {root}: {done.stderr.decode()}')
    files = [f for f in done.stdout.decode().split('\0') if f]
    if not files:
        raise AssertionError(f'git ls-files lists no Python file in {root}')
    return files


def senders(source: str) -> list[str]:
    """Each way `source` imports urllib.request or http.client (`import x as y`,
    `from urllib import request`, an attribute of an imported urllib or http
    included) or starts curl or wget from an argv literal, by line."""
    found, parents = [], {}
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                top = alias.name.partition('.')[0]
                if alias.name in SENDERS or alias.name.startswith(tuple(f'{m}.' for m in SENDERS)):
                    found.append(f'{node.lineno}: import {alias.name}')
                elif top in ('urllib', 'http') and (alias.asname is None or '.' not in alias.name):
                    parents[alias.asname or top] = top
        elif isinstance(node, ast.ImportFrom):
            names = [f'{node.module}.{alias.name}' for alias in node.names]
            if node.module in SENDERS or any(name in SENDERS for name in names):
                found.append(f'{node.lineno}: from {node.module} import ...')
        elif isinstance(node, ast.List | ast.Tuple) and node.elts:
            first = node.elts[0]
            value = first.value if isinstance(first, ast.Constant) else None
            if isinstance(value, bytes):
                value = value.decode(errors='replace')
            if isinstance(value, str) and value.rpartition('/')[2] in RAW_CLIENTS:
                found.append(f'{node.lineno}: runs {value}')
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and f'{parents.get(node.value.id)}.{node.attr}' in SENDERS
        ):
            found.append(f'{node.lineno}: {node.value.id}.{node.attr}')
    return found


def census(root: Path) -> dict[str, list[str]]:
    """{file: its senders} for the tracked Python at `root` outside
    scripts/ghrest.py, the one owner of a request, and the test modules;
    AssertionError when no file is left to read."""
    out, read = {}, 0
    for name in tracked_python(root):
        if name == 'scripts/ghrest.py' or Path(name).name.startswith('test'):
            continue
        read += 1
        if hits := senders((root / name).read_text()):
            out[name] = hits
    if not read:
        raise AssertionError(f'{root} tracks no Python outside ghrest.py and the tests')
    return out


class OneRequestLayer(unittest.TestCase):
    """Only ghrest.request sends HTTP from ci's Python."""

    def test_no_shipped_python_sends_a_request_itself(self):
        self.assertEqual(census(SCRIPTS.parent), {})

    def test_every_spelling_is_seen(self):
        for source in (
            'import urllib.request\n',
            'import urllib.request as u\n',
            'from urllib import request\n',
            'from urllib.request import urlopen\n',
            'import http.client\n',
            'from http import client as c\n',
            'import urllib.parse\nurllib.request.urlopen(x)\n',
            'import http as h\nh.client.HTTPSConnection(x)\n',
            "subprocess.run(['curl', '-s', url])\n",
            "subprocess.run(('/usr/bin/wget', url))\n",
            "subprocess.run([b'curl', url])\n",
        ):
            with self.subTest(source):
                self.assertTrue(senders(source))
        for source in ('import urllib.parse\nurllib.parse.quote(x)\n', 'import urllib.error\n'):
            with self.subTest(source):
                self.assertEqual(senders(source), [])

    def test_a_census_over_nothing_or_a_failed_listing_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(AssertionError):
                census(Path(tmp))
            subprocess.run(['git', 'init', '-q', tmp], check=True)
            with self.assertRaises(AssertionError):
                census(Path(tmp))
            for name in ('scripts/ghrest.py', 'scripts/test_x.py'):
                (Path(tmp) / name).parent.mkdir(exist_ok=True)
                (Path(tmp) / name).write_text('import urllib.request\n')
            subprocess.run(
                ['git', '-C', tmp, 'add', 'scripts/ghrest.py', 'scripts/test_x.py'], check=True
            )
            with self.assertRaises(AssertionError):
                census(Path(tmp))


if __name__ == '__main__':
    unittest.main()
