"""A test's `gh` stub written for plain `gh api`, served to ghrest.py's `gh api -i`.

install() puts the test's stub on PATH as `gh-plain` and an adapter as `gh`. The
adapter hands a `gh api -i ARGS` call to the stub as `gh api ARGS` and prints its
answer the way `gh api -i` does: a 2xx status line before the stub's output, or,
for a stub that failed naming `HTTP NNN`, that status and the stub's message as
the body. A failure naming no status prints no status line, as gh's own transport
failures do. A walk's page (an absolute URL on the API) goes to a stub that
`walks` as it is; any other stub is asked `gh api --paginate PATH`, PATH without
the page parameters, and its pages are answered as one, so the walk ends there.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import pathlib

ADAPTER = r"""#!/usr/bin/env python3
import json, os, re, subprocess, sys
from urllib.parse import parse_qsl, urlencode, urlsplit

WALKS = WALKS_FLAG
PLAIN = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'gh-plain')
API = 'https://api.github.com/'
args = sys.argv[1:]


def plain(argv):
    return subprocess.run([PLAIN, *argv], capture_output=True, check=False)


def answer(proc):
    if proc.returncode == 0:
        sys.stdout.buffer.write(b'HTTP/2.0 200 OK\r\n\r\n' + proc.stdout)
        sys.exit(0)
    err = proc.stderr.decode(errors='replace')
    m = re.search(r'HTTP (\d{3})', err)
    if not m:
        sys.stderr.write(err)
        sys.exit(proc.returncode)
    message = re.sub(r'^gh: |\s*\(HTTP \d{3}\)\s*$', '', err.strip())
    body = json.dumps({'message': message}).encode()
    sys.stdout.buffer.write(f'HTTP/2.0 {m[1]} Reason\r\n\r\n'.encode() + body)
    sys.stderr.write(err)
    sys.exit(1)


def pages(out):
    dec, text, i, docs = json.JSONDecoder(), out.decode(), 0, []
    while i < len(text):
        if text[i].isspace():
            i += 1
            continue
        doc, i = dec.raw_decode(text, i)
        docs.append(doc)
    if all(isinstance(d, list) for d in docs):
        return [x for d in docs for x in d]
    merged = dict(docs[0])
    for d in docs[1:]:
        for k, v in d.items():
            if isinstance(v, list):
                merged[k] = merged[k] + v
    return merged


if args[:2] != ['api', '-i']:
    os.execv(PLAIN, [PLAIN, *args])
rest = args[2:]
url = next((a for a in rest if a.startswith(API)), None)
if url is None:
    answer(plain(['api', *rest]))
if WALKS:
    os.execv(PLAIN, [PLAIN, *args])
parts = urlsplit(url)
query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ('page', 'per_page')]
path = parts.path.removeprefix('/') + (f'?{urlencode(query, safe="/:,")}' if query else '')
proc = plain(['api', '--paginate', path])
if proc.returncode == 0:
    proc = subprocess.CompletedProcess(proc.args, 0, json.dumps(pages(proc.stdout)).encode(), b'')
answer(proc)
"""


def install(bindir: pathlib.Path, plain: str, walks: bool = False) -> None:
    """`gh` in BINDIR, answering ghrest.py's calls from PLAIN, a plain-`gh api` stub
    that answers a walk's `gh api -i URL` itself when `walks`."""
    adapter = ADAPTER.replace('WALKS_FLAG', str(walks))
    for name, text in (('gh-plain', plain), ('gh', adapter)):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)


def main(argv: list[str]) -> int:
    """`gh_stub.py BINDIR [--walks]`: wraps the plain stub already at BINDIR/gh, for a
    shell probe."""
    import pathlib

    bindir = pathlib.Path(argv[0])
    install(bindir, (bindir / 'gh').read_text(), walks='--walks' in argv[1:])
    return 0


if __name__ == '__main__':
    import sys

    sys.exit(main(sys.argv[1:]))
