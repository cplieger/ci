#!/usr/bin/env python3
"""Pin the contract of the comment-ratio and private-pointer gates shipped as
actions/comment-audit.

The gate runs over this repository itself too, but a scanner defect that this
repository's own source does not exercise merges green and then fails every
consumer at once, one tag and one Renovate hop later. So this probe pins the
counters per language, the three constructs whose state machines a
line-at-a-time scanner gets wrong (a Go block comment, a Go raw string literal,
a shell heredoc), the exclusion decisions, and the verdicts end to end through a
real git checkout.

Run: python3 scripts/test-comment-audit.py     (exit 0 = pass)
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AUDIT = HERE.parent / 'actions' / 'comment-audit' / 'comment-audit.py'

FAILURES: list[str] = []


def check(name: str, *, ok: bool, detail: str = '') -> None:
    if ok:
        print(f'  PASS  {name}')
    else:
        print(f'  FAIL  {name}{": " + detail if detail else ""}')
        FAILURES.append(name)


def load_audit():
    """Import the action script, whose filename is not a Python identifier."""
    spec = importlib.util.spec_from_file_location('comment_audit', AUDIT)
    module = importlib.util.module_from_spec(spec)
    sys.modules['comment_audit'] = module
    spec.loader.exec_module(module)
    return module


CA = load_audit()


def counts(name: str, body: str) -> tuple[int, int]:
    """Return (comment lines, code lines) for a file named `name`."""
    path = Path(name)
    kind = CA.source_kind(path)
    if kind is None:
        raise AssertionError(f'{name} is not recognised as source')
    counted = CA.scan(path, body, kind)
    return counted.comments, counted.code


# ---------------------------------------------------------------------------
# Line counters, per language
# ---------------------------------------------------------------------------


def test_go_line_and_block_comments() -> None:
    got = counts(
        'a.go',
        'package main\n'
        '\n'
        '// a line comment\n'
        '/* one line block */\n'
        '/* opening\n'
        '   continued\n'
        '*/\n'
        'func main() {}\n'
        '/* trailing */ x := 1\n',
    )
    # 1 line + 1 one-line block + 3 block = 6 comments; package, func, x := 1.
    check('go line, block and trailing-code comments', ok=got == (6, 3), detail=str(got))


def test_go_generated_tail_is_neither() -> None:
    hand = ''.join(f'// hand line {n}\n' for n in range(6))
    tail = '// Per forge:\n' + ''.join(f'//   - forge {n}\n' for n in range(8)) + '// see AP1-9\n'
    body = (
        f'package a\n\n{hand}{tail}func F() {{\n'
        '\t// in the body, right under the signature\n'
        '}\n\n// after the tail\nvar x = 1\n'
    )
    path = Path('a.go')
    counted = CA.scan(path, body, CA.source_kind(path))
    got = (counted.comments, counted.code)
    # 6 hand lines + the body comment + the later comment; the 10-line tail is neither;
    # package, func, closing brace, var.
    check(
        'go generated comment tail is neither comment nor code', ok=got == (8, 4), detail=str(got)
    )
    found = [item.token for item in CA.pointers(counted)]
    check(
        'go generated comment tail is still read for pointers',
        ok=found == ['AP1-9'],
        detail=str(found),
    )


def test_tail_marker_only_opens_on_a_raw_go_line() -> None:
    cases = {
        'indented go marker': (
            'a.go',
            'package a\nfunc F() {\n\t// Per forge:\n\t// hand\n}\n',
            (2, 3),
        ),
        'go marker with more text': (
            'a.go',
            'package a\n// Per forge: none\n// hand\nvar x = 1\n',
            (2, 2),
        ),
        'go marker with a trailing space': (
            'a.go',
            'package a\n// Per forge: \n// hand\nvar x = 1\n',
            (2, 2),
        ),
        'typescript marker': (
            'a.ts',
            'const a = 1;\n// Per forge:\n// hand\nexport { a };\n',
            (2, 2),
        ),
    }
    for name, (file, body, want) in cases.items():
        got = counts(file, body)
        check(f'{name} counts as authored comment', ok=got == want, detail=str(got))


def test_go_blank_lines_count_as_neither() -> None:
    check(
        'go blank lines are not code and not comments',
        ok=counts('a.go', 'package main\n\n\n\nvar x = 1\n') == (0, 2),
    )


def test_go_raw_string_holding_comment_markers_is_code() -> None:
    got = counts(
        'a.go',
        'package main\nvar q = `\n// not a comment\n/* also not */\n`\n',
    )
    check(
        'go raw string literal body counts as code',
        ok=got == (0, 5),
        detail=f'{got} (a backtick state machine regression reads the body as comments)',
    )


def test_go_raw_string_holding_a_double_quote_closes() -> None:
    got = counts(
        'a.go',
        'package main\nvar r = `https://example.com"x`\n// a comment after it\nvar y = 1\n',
    )
    check(
        'a Go raw string holding a double quote closes on its line',
        ok=got == (1, 3),
        detail=f'{got} (a quote inside the raw string read as opening one turns the rest into code)',
    )


def test_ts_template_with_escaped_backtick_closes() -> None:
    got = counts('a.ts', 'const t = `a \\` b`;\n// c\n')
    check(
        'an escaped backtick in a template literal does not close it',
        ok=got == (1, 1),
        detail=str(got),
    )


def test_ts_regex_literal_is_code() -> None:
    body = (
        'const fence = /^(`{3,})$/u;\n'
        '// a comment after it\n'
        'const q = /["\']/g; // AP1-23\n'
        'const half = total / 2; // SE2-16\n'
        'const el = <a>x</a>; // CP12-3\n'
        'const ok = (s) => /`/.test(s); // G4-1\n'
    )
    got = (counts('a.tsx', body), pointer_lines('a.tsx', body))
    want = ((1, 5), [(3, 'AP1-23'), (4, 'SE2-16'), (5, 'CP12-3'), (6, 'G4-1')])
    check(
        'a regex literal opens no string, and a division or JSX closing tag no regex',
        ok=got == want,
        detail=str(got),
    )


def test_ts_division_is_not_a_regex() -> None:
    body = (
        'const n = i++ / 2; // AP1-23\n'
        'const m = i-- / 2; /* SE2-16 */\n'
        'const q = myreturn / 2; // CP12-3\n'
        'i++ / 2; // a note with a `\n'
        '// G4-1\n'
        'const x = total\n'
        "  / 2; // it's AP1-24\n"
        'expect(s).toMatch(\n'
        "  / it's$/u, // SE2-17\n"
        ');\n'
        'const t = `a\\`b`; // CP12-4\n'
    )
    got = pointer_lines('a.ts', body)
    want = [
        (1, 'AP1-23'),
        (2, 'SE2-16'),
        (3, 'CP12-3'),
        (5, 'G4-1'),
        (7, 'AP1-24'),
        (9, 'SE2-17'),
        (11, 'CP12-4'),
    ]
    check(
        'a slash after ++, --, an identifier ending in return or a code line ending in an '
        'operand divides, a line-start slash after ( opens a regex, and \\` escapes in a template',
        ok=got == want,
        detail=str(got),
    )


def test_go_url_in_code_is_not_a_comment() -> None:
    check(
        'a // inside a Go string is code',
        ok=counts('a.go', 'package main\nvar u = "https://example.com"\n') == (0, 2),
    )


def test_shell_comments_and_shebang() -> None:
    got = counts(
        'a.sh',
        '#!/usr/bin/env bash\n'
        '# a comment\n'
        'set -euo pipefail\n'
        'echo hi  # trailing, so the line is code\n',
    )
    check('shell shebang is code, leading # is a comment', ok=got == (1, 3), detail=str(got))


def test_shell_heredoc_body_is_code() -> None:
    got = counts(
        'a.sh',
        'cat <<EOF\n# inside a heredoc\nstill inside\nEOF\n# a real comment\n',
    )
    check(
        'shell heredoc body counts as code',
        ok=got == (1, 4),
        detail=f'{got} (a heredoc regression reads the body as comments)',
    )


def test_shell_quoted_heredoc_delimiter() -> None:
    got = counts('a.sh', "cat <<'PY'\n# inside\nPY\n")
    check('quoted heredoc delimiter is honoured', ok=got == (0, 3), detail=str(got))


def test_dockerfile_directives_are_code() -> None:
    got = counts(
        'Dockerfile',
        '# syntax=docker/dockerfile:1\n# a real comment\nFROM scratch\n',
    )
    check(
        'Dockerfile syntax directive is code, prose is a comment',
        ok=got == (1, 2),
        detail=str(got),
    )


def test_python_counters() -> None:
    counted = CA.scan_python(
        Path('a.py'),
        '#!/usr/bin/env python3\n'
        '"""A docstring, which is code."""\n'
        '# a comment\n'
        'x = 1  # trailing\n',
    )
    got = (counted.comments, counted.code)
    check(
        'python shebang is code, docstring is code, trailing # is not double counted',
        ok=got == (1, 3),
        detail=str(got),
    )


def test_python_unparsable_file_is_loud() -> None:
    try:
        CA.scan_python(Path('a.py'), 'def (:\n')
    except RuntimeError:
        check('an untokenizable python file raises rather than counting zero', ok=True)
        return
    check('an untokenizable python file raises rather than counting zero', ok=False)


def test_typescript_is_measured() -> None:
    check(
        'a .ts file is measured with slash comments',
        ok=counts('a.ts', '// c\nexport const x = 1;\n') == (1, 1),
    )


def test_unmeasured_suffixes() -> None:
    check(
        'markdown and yaml carry no comment budget',
        ok=CA.source_kind(Path('a.md')) is None and CA.source_kind(Path('a.yaml')) is None,
    )


# ---------------------------------------------------------------------------
# Exclusions
# ---------------------------------------------------------------------------


def test_tests_are_measured() -> None:
    for name in ('pkg/thing_test.go', 'src/a.test.ts', 'tests/helper.go'):
        check(
            f'test source is measured, not excluded ({name})',
            ok=CA.exclusion(Path(name), '') is None,
        )


def test_excluded_paths() -> None:
    cases = {
        'vendor/x/a.go': 'generated/vendor',
        'node_modules/x/a.js': 'generated/vendor',
        'a.gen.go': 'generated/vendor',
        'docs/example.go': 'docs/example',
        'vitest.config.ts': 'config/example',
        'eslint.config.base.mjs': 'config/example',
        'a.example.sh': 'config/example',
        'tests/image-smoke.sh': 'synced from cplieger/ci',
        'tests/shell/lib.sh': 'synced from cplieger/ci',
        'scripts/repin-sha.sh': 'synced from cplieger/ci',
        'scripts/collect-licenses.sh': 'synced from cplieger/ci',
    }
    for name, reason in cases.items():
        got = CA.exclusion(Path(name), '')
        check(f'{name} excluded as {reason}', ok=got == reason, detail=str(got))


def test_generated_header_needs_both_markers() -> None:
    header = '// Code generated by tool. DO NOT EDIT.\npackage x\n'
    check(
        'a code-generated + do-not-edit header excludes the file',
        ok=CA.exclusion(Path('a.go'), header) == 'generated/vendor',
    )
    check(
        'a generated marker alone does not exclude the file',
        ok=CA.exclusion(Path('a.go'), '// Code generated by hand\npackage x\n') is None,
    )


def test_synced_path_beats_the_test_directory_rule() -> None:
    # Three of the synced paths live under tests/, which the test-source
    # branch admits — so their check has to come first or they are measured.
    check(
        'a synced path under tests/ is still excluded',
        ok=CA.exclusion(Path('tests/shell/harness_test.sh'), '') == 'synced from cplieger/ci',
    )


# ---------------------------------------------------------------------------
# Private pointers
# ---------------------------------------------------------------------------

# Each names what a public reader cannot open, with the rule that must catch it.
POINTER_TRUE = {
    'AP1-23 keeps the bound': 'plan id',
    'the SE2-16 arm': 'plan id',
    'see CP12-3': 'plan id',
    'none usable (G4-23).': 'plan id',
    "A5-2's reproduction reversed": 'plan id',
    'reads every export (P-J14-3 point 2)': 'plan id',
    'The attempt-row spellings (CR-SE-10).': 'finding id',
    "CR-UX-1's recount": 'finding id',
    'refuses redirects (PLEX-LS-SEC-01)': 'finding id',
    'sends (DECISIONS 41, D-UA).': 'decision',
    'keeps it (D-UA) for this exception': 'letter id',
    'D-UA: the agent header': 'letter id',
    'D-UA 3 sets the cap': 'letter id',
    'TestNoStoreEverywhere is BRIEF-8 over every route': 'document id',
    'opened inside its repository (ADR-0104).': 'document id',
    'The queue bounds (NFR4).': 'requirement id',
    'must reserve no revision (AC1).': 'requirement id',
    "checkCut asserts AC19's bar": 'requirement id',
    "decision 28's change cost": 'decision',
    'referenceGate = 0.6, decision 28': 'decision',
    'audioGate, decision 27, on peak': 'decision',
    'the spellings (decision 16)': 'decision',
    'decision §4 keeps it': 'decision',
    'design 5.4 removes the source': 'design section',
    'Design 9.5 "Provisioning": a refusing Policy': 'design section',
    "pins design 7's refusal step": 'design section',
    'the boundary error (design 7).': 'design section',
    'design 5 names the error Failure': 'design section',
    'the tick (design section 6).': 'design section',
    'keys and rows (design sections 4 and 9).': 'design section',
    'DESIGN sections 1 and 2 hold the table': 'design section',
    "the case grammar of the design's section 7.2.": 'design section',
    'DESIGN §7.1: a lock write': 'design section',
    "one script per row of DESIGN section 3's table": 'design section',
    'the corpus (its REPORT section 1)': 'design section',
    'FA §4.5 "Bounded decode" holds the bound': 'document abbreviation',
    'the failed state (FA § 4.12)': 'document abbreviation',
    'the fit (reference-sync-research.md section 6)': 'private file',
    'recorded in FOLLOWUPS': 'private file',
    'as gate.json records': 'private file',
    'see PLAN.md': 'private file',
    'fixed in review round 3': 'review round',
    "refused, round 8's IgnoredFiles range": 'review round',
    'the review seat of the run': 'review round',
    'replays wf_21c4c7533f79f52d pf-build': 'run id',
    'written to _scratch/x/notes.md': 'scratch path',
}
# Each is public text one of the rules would reach for if drawn looser.
POINTER_FALSE = [
    'decodes UTF-8 and UTF-16LE',
    'the SHA-256 of the username, never SHA-1',
    'SHA3-256 instead of SHA-256',
    'an ISO-8601 time, ISO-8859-1 text',
    'RFC 9110 section 15 lists the codes',
    'RFC 9111 section 4.2.1 freshness',
    'Discovery 1.0 §3 requires the list',
    'RFC 9700 §4.1 bars the implicit grant',
    'WebAuthn L3 §5.1.8 sets the flags',
    'URL §4.4 parses the host',
    'an ISO 8601 §5 date',
    'FA 4.5 §1 is not a direct section pointer',
    'RFC §4.1 bars the implicit grant',
    'ISO §5 dates',
    'IEC §6 units',
    'IETF §2 process',
    'HTML §4.8 embeds the image',
    'CSS §3 cascades',
    'ECMA §7.1 conversions',
    'FIPS §4 curves',
    'NIST §5.1 key lengths',
    'PyJWT CVE-2026-102267; CWE-532',
    'x/crypto for GO-2026-5932',
    'HTTP/2 and HTTP-200 GraphQL failures',
    'https://github.com/owner/repo/issues/123',
    'access offers ML-DSA-44 and ML-KEM-768',
    'RFC 5737 TEST-NET-1, HMAC-SHA-1, AVD-DS-0002, DS-0026',
    'the X-UA-Compatible header',
    'the X-UI panel and an A-OK reply, then T-UI.',
    '"eng": "Decision 3012",',
    'for decision 5 too',
    'decisions 3 times over',
    'Design 3 is the product line',
    "want within the design's 2s",
    'ids are [a-zA-Z0-9]+',
    'a name like "JDK-21" or "Z3-9" is ordinary',
    'Show S01E01 E05-05 and S2 EP01-12',
    'Audio decoders: AAC, AC3, EAC3',
    'a Material Design 3 surface',
    'an orchestrator restarts the container',
    'a slot may round 1/64 px wider; round 240 KB',
    'Seat a repaired turn at its seq',
    'tests/perf/plan.json names the cells',
    'docs/design.md explains the cost model',
    'the plan is REPORT-ONLY BY DESIGN',
    'the P-256 key, AES-256-CTR, BSD-3-Clause, MPEG-2',
    'UTC-4 to UTC-3, a DPR-3 phone',
    'builds for X86-64 and arm64',
    'an MD5-128 sum, IPV4-1 and IPV6-2 addresses',
]


def pointer_rules_of(text: str) -> list[str]:
    counted = CA.FileCount('a.go', 1, 0, (CA.Note(1, text),))
    return [item.rule for item in CA.pointers(counted)]


def test_pointer_rules_catch_each_private_shape() -> None:
    for text, rule in POINTER_TRUE.items():
        got = pointer_rules_of(text)
        check(f'pointer {rule}: {text!r}', ok=rule in got, detail=str(got))


def test_pointer_rules_pass_public_text() -> None:
    for text in POINTER_FALSE:
        got = pointer_rules_of(text)
        check(f'no pointer in {text!r}', ok=not got, detail=str(got))


def test_pointer_notes_per_language() -> None:
    cases = {
        'a.go': 'package a\n// see AP1-23\nvar x = 1 // and SE2-16\nvar u = "https://x//AP1-24"\n',
        'a.ts': '/* AP1-23\n * SE2-16 */\nconst x = 1; // CP12-3\n',
        'a.py': '"""AP1-23 docstring."""\n# SE2-16\nx = "CP12-3"  # G4-1\n',
        'a.sh': '#!/bin/sh\n# AP1-23\necho "#SE2-16" # CP12-3\ncat <<EOF\n# G4-1\nEOF\n',
        'Dockerfile': '# syntax=docker/dockerfile:1\n# AP1-23\nRUN true # SE2-16\n',
        'a.yaml': '# AP1-23\nkey: "#SE2-16" # CP12-3\n',
    }
    want = {
        'a.go': [2, 3],
        'a.ts': [1, 2, 3],
        'a.py': [1, 2, 3],
        'a.sh': [2, 3],
        'Dockerfile': [2, 3],
        'a.yaml': [1, 2],
    }
    for name, body in cases.items():
        path = Path(name)
        counted = CA.scan(path, body, CA.pointer_kind(path))
        got = sorted({item.line for item in CA.pointers(counted)})
        check(
            f'{name}: comments, trailing comments and docstrings are read, strings and heredocs are not',
            ok=got == want[name],
            detail=str(got),
        )


def pointer_lines(name: str, body: str) -> list[tuple[int, str]]:
    path = Path(name)
    counted = CA.scan(path, body, CA.pointer_kind(path))
    return [(item.line, item.token) for item in CA.pointers(counted)]


def test_pointer_wrapped_across_comment_lines() -> None:
    cases = {
        'reads the rows from design section\n6 alone': [(1, 'design section 6')],
        "(the storage spec's design\n * sections 3 to 10).": [(1, 'design sections 3')],
        'the bound is\nAP1-23 now': [(2, 'AP1-23')],
        'holds FA\n§4.5 "One account per quota"': [(1, 'FA §4.5')],
        'as its REPORT\n§12.3 states': [(1, 'REPORT §12.3')],
        'kept by decision\n§4.10 still': [(1, 'decision §4.10')],
    }
    for text, want in cases.items():
        body = 'package a\n/* ' + text + ' */\n'
        got = [(line - 1, token) for line, token in pointer_lines('a.go', body)]
        check(f'a pointer wrapped across lines: {text!r}', ok=got == want, detail=str(got))
    body = 'package a\n// the "Decision\n// 3012" title\n// by design\n//\n// 5 retries\n'
    got = pointer_lines('a.go', body)
    check(
        'joined comment lines add no hit: a title, and a blank comment line ends the run',
        ok=not got,
        detail=str(got),
    )
    body = 'package a\n// see the design\nvar x = 1\n// 5 retries\n'
    got = pointer_lines('a.go', body)
    check('a code line ends the run', ok=not got, detail=str(got))
    cases = {
        'a.go': (
            'package a\n'
            'type T struct {\n'
            '\tMode    string // fixed by design\n'
            '\tRetries int    // 3 by default\n'
            '}\n'
            'var x = 1 // fixed by design\n'
            '// 3 retries follow\n'
            'var a = 1 // per decision\n'
            'var b = 2 // 5, the default\n'
            '/* fixed by\n'
            '   design */ f()\n'
            '// 3 retries follow\n'
            '/* by design */ g()\n'
            '// 4 retries follow\n'
            'func h() { f(/* fixed by design */ x, /* 3 tries */ y) }\n'
            'func k() { f(x) /* fixed by design */ // 3 tries\n'
            '/* by design */ // 3 tries\n'
            'x := f(/* fixed by design */ 1) /*\n'
            '3 tries */\n'
            '/* fixed by design */ /*\n'
            '3 tries */\n'
            '/* fixed by\n'
            '   design */ /* 3 tries */\n'
            'x := 1 /* see the design\n'
            '   section 4 */\n'
            '/* see design\n'
            '   section 4 */ f()\n'
        ),
        'a.ts': 'const t = `\nline\nend` /* see design\n   section 4 */\n',
        'a.py': 'X = 1  # fixed by design\nY = 3  # 3 tries\n',
        'a.sh': 'x=1 # fixed by design\ny=3 # 3 tries\n',
    }
    for name, body in cases.items():
        got = pointer_lines(name, body)
        check(
            f'{name}: a comment sharing its line with code or another comment joins no other',
            ok=not got,
            detail=str(got),
        )
    body = 'package a\nvar x = 1 // by design\nvar y = 2 // AP1-23\n'
    got = pointer_lines('a.go', body)
    check('a trailing comment is read alone', ok=got == [(3, 'AP1-23')], detail=str(got))


def test_comment_text_after_a_closing_token_is_read() -> None:
    cases = {
        'a.tsx': ('const a = (\n  <div>{/* AP1-23\n  SE2-16 */}</div>\n);\n', [2, 3]),
        'a.go': (
            'package a\n/* x\n*/ // AP1-23\n/* y */ x := 1 // SE2-16\nvar z = 1 /* w */ // CP12-3\n',
            [3, 4, 5],
        ),
        'a.ts': ('const t = `\nline\n` // AP1-23\nconst u = 1;\n', [3]),
    }
    for name, (body, want) in cases.items():
        got = sorted({line for line, _ in pointer_lines(name, body)})
        check(
            f'{name}: a mid-line block opener and a comment after */ or a closing backtick are read',
            ok=got == want,
            detail=str(got),
        )
    body = 'package a\nfunc f() { g(a /* n */, "PLAN.md") }\nvar s = `C:\\` // AP1-23\n'
    got = pointer_lines('a.go', body)
    check(
        'code after an inline /* */ is not comment text, and a Go raw string has no escapes',
        ok=got == [(3, 'AP1-23')],
        detail=str(got),
    )
    body = 'package a\nvar q = `\nC:\\`\n// AP1-23\nvar y = 1\n'
    got = (counts('a.go', body), pointer_lines('a.go', body))
    check(
        'a Go raw string whose closing line ends in a backslash closes',
        ok=got == ((1, 4), [(4, 'AP1-23')]),
        detail=str(got),
    )


def test_private_file_the_repository_carries() -> None:
    counted = CA.FileCount('a.go', 1, 0, (CA.Note(1, 'the REPORT.md format, then PLAN.md'),))
    got = [(item.rule, item.token) for item in CA.pointers(counted)]
    check(
        'a private file name is refused', ok=got == [('private file', 'REPORT.md')], detail=str(got)
    )
    got = [(item.rule, item.token) for item in CA.pointers(counted, frozenset({'REPORT.md'}))]
    check(
        'a file name the repository carries is skipped, and the next private one is reported',
        ok=got == [('private file', 'PLAN.md')],
        detail=str(got),
    )
    counted = CA.FileCount('a.go', 1, 0, (CA.Note(1, 'as gate.json records'),))
    check(
        'a gate.json fixture of the repository makes gate.json public',
        ok=not CA.pointers(counted, frozenset({'gate.json'})),
    )


def test_go_test_literal_naming_a_plan_id() -> None:
    body = 'package a\nvar rows = []string{"MS2-15", `AP1-3`, "switched to X9-2", "E05-05"}\n'
    test_hits = CA.pointers(CA.scan(Path('a_test.go'), body, 'slash'))
    check(
        'a Go test literal holding only a plan id is refused',
        ok=[(item.rule, item.token) for item in test_hits]
        == [('plan id literal', 'MS2-15'), ('plan id literal', 'AP1-3')],
        detail=str(test_hits),
    )
    check(
        'a production Go literal is not test data',
        ok=not CA.pointers(CA.scan(Path('a.go'), body, 'slash')),
    )


def test_pointer_kind_covers_yaml_without_a_ratio_budget() -> None:
    check(
        'YAML is read for pointers and still carries no ratio budget',
        ok=CA.pointer_kind(Path('a.yml')) == 'hash' and CA.source_kind(Path('a.yml')) is None,
    )


# ---------------------------------------------------------------------------
# Verdicts, end to end through a real checkout
# ---------------------------------------------------------------------------


def make_repo(root: Path, files: dict[str, str], *, origin: str) -> None:
    for name, body in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    env = {
        **os.environ,
        'GIT_CONFIG_GLOBAL': os.devnull,
        'GIT_CONFIG_SYSTEM': os.devnull,
    }
    subprocess.run(['git', 'init', '-q'], cwd=root, check=True, env=env)
    subprocess.run(
        ['git', 'remote', 'add', 'origin', f'https://github.com/{origin}.git'],
        cwd=root,
        check=True,
        env=env,
    )


def run_audit(
    root: Path,
    *,
    repository: str | None = None,
    check: str = 'ratio',
    private: str | None = None,
    extra_env: dict[str, str] | None = None,
):
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in {'GITHUB_REPOSITORY', 'REPOSITORY_PRIVATE', 'GITHUB_EVENT_NAME'}
    }
    if repository is not None:
        env['GITHUB_REPOSITORY'] = repository
    if private is not None:
        env['REPOSITORY_PRIVATE'] = private
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, str(AUDIT), '--check', check, '--github'],
        cwd=root,
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )


def test_lean_repo_passes(td: Path) -> None:
    body = 'package main\n' + ''.join(f'var x{i} = {i}\n' for i in range(50))
    make_repo(td, {'main.go': '// one comment\n' + body}, origin='cplieger/probe')
    got = run_audit(td)
    check(
        'a lean repo exits 0 and reports PASS',
        ok=got.returncode == 0 and 'Comment ratio: PASS' in got.stdout,
        detail=got.stdout.strip() + got.stderr.strip(),
    )


def test_comment_heavy_repo_fails(td: Path) -> None:
    body = 'package main\n' + ''.join(f'// c{i}\nvar x{i} = {i}\n' for i in range(50))
    make_repo(td, {'main.go': body}, origin='cplieger/probe')
    got = run_audit(td)
    check(
        'a repo over the ratio exits 1, reports FAIL and names the contributor',
        ok=(
            got.returncode == 1
            and 'Comment ratio: FAIL' in got.stdout
            and 'main.go' in got.stdout
            and '::error title=Excessive comments::' in got.stdout
        ),
        detail=got.stdout.strip(),
    )


def test_limit_boundary_is_inclusive(td: Path) -> None:
    # 11 comments over 20 code lines is 0.550, exactly the limit, and passes.
    body = 'package main\n' + ''.join(f'var x{i} = {i}\n' for i in range(19))
    make_repo(td, {'main.go': '// c\n' * 11 + body}, origin='cplieger/probe')
    got = run_audit(td)
    check(
        f'a ratio equal to the {CA.LIMIT:.2f} limit passes',
        ok=got.returncode == 0 and '= 0.550:1' in got.stdout,
        detail=got.stdout.strip(),
    )


def test_denylisted_repo_skips(td: Path) -> None:
    # Asserted as literals, not read from the module: iterating the module's own
    # value would make removing an entry invisible to this probe.
    check(
        'the denylist is exactly the repository name with no source file',
        ok={'.github'} == CA.EXCLUDED_NAMES,
        detail=str(sorted(CA.EXCLUDED_NAMES)),
    )
    expected = {'cplieger/.github', 'escarcelle/.github'}
    make_repo(td, {'README.md': 'no source here\n'}, origin='cplieger/ci')
    for repository in sorted(expected):
        got = run_audit(td, repository=repository)
        check(
            f'{repository} with no source file skips with exit 0',
            ok=got.returncode == 0 and 'Comment ratio: SKIP' in got.stdout,
            detail=got.stdout.strip(),
        )
    (td / 'main.go').write_text('// c\n' * 30 + 'package main\n')
    for repository in sorted(expected):
        got = run_audit(td, repository=repository)
        check(
            f'{repository} fails once it holds a source file, naming the entry to remove',
            ok=(
                got.returncode == 1
                and 'Comment ratio: FAIL' in got.stdout
                and 'holds 1 source file(s)' in got.stdout
                and 'remove the entry' in got.stdout
                and '::error title=Comment ratio::' in got.stdout
            ),
            detail=got.stdout.strip(),
        )
    for repository in (
        'cplieger/ci',
        'cplieger/some-app',
        'escarcelle/ci',
        'evil/.github',
        'cpliegerx/.github',
        '.github',
        'cplieger/.github/x',
    ):
        got = run_audit(td, repository=repository)
        check(
            f'{repository}, off the denylist, is measured',
            ok=got.returncode == 1 and 'Comment ratio: FAIL' in got.stdout,
            detail=got.stdout.strip(),
        )


def test_repository_comes_from_the_git_remote(td: Path) -> None:
    # The step passes no repository name, so the denylist depends on this.
    make_repo(td, {'README.md': 'no source here\n'}, origin='cplieger/.github')
    got = run_audit(td)
    check(
        'the repository name is read from origin when GITHUB_REPOSITORY is unset',
        ok=got.returncode == 0 and 'Comment ratio: SKIP' in got.stdout,
        detail=got.stdout.strip(),
    )


def test_repo_with_no_measurable_code_fails(td: Path) -> None:
    make_repo(td, {'README.md': 'no source here\n'}, origin='cplieger/probe')
    got = run_audit(td)
    check(
        'a repo with no measurable code fails rather than passing vacuously',
        ok=got.returncode == 1 and 'no executable code lines' in got.stdout,
        detail=got.stdout.strip(),
    )


def test_untracked_but_visible_file_is_measured(td: Path) -> None:
    # git ls-files --others --exclude-standard: new work is measured before it is
    # committed, and a gitignored file never is.
    make_repo(
        td,
        {
            '.gitignore': 'ignored.go\n',
            'ignored.go': '// c\n' * 40 + 'package main\n',
            'main.go': 'package main\n' + ''.join(f'var x{i} = {i}\n' for i in range(30)),
        },
        origin='cplieger/probe',
    )
    got = run_audit(td)
    check(
        'a gitignored file cannot move the ratio',
        ok=got.returncode == 0,
        detail=got.stdout.strip(),
    )
    check(
        'the uncommitted source file IS measured',
        ok='across 1 source files' in got.stdout,
        detail=got.stdout.strip(),
    )


def test_pointer_verdicts(td: Path) -> None:
    make_repo(
        td,
        {
            'main.go': 'package main\n// The bound is AP1-23 (design 5.4).\nfunc main() {}\n',
            'docs/example.go': 'package docs\n// DECISIONS 4\n',
            'vendor/x/a.go': 'package x\n// AP1-23\n',
            'tests/shell/lib.sh': '# AP1-23\n',
            'clean.go': 'package main\n// UTF-8, RFC 9110 section 15.\n',
        },
        origin='cplieger/probe',
    )
    got = run_audit(td, check='pointers', private='false')
    check(
        'a pointer fails the pointer check with a file and line annotation',
        ok=(
            got.returncode == 1
            and 'Private pointers: FAIL' in got.stdout
            and '::error file=main.go,line=2,title=Private pointer::plan id AP1-23' in got.stdout
            and '"docs/example.go":2: decision' in got.stdout
            and 'FAIL — 2 line(s)' in got.stdout
        ),
        detail=got.stdout.strip() + got.stderr.strip(),
    )
    check(
        'vendored and synced files are not read for pointers',
        ok='vendor/' not in got.stdout and 'tests/shell/lib.sh' not in got.stdout,
        detail=got.stdout.strip(),
    )
    got = run_audit(td, check='pointers', private='true')
    check(
        'a private repository skips the pointer check',
        ok=got.returncode == 0 and 'Private pointers: SKIP' in got.stdout,
        detail=got.stdout.strip(),
    )
    got = run_audit(td, check='pointers', repository='cplieger/.github', private='false')
    check(
        'the ratio denylist does not exempt a repository from the pointer check',
        ok=got.returncode == 1,
        detail=got.stdout.strip(),
    )


def write_fake_gh(bin_dir: Path, *, answer: str, code: int) -> Path:
    """A gh stub that logs its arguments and answers `gh api -i` with repository.private
    set to `answer` (JSON), or a 502 when `code` is not 0; returns the log path."""
    log = bin_dir / 'gh-args.log'
    gh = bin_dir / 'gh'
    status = '200 OK' if code == 0 else '502 Bad Gateway'
    body = f'{{"private": {answer}}}' if code == 0 else '{"message": "Bad Gateway"}'
    gh.write_text(
        f"#!/bin/sh\necho \"$*\" >> {log}\nprintf 'HTTP/2.0 {status}\\r\\n\\r\\n%s' '{body}'\nexit {code}\n"
    )
    gh.chmod(0o755)
    return log


def test_private_flag_falls_back_to_the_api(td: Path) -> None:
    make_repo(td, {'main.go': 'package main\n// AP1-23\nfunc main() {}\n'}, origin='cplieger/probe')
    git = shutil.which('git')
    assert git, 'git is required'
    for answer, code, want_rc, want, label in (
        ('true', 0, 0, 'Private pointers: SKIP', 'an API answer of true skips'),
        ('false', 0, 1, 'Private pointers: FAIL — 1 line', 'an API answer of false checks'),
        ('', 1, 2, 'so the repository is not treated as public', 'a failed API call fails'),
        ('null', 0, 2, 'so the repository is not treated as public', 'a non-boolean fails'),
    ):
        with tempfile.TemporaryDirectory() as bin_name:
            bin_dir = Path(bin_name)
            log = write_fake_gh(bin_dir, answer=answer, code=code)
            got = run_audit(
                td,
                check='pointers',
                private='',
                extra_env={
                    'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}',
                    'GITHUB_EVENT_NAME': 'schedule',
                },
            )
            asked = log.read_text().strip() if log.exists() else ''
        check(
            f'an empty payload flag asks gh api: {label}',
            ok=(
                got.returncode == want_rc
                and want in got.stdout
                and asked.splitlines()[0] == 'api -i repos/cplieger/probe'
                and (want_rc != 2 or 'the schedule event payload' in got.stdout)
            ),
            detail=f'rc={got.returncode} asked={asked!r} {got.stdout.strip()}',
        )
    with tempfile.TemporaryDirectory() as bin_name:
        bin_dir = Path(bin_name)
        (bin_dir / 'git').symlink_to(git)
        got = run_audit(
            td,
            check='pointers',
            extra_env={'PATH': str(bin_dir), 'GITHUB_EVENT_NAME': 'schedule'},
        )
    check(
        'an unset payload flag with no gh installed fails closed and names the event',
        ok=(
            got.returncode == 2
            and 'the schedule event payload' in got.stdout
            and 'gh did not run' in got.stdout
        ),
        detail=f'rc={got.returncode} {got.stdout.strip()}',
    )
    with tempfile.TemporaryDirectory() as bin_name:
        bin_dir = Path(bin_name)
        log = write_fake_gh(bin_dir, answer='true', code=0)
        got = run_audit(
            td,
            check='pointers',
            private='false',
            extra_env={'PATH': f'{bin_dir}{os.pathsep}{os.environ["PATH"]}'},
        )
        asked = log.exists()
    check(
        'a payload flag is trusted without asking the API',
        ok=got.returncode == 1 and not asked,
        detail=f'rc={got.returncode} asked={asked}',
    )


def test_private_file_name_against_the_visible_files(td: Path) -> None:
    comment = 'package main\n// The layout REPORT.md documents, as gate.json records.\n'
    carries, lacks = td / 'carries', td / 'lacks'
    make_repo(
        carries,
        {'main.go': comment, 'docs/REPORT.md': '# Report\n', 'testdata/gate.json': '{}\n'},
        origin='cplieger/probe',
    )
    make_repo(lacks, {'main.go': comment, 'report.md': '# lowercase\n'}, origin='cplieger/probe')
    got = run_audit(carries, check='pointers', private='false')
    check(
        'a repository that carries REPORT.md and gate.json passes',
        ok=got.returncode == 0 and 'Private pointers: PASS' in got.stdout,
        detail=got.stdout.strip() + got.stderr.strip(),
    )
    got = run_audit(lacks, check='pointers', private='false')
    check(
        'a repository that carries no REPORT.md fails on it',
        ok=got.returncode == 1 and '"main.go":2: private file \'REPORT.md\'' in got.stdout,
        detail=got.stdout.strip() + got.stderr.strip(),
    )


def test_clean_repo_passes_the_pointer_check(td: Path) -> None:
    make_repo(td, {'main.go': 'package main\n// UTF-8 per RFC 3629.\n'}, origin='cplieger/probe')
    got = run_audit(td, check='pointers', private='false')
    check(
        'a repository with no pointer passes',
        ok=got.returncode == 0 and 'Private pointers: PASS' in got.stdout,
        detail=got.stdout.strip(),
    )


def main() -> int:
    if not AUDIT.is_file():
        print(f'error: {AUDIT} not found', file=sys.stderr)
        return 2

    unit_tests = [
        test_go_line_and_block_comments,
        test_go_generated_tail_is_neither,
        test_tail_marker_only_opens_on_a_raw_go_line,
        test_go_blank_lines_count_as_neither,
        test_go_raw_string_holding_comment_markers_is_code,
        test_go_raw_string_holding_a_double_quote_closes,
        test_ts_template_with_escaped_backtick_closes,
        test_ts_regex_literal_is_code,
        test_ts_division_is_not_a_regex,
        test_go_url_in_code_is_not_a_comment,
        test_shell_comments_and_shebang,
        test_shell_heredoc_body_is_code,
        test_shell_quoted_heredoc_delimiter,
        test_dockerfile_directives_are_code,
        test_python_counters,
        test_python_unparsable_file_is_loud,
        test_typescript_is_measured,
        test_unmeasured_suffixes,
        test_tests_are_measured,
        test_excluded_paths,
        test_generated_header_needs_both_markers,
        test_synced_path_beats_the_test_directory_rule,
        test_pointer_rules_catch_each_private_shape,
        test_pointer_rules_pass_public_text,
        test_pointer_notes_per_language,
        test_pointer_wrapped_across_comment_lines,
        test_comment_text_after_a_closing_token_is_read,
        test_private_file_the_repository_carries,
        test_go_test_literal_naming_a_plan_id,
        test_pointer_kind_covers_yaml_without_a_ratio_budget,
    ]
    repo_tests = [
        test_lean_repo_passes,
        test_comment_heavy_repo_fails,
        test_limit_boundary_is_inclusive,
        test_denylisted_repo_skips,
        test_repository_comes_from_the_git_remote,
        test_repo_with_no_measurable_code_fails,
        test_untracked_but_visible_file_is_measured,
        test_pointer_verdicts,
        test_private_flag_falls_back_to_the_api,
        test_private_file_name_against_the_visible_files,
        test_clean_repo_passes_the_pointer_check,
    ]
    for t in unit_tests:
        print(f'{t.__name__}:')
        t()
    for t in repo_tests:
        print(f'{t.__name__}:')
        with tempfile.TemporaryDirectory() as td:
            t(Path(td))
    print()
    if FAILURES:
        print(f'FAILED ({len(FAILURES)}): ' + ', '.join(FAILURES))
        return 1
    print('all comment-audit checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
