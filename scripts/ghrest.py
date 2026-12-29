"""GitHub REST over `gh api -i` (Client) or over request() (DirectClient), with the
one retry policy the scripts share.

Every outcome is read from the response, the one `gh api -i` prints on a non-2xx
exit too, or the one request() returns:
- 2xx returns; 404 raises NotFoundError; any other status raises ApiError.
- A 429 or rate-limit 403 waits for `retry-after` or `x-ratelimit-reset` within
  `max_wait`, then raises naming when the limit lifts; `pause` hears every refusal.
- A 5xx or transport failure backs off 2, 4, 8 s, except a POST: it may have applied.
- A DELETE a retry confirmed answers 404; one a rate limit refused raises
  WriteDeferredError after its cooldown, so the caller decides again before resubmitting.
- A `deadline` bounds every attempt and wait: DeadlineError rather than overrun it.
- A paged listing ends where its `Link` header says, never on a short page; each
  page is an absolute URL on the API base, bound to the listing asked for
  (walk_pages, the one traversal; shell callers use `ghrest.py walk`).
- Shell callers send every other `gh api` call through `ghrest.py api` (gh-api.sh).
- DirectClient sends the same requests over HTTPS itself, under the same policy,
  and follows no redirect: gh follows one silently, so a request addressed by
  repository id could be answered for another repository.
- request() is the one HTTP request a ci script sends itself, DirectClient's and
  every other: HTTPS only, verified, no redirect followed, the body bounded.

Stdlib only, but for the CLI's error line (workflow_commands).
"""

from __future__ import annotations

import http.client
import itertools
import json
import math
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, overload
from urllib.parse import parse_qsl, urljoin, urlsplit

if TYPE_CHECKING:
    from collections.abc import Iterator

STATUS_LINE = re.compile(rb'HTTP/\d(?:\.\d)? (\d{3})')
WINDOWS = os.name == 'nt'
IDEMPOTENT = frozenset({'GET', 'PUT', 'PATCH', 'DELETE'})
# A call's attempts, and the first wait after a server failure, doubling after each;
# gh-api.sh's GH_TRIES and GH_BACKOFF are these (test_gh_api.py keeps them equal).
TRIES = 4
BACKOFF = 2
# The longest wait for a rate limit to lift, in seconds: a run nobody waits for sets
# GH_MAX_WAIT past the hour GitHub's limit takes to reset.
MAX_WAIT = int(os.environ.get('GH_MAX_WAIT') or 600)
# GitHub's rule when neither retry-after nor an exhausted primary limit says how
# long: https://docs.github.com/en/rest/using-the-rest-api/rate-limits-for-the-rest-api#exceeding-the-rate-limit
SECONDARY_WAIT = 60


def secondary_wait(refusals: int) -> int:
    """Seconds to wait out a rate-limit refusal that names no time, after `refusals`
    earlier refusals of the same call: GitHub asks for an exponentially increasing wait
    while the limit persists:
    https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api#handle-rate-limit-errors-appropriately
    """
    return SECONDARY_WAIT * 2**refusals


# gh's words for a failure on GitHub's side: `HTTP 502: Bad Gateway (...)`, or a GraphQL
# error GitHub returns for an internal failure or timeout.
SERVER_FAILURE = re.compile(
    r'\bHTTP 5\d\d\b|Something went wrong while executing your query'
    r"|couldn't respond to your request in time",
    re.IGNORECASE,
)
SERVER_WAIT = 10

# Go names the phase of a transport failure in its error prefix, and a failure in the
# connect phase established no connection, so nothing left this client whatever words
# follow it. Tested first and decisive: `connection reset` and a trailing `EOF` are
# spelled the same way either side of the connect boundary.
NEVER_TRANSMITTED = re.compile(
    r'\bdial\b|\bproxyconnect\b|\blookup\b|no such host|\bconnect:|\btls:|\bx509:',
    re.IGNORECASE,
)

# gh's words for a reply lost after the request was sent, so the write may have been
# applied. A reset counts only in the read phase. Anything else is read as not
# transmitted: a 404 that follows is then a wrong id rather than a confirmed deletion.
TRANSMITTED_LOSS = re.compile(
    r'unexpected EOF|read: connection reset|server sent GOAWAY|\bEOF$', re.IGNORECASE
)


def transmitted_loss(detail: str) -> bool:
    """Whether gh's stderr says this request left the client, which is what decides
    whether a later 404 can confirm a write. The phase outranks the words: a
    connect-phase failure transmitted nothing even when it reports a reset or an EOF."""
    return not NEVER_TRANSMITTED.search(detail) and bool(TRANSMITTED_LOSS.search(detail))


class ApiError(Exception):
    """A request that failed: `status` is the HTTP status, None when gh got no
    response; `reset` is the epoch second a rate limit that refused it lifts.
    `transmitted` is whether the request may have been applied, which decides
    whether a later 404 confirms a write: set by a server failure, a reply lost
    after sending and an attempt this client's timeout killed; never by an answer
    GitHub chose to give (any 4xx) or a failure before the request left. It says
    what cannot be ruled out, not what was observed."""

    def __init__(
        self, status, message, reset=None, *, rate_limited=False, wait=0, transmitted=False
    ):
        super().__init__(message)
        self.status, self.reset, self.rate_limited, self.wait = status, reset, rate_limited, wait
        self.transmitted = transmitted

    @property
    def definitive(self) -> bool:
        """Whether the failure is a fact about the resource (a 4xx that is not a
        rate limit) rather than a failure to learn about it."""
        return self.status is not None and 400 <= self.status < 500 and not self.rate_limited


class NotFoundError(ApiError):
    """HTTP 404."""


class HookError(RuntimeError):
    """A Client's after_attempt raised (its error is the cause): `status` is what
    the attempt it heard answered, None when no answer came back. Not an
    ApiError, so no retry policy reads it as the answer."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


class RequestTimeoutError(ApiError):
    """gh did not answer within the client's timeout."""


class LinkError(ApiError):
    """A listing whose pagination metadata cannot be used: a malformed `Link`
    field, two entries advertising different next pages, a next page outside the
    configured API base, or one already read in this walk. Distinct from a valid
    end, because reading it as one would answer a prefix of the listing as the
    whole of it."""


class PageCapError(ApiError):
    """A listing that still advertised a next page after its walk's page cap, so
    the items read are a prefix and not the listing. Raised only when a further
    page is needed: a listing that ends on the last page within the cap, or a
    consumer that stops before it, never meets this."""


class SearchCeilingError(ApiError):
    """A workflow-run search that ended without its answer after GitHub's
    RUN_SEARCH_CEILING results: what lies past the ceiling was never served, so
    the runs read are not the search's whole answer."""


class WriteDeferredError(ApiError):
    """A write this call waited a rate-limit cooldown out for and did not resubmit.
    The wait makes it a new decision, so its caller re-reads what it may write before
    sending it again; the cooldown has already been taken when this is raised.
    `transmitted` carries whether an earlier attempt of this call left the client: the
    refusal that earned the cooldown applied nothing, so it never sets the bit on its
    own, and a caller reading a resource's later absence needs it to know whether this
    call can be credited with it."""


class DeadlineError(ApiError):
    """A run out of time: the clock and not the resource ended the call, so a caller
    reads it as its own out-of-time exit and never as the failure of whichever request
    happened to be holding the clock."""


# What the question "did this deletion complete, and if not what is owed" can answer:
# one name per fact, so no handler of a refused DELETE decides it from error values.
DELETED = 'deleted'
ALREADY_GONE = 'already gone'
WITHDRAWN = 'withdrawn'
REFUSED = 'refused'
HELD = 'held'
MOVED = 'moved'
UNKNOWN = 'unknown'
# The causes that leave work for a human or the next run. `owed` is read off this set,
# so a cause cannot be added without pricing what it owes.
DELETION_OWED = frozenset({REFUSED, HELD, MOVED, UNKNOWN})


class Deletion(NamedTuple):
    """One DELETE's completion, read the same way by every handler: `cause` is one
    of `deleted` (this run removed it), `already gone`, `withdrawn` (the cooldown's
    re-read no longer wants it), `refused` (nothing applied), `held` (a rate limit
    outlasted the last attempt), `moved` (the target changed under a wanted write,
    not replayed) or `unknown` (an attempt reached GitHub, nothing settles it);
    `detail` is the refusal's words. `owed` is derived, so no handler reaches a
    success row while work stands; only `deleted` is `credited`."""

    cause: str
    detail: str = ''

    @property
    def owed(self) -> bool:
        return self.cause in DELETION_OWED

    @property
    def credited(self) -> bool:
        return self.cause == DELETED


def deletion_refused(err: ApiError) -> Deletion:
    """The Deletion a failed DELETE earns, from the refusal its caller was left with.
    An attempt that reached GitHub leaves an outcome nothing here reads, a cooldown the
    client handed back held the write, and any other refusal GitHub answered applied
    nothing. A DeadlineError is the caller's own out-of-time exit and never passed
    here: the run, not the deletion, is what ended."""
    if err.transmitted:
        return Deletion(UNKNOWN, str(err))
    if isinstance(err, WriteDeferredError):
        return Deletion(HELD, str(err))
    return Deletion(REFUSED, str(err))


# The floor one `gh api` attempt needs, measured from this image against github.com:
# `gh api rate_limit` took 0.319s at its fastest and 0.493s at its slowest over 25
# runs, while `gh --version`, which transmits nothing, took 0.095s at its slowest over
# 30. An attempt handed less than this cannot finish, and one handed less than gh's own
# startup cannot transmit at all, yet its TimeoutExpired would still be reported as a
# write that may have been sent.
MIN_ATTEMPT_SECS = 0.5


class Deadline:
    """A run's clock against `total` seconds from `started`: `left` is what remains,
    `check` refuses an attempt the clock has no room left to finish and `wait` refuses
    a wait ending past it. A Client given one weighs it before every transport attempt,
    so it is the only cap this run's waiting needs."""

    def __init__(self, total: float, sleep=time.sleep, now=time.monotonic):
        self.total, self.sleep, self.now = total, sleep, now
        self.started = now()

    def start(self, total: float) -> None:
        """Starts the clock on `total` seconds, so the deadline measures the run and
        not the time since its module was imported."""
        self.total = total
        self.started = self.now()

    def left(self) -> float:
        return self.total - (self.now() - self.started)

    def check(self, what: str) -> None:
        """Refuses the attempt `what` names while the clock has less than
        MIN_ATTEMPT_SECS left, so no attempt is started that cannot finish: one killed
        inside gh's own startup transmitted nothing and would still be carried as a
        write that may have been sent."""
        if (left := self.left()) <= 0:
            raise DeadlineError(None, f'the {self.total:g}s run deadline passed before {what}')
        if left < MIN_ATTEMPT_SECS:
            raise DeadlineError(
                None,
                f'the {self.total:g}s run deadline has {left:.3g}s left, under the '
                f'{MIN_ATTEMPT_SECS:g}s one attempt needs, before {what}',
            )

    def refuse(self, seconds: float) -> DeadlineError | None:
        """The refusal a wait ending past this deadline earns, None while it fits: a
        caller with no attempt left after the wait weighs it here instead of sleeping
        it, since the allowance it would spend belongs to the run's other work."""
        if seconds > self.left():
            return DeadlineError(
                None, f'the run cannot wait {seconds:g}s past its {self.total:g}s deadline'
            )
        return None

    def wait(self, seconds: float) -> None:
        if refused := self.refuse(seconds):
            raise refused
        self.sleep(seconds)


class Response(NamedTuple):
    status: int
    headers: dict[str, str]
    body: bytes


def linux_only() -> None:
    """Refuse to call gh on Windows. It starts no script without an extension, so a
    test's stub on PATH is passed over and the real gh answers, signed in."""
    if WINDOWS:
        raise RuntimeError("ci's scripts call gh on Linux only")


def run_process(args, stdin=None, timeout=None) -> subprocess.CompletedProcess:
    """`gh <args>` with bytes in and out; never raises on a non-zero exit."""
    linux_only()
    return subprocess.run(
        ['gh', *args], input=stdin, capture_output=True, timeout=timeout, check=False
    )


def is_write(args) -> bool:
    """Whether a `gh <args>` call may write: an `api` call with a `-X` other than GET,
    or any command that is not `api` (`gh pr merge` is one)."""
    if args[:1] != ['api']:
        return True
    return '-X' in args and args[args.index('-X') + 1] != 'GET'


def _stderr(proc) -> str:
    return proc.stderr if isinstance(proc.stderr, str) else (proc.stderr or b'').decode()


def refused_by_rate_limit(proc) -> bool:
    """Whether a failed non-API gh command (`gh pr merge`) was refused by a rate limit.
    gh prints GitHub's message but none of its headers, so the message is all there is."""
    return proc.returncode != 0 and 'rate limit' in _stderr(proc).lower()


def failed_on_github(proc) -> bool:
    """Whether a failed non-API gh command failed on GitHub's side (a 5xx, or a GraphQL
    reply whose error is the server's own), so it says nothing about its target."""
    return proc.returncode != 0 and bool(SERVER_FAILURE.search(_stderr(proc)))


class Pacer:
    """Admission for the gh calls of every thread sharing it: writes start at least
    `gap` seconds apart (0: no wait), and no call starts while a rate-limit `pause`
    runs. GitHub asks for a second between mutating requests, and for no requests
    until a limit lifts:
    https://docs.github.com/en/rest/using-the-rest-api/best-practices-for-using-the-rest-api
    A call that would wait out more than `max_wait` of pause raises a rate-limited
    ApiError instead, sending nothing.
    """

    def __init__(self, gap=0.0, sleep=time.sleep, clock=time.monotonic, max_wait=MAX_WAIT):
        self.gap, self.sleep, self.clock, self.max_wait = gap, sleep, clock, max_wait
        # Held across a write's sleep, so writers queue; reads never take it.
        self._writes = threading.Lock()
        self._lock = threading.Lock()
        self._next = 0.0
        self._resume = 0.0

    def pause(self, seconds) -> None:
        """Hold every call for `seconds` from now, or until a longer pause ends."""
        with self._lock:
            self._resume = max(self._resume, self.clock() + seconds)

    def _left(self, until) -> float:
        with self._lock:
            now = self.clock()
            held = self._resume - now
            if held > self.max_wait:
                raise ApiError(
                    None,
                    f'every call is rate limited until {utc(time.time() + held)}',
                    rate_limited=True,
                    wait=held,
                )
            return max(until, self._resume) - now

    def wait(self, write=True) -> None:
        if not write:
            while (left := self._left(0.0)) > 0:
                self.sleep(left)
            return
        with self._writes:
            while (left := self._left(self._next)) > 0:
                self.sleep(left)
            # From the clock, not the slot slept toward: a late wake still leaves
            # the next writer a full gap.
            self._next = self.clock() + self.gap


def paced(run, pacer: Pacer, tries=3):
    """`run` (run_process's contract) admitted by `pacer`, a write as a write; raises
    the pacer's ApiError. A non-API command refused by a rate limit pauses `pacer` for
    secondary_wait, one that failed on GitHub's side for SERVER_WAIT doubling, and is
    tried again, `tries` times in all; the last refusal is returned, its pause still
    published. A retry repeats no write: `gh pr merge`, the one command sent here, exits
    0 on a pull request an earlier attempt already merged."""

    def call(args, stdin=None, timeout=None):
        for refusals in range(tries):
            pacer.wait(is_write(args))
            proc = run(args, stdin, timeout)
            if args[:1] == ['api']:
                return proc
            if refused_by_rate_limit(proc):
                pacer.pause(secondary_wait(refusals))
            elif failed_on_github(proc):
                pacer.pause(SERVER_WAIT * 2**refusals)
            else:
                return proc
        return proc

    return call


def parse(out: bytes) -> Response | None:
    """The response `gh api -i` printed, or None when it printed no status line."""
    m = STATUS_LINE.match(out)
    if not m:
        return None
    headers = {}
    _, _, rest = out.partition(b'\n')
    while rest:
        line, _, rest = rest.partition(b'\n')
        line = line.rstrip(b'\r')
        if not line:
            break
        name, _, value = line.partition(b':')
        name = name.decode('latin-1').strip().lower()
        value = value.decode('latin-1').strip()
        # Repeated field lines are one field value, comma-joined (RFC 9110
        # section 5.3): a listing may send its Link entries on several lines,
        # and keeping only the last would drop the rel=next among them.
        headers[name] = f'{headers[name]}, {value}' if name in headers else value
    return Response(int(m[1]), headers, rest)


def utc(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, UTC).strftime('%Y-%m-%d %H:%M:%S UTC')


TOKEN = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")


def _parameter(field: str, i: int) -> tuple[str, str, int]:
    """One `Link` parameter from `field` at `i`, as (lowercase name, value, the
    index after it). A parameter may carry no value; one written with `=` carries
    a token or a terminated quoted string, and LinkError otherwise:
    https://www.rfc-editor.org/rfc/rfc9110.html#section-5.6.6
    """
    n = len(field)
    while i < n and field[i] in ' \t':
        i += 1
    start = i
    while i < n and field[i] not in '=;, \t':
        i += 1
    name = field[start:i].lower()
    while i < n and field[i] in ' \t':
        i += 1
    if i >= n or field[i] != '=':
        return name, '', i
    i += 1
    while i < n and field[i] in ' \t':
        i += 1
    if i >= n or field[i] != '"':
        start = i
        while i < n and field[i] not in ';, \t':
            i += 1
        if not TOKEN.fullmatch(field[start:i]):
            raise LinkError(None, f'the Link parameter {name!r} has no valid value: {field!r}')
        return name, field[start:i], i
    i += 1
    out: list[str] = []
    while True:
        if i >= n:
            raise LinkError(None, f'the Link header has an unterminated quoted string: {field!r}')
        if field[i] == '\\' and i + 1 < n:
            out.append(field[i + 1])
            i += 2
        elif field[i] == '"':
            return name, ''.join(out), i + 1
        else:
            out.append(field[i])
            i += 1


def parse_links(field: str) -> list[tuple[str, dict[str, str]]]:
    """Every link-value of a `Link` header field as (target, parameters), the
    first of a repeated parameter kept. LinkError when the field is not a
    well-formed field value, which must not be read as a field advertising
    nothing: https://www.rfc-editor.org/rfc/rfc8288.html#section-3
    """
    links: list[tuple[str, dict[str, str]]] = []
    i, n = 0, len(field)
    while True:
        while i < n and field[i] in ' \t,':
            i += 1
        if i >= n:
            return links
        if field[i] != '<':
            raise LinkError(None, f'the Link header is malformed: {field!r}')
        end = field.find('>', i)
        if end < 0:
            raise LinkError(None, f'the Link header has an unterminated target: {field!r}')
        target, i = field[i + 1 : end].strip(), end + 1
        params: dict[str, str] = {}
        while True:
            while i < n and field[i] in ' \t':
                i += 1
            if i >= n or field[i] != ';':
                break
            name, value, i = _parameter(field, i + 1)
            if not name:
                raise LinkError(None, f'the Link header has a nameless parameter: {field!r}')
            params.setdefault(name, value)
        links.append((target, params))
        if i < n and field[i] != ',':
            raise LinkError(None, f'the Link header is malformed at {field[i:]!r}: {field!r}')


def next_targets(headers: dict[str, str]) -> list[str]:
    """Every target the listing's `Link` header advertises as its next page, in
    field order and unresolved. An entry naming an `anchor` describes another
    resource's context rather than this response's, so it is not this listing's
    next page. LinkError for an entry whose `rel` names no relation, which is
    metadata that cannot be read and not a listing that ended:
    https://www.rfc-editor.org/rfc/rfc8288.html#section-3.3
    """
    targets = []
    for target, params in parse_links(headers.get('link', '')):
        if 'rel' in params and not params['rel'].split():
            raise LinkError(None, f'the Link entry for {target!r} names no relation')
        if 'anchor' not in params and 'next' in params.get('rel', '').lower().split():
            targets.append(target)
    return targets


def api_base(env=None) -> str:
    """The API root every `gh api` path hangs off, slash-terminated: the forge
    the run is configured against, which Actions names in GITHUB_API_URL."""
    url = (env if env is not None else os.environ).get('GITHUB_API_URL') or 'https://api.github.com'
    return url if url.endswith('/') else f'{url}/'


def _authority(netloc: str) -> str:
    """`netloc` as one spelling: host case folded and https's default port
    dropped, so API.GITHUB.COM and api.github.com:443 are the configured forge:
    https://www.rfc-editor.org/rfc/rfc9110.html#section-4.2.3
    """
    return netloc.lower().removesuffix(':443')


# gh expands these in its endpoint argument, an absolute URL's included, so a URL
# holding one is not the URL gh sends:
# https://github.com/cli/cli/blob/v2.96.0/pkg/cmd/api/api.go (fillPlaceholders)
PLACEHOLDER = re.compile(r':(?:owner|repo|branch)\b|\{[a-z]+\}', re.ASCII)


def _on_base(url: str, base: str) -> str:
    """`url` respelled on `base`'s authority when it is a page request on `base`
    that gh sends as spelled, and LinkError otherwise: printable ASCII, https on
    base's authority, under base's path, with no userinfo, fragment or gh
    placeholder, and a path below base holding no escape, backslash, `;`, empty
    or dot segment, so no hop that decodes or normalises a path reads it as
    another. That path, query attached, has to resolve against base back to
    `url`. The query is opaque and kept as spelled."""
    try:
        parts, root = urlsplit(url), urlsplit(base)
        if not url.isascii() or not url.isprintable() or ' ' in url:
            raise LinkError(None, f'{url!r} is not a printable ASCII URL')
        if parts.scheme != 'https':
            raise LinkError(None, f'{url!r} is not https')
        if '@' in parts.netloc:
            raise LinkError(None, f'{url!r} carries userinfo')
        if '#' in url:
            raise LinkError(None, f'{url!r} carries a fragment')
        if PLACEHOLDER.search(url):
            raise LinkError(None, f'{url!r} holds a gh placeholder')
        if _authority(parts.netloc) != _authority(root.netloc) or not parts.path.startswith(
            root.path
        ):
            raise LinkError(None, f'{url!r} is outside {base}')
        rest = parts.path[len(root.path) :]
        if not rest:
            raise LinkError(None, f'{url!r} is not a page request on {base}')
        if any(c in rest for c in '%\\;') or any(s in {'', '.', '..'} for s in rest.split('/')):
            raise LinkError(None, f'{url!r} holds an ambiguous path segment')
        again = urlsplit(urljoin(base, f'{rest}?{parts.query}' if parts.query else rest))
    except ValueError as err:
        raise LinkError(None, f'{url!r} is not a URL: {err}') from None
    if (again.scheme, _authority(again.netloc), again.path, again.query) != (
        parts.scheme,
        _authority(parts.netloc),
        parts.path,
        parts.query,
    ):
        raise LinkError(None, f'{url!r} does not resolve on {base} to itself')
    return again.geturl()


def next_link(headers: dict[str, str], current_url: str, base: str | None = None) -> str | None:
    """The next page of the listing whose response to `current_url` carried
    `headers` (lowercase-keyed, as `parse` returns them), as the absolute URL to
    request, or None when the listing ends there. Each advertised target is
    resolved against `current_url` (RFC 8288 section 3.1), itself resolved on
    `base` (api_base() by default), and has to pass _on_base. LinkError when one
    fails or the valid ones name more than one page; None is the only answer
    that means the listing ended."""
    base = base or api_base()
    found: dict[str, None] = {}
    for target in next_targets(headers):
        try:
            resolved = urljoin(urljoin(base, current_url), target)
        except ValueError as err:
            raise LinkError(None, f'the next page {target!r} is not a URL: {err}') from None
        found[_on_base(resolved, base)] = None
    if len(found) > 1:
        raise LinkError(None, f'the listing advertises {len(found)} different next pages')
    return next(iter(found), None)


# The query parameters a forward walk moves a listing along with. `before` is
# not one: cursor listings advertise it only on rel="prev", and it is a filter
# on user/repos and notifications. `since` is the cursor of the top-level
# SINCE_PAGED listings and a filter on every other one:
# https://docs.github.com/en/rest/users/users#list-users
# https://docs.github.com/en/rest/repos/repos#list-repositories-for-the-authenticated-user
CURSORS = frozenset({'page', 'per_page', 'after', 'cursor'})
SINCE_PAGED = frozenset({'users', 'organizations', 'repositories'})


def _cursors(path: list[str]) -> frozenset[str]:
    """The query parameters a continuation of the listing at `path` may change."""
    return CURSORS | {'since'} if len(path) == 1 and path[0] in SINCE_PAGED else CURSORS


def _listing(url: str, base: str) -> tuple[list[str], list]:
    """`url`'s path segments below `base` and its non-cursor query pairs, decoded
    and sorted: what has to stay fixed from one page of a listing to the next."""
    parts = urlsplit(url)
    path = parts.path[len(urlsplit(base).path) :].split('/')
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    return path, sorted(p for p in pairs if p[0] not in _cursors(path))


# GitHub spells a continuation of a listing under a repository, user or org by
# its id: `repos/<owner>/<name>/x` as `repositories/<id>/x`, `users/<login>/x`
# as `user/<id>/x`, `orgs/<login>/x` as `organizations/<id>/x`. Each prefix maps
# to its alias and how many name segments the id replaces.
ALIASES = {'repos': ('repositories', 2), 'users': ('user', 1), 'orgs': ('organizations', 1)}


def _same_path(want: list[str], got: list[str]) -> bool:
    """Whether `got` is `want`'s path, an owner or repository name spelled in
    another case included: GitHub reads both case-insensitively."""
    n = ALIASES.get(want[0], ('', 0))[1]
    if n and want[:1] == got[:1] and len(want) == len(got) > n:
        fold = [s.casefold() for s in want[1 : n + 1]] == [s.casefold() for s in got[1 : n + 1]]
        return fold and got[n + 1 :] == want[n + 1 :]
    return got == want


def _alias(want: list[str], got: list[str]) -> int | None:
    """The id `got` names in place of the names in `want`'s ALIASES prefix, the
    rest of the path unchanged, and None when `got` is not that spelling."""
    alias, n = ALIASES.get(want[0], ('', 0))
    if not n or len(want) <= n or len(got) != len(want) - n + 1:
        return None
    if got[0] != alias or got[2:] != want[n + 1 :]:
        return None
    i = got[1]
    return int(i) if i.isascii() and i.isdecimal() and str(int(i)) == i else None


def _named_id(read, base: str, want: list[str]) -> int:
    """The integer `id` the object `want`'s ALIASES prefix names answers."""
    url = _on_base(f'{base}{"/".join(want[: ALIASES[want[0]][1] + 1])}', base)
    try:
        body = json.loads(read(url).body)
    except ValueError:
        body = None
    rid = body.get('id') if isinstance(body, dict) else None
    if type(rid) is not int:
        raise LinkError(None, f'GET {url}: answered no id')
    return rid


def walk_pages(read, path: str, per_page=100, cap=10, base=None) -> Iterator[tuple[str, Response]]:
    """Each (url, response) of the paged listing at `path`, first page first, each
    read by `read(url)` as an absolute URL on `base` (api_base() by default). It
    ends only on a page whose `Link` advertises no next page, never a short page.
    ValueError for `cap` < 1 before any read; PageCapError when a page past `cap`
    is asked for; LinkError on an unusable target, a URL already read, or a
    continuation off the first page's listing: a path other than it or its
    ALIASES spelling bound by `id`, or changed non-cursor parameters (_listing)."""
    if cap < 1:
        raise ValueError(f'{path}: a page cap of {cap} cannot read a listing')
    base = base or api_base()
    sep = '&' if '?' in path else '?'
    # Appended rather than resolved, so `path` is checked as the caller spelled
    # it: urljoin would fold '../x' or '//host/x' into a URL that passes.
    url = _on_base(f'{base}{path}{sep}per_page={per_page}&page=1', base)
    want, filters = _listing(url, base)
    alias = None
    seen = {url}
    for page in range(1, cap + 1):
        resp = read(url)
        yield url, resp
        nxt = next_link(resp.headers, url, base)
        if nxt is None:
            return
        got, got_filters = _listing(nxt, base)
        if got_filters != filters:
            raise LinkError(None, f'GET {url}: the next page {nxt} changes the listing filters')
        if not _same_path(want, got):
            n = _alias(want, got)
            if n is None:
                raise LinkError(None, f'GET {url}: the next page {nxt} is another listing')
            if alias is None:
                alias = _named_id(read, base, want)
            if n != alias:
                raise LinkError(None, f'GET {url}: the next page {nxt} names id {n}, not {alias}')
        if nxt in seen:
            raise LinkError(None, f'GET {url}: {nxt} was already read in this listing')
        seen.add(nxt)
        if page == cap:
            raise PageCapError(None, f'{path}: {cap} pages did not reach the end of the listing')
        url = nxt


def page_batch(url: str, body, key: str | None = None) -> list:
    """The items one listing page carries: with `key`, an object holding a list
    at `key`, the envelope GitHub documents for that listing; without, a bare
    list. ApiError for anything else, an empty 2xx body (None) included, since
    a listing that ends does so with an empty list in its own envelope and a
    bare `[]` where an envelope belongs is not that."""
    batch = body.get(key) if key and isinstance(body, dict) else None if key else body
    if not isinstance(batch, list):
        shape = f'an object with a {key!r} list' if key else 'a list'
        raise ApiError(None, f'GET {url}: the page is not {shape}')
    return batch


# A workflow-run listing filtered by actor, branch, check_suite_id, created, event,
# head_sha or status answers at most this many runs, whatever its total_count says:
# https://docs.github.com/en/rest/actions/workflow-runs#list-workflow-runs-for-a-repository
RUN_SEARCH_CEILING = 1000


def error_detail(resp: Response) -> str:
    try:
        doc = json.loads(resp.body)
    except ValueError:
        return ' '.join(resp.body.decode(errors='replace').split())[:200]
    if not isinstance(doc, dict):
        return ''
    codes = [
        e.get('code') for e in doc.get('errors') or [] if isinstance(e, dict) and e.get('code')
    ]
    message = str(doc.get('message') or '')
    return f'{message} ({", ".join(codes)})' if codes else message


class Client:
    refuses_redirects = False

    def __init__(
        self,
        run=None,
        sleep=time.sleep,
        now=time.time,
        max_wait=MAX_WAIT,
        tries=TRIES,
        timeout=None,
        pause=None,
        deadline=None,
        before_write=None,
        after_attempt=None,
    ):
        """`before_write(method, path, attempt)` runs before each attempt of every
        request but a GET, `attempt` counting from 1, after any wait and just
        before the attempt is sent; whatever it raises ends the call unsent.
        `after_attempt(method, path, attempt, status)` runs after each attempt of
        every request but a GET, with the HTTP status it answered (None when no
        answer came back), before the retry policy reads it; whatever it raises
        ends the call, never retried."""
        self.run = run or run_process
        self.sleep, self.now, self.pause = sleep, now, pause
        self.max_wait, self.tries, self.timeout = max_wait, tries, timeout
        self.deadline, self.before_write = deadline, before_write
        self.after_attempt = after_attempt

    def request(self, method: str, path: str, body=None, headers=()) -> Response:
        """The 2xx response to one request, after the retry policy above; a DELETE
        whose deletion a retry confirmed answers 404, which the caller reads off the
        status it is handed. An absolute `path` is sent only when _on_base passes
        it on api_base(), so no caller hands gh a URL gh would reinterpret or send
        to another host."""
        args = ['api', '-i']
        if method != 'GET':
            args += ['-X', method]
        for header in headers:
            args += ['-H', header]
        args.append(path)
        stdin = None
        if body is not None:
            args += ['--input', '-']
            stdin = json.dumps(body).encode()
        return self.call(method, path, args, stdin)

    def call(self, method: str, path: str, args: list[str], stdin: bytes | None) -> Response:
        """request() for `gh <args>` already built, `-i` among them: `method` and
        `path` are what `args` sends, and decide its retries and its error text."""
        return self._attempts(
            method, path, lambda timeout: self._gh(method, path, args, stdin, timeout)
        )

    def _attempts(self, method: str, path: str, send) -> Response:
        """The retry policy over `send(timeout)`, one attempt's transport: the
        Response it got, or the ApiError of a request that got none."""
        if '://' in path:
            _on_base(path, api_base())
        waited, backoff, refusals, transmitted = 0, BACKOFF, 0, False
        for attempt in range(1, self.tries + 1):
            if self.before_write is not None and method != 'GET':
                # Outside the handling below, so nothing the hook raises is retried.
                if self.deadline is not None:
                    try:
                        self.deadline.check(f'{method} {path}')
                    except DeadlineError as err:
                        err.transmitted = transmitted
                        raise
                self.before_write(method, path, attempt)
            try:
                return self._attempt(
                    method, path, send, attempt, refusals, transmitted and method == 'DELETE'
                )
            except NotFoundError:
                raise
            except DeadlineError as err:
                # The clock ended the call, and an attempt of it may already have been
                # applied: the outcome is the caller's to own, not this layer's to
                # report as a write that did not happen.
                err.transmitted = transmitted
                raise
            except ApiError as err:
                if attempt == self.tries:
                    err.transmitted = transmitted or err.transmitted
                    if err.rate_limited and method == 'DELETE':
                        if capped := self._capped(err, waited, err.transmitted):
                            raise capped from None
                        # The cooldown a deferred DELETE owes its caller is the one wait
                        # worth taking past the attempt limit: the caller's second
                        # decision reads eligibility once it is over.
                        self._wait(err.wait, err.transmitted)
                        raise self._deferred(err, err.transmitted) from None
                    if err.rate_limited and self.deadline is not None:
                        if capped := self._capped(err, waited, err.transmitted):
                            raise capped from None
                        # No attempt follows this one, so the cooldown is weighed
                        # against the clock instead of slept: one that would not fit
                        # ends the run's work here, and one that would fit leaves the
                        # allowance to the run's other work rather than spending it on
                        # a retry that never happens.
                        if refused := self.deadline.refuse(err.wait):
                            refused.transmitted = err.transmitted
                            raise refused from None
                        raise
                    if self.deadline is not None and self.deadline.left() <= 0:
                        # The clock and not the resource ended the call, so the caller's
                        # own out-of-time exit owns it: left as the transport failure it
                        # arrived as, the run would file an expired deadline against
                        # whichever request happened to be holding the clock.
                        raise DeadlineError(
                            None,
                            f'the {self.deadline.total:g}s run deadline passed during '
                            f'{method} {path}',
                            transmitted=err.transmitted,
                        ) from None
                    raise
                if err.rate_limited:
                    if capped := self._capped(err, waited, transmitted):
                        raise capped from None
                    waited += err.wait
                    refusals += 1
                    self._wait(err.wait, transmitted)
                    if method == 'DELETE':
                        raise self._deferred(err, transmitted) from None
                elif method in IDEMPOTENT and (err.status is None or err.status >= 500):
                    # A request that left the client may have been applied before it
                    # failed, which is why the next attempt's 404 is this call's own
                    # work on a DELETE. One that never transmitted applied nothing.
                    transmitted = transmitted or err.transmitted
                    self._wait(backoff, transmitted)
                    backoff *= 2
                else:
                    raise
        raise AssertionError('unreachable')

    def _capped(self, err, waited, transmitted) -> ApiError | None:
        """The refusal to raise when `waited` plus this one's cooldown passes
        `max_wait`, None while the cap leaves room for it. The cap bounds every wait of
        a call, the last attempt's included, so past it nothing is slept and no write is
        deferred: a job whose own timeout is shorter than GitHub's cooldown reports
        inside it rather than being killed with its work unwritten."""
        if waited + err.wait <= self.max_wait:
            return None
        return ApiError(
            err.status,
            f'{err}. That is past the {self.max_wait}s wait cap.',
            err.reset,
            rate_limited=True,
            transmitted=transmitted,
        )

    def _deferred(self, err, transmitted) -> WriteDeferredError:
        """The write whose cooldown this call has taken, handed back for its caller's
        second decision; `transmitted` is this call's own flag and not the refusal's,
        which applied nothing."""
        return WriteDeferredError(
            err.status,
            f'{err}. The cooldown is over and the deletion was not '
            'resubmitted: read what may be deleted again first.',
            err.reset,
            rate_limited=True,
            transmitted=transmitted,
        )

    def _wait(self, seconds: float, transmitted=False) -> None:
        """One of this call's waits, through the run's clock when it has one: the
        deadline refuses a wait ending past it instead of taking it, and its refusal
        carries `transmitted` on, since a write already sent has an outcome the clock
        does not settle."""
        try:
            if self.deadline is not None:
                self.deadline.wait(seconds)
            else:
                self.sleep(seconds)
        except DeadlineError as err:
            err.transmitted = transmitted
            raise

    def _left(self, method, path) -> float | None:
        """The subprocess timeout for one attempt: the client's own, cut to what the
        run's clock has left, so no call can outlive the deadline."""
        if self.deadline is None:
            return self.timeout
        self.deadline.check(f'{method} {path}')
        left = self.deadline.left()
        return left if self.timeout is None else min(self.timeout, left)

    def _attempt(self, method, path, send, attempt, refusals, gone_ok) -> Response:
        """One attempt. A write's after_attempt hears the status it answered, None
        when none came back, even when reading the answer then fails; a refusal
        before sending, such as the run's clock, sends nothing and runs no hook."""
        timeout = self._left(method, path)
        observed = self.after_attempt is not None and method != 'GET'
        try:
            resp = send(timeout)
        except ApiError as err:
            if observed:
                self._after(method, path, attempt, err.status)
            raise
        try:
            return self._answer(method, path, resp, refusals, gone_ok)
        except ApiError as err:
            # Before the hook, which may raise: a refusal this call gives up on
            # still holds the other threads until GitHub's cooldown ends.
            if err.rate_limited and self.pause is not None:
                self.pause(err.wait)
            raise
        finally:
            if observed:
                self._after(method, path, attempt, resp.status)

    def _after(self, method, path, attempt, status) -> None:
        try:
            self.after_attempt(method, path, attempt, status)
        except Exception as err:
            raise HookError(f'after_attempt failed on {method} {path}', status) from err

    def _gh(self, method, path, args, stdin, timeout) -> Response:
        """One attempt through `gh api -i`: the response it printed."""
        try:
            proc = self.run(args, stdin, timeout)
        except subprocess.TimeoutExpired:
            # gh was killed with the request in flight, so whether it reached GitHub is
            # unknown: the flag asks what can be ruled out, and nothing here can.
            raise RequestTimeoutError(
                None, f'{method} {path}: gh timed out after {timeout}s', transmitted=True
            ) from None
        except OSError as err:
            raise ApiError(None, f'{method} {path}: gh did not run: {err}') from None
        out = proc.stdout if isinstance(proc.stdout, bytes) else (proc.stdout or '').encode()
        resp = parse(out)
        if resp is None:
            err = proc.stderr if isinstance(proc.stderr, str) else (proc.stderr or b'').decode()
            detail = ' '.join(err.split()) or f'exit {proc.returncode}'
            raise ApiError(
                None,
                f'{method} {path}: no HTTP response ({detail})',
                transmitted=transmitted_loss(detail),
            )
        return resp

    def _answer(self, method, path, resp, refusals, gone_ok) -> Response:
        """`resp` when it is a 2xx, or the 404 that confirms a retried DELETE;
        the ApiError the policy above reads it as otherwise."""
        if 200 <= resp.status < 300:
            return resp
        where = f'{method} {path}: HTTP {resp.status}'
        if self.refuses_redirects and 300 <= resp.status < 400:
            raise ApiError(resp.status, f'{where}, a 3xx answer, which is never followed')
        detail = error_detail(resp)
        if resp.status == 404:
            if gone_ok:
                return resp
            raise NotFoundError(404, f'{where} {detail}'.rstrip())
        if resp.status == 429 or (
            resp.status == 403
            and (
                resp.headers.get('x-ratelimit-remaining') == '0'
                or 'retry-after' in resp.headers
                or 'rate limit' in detail.lower()
            )
        ):
            wait, reset = self._rate_wait(resp.headers, refusals)
            raise ApiError(
                resp.status,
                f'{where} rate limited until {utc(reset)}',
                reset,
                rate_limited=True,
                wait=wait,
            )
        raise ApiError(resp.status, f'{where} {detail}'.rstrip(), transmitted=resp.status >= 500)

    def _rate_wait(self, headers, refusals) -> tuple[int, int]:
        """(seconds to wait, epoch second the limit lifts) from the refusal's headers;
        `refusals` is how many of this call's earlier attempts were refused."""
        now = int(self.now())
        after = headers.get('retry-after', '')
        if after.isdigit():
            return int(after), now + int(after)
        reset = headers.get('x-ratelimit-reset', '')
        if headers.get('x-ratelimit-remaining') == '0' and reset.isdigit():
            return max(int(reset) - now, 1), int(reset)
        wait = secondary_wait(refusals)
        return wait, now + wait

    def json_of(self, method: str, path: str, resp: Response) -> Any:
        if not resp.body.strip():
            return None
        try:
            return json.loads(resp.body)
        except ValueError:
            raise ApiError(resp.status, f'{method} {path}: response is not JSON') from None

    def get(self, path: str, headers=()) -> Any:
        return self.json_of('GET', path, self.request('GET', path, headers=headers))

    def get_or_none(self, path: str, headers=()) -> Any:
        """get(), with a 404 read as None, the only answer that means absent.
        ApiError for a 2xx whose body is empty or JSON null, so a malformed
        success cannot pass for a resource that is not there."""
        try:
            resp = self.request('GET', path, headers=headers)
        except NotFoundError:
            return None
        body = self.json_of('GET', path, resp)
        if body is None:
            raise ApiError(resp.status, f'GET {path}: answered no body')
        return body

    def page_responses(self, path: str, per_page=100, cap=10) -> Iterator[tuple[str, Response]]:
        """walk_pages over this client's GET, for a caller reading each page
        itself: one whose own budget counts items, or one that stops at the
        first page answering its question."""
        return walk_pages(lambda url: self.request('GET', url), path, per_page, cap)

    @overload
    def pages(
        self,
        path: str,
        key=None,
        per_page=100,
        cap=10,
        stop=None,
        *,
        missing_ok: Literal[False] = False,
        row=None,
    ) -> list: ...

    @overload
    def pages(
        self,
        path: str,
        key=None,
        per_page=100,
        cap=10,
        stop=None,
        *,
        missing_ok: Literal[True],
        row=None,
    ) -> list | None: ...

    def pages(
        self, path: str, key=None, per_page=100, cap=10, stop=None, *, missing_ok=False, row=None
    ) -> list | None:
        """Every item of a paged listing (`key` names the list in an object page), to
        the end its `Link` advertises or until `stop(item)` holds, that item and the
        rest dropped. PageCapError past `cap`; ApiError when a page is not what
        page_batch accepts or `row(item)` is false for any item, checked over the
        whole page first. `missing_ok` answers None for a first-page 404, which no
        existing listing answers; a later page's 404 raises either way."""
        walk = self.page_responses(path, per_page, cap)
        try:
            first = next(walk, None)
        except NotFoundError:
            if missing_ok:
                return None
            raise
        out = []
        if first is None:
            return out
        for url, resp in itertools.chain([first], walk):
            batch = page_batch(url, self.json_of('GET', url, resp), key)
            bad = [n for n, i in enumerate(batch, 1) if not row(i)] if row is not None else []
            if bad:
                # A caller prints this to a public log, and the row may be a private
                # repository's, so it is named by its position alone.
                raise ApiError(
                    resp.status, f'GET {url}: the page holds a malformed row (item {bad[0]})'
                )
            for item in batch:
                if stop and stop(item):
                    return out
                out.append(item)
        return out

    def runs(self, path: str, stop=None, per_page=100) -> list[dict]:
        """The workflow runs the listing at `path` answers, up to and including
        the first for which `stop(run)` holds, or all of them when none does.
        Every page has to be the documented envelope, an object with an integer
        `total_count` and a `workflow_runs` list of objects, checked whole before
        any run of it is taken. SearchCeilingError when no run stopped the walk
        and the search reached RUN_SEARCH_CEILING, by its `total_count` or by
        the runs read, since the runs past it were never served."""
        cap = math.ceil(RUN_SEARCH_CEILING / per_page) + 1
        out: list[dict] = []
        total = 0
        for url, resp in self.page_responses(path, per_page, cap):
            body = self.json_of('GET', url, resp)
            batch = page_batch(url, body, 'workflow_runs')
            total = body.get('total_count')
            if type(total) is not int or not all(isinstance(r, dict) for r in batch):
                raise ApiError(resp.status, f'GET {url}: the page is not a workflow-run listing')
            for run in batch:
                out.append(run)
                if stop is not None and stop(run):
                    return out
        if max(total, len(out)) >= RUN_SEARCH_CEILING:
            raise SearchCeilingError(
                None,
                f'GET {path}: {max(total, len(out))} runs reach the'
                f' {RUN_SEARCH_CEILING}-result search ceiling without an answer',
            )
        return out

    def send(self, method: str, path: str, body=None) -> Any:
        """The JSON a write answered, None for an empty body and for the 404 that
        confirms a retried DELETE applied."""
        resp = self.request(method, path, body)
        return None if resp.status == 404 else self.json_of(method, path, resp)


DEFAULT = Client()
get, get_or_none, pages, send = DEFAULT.get, DEFAULT.get_or_none, DEFAULT.pages, DEFAULT.send
runs = DEFAULT.runs

# The REST version DirectClient asks for, the one the id-route probes were read under:
# https://docs.github.com/en/rest/about-the-rest-api/api-versions
API_VERSION = '2022-11-28'
USER_AGENT = 'cplieger-ci-ghrest'
DIRECT_TIMEOUT = 60
DIRECT_ORIGIN = 'https://api.github.com/'
MAX_BODY = 32 << 20
# What urllib wraps for a failure that can come only before any byte of the request left.
NOT_SENT = (socket.gaierror, ConnectionRefusedError, ssl.SSLCertVerificationError)
TOKEN_TEXT = re.compile(r'[!-~]+')
UNSAFE_SEGMENT = re.compile(r'\.{1,2}|.*(?:%2e|%2f|%5c|\\|;).*|', re.IGNORECASE)


def _context() -> ssl.SSLContext:
    """Certificates and host names checked against the platform's trust store,
    strict X.509 as create_default_context sets it. Built directly, so neither
    SSLKEYLOGFILE (which create_default_context reads) nor a replaced process
    default reaches a connection."""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_default_certs()
    ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN | ssl.VERIFY_X509_STRICT
    return ctx


# Only the proxy policy and the HTTPS handler, at debug level 0: with no redirect
# handler a 3xx comes back as the answer, and with no error processor so does any
# other status, so request() reads every answer the same way.
_DIRECTOR = urllib.request.OpenerDirector()
_DIRECTOR.add_handler(urllib.request.ProxyHandler())
_DIRECTOR.add_handler(urllib.request.HTTPSHandler(debuglevel=0, context=_context()))


def _fields(message) -> dict[str, str]:
    """A response's header fields as parse() gives them: names lowercased, a
    repeated field comma-joined."""
    out: dict[str, str] = {}
    for name in message:
        out.setdefault(name.lower(), ', '.join(v.strip() for v in message.get_all(name)))
    return out


def request(
    method: str,
    url: str,
    *,
    headers=(),
    body=None,
    timeout: float,
    clock=time.monotonic,
    where=None,
) -> Response:
    """The answer to one HTTPS request to `url`, whatever its status: every HTTP
    request a ci script sends itself goes through here. `headers` is a mapping or
    (name, value) pairs; `where` names the request in errors (method and URL by
    default). A 3xx is never followed and its body never read; any other body is
    read within MAX_BODY bytes and `timeout` seconds of `clock` from the start of
    the request, ApiError when that fails on a 2xx, an empty body on another
    status. ValueError for a URL that is not https, before any connection;
    ApiError when no answer came back, RequestTimeoutError when none came within
    `timeout`. An error names the request and the failure's type, never a value
    the request carried (a header, a proxy setting)."""
    where = where or f'{method} {url}'
    end = clock() + timeout
    req = urllib.request.Request(url, data=body, headers=dict(headers), method=method)  # noqa: S310 - https only, checked next
    if req.type != 'https':
        raise ValueError(f'{where}: not an https URL')
    try:
        with _DIRECTOR.open(req, timeout=timeout) as resp:
            status = resp.status
            if 300 <= status < 400:
                return Response(status, _fields(resp.headers), b'')
            try:
                got = _body(resp, status, where, timeout, clock, end)
            except ApiError:
                if 200 <= status < 300:
                    raise
                got = b''
            return Response(status, _fields(resp.headers), got)
    except ApiError:
        raise
    except ValueError as err:
        # urllib and http.client put the value they refuse into the message: a
        # proxy URL with its credential, a header with its token.
        raise ApiError(None, f'{where}: not sent ({type(err).__name__})') from None
    except urllib.error.URLError as err:
        raise ApiError(
            None,
            f'{where}: no HTTP response ({type(err.reason).__name__})',
            transmitted=not isinstance(err.reason, NOT_SENT),
        ) from None
    except TimeoutError:
        raise RequestTimeoutError(
            None, f'{where}: no answer within {timeout}s', transmitted=True
        ) from None
    except (OSError, http.client.HTTPException) as err:
        raise ApiError(
            None, f'{where}: the answer was lost ({type(err).__name__})', transmitted=True
        ) from None


def _body(fp, status, where, timeout, clock, end) -> bytes:
    """The body of an answer with `status`, read in chunks; ApiError, the status
    kept, past MAX_BODY bytes or the `end` of `clock` that `timeout` set, cut
    short of its Content-Length, or when the read fails."""

    # read1 returns once it has bytes, so the clock is checked before and between
    # reads; each socket read inside one (a chunked body reads its framing too)
    # waits at most the socket's timeout.
    def spent() -> ApiError:
        return ApiError(
            status,
            f'{where}: HTTP {status}, a body past {MAX_BODY} bytes or {timeout}s',
            transmitted=True,
        )

    chunks, size = [], 0
    try:
        if clock() > end:
            raise spent()
        while True:
            chunk = fp.read1(min(1 << 16, MAX_BODY - size + 1))
            size += len(chunk)
            if size > MAX_BODY or clock() > end:
                raise spent()
            if not chunk:
                break
            chunks.append(chunk)
        # http.client's read1 ends at a closed connection with no error, the
        # bytes its Content-Length still owes left in `length`.
        if fp.length:
            raise http.client.IncompleteRead(b''.join(chunks), fp.length)
        return b''.join(chunks)
    except (OSError, http.client.HTTPException) as err:
        raise ApiError(
            status,
            f'{where}: HTTP {status}, its body was lost ({type(err).__name__})',
            transmitted=True,
        ) from None


class DirectClient(Client):
    """A Client that sends each request itself, through request(), to
    DIRECT_ORIGIN only, with the token gh would send, and reads a 3xx as the
    request's failed answer. A `gh` command line is gh's own, so call() refuses
    one."""

    refuses_redirects = True

    def __init__(self, *, token=None, timeout=DIRECT_TIMEOUT, clock=time.monotonic, **kw):
        super().__init__(timeout=timeout, **kw)
        self.token, self.clock = token, clock

    def request(self, method: str, path: str, body=None, headers=()) -> Response:
        if api_base() != DIRECT_ORIGIN:
            raise ApiError(
                None, f'{method} {path}: the direct client talks only to {DIRECT_ORIGIN}'
            )
        if '://' in path:
            url = _on_base(path, DIRECT_ORIGIN)
        else:
            rest = path.removeprefix('/')
            if '#' in rest or any(map(UNSAFE_SEGMENT.fullmatch, rest.partition('?')[0].split('/'))):
                raise ApiError(None, f'{method} {path}: not a path below the API root')
            url = DIRECT_ORIGIN + rest
        fields = {
            'Accept': 'application/vnd.github+json',
            'X-GitHub-Api-Version': API_VERSION,
            'User-Agent': USER_AGENT,
        }
        for header in headers:
            name, _, value = header.partition(':')
            fields[name.strip()] = value.strip()
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            fields['Content-Type'] = 'application/json'
        fields['Authorization'] = f'Bearer {self._token()}'
        return self._attempts(
            method,
            path,
            lambda timeout: request(
                method,
                url,
                headers=fields,
                body=data,
                timeout=timeout,
                clock=self.clock,
                where=f'{method} {path}',
            ),
        )

    def call(self, *_call) -> Response:
        raise TypeError('DirectClient sends requests, not gh command lines')

    def _token(self) -> str:
        """GH_TOKEN, else GITHUB_TOKEN, else what `gh auth token` holds for the
        API's host: the token gh itself would send."""
        token = self.token or os.environ.get('GH_TOKEN') or os.environ.get('GITHUB_TOKEN')
        if not token:
            proc = self.run(['auth', 'token', '--hostname', 'github.com'], None, DIRECT_TIMEOUT)
            out = proc.stdout if isinstance(proc.stdout, str) else (proc.stdout or b'').decode()
            token = out.strip() if proc.returncode == 0 else ''
        if not TOKEN_TEXT.fullmatch(token):
            raise ApiError(None, 'no usable GitHub token: set GH_TOKEN')
        self.token = token
        return token


def fail(err: Exception) -> None:
    """The CLI's one error line on stderr, behind `ghrest.py: `, so no value in it
    (a path, GitHub's message) can end the line or open a workflow command."""
    import workflow_commands as wc

    print(wc.inert(f'ghrest.py: {wc.escape_line(str(err))}'), file=sys.stderr)


def walk(argv: list[str], make=None) -> int:
    """`ghrest.py walk PATH [--key K | --runs] [--per-page N] [--cap N]
    [--limit N] [--deadline SECONDS] [--stop-before FIELD EPOCH]` prints each
    item of the listing at PATH as one JSON line, only once the walk ended, so
    a caller never reads a prefix as the listing. Pages are what page_batch
    accepts for `--key`; `--runs` reads Client.runs, so a run search at its
    ceiling fails. `--limit` and `--stop-before` end the walk before any later
    page is requested. Exit 2, error on stderr and nothing printed, on every
    failure and on a walk that ends past `--deadline`."""
    import argparse

    p = argparse.ArgumentParser(prog='ghrest.py walk')
    p.add_argument('path')
    p.add_argument('--key')
    p.add_argument('--runs', action='store_true')
    p.add_argument('--per-page', type=int, default=100)
    p.add_argument('--cap', type=int)
    p.add_argument('--limit', type=int)
    p.add_argument('--deadline', type=float)
    p.add_argument('--stop-before', nargs=2, metavar=('FIELD', 'EPOCH'))
    try:
        args = p.parse_args(argv)
    except SystemExit as err:
        return 2 if err.code else 0
    if args.runs and (
        args.key is not None or args.cap is not None or args.limit is not None or args.stop_before
    ):
        print('ghrest.py: --runs reads a whole run search, by its own cap', file=sys.stderr)
        return 2
    if args.limit is not None and args.limit < 1:
        fail(ValueError(f'a limit of {args.limit} reads nothing'))
        return 2
    floor = None
    if args.stop_before:
        try:
            floor = float(args.stop_before[1])
        except ValueError:
            fail(ValueError(f'{args.stop_before[1]!r} is not an epoch time'))
            return 2
    clock = Deadline(args.deadline) if args.deadline is not None else None
    client = (make or (lambda deadline: Client(deadline=deadline)))(clock)
    try:
        if args.runs:
            items = client.runs(args.path, None, args.per_page)
        else:
            items = _listing_items(client, args, floor)
        if clock is not None and clock.left() <= 0:
            raise DeadlineError(
                None, f'the {clock.total:g}s deadline passed before {args.path} was read whole'
            )
    except (ApiError, ValueError) as err:
        fail(err)
        return 2
    sys.stdout.write(''.join(json.dumps(item, separators=(',', ':')) + '\n' for item in items))
    return 0


def _listing_items(client, args, floor) -> list:
    items: list = []
    cap = 10 if args.cap is None else args.cap
    for url, resp in client.page_responses(args.path, args.per_page, cap):
        batch = page_batch(url, client.json_of('GET', url, resp), args.key)
        room = None if args.limit is None else args.limit - len(items)
        items.extend(batch[:room])
        if len(items) == args.limit:
            break
        if floor is not None and batch and _time_of(url, batch[-1], args.stop_before[0]) < floor:
            break
    return items


def _time_of(url: str, item, field: str) -> float:
    """The epoch seconds of `item[field]`, an ISO 8601 time with its offset."""
    value = item.get(field) if isinstance(item, dict) else None
    try:
        when = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        when = None
    if when is None or when.tzinfo is None:
        raise ApiError(None, f'GET {url}: the last item has no ISO 8601 {field} to stop at')
    return when.timestamp()


# gh api's flags that take a value, so the endpoint is the one argument none of them
# consumes, and those that make gh send a body, which makes its default method POST:
# https://cli.github.com/manual/gh_api
VALUE_FLAGS = frozenset(
    {'-X', '--method', '-H', '--header', '-f', '--raw-field', '-F', '--field', '--input'}
    | {'-q', '--jq', '-t', '--template', '--cache', '-p', '--preview', '--hostname'}
)
BODY_FLAGS = frozenset({'-f', '--raw-field', '-F', '--field', '--input'})


def api_request(argv: list[str]) -> tuple[str, str, bool]:
    """The (method, endpoint, whether the body is read from stdin) a `gh api`
    argument list sends, as gh decides them.
    ValueError for a flag this does not read: -i is added here, --silent would
    hide the status line Client reads, and --paginate reads a listing whose end
    only `walk` checks."""
    method, path, body, stdin, i = None, None, False, False, 0
    while i < len(argv):
        name, eq, value = argv[i].partition('=') if argv[i].startswith('--') else (argv[i], '', '')
        if name in VALUE_FLAGS:
            if not eq:
                i += 1
                if i == len(argv):
                    raise ValueError(f'{name} takes a value')
                value = argv[i]
            if name in {'-X', '--method'}:
                method = value.upper()
            body = body or name in BODY_FLAGS
            stdin = stdin or (name == '--input' and value == '-')
        elif name.startswith('-'):
            raise ValueError(f'{name} is not a flag `ghrest.py api` sends')
        elif path is None:
            path = name
        else:
            raise ValueError(f'two endpoints: {path} and {name}')
        i += 1
    if path is None:
        raise ValueError('no endpoint')
    return method or ('POST' if body else 'GET'), path, stdin


def api(argv: list[str], run=None, sleep=time.sleep, stdin=None) -> int:
    """`ghrest.py api <gh api arguments>`: one `gh api` call under Client's policy,
    the stance every shell caller shares. Prints what gh prints on a 2xx (its
    --jq or --template output) and nothing for a retried DELETE a 404 confirmed.
    Exit 0; 4 for a 404; 3 for a DELETE a rate limit deferred, its cooldown taken,
    so the caller reads again before resending; 2 otherwise, a 2xx gh could not
    read (--jq over a body that is not JSON) included. A failure's error goes to
    stderr, prefixed `ghrest.py: `."""
    try:
        resp = _api_call(argv, run or run_process, sleep, stdin)
    except (ApiError, ValueError) as err:
        fail(err)
        if isinstance(err, NotFoundError):
            return 4
        return 3 if isinstance(err, WriteDeferredError) else 2
    if resp.status != 404:
        sys.stdout.buffer.write(resp.body)
        sys.stdout.flush()
    return 0


def _api_call(argv, run, sleep, stdin) -> Response:
    """api()'s response; ApiError also for a 2xx gh failed on, since gh applies --jq
    only to a 2xx and its failure there printed nothing the caller asked for."""
    procs = []

    def recorded(args, stdin=None, timeout=None):
        procs.append(proc := run(args, stdin, timeout))
        return proc

    method, path, reads = api_request(argv)
    body = (stdin or sys.stdin.buffer).read() if reads else None
    resp = Client(run=recorded, sleep=sleep).call(method, path, ['api', '-i', *argv], body)
    if procs[-1].returncode != 0 and resp.status != 404:
        detail = ' '.join(_stderr(procs[-1]).split()) or f'exit {procs[-1].returncode}'
        raise ApiError(resp.status, f'{method} {path}: HTTP {resp.status}, unread ({detail})')
    return resp


def main(argv: list[str], make=None) -> int:
    """`ghrest.py walk ...` (see walk) or `ghrest.py api ...` (see api)."""
    if argv[:1] == ['api']:
        # retry.sh's knob: tests replace every wait's length, the schedule kept.
        fixed = os.environ.get('READBACK_SLEEP')
        return api(argv[1:], sleep=(lambda _s: time.sleep(float(fixed))) if fixed else time.sleep)
    if argv[:1] != ['walk']:
        print('usage: ghrest.py walk PATH [options] | ghrest.py api ARGS', file=sys.stderr)
        return 2
    return walk(argv[1:], make)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
