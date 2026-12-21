"""Fake HTTPS peers for the tests of code that sends through ghrest.request.

install(test, peer) replaces http.client.HTTPSConnection for one test, so
ghrest's own director runs whole (its proxy policy, its HTTPS handler, its TLS
context and debug level) and only the connection is fake. Each connection
records what urllib handed it, and `peer.answer(sent)` answers each request
with a Reply, an exception raised while the request is sent, or a Late (an
exception raised once it left). Another answer, or a request to a host the
peer does not serve, is a fault: the patch raises PeerFaultError when it closes.
Stub answers a script of replies, FakeGitHub one owner's repositories by id.
"""

from __future__ import annotations

import contextlib
import http.client
import io
import json
import unittest.mock
from typing import Any, NamedTuple
from urllib.parse import parse_qs, unquote

import ghrest

BEARER = 'test-key'
API_HOST = 'api.github.com'


class PeerFaultError(AssertionError):
    """A test peer recorded a fault: an answer of another shape, or a request
    to a host it does not serve."""


class Sent(NamedTuple):
    """One request as it reached the peer, header names lowercased."""

    method: str
    url: str
    headers: dict[str, str]
    data: bytes | None

    @property
    def path(self) -> str:
        """The URL below the API base, or the whole URL on another host."""
        return self.url.removeprefix(ghrest.DIRECT_ORIGIN)

    @property
    def body(self) -> Any:
        return json.loads(self.data) if self.data else None


class Reply(NamedTuple):
    """One answer: a status code or a whole status line ('500 Reason text'), a
    body (JSON unless bytes or a Stream) and its header fields."""

    status: int | str
    body: Any
    headers: dict[str, str] | None = None


class Late:
    """A failure once the request has left: raised by the read of its answer."""

    def __init__(self, error: BaseException):
        self.error = error


class Stream:
    """A body served piece by piece; an exception piece is raised by the read
    that reaches it."""

    def __init__(self, *pieces):
        self.pieces = pieces


class _Wire(io.RawIOBase):
    def __init__(self, pieces):
        self.pieces, self.left = list(pieces), b''

    def readable(self):
        return True

    def readinto(self, buf):
        while not self.left:
            if not self.pieces:
                return 0
            piece = self.pieces.pop(0)
            if isinstance(piece, BaseException):
                raise piece
            self.left = piece
        n = min(len(buf), len(self.left))
        buf[:n], self.left = self.left[:n], self.left[n:]
        return n


class _Socket:
    def __init__(self, pieces):
        self.pieces = pieces

    def makefile(self, _mode):
        return io.BufferedReader(_Wire(self.pieces))


class Connection:
    """What urllib's HTTPS handler opens: its host, port, timeout, TLS context,
    debug level and tunnel are kept for the test to read."""

    def __init__(self, peer, host, port=None, *, timeout=None, context=None, **_kw):
        self.peer, self.timeout, self.context = peer, timeout, context
        self.host, _, given = host.partition(':')
        self.port = port or int(given or 443)
        self.debuglevel = self.tunnel = self.sock = self.reply = self.method = None
        peer.connections.append(self)

    def set_debuglevel(self, level):
        self.debuglevel = level

    def set_tunnel(self, host, port=None, headers=None):
        self.tunnel = (host, port, headers)

    def request(self, method, url, body=None, headers=None, *, encode_chunked=False):
        host = self.tunnel[0] if self.tunnel else self.host
        if host not in self.peer.hosts:
            self.peer.faults.append(f'a request to {host}, which the peer does not serve')
            raise ConnectionRefusedError(f'{host} is no test peer')
        sent = Sent(
            method, f'https://{host}{url}', {k.lower(): v for k, v in (headers or {}).items()}, body
        )
        self.peer.sent.append(sent)
        self.method, self.reply = method, self.peer.answer(sent)
        # type() rather than isinstance(): an answer's own __class__ is not trusted.
        if issubclass(type(self.reply), BaseException):
            raise self.reply
        if not issubclass(type(self.reply), Reply | Late):
            self.peer.faults.append('an answer that is not a Reply, a Late or an exception')
            raise TypeError('a test peer answers a Reply, a Late or an exception')

    def getresponse(self):
        if issubclass(type(self.reply), Late):
            raise self.reply.error
        status, body, headers = self.reply
        fields = dict(headers or {})
        if isinstance(body, Stream):
            pieces = list(body.pieces)
        else:
            if not isinstance(body, bytes):
                body = json.dumps(body).encode()
            pieces = [body]
            fields.setdefault('Content-Length', str(len(body)))
        line = status if isinstance(status, str) else f'{status} Reason'
        head = f'HTTP/1.1 {line}\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in fields.items())
        resp = http.client.HTTPResponse(
            _Socket([(head + '\r\n').encode(), *pieces]), method=self.method
        )
        resp.begin()
        return resp

    def close(self):
        pass


class Peer:
    """The hosts a test lets requests reach, and what reached them."""

    def __init__(self, *hosts):
        self.hosts = hosts
        self.sent: list[Sent] = []
        self.connections: list[Connection] = []
        self.faults: list[str] = []

    def answer(self, sent: Sent):
        raise NotImplementedError

    @contextlib.contextmanager
    def patch(self):
        """On entry, http.client.HTTPSConnection becomes a factory of connections to
        this peer; on exit, the factory it replaced is back. A fault recorded by then
        raises PeerFaultError however the context closes, except that a
        KeyboardInterrupt stays one and carries the faults as a note."""
        try:
            with unittest.mock.patch.object(
                http.client, 'HTTPSConnection', lambda *a, **kw: Connection(self, *a, **kw)
            ):
                yield self
        except KeyboardInterrupt as stop:
            if self.faults:
                stop.add_note(f'test peer faults: {self.faults}')
            raise
        except BaseException:
            self.raise_faults()
            raise
        self.raise_faults()

    def raise_faults(self):
        if self.faults:
            raise PeerFaultError(f'test peer faults: {self.faults}')


class Served(Peer):
    """A peer whose answers come from `answer(sent)`."""

    def __init__(self, answer, *hosts):
        super().__init__(*hosts)
        self.answer = answer


def install(test: unittest.TestCase, peer: Peer) -> Peer:
    """Registers `peer.patch()` with `test`'s cleanups, so `peer` answers until a
    later install or the end of `test`; a fault fails the test."""
    test.enterContext(peer.patch())
    return peer


def client(test: unittest.TestCase, peer: Peer, **kw) -> ghrest.DirectClient:
    """A DirectClient with the test token and no sleep, `peer` installed."""
    install(test, peer)
    kw.setdefault('sleep', lambda _seconds: None)
    kw.setdefault('token', BEARER)
    return ghrest.DirectClient(**kw)


class Stub(Peer):
    """api.github.com answering each request with the next reply."""

    def __init__(self, *replies):
        super().__init__(API_HOST)
        self.replies = list(replies)

    def answer(self, sent):
        return self.replies.pop(0)


class FakeGitHub(Peer):
    """api.github.com holding one owner's repositories by id, with their open
    issues, labels, comments and assignees. `moved` maps a (method, path) to the path it
    answers 301 with, `refuse` a (method, path) to the status it answers with,
    and `before(sent)` runs on each request before it is answered."""

    def __init__(self, owner='cplieger'):
        super().__init__(API_HOST)
        self.owner = owner
        self.repos: dict[int, dict] = {}
        self.issues: dict[int, list[dict]] = {}
        self.labels: dict[int, list[dict]] = {}
        self.comments: list[tuple[int, int, str]] = []
        self.moved: dict[tuple[str, str], str] = {}
        self.refuse: dict[tuple[str, str], int] = {}
        self.before = None

    def add(self, repo_id, name, **over) -> dict:
        """A public repository `name` with id `repo_id`, issues on, unless `over` says otherwise."""
        self.repos[repo_id] = {
            'id': repo_id,
            'name': name,
            'full_name': f'{self.owner}/{name}',
            'owner': {'login': self.owner},
            'visibility': 'public',
            'private': False,
            'has_issues': True,
            **over,
        }
        return self.repos[repo_id]

    def hide(self, repo_id):
        self.repos[repo_id].update(visibility='private', private=True)

    def open_issue(self, repo_id, title, body='b', labels=('repo-audit',)) -> dict:
        issues = self.issues.setdefault(repo_id, [])
        issue = {
            'number': len(issues) + 1,
            'state': 'open',
            'title': title,
            'body': body,
            'labels': [{'name': n} for n in labels],
        }
        issues.append(issue)
        return issue

    def answer(self, sent):
        assert sent.headers.get('authorization') == f'Bearer {BEARER}', sent
        if self.before is not None:
            self.before(sent)
        where = (sent.method, sent.path.partition('?')[0])
        if where in self.refuse:
            return Reply(self.refuse[where], {'message': 'refused'})
        if where in self.moved:
            location = ghrest.DIRECT_ORIGIN + self.moved[where]
            return Reply(301, {'message': 'Moved Permanently'}, {'Location': location})
        return self.route(sent)

    def route(self, sent) -> Reply:
        path, _, query = sent.path.partition('?')
        parts = path.split('/')
        missing = Reply(404, {'message': 'Not Found'})
        if parts[0] != 'repositories' or len(parts) < 2 or not parts[1].isdigit():
            return missing
        repo = self.repos.get(int(parts[1]))
        if repo is None:
            return missing
        rid, rest, method = int(parts[1]), parts[2:], sent.method
        if not rest and method == 'GET':
            return Reply(200, repo)
        if rest == ['issues'] and method == 'GET':
            label = parse_qs(query).get('labels', [''])[0]
            return Reply(
                200,
                [
                    i
                    for i in self.issues.get(rid, [])
                    if i['state'] == 'open'
                    and (not label or label in {n.get('name') for n in i['labels']})
                ],
            )
        if rest == ['labels'] and method == 'POST':
            labels = self.labels.setdefault(rid, [])
            if sent.body['name'] in {n['name'] for n in labels}:
                return Reply(
                    422, {'message': 'Validation Failed', 'errors': [{'code': 'already_exists'}]}
                )
            labels.append(sent.body)
            return Reply(201, sent.body)
        if len(rest) == 2 and rest[0] == 'labels' and method == 'GET':
            name = unquote(rest[1]).casefold()
            found = [n for n in self.labels.get(rid, []) if n['name'].casefold() == name]
            return Reply(200, found[0]) if found else missing
        if rest == ['issues'] and method == 'POST':
            issue = self.open_issue(rid, sent.body['title'], sent.body['body'], sent.body['labels'])
            issue['assignees'] = [{'login': login} for login in sent.body.get('assignees', [])]
            return Reply(201, issue)
        if len(rest) >= 2 and rest[0] == 'issues' and rest[1].isdigit():
            number = int(rest[1])
            issue = next((i for i in self.issues.get(rid, []) if i['number'] == number), None)
            if issue is None:
                return missing
            if rest[2:] == ['comments'] and method == 'POST':
                self.comments.append((rid, number, sent.body['body']))
                return Reply(201, {'body': sent.body['body']})
            if rest[2:] == ['assignees'] and method == 'POST':
                issue['assignees'] = [{'login': login} for login in sent.body['assignees']]
                return Reply(201, issue)
            if not rest[2:] and method == 'PATCH':
                issue.update(sent.body)
                return Reply(200, issue)
        return missing
