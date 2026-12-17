"""GitHub's REST API behind ghrest.DirectClient's HTTPS seam, for the tests.

Each fake here is a urllib HTTPS handler: a DirectClient built with it sends its
requests through urllib's own handler chain, the redirect refusal included, and
the fake answers in GitHub's shapes. Stub answers a script of replies; FakeGitHub
holds one owner's repositories, open issues, labels and comments, addressed by
repository id.
"""

from __future__ import annotations

import email.message
import io
import json
import urllib.request
import urllib.response
from typing import Any, NamedTuple
from urllib.parse import parse_qs, unquote

import ghrest

BEARER = 'test-key'


class Sent(NamedTuple):
    """One request as it left the client: the path below the API base."""

    method: str
    path: str
    headers: dict[str, str]
    body: Any

    @classmethod
    def of(cls, req) -> Sent:
        headers = {k.lower(): v for k, v in req.header_items()}
        body = json.loads(req.data) if req.data else None
        return cls(req.get_method(), req.full_url.removeprefix(ghrest.api_base()), headers, body)


def answer(req, status, body=b'', headers=None):
    """The urllib response to `req`: `status`, `body` as JSON unless bytes, `headers`."""
    if not isinstance(body, bytes):
        body = json.dumps(body).encode()
    fields = email.message.Message()
    for name, value in (headers or {}).items():
        fields[name] = value
    resp = urllib.response.addinfourl(io.BytesIO(body), fields, req.full_url, status)
    resp.msg = 'Reason'
    return resp


def client(handler, **kw) -> ghrest.DirectClient:
    """A DirectClient whose requests reach `handler`, with no sleep. The fake
    joins the client's own opener, so its NoRedirect and urllib's handlers
    still run; DirectClient itself takes no handler."""
    kw.setdefault('sleep', lambda _seconds: None)
    kw.setdefault('token', BEARER)
    c = ghrest.DirectClient(**kw)
    c.opener.add_handler(handler)
    return c


class Fake(urllib.request.HTTPSHandler):
    """An HTTPS handler that opens each request ahead of urllib's own and of
    any proxy handler, so no request leaves the process."""

    handler_order = 50


class Stub(Fake):
    """Answers each request with the next reply: (status, body, headers), or an
    exception it raises in place of an answer."""

    def __init__(self, *replies):
        super().__init__()
        self.replies = list(replies)
        self.sent: list[Sent] = []

    def https_open(self, req):
        self.sent.append(Sent.of(req))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return answer(req, *reply)


class FakeGitHub(Fake):
    """One owner's repositories by id, with their open issues, labels and
    comments. `moved` maps a (method, path) to the path it answers 301 with,
    `refuse` a (method, path) to the status it answers with, and `before(sent)`
    runs on each request before it is answered."""

    def __init__(self, owner='cplieger'):
        super().__init__()
        self.owner = owner
        self.repos: dict[int, dict] = {}
        self.issues: dict[int, list[dict]] = {}
        self.labels: dict[int, list[dict]] = {}
        self.comments: list[tuple[int, int, str]] = []
        self.sent: list[Sent] = []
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

    def https_open(self, req):
        sent = Sent.of(req)
        assert sent.headers.get('authorization') == f'Bearer {BEARER}', sent
        self.sent.append(sent)
        if self.before is not None:
            self.before(sent)
        where = (sent.method, sent.path.partition('?')[0])
        if where in self.refuse:
            return answer(req, self.refuse[where], {'message': 'refused'})
        if where in self.moved:
            location = ghrest.api_base() + self.moved[where]
            return answer(req, 301, {'message': 'Moved Permanently'}, {'Location': location})
        return answer(req, *self.route(sent))

    def route(self, sent) -> tuple:
        path, _, query = sent.path.partition('?')
        parts = path.split('/')
        missing = (404, {'message': 'Not Found'})
        if parts[0] != 'repositories' or len(parts) < 2 or not parts[1].isdigit():
            return missing
        repo = self.repos.get(int(parts[1]))
        if repo is None:
            return missing
        rid, rest, method = int(parts[1]), parts[2:], sent.method
        if not rest and method == 'GET':
            return 200, repo
        if rest == ['issues'] and method == 'GET':
            label = parse_qs(query).get('labels', [''])[0]
            return 200, [
                i
                for i in self.issues.get(rid, [])
                if i['state'] == 'open'
                and (not label or label in {n.get('name') for n in i['labels']})
            ]
        if rest == ['labels'] and method == 'POST':
            labels = self.labels.setdefault(rid, [])
            if sent.body['name'] in {n['name'] for n in labels}:
                return 422, {'message': 'Validation Failed', 'errors': [{'code': 'already_exists'}]}
            labels.append(sent.body)
            return 201, sent.body
        if len(rest) == 2 and rest[0] == 'labels' and method == 'GET':
            name = unquote(rest[1]).casefold()
            found = [n for n in self.labels.get(rid, []) if n['name'].casefold() == name]
            return (200, found[0]) if found else missing
        if rest == ['issues'] and method == 'POST':
            issue = self.open_issue(rid, sent.body['title'], sent.body['body'], sent.body['labels'])
            return 201, issue
        if len(rest) >= 2 and rest[0] == 'issues' and rest[1].isdigit():
            number = int(rest[1])
            issue = next((i for i in self.issues.get(rid, []) if i['number'] == number), None)
            if issue is None:
                return missing
            if rest[2:] == ['comments'] and method == 'POST':
                self.comments.append((rid, number, sent.body['body']))
                return 201, {'body': sent.body['body']}
            if not rest[2:] and method == 'PATCH':
                issue.update(sent.body)
                return 200, issue
        return missing
