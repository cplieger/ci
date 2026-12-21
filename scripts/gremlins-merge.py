#!/usr/bin/env python3
"""Merge one gremlins result per Go module into a single per-attempt result.

Why this exists
---------------
`gremlins unleash .` measures exactly ONE Go module: it gathers coverage with
`go test -cover ./...` at the module root and then strips the module path off
every coverage-profile line to key blocks by repo-relative filename
(`internal/coverage/coverage.go:removeModuleFromPath`). A NESTED module's
packages carry a different module path, and a root `go test ./...` cannot run
their tests at all. When the root tests do not compile those files either, their
mutants come back `NOT COVERED` no matter how good that module's own suite is;
when an in-tree `replace` the root tests import compiles them and the run is in
integration mode (`--coverpkg ./...`), the root suite gives them a real verdict
instead. Measured on cplieger/envx: its `yamlenv` subdirectory (own `go.mod`,
own suite at 98.6% coverage) contributed 43 analysed / 43 uncovered / 0 killed /
0 lived, which dragged the repo's published mutant coverage to 41.4%, a number
that described a module boundary, not a test suite.

So the weekly runner unleashes gremlins once per module. That yields several
JSON results per attempt, while everything downstream — `gremlins-aggregate.py`,
the README badge, the tracker issue — is built on ONE result per attempt. This
script closes that gap: it folds the per-module results into a single document
in gremlins' own output schema, so the repo keeps exactly one published number
and that number covers every module instead of one of several.

What it does
------------
1. Reads exactly the mutation passes each module's manifest records, which
   scripts/gremlins-run.sh wrote beside the reports as it produced them: one
   pass per module, whose mutants gremlins bounds by their own package's test
   time. A manifest naming another module than the one the caller gave it, a
   report name that is not the basename the runner writes, and a named report
   that is gone, empty, oversized or not a regular file all exit 1, and a report
   in the directory that no manifest names is ignored.
2. Folds a module's passes into one result. A pass only executes mutants its
   `--coverage-profile` covers, so each mutant's verdict comes from the one pass
   that executed it, and two passes claiming the same mutant means their profiles
   overlapped, which exits 1.
3. Verifies each input against itself: recomputes gremlins' own counters and
   percentages from that file's `files[]` entries and compares them with the
   file's top-level fields. A mismatch means gremlins changed how it counts, and
   this script would then publish a number nobody has checked, so it exits 1 and
   the attempt goes red instead.
4. Drops, from each module's result, mutations that live inside a DEEPER module's
   directory. gremlins-scope.py excludes those directories from every outer
   module's run, so a healthy run has none. One that still appears is dropped
   when every mutation is NOT COVERED or SKIPPED (never executed, so no verdict;
   its module's own run counts it); anything else means the exclusion failed and
   the outer suite ran nested code, so it exits 1.
5. Prefixes each non-root module's filenames with its directory, so positions in
   the tracker issue stay repo-relative and unambiguous.
6. Recomputes the merged counters, `test_efficacy`, `mutations_coverage` and
   `mutator_statistics` with gremlins' own formulas (see `internal/report`):

       mutants_total      = every mutant listed, whatever its status
                                         (go-gremlins/gremlins#490)
       test_efficacy      = killed / (killed + lived)          [0 if killed == 0]
       mutations_coverage = (killed + lived) / (killed + lived + not_covered)
                                                    [0 if killed + lived == 0]

   Summing the counters and re-deriving the percentages is the whole point: a
   plain mean of per-module percentages would weight a 3-mutant module the same
   as a 300-mutant one.

Usage
-----
    gremlins-merge.py --out merged.json \
        --module .=results/0/manifest.json \
        --module yamlenv=results/1/manifest.json

Stdout stays clean; per-module diagnostics go to stderr.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import mutation_cost
import workflow_commands

# gremlins' mutator.Type.String() values are NOT the JSON keys of
# mutator_statistics for every type: INVERT_BWASSIGN -> invert_bitwise_assignments
# and INVERT_LOOPCTRL -> invert_loop_ctrl. The rest are the lowercased string.
# Pinned against gremlins v0.6.0 internal/report/testdata/normal_output.json,
# which exercises all eleven.
TYPE_TO_STAT_KEY = {
    'ARITHMETIC_BASE': 'arithmetic_base',
    'CONDITIONALS_NEGATION': 'conditionals_negation',
    'CONDITIONALS_BOUNDARY': 'conditionals_boundary',
    'INCREMENT_DECREMENT': 'increment_decrement',
    'INVERT_ASSIGNMENTS': 'invert_assignments',
    'INVERT_BITWISE': 'invert_bitwise',
    'INVERT_BWASSIGN': 'invert_bitwise_assignments',
    'INVERT_LOGICAL': 'invert_logical',
    'INVERT_LOOPCTRL': 'invert_loop_ctrl',
    'INVERT_NEGATIVES': 'invert_negatives',
    'REMOVE_SELF_ASSIGNMENTS': 'remove_self_assignments',
}

# Statuses a mutant inside a nested module may legitimately carry in an OUTER
# module's run that missed the scope exclusion. An uncovered mutant is never
# executed, so it cannot come back killed, lived, timed out or not viable.
# ERRORED stays out: gremlins gives it to a mutant it tried to judge and could not,
# so one in a nested module is a lost verdict to name, not a copy to drop.
DROPPABLE_STATUSES = {'NOT_COVERED', 'SKIPPED'}

# How much a pass's verdict on one mutant is worth when its passes are folded.
# A pass executes only the mutants its --coverage-profile covers, so every other
# mutant of the module comes back NOT COVERED from it; a mutant no pass executed
# keeps the strongest status any pass gave it, SKIPPED over NOT COVERED, which is
# the order a single run reports (internal/engine/engine.go mutationStatus).
# An ERRORED status is in neither rank and falls to EXECUTED_RANK: that pass did
# reach the mutant, so two passes that both reach one still read as overlapping.
PASS_RANK = {'NOT_COVERED': 0, 'SKIPPED': 1}
EXECUTED_RANK = 2

# Percentage comparison tolerance for the per-input self-check. gremlins writes
# full float64 precision; we recompute the same expression, so any real
# divergence is far larger than this.
PCT_TOLERANCE = 0.01

MODES = {'integration', 'per-package'}

# How long a mutant was given, as scripts/gremlins-run.sh's write_manifest
# composes it: the measure a budget derives from (`pkgmin<N>`, a package's own
# test time under an N s floor; `suite`; or a `min<N>` floor a stored record
# still names) and the coefficient over it.
# `suite-product` is the policy of the runs made before the manifest carried the
# word, which is what an absent value reads as.
POLICY_RE = re.compile(r'^(suite-product|(suite|pkgmin[0-9]+|min[0-9]+)-coef[0-9]+(\.[0-9]+)?)$')
ABSENT_POLICY = 'suite-product'

# What became of one mutation pass, as scripts/gremlins-run.sh records it: its
# report is on disk, it exited 0 without one, or it has not run. Only `report` is
# a measurement, so neither of the other two may publish a zero.
OUTCOMES = ('report', 'unknown', 'pending')

# The times file scripts/gremlins-run.sh writes beside the manifest, whose
# `#passes` header row is the pass count the run undertook at launch.
TIMES_NAME = 'gremlins-out.json.times'

# The document scripts/gremlins-run.sh's coverage run analyses the module into
# before the pass runs, whose digest the supervisor channel seals.
INVENTORY_NAME = 'gremlins-inventory.json'

# A mutant gremlins applied and ran a test process against. The other statuses
# are reported without one (internal/engine/executor.go:459-472 at v0.10.0).
# ERRORED stays out: that mutant reached no verdict, so counting it as executed
# would let a pass claim more verdicts than the ledger counted test processes
# for, and let gremlins-shard.COMPLETED price a mutant that produced no measure.
EXECUTED_STATUSES = frozenset({'KILLED', 'LIVED', 'TIMED_OUT', 'RUN_TIMED_OUT', 'NOT_VIABLE'})

# Identities a refusal names before counting the rest: enough to find the file.
NAMED_IDENTITIES = 3


def report_name(n: int) -> str:
    """The one basename scripts/gremlins-run.sh gives pass N's report."""
    return f'gremlins-out-pass-{n}.json'


def launch_passes(dir_: str, path: Path) -> int:
    """The `#passes` count among the header rows of the times file at PATH.

    The rows before the first `#start` are written before any child of the pass
    prints, so only they are read: a later line is the measured suite's output.
    Each claimed pass also owns a `#start` row, which a header shortened to claim
    fewer passes than the run undertook does not have.
    """
    try:
        raw = mutation_cost.read_regular(path)
    except OSError as exc:
        raise SystemExit(
            f'[{dir_}] {path} cannot be read, so the pass count the run undertook is unknown: {exc}'
        ) from exc
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {path} is past the largest times file read: {exc}') from exc
    counts = []
    starts = 0
    header = True
    for row in raw.decode(errors='replace').splitlines():
        key, _, value = row.partition('\t')
        if key == '#start':
            header = False
            starts += 1
        elif header and key == '#passes':
            counts.append(value)
    if len(counts) != 1 or not re.fullmatch(r'[1-9][0-9]{0,3}', counts[0]):
        raise SystemExit(
            f'[{dir_}] {path} records no single launch pass count, got {counts!r:.200}'
        )
    if starts != int(counts[0]):
        raise SystemExit(
            f'[{dir_}] {path} opens {starts} passes, not the {counts[0]} it says the run '
            "undertook, so its header is not this run's"
        )
    return int(counts[0])


# The supervisor ledger the runner writes to fd 2 and the container captures
# outside every mount: the pass count, each pass's outcome and report digest, the
# coverage state and mode, the pool, launch and budget a cost record is priced
# from, the inventory's digest, and one row per test process launched. The
# measured phases write elsewhere, so everything else is held to these rows.
LEDGER_LAUNCH = re.compile(r'^#passes\t([1-9][0-9]{0,3})$')
LEDGER_PASS = re.compile(r'^#pass\t([1-9][0-9]{0,3})\t([a-z]+)(?:\t([0-9a-f]{64}))?$')
LEDGER_COVER = re.compile(r'^#cover\t([a-z]+)\t([a-z]+)$')
LEDGER_FIELD = re.compile(r'^#(workers|launch|policy|inventory)\t([^\t]+)$')
LEDGER_TEST = '#test\t'
LEDGER_FIELDS = ('cover', 'workers', 'launch', 'policy', 'inventory')
DIGEST = re.compile(r'^[0-9a-f]{64}$')


def read_ledger(dir_: str, path: Path) -> dict:
    """What the supervisor ledger records of one module's run.

    Every pass ordinal of 1..N owns exactly one terminal row, and each field a
    publisher reads owns one row too. A second row for either is refused whether
    it agrees with the first or not, because two records leave which one the run
    wrote unknown, and a row that is missing is refused as well: fail-closed
    holds only while the one record outside the container is read as one.
    """
    try:
        raw = mutation_cost.read_regular(path)
    except OSError as exc:
        raise SystemExit(
            f'[{dir_}] {path} cannot be read, so nothing outside the run records what it '
            f'undertook: {exc}'
        ) from exc
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {path} is past the largest ledger read: {exc}') from exc
    counts: list[int] = []
    rows: dict[int, list[tuple[str, str | None]]] = {}
    fields: dict[str, list[str]] = {}
    tests = 0
    for row in raw.decode(errors='replace').splitlines():
        if row.startswith(LEDGER_TEST):
            tests += 1
            continue
        if launch := LEDGER_LAUNCH.match(row):
            counts.append(int(launch.group(1)))
            continue
        if cover := LEDGER_COVER.match(row):
            fields.setdefault('cover', []).append('\t'.join(cover.groups()))
            continue
        if field := LEDGER_FIELD.match(row):
            fields.setdefault(field.group(1), []).append(field.group(2))
            continue
        passed = LEDGER_PASS.match(row)
        if not passed:
            continue
        if passed.group(2) not in OUTCOMES:
            raise SystemExit(
                f'[{dir_}] {path} records outcome {passed.group(2)!r:.200} for pass '
                f'{passed.group(1)}, none of {OUTCOMES}'
            )
        rows.setdefault(int(passed.group(1)), []).append((passed.group(2), passed.group(3)))
    if len(counts) != 1:
        raise SystemExit(
            f'[{dir_}] {path} records no single launch pass count, got {counts!r:.200}'
        )
    for name in LEDGER_FIELDS:
        got = fields.get(name) or []
        if len(got) != 1:
            raise SystemExit(
                f'[{dir_}] {path} records {len(got)} #{name} row(s), not the one its run writes '
                'outside the container'
            )
    if not DIGEST.match(fields['inventory'][0]):
        raise SystemExit(
            f'[{dir_}] {path} seals the mutant inventory with '
            f'{fields["inventory"][0]!r:.200}, which is no digest of it'
        )
    beyond = sorted(n for n in rows if n > counts[0])
    if beyond:
        raise SystemExit(
            f'[{dir_}] {path} records passes {beyond} past the {counts[0]} the run undertook'
        )
    twice = sorted(n for n, got in rows.items() if len(got) > 1)
    if twice:
        raise SystemExit(
            f'[{dir_}] {path} records outcomes {[o for o, _ in rows[twice[0]]]!r:.200} for pass '
            f'{twice[0]}, not the one terminal outcome a pass reaches'
        )
    missing = sorted(n for n in range(1, counts[0] + 1) if n not in rows)
    if missing:
        raise SystemExit(
            f'[{dir_}] {path} records no terminal outcome for pass {missing[0]} of the '
            f'{counts[0]} the run undertook, so what became of it is unrecorded'
        )
    return {
        'passes': counts[0],
        'outcomes': {n: got[0][0] for n, got in rows.items()},
        'digests': {n: got[0][1] for n, got in rows.items()},
        'cover': fields['cover'][0].split('\t'),
        'workers': fields['workers'][0],
        'launch': fields['launch'][0],
        'policy': fields['policy'][0],
        'inventory': fields['inventory'][0],
        'tests': tests,
    }


def identities(data: dict) -> frozenset[tuple]:
    """Every mutant identity a gremlins document reports: its file, position and type."""
    return frozenset(
        (fe.get('file_name') or '', *mutant_key(m))
        for fe in data.get('files') or []
        for m in fe.get('mutations') or []
    )


def named(keys: set[tuple]) -> str:
    """A refusal's naming of mutant identities KEYS, the first few and how many more."""
    first = sorted(f'{k[0]}:{k[1]}:{k[2]} {k[3]}' for k in keys)[:NAMED_IDENTITIES]
    rest = len(keys) - len(first)
    return ', '.join(first) + (f' and {rest} more' if rest else '')


def read_inventory(dir_: str, path: Path, digest: str) -> frozenset[tuple]:
    """The mutant identities the run registered before its first test, sealed by DIGEST.

    scripts/gremlins-run.sh analyses the module once with --dry-run before any
    pass and records that document's digest on the supervisor channel, so the
    inventory a report is reconciled against is one no measured phase could
    shorten afterwards.
    """
    try:
        raw = mutation_cost.read_regular(path)
    except OSError as exc:
        raise SystemExit(
            f'[{dir_}] {path} is not the mutant inventory this run registered: {exc}'
        ) from exc
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {path} is past the largest inventory read: {exc}') from exc
    if hashlib.sha256(raw).hexdigest() != digest:
        raise SystemExit(
            f'[{dir_}] {path} does not hash to the {digest[:12]} its run sealed, so its bytes '
            'changed after the inventory was registered'
        )
    try:
        data = json.loads(raw.decode())
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {path} is not valid JSON: {exc}') from exc
    if not isinstance(data, dict) or not (got := identities(data)):
        raise SystemExit(
            f'[{dir_}] {path} registers no mutant identity, so nothing says what this run '
            'undertook to judge'
        )
    return got


def norm_status(status: str | None) -> str:
    """gremlins prints statuses with spaces ("NOT COVERED"); normalise to _."""
    return (status or '').upper().replace(' ', '_')


def counts_from_files(files: list[dict]) -> dict:
    """Tally gremlins' counters from per-mutation statuses.

    Mirrors internal/report.newReport: `mutants_total` counts every mutant
    listed (go-gremlins/gremlins#490). FLAKY, which only --confirm-kills gives,
    is an unknown status here.
    """
    c = {
        'killed': 0,
        'lived': 0,
        'not_covered': 0,
        'not_viable': 0,
        'timed_out': 0,
        'run_timed_out': 0,
        'skipped': 0,
        'runnable': 0,
        'errored': 0,
    }
    stats: dict[str, int] = {}
    for fe in files:
        for m in fe.get('mutations') or []:
            status = norm_status(m.get('status'))
            key = {
                'KILLED': 'killed',
                'LIVED': 'lived',
                'NOT_COVERED': 'not_covered',
                'NOT_VIABLE': 'not_viable',
                'TIMED_OUT': 'timed_out',
                'RUN_TIMED_OUT': 'run_timed_out',
                'SKIPPED': 'skipped',
                'RUNNABLE': 'runnable',
                'ERRORED': 'errored',
            }.get(status)
            if key is None:
                raise SystemExit(
                    f'unknown gremlins mutant status {status!r} in {fe.get("file_name")!r}'
                )
            c[key] += 1
            stat_key = TYPE_TO_STAT_KEY.get((m.get('type') or '').upper())
            if stat_key:
                stats[stat_key] = stats.get(stat_key, 0) + 1
    c['total'] = sum(c.values())
    return {'counts': c, 'stats': stats}


def efficacy(c: dict) -> float:
    """gremlins: killed / (killed + lived), and 0 when nothing was killed."""
    if c['killed'] <= 0:
        return 0.0
    return c['killed'] / (c['killed'] + c['lived']) * 100


def mutant_coverage(c: dict) -> float:
    """gremlins: (killed + lived) / (killed + lived + not_covered)."""
    runnable = c['killed'] + c['lived']
    if runnable <= 0:
        return 0.0
    return runnable / (runnable + c['not_covered']) * 100


def self_check(dir_: str, data: dict, tallied: dict) -> list[str]:
    """Compare a recomputation of an input against its own top-level fields."""
    c = tallied['counts']
    problems = []
    for field, got in (
        ('mutants_killed', c['killed']),
        ('mutants_lived', c['lived']),
        ('mutants_not_covered', c['not_covered']),
        ('mutants_not_viable', c['not_viable']),
        ('mutants_total', c['total']),
    ):
        want = int(data.get(field) or 0)
        if want != got:
            problems.append(f'{field}: file says {want}, files[] tally says {got}')
    for field, got in (
        ('test_efficacy', efficacy(c)),
        ('mutations_coverage', mutant_coverage(c)),
    ):
        want = float(data.get(field) or 0.0)
        if abs(want - got) > PCT_TOLERANCE:
            problems.append(f'{field}: file says {want:.4f}, recomputed {got:.4f}')
    if data.get('mutator_statistics') is not None:
        want_stats = {k: v for k, v in (data['mutator_statistics'] or {}).items() if v}
        if want_stats != tallied['stats']:
            problems.append(
                f'mutator_statistics: file says {want_stats}, recomputed {tallied["stats"]}'
            )
    return [f'[{dir_}] {p}' for p in problems]


@dataclass(frozen=True)
class Module:
    """One module's inputs: what its manifest recorded, and what the host captured outside it."""

    dir: str
    mode: str
    policy: str
    passes: list[tuple[str, Path, str, str | None]]
    led: dict
    inventory: frozenset[tuple]


def read_manifest(expected: str, path: Path, ledger: Path) -> Module:
    """One module's manifest, reconciled against the ledger the host captured outside it.

    EXPECTED is the module directory the caller gave the run that wrote PATH, and
    it is the one every result is filed under. scripts/gremlins-run.sh writes the
    document inside the measured container, beside the reports: `{"module": DIR,
    "mode": MODE, "timeout_policy": POLICY, "passes": [{"id": ID, "report": NAME,
    "outcome": OUTCOME}]}`. A manifest naming another module, a pass naming any
    report but its own ordinal's, and a pass list that is not exactly `pass 1` ..
    `pass N` for the N the supervisor LEDGER recorded at launch are all refused
    before any report is opened: a missing or renumbered entry is a pass whose
    outcome nothing recorded, never a module with less work. The outcome merged is
    the ledger's one terminal row for that ordinal, and a manifest that gives a
    pass another one, or a budget the ledger did not record, is refused: the
    container can write its own manifest and times file, and neither names what
    the run undertook.
    """
    try:
        data = mutation_cost.load_json(path)
    except OSError as exc:
        raise SystemExit(
            f'{path} cannot be read, so no pass of its module is on record: {exc}'
        ) from exc
    except ValueError as exc:
        raise SystemExit(f'{path} is not valid JSON: {exc}') from exc
    named = data.get('module') if isinstance(data, dict) else None
    if not isinstance(named, str):
        raise SystemExit(f'{path} names no module directory of its own')
    dir_ = named.rstrip('/') or '.'
    if dir_ != expected:
        raise SystemExit(
            f'[{expected}] {path} names module {dir_!r:.200}, not the module this run gave it'
        )
    mode = data.get('mode') or 'per-package'
    if mode not in MODES:
        raise SystemExit(f'{path} names unknown mode {mode!r}')
    policy = data.get('timeout_policy') or ABSENT_POLICY
    if not POLICY_RE.match(policy):
        raise SystemExit(f'{path} names unknown timeout policy {policy!r}')
    if not isinstance(data.get('passes'), list) or not data['passes']:
        raise SystemExit(f'[{dir_}] {path} lists no mutation pass of its own')
    want = launch_passes(dir_, path.parent / TIMES_NAME)
    led = read_ledger(dir_, ledger)
    recorded, transitions = led['passes'], led['outcomes']
    if policy != led['policy']:
        raise SystemExit(
            f'[{dir_}] {path} records the budget {policy!r:.200}, not the '
            f'{led["policy"]!r:.200} the supervisor ledger recorded for the run'
        )
    if recorded != want:
        raise SystemExit(
            f'[{dir_}] {path.parent / TIMES_NAME} says the run undertook {want} passes, not the '
            f'{recorded} the supervisor ledger recorded'
        )
    if len(data['passes']) != want:
        raise SystemExit(
            f'[{dir_}] {path} lists {len(data["passes"])} passes, not the {want} the run '
            'undertook at launch'
        )
    passes = []
    for n, entry in enumerate(data['passes'], start=1):
        if not isinstance(entry, dict):
            raise SystemExit(f'[{dir_}] {path} pass {n} is not a pass record')
        report = entry.get('report')
        if report != report_name(n):
            raise SystemExit(
                f'[{dir_}] {path} pass {n} names {report!r:.200}, not its own {report_name(n)}'
            )
        label = entry.get('id')
        if label != f'pass {n}':
            raise SystemExit(
                f'[{dir_}] {path} pass {n} is recorded as {label!r:.200}, so its pass list is not '
                f'the `pass 1` .. `pass {want}` the run undertook to produce'
            )
        outcome = entry.get('outcome')
        if outcome not in OUTCOMES:
            raise SystemExit(
                f'[{dir_}] {path} {label} records outcome {outcome!r:.200}, none of {OUTCOMES}'
            )
        said = transitions[n]
        if outcome != said:
            raise SystemExit(
                f'[{dir_}] {path} {label} records outcome {outcome!r:.200}, not the {said!r} the '
                'supervisor ledger recorded for it'
            )
        passes.append((label, path.parent / report, said, led['digests'][n]))
    return Module(
        dir=dir_,
        mode=mode,
        policy=policy,
        passes=passes,
        led=led,
        inventory=read_inventory(dir_, path.parent / INVENTORY_NAME, led['inventory']),
    )


def load_pass(dir_: str, label: str, path: Path, *, outcome: str, digest: str | None) -> dict:
    """One pass's gremlins report, as the digest its run sealed on the supervisor channel names it.

    Every refusal here is a run that did not produce what it recorded, and one
    number for the whole repo is derived from these files, so a pass that never
    ran or exited without a report, a report that is gone, empty, past the
    largest input or anything but a regular file, and one whose bytes changed
    after its ledger row was written, fail the attempt rather than counting as a
    silent zero.
    """
    if outcome == 'pending':
        raise SystemExit(
            f'[{dir_}] {label} has no outcome on record, so the run stopped before it ran: '
            'its mutants are unmeasured, not zero'
        )
    if outcome == 'unknown':
        raise SystemExit(
            f'[{dir_}] {label} exited without a report: its mutants are unmeasured, not zero'
        )
    try:
        raw = mutation_cost.read_regular(path)
    except OSError as exc:
        raise SystemExit(
            f'[{dir_}] {label}: {path} is not a regular file this run wrote: {exc}'
        ) from exc
    except ValueError as exc:
        raise SystemExit(
            f'[{dir_}] {label}: {path} is past the largest report read: {exc}'
        ) from exc
    if not raw:
        raise SystemExit(
            f'[{dir_}] {label}: {path} is empty, so the run recorded a pass whose report it never wrote'
        )
    if digest is None:
        raise SystemExit(
            f'[{dir_}] {label}: the supervisor ledger seals no digest of {path}, so nothing '
            'outside the container records the bytes it reported'
        )
    if hashlib.sha256(raw).hexdigest() != digest:
        raise SystemExit(
            f'[{dir_}] {label}: {path} does not hash to the {digest[:12]} its run sealed, so its '
            'bytes changed after the pass recorded them'
        )
    try:
        data = json.loads(raw.decode())
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {label}: {path} is not valid JSON: {exc}') from exc
    if not isinstance(data, dict) or 'files' not in data:
        raise SystemExit(f"[{dir_}] {label}: {path} is not a gremlins result (no 'files' key)")
    return data


def deeper_dirs(dir_: str, all_dirs: list[str]) -> list[str]:
    """Module dirs strictly inside `dir_`, as module-relative prefixes.

    A deeper module's files are that module's business, counted by its own run:
    gremlins-scope.py excludes these prefixes from `dir_`'s run and merge() drops
    any file under them that still appears. Doing this by containment rather
    than by rejecting overlapping modules means a module nested inside a nested
    module still lands in exactly one bucket.
    """
    out = []
    for other in all_dirs:
        if other == dir_:
            continue
        if dir_ == '.':
            out.append(other)
        elif other.startswith(dir_ + '/'):
            out.append(other[len(dir_) + 1 :])
    return out


def mutant_key(mutation: dict) -> tuple:
    """A mutant's position and type, which identify it across one module's passes."""
    return (mutation.get('line'), mutation.get('column'), (mutation.get('type') or '').upper())


def fold_passes(mod: Module) -> tuple[dict, list[str]]:
    """Fold one module's mutation passes into one result in gremlins' own schema.

    Every pass analyses the whole module and reports the mutants outside its
    `--coverage-profile` as NOT COVERED, so a mutant's verdict is the one pass
    that executed it. Two passes executing one mutant is refused: their profiles
    overlapped, so one of the two verdicts times that mutant by another package's
    suite. Every pass reports every mutant of the module, so each one is held to
    the whole inventory the run registered before its first test, and the
    verdicts are bounded by the test processes the ledger counted:
    gremlins v0.10.0 reports a mutant whose Apply failed as ERRORED
    (internal/engine/executor.go:490-496) and one whose test command reached no
    verdict as ERRORED too (:708-746 and getTestFailedStatus :969-980), so
    neither is silent and neither is a verdict. The inventory digest and the
    test-process count stay the host's own record of what ran.
    Each pass is self-checked, and named by the id the manifest gave it.
    """
    dir_, passes = mod.dir, mod.passes
    problems: list[str] = []
    held: dict[str, dict[tuple, tuple[int, str, dict]]] = {}
    go_module = ''
    executed = 0
    for label, path, outcome, digest in passes:
        data = load_pass(dir_, label, path, outcome=outcome, digest=digest)
        named_as = dir_ if len(passes) == 1 else f'{dir_} {label}'
        problems += self_check(named_as, data, counts_from_files(data.get('files') or []))
        go_module = go_module or data.get('go_module') or ''
        got = identities(data)
        if extra := got - mod.inventory:
            problems.append(
                f'[{dir_}] {label} reports {named(extra)}, which the inventory this run '
                'registered does not hold'
            )
        if lost := mod.inventory - got:
            problems.append(
                f'[{dir_}] {label} folds {len(got)} of the {len(mod.inventory)} mutants this run '
                f'registered before its first test, leaving {named(lost)} unaccounted for'
            )
        executed += sum(
            1
            for fe in data.get('files') or []
            for m in fe.get('mutations') or []
            if norm_status(m.get('status')) in EXECUTED_STATUSES
        )
        if not any(fe.get('mutations') for fe in data.get('files') or []):
            # The inventory holds a mutant, and a pass reports every mutant of
            # the module, so a report listing none answers to another module.
            problems.append(
                f'[{dir_}] {label} reported no mutation at all, which gremlins never writes'
            )
        for fe in data.get('files') or []:
            name = fe.get('file_name') or ''
            muts = held.setdefault(name, {})
            for mutation in fe.get('mutations') or []:
                rank = PASS_RANK.get(norm_status(mutation.get('status')), EXECUTED_RANK)
                key = mutant_key(mutation)
                prior = muts.get(key)
                if prior is None or rank > prior[0]:
                    muts[key] = (rank, label, mutation)
                elif rank == EXECUTED_RANK and prior[0] == EXECUTED_RANK:
                    problems.append(
                        f'[{dir_}] {name} {key[0]}:{key[1]} {key[2]} was executed by '
                        f'{prior[1]} and {label}, so their coverage profiles overlap and one '
                        "verdict times the mutant by another package's suite"
                    )
    if executed > mod.led['tests']:
        problems.append(
            f'[{dir_}] its passes judge {executed} executed mutant(s) and the supervisor ledger '
            f'counted {mod.led["tests"]} test process(es), so {executed - mod.led["tests"]} '
            'verdict(s) rest on no test run at all'
        )
    files = [
        {'file_name': name, 'mutations': [entry[2] for entry in muts.values()]}
        for name, muts in held.items()
    ]
    return gremlins_doc(go_module, files), problems


def merge(modules: list[Module], skipped: list[str] = ()) -> dict:
    all_dirs = [m.dir for m in modules] + list(skipped)
    merged_files: list[dict] = []
    per_module = []
    problems: list[str] = []
    root_module_name = ''

    for mod in modules:
        dir_, mode, policy = mod.dir, mod.mode, mod.policy
        data, pass_problems = fold_passes(mod)
        problems += pass_problems
        if dir_ == '.':
            root_module_name = data.get('go_module') or ''

        inner = deeper_dirs(dir_, all_dirs)
        kept: list[dict] = []
        dropped = 0
        for fe in data.get('files') or []:
            name = fe.get('file_name') or ''
            if any(name == d or name.startswith(d + '/') for d in inner):
                statuses = {norm_status(m.get('status')) for m in fe.get('mutations') or []}
                bad = statuses - DROPPABLE_STATUSES
                if bad:
                    problems.append(
                        f'[{dir_}] {name} belongs to a nested module but carries {sorted(bad)} '
                        'in this run — its directory escaped the nested-module exclusion '
                        '(scripts/gremlins-scope.py), and dropping it would discard a real verdict'
                    )
                dropped += len(fe.get('mutations') or [])
                continue
            kept.append(
                {
                    'file_name': name if dir_ == '.' else f'{dir_}/{name}',
                    'mutations': list(fe.get('mutations') or []),
                }
            )

        tallied = counts_from_files(kept)
        c = tallied['counts']
        per_module.append(
            {
                'dir': dir_,
                'go_module': data.get('go_module') or '',
                'test_efficacy': round(efficacy(c), 4),
                'mutations_coverage': round(mutant_coverage(c), 4),
                'mutants_total': c['total'],
                'mutants_killed': c['killed'],
                'mutants_lived': c['lived'],
                'mutants_not_covered': c['not_covered'],
                'mutants_not_viable': c['not_viable'],
                'mutants_timed_out': c['timed_out'],
                'mutants_run_timed_out': c['run_timed_out'],
                'mutants_errored': c['errored'],
                'dropped_nested_mutations': dropped,
                'mode': mode,
                'timeout_policy': policy,
                # What the host captured outside this module's container, which
                # the record is minted from: its passes, their outcomes, and the
                # state and mode its coverage profile was read in.
                'ledger': {
                    'passes': mod.led['passes'],
                    'rows': [[n, o] for n, o in sorted(mod.led['outcomes'].items())],
                    'cover': mod.led['cover'],
                },
            }
        )
        merged_files += kept
        workflow_commands.say(
            t'[{dir_}] module={data.get("go_module") or "?"} killed={c["killed"]} lived={c["lived"]} '
            t'not_covered={c["not_covered"]} not_viable={c["not_viable"]} timed_out={c["timed_out"]} '
            t'run_timed_out={c["run_timed_out"]} errored={c["errored"]} '
            t'efficacy={efficacy(c):.1f}% coverage={mutant_coverage(c):.1f}% '
            t'dropped_nested={dropped} mode={mode} timeout_policy={policy}',
            file=sys.stderr,
        )

    if problems:
        for p in problems:
            print(workflow_commands.command('error', f'gremlins-merge: {p}'), file=sys.stderr)
        raise SystemExit(
            'gremlins-merge: refusing to publish a number derived from results that '
            'do not add up (see errors above)'
        )
    return result_doc(root_module_name, merged_files, per_module)


def gremlins_doc(go_module: str, files: list[dict]) -> dict:
    """A result in gremlins' own output schema, its counters derived from FILES."""
    tallied = counts_from_files(files)
    c = tallied['counts']
    return {
        'go_module': go_module,
        'test_efficacy': efficacy(c),
        'mutations_coverage': mutant_coverage(c),
        'mutants_total': c['total'],
        'mutants_killed': c['killed'],
        'mutants_lived': c['lived'],
        'mutants_not_viable': c['not_viable'],
        'mutants_not_covered': c['not_covered'],
        'elapsed_time': 0.0,
        'mutator_statistics': tallied['stats'],
        'files': files,
    }


MIXED_RE = re.compile(r'^mixed\[(.*)\]$')


def policy_parts(policy: str) -> list[str]:
    """The policies a recorded identifier stands for, one per shard: a mixture's own members, else itself.

    A module's shards each ran under one budget, so the identifier keeps one
    member per shard: A,A,B and A,B,B are two mappings, and
    gremlins-aggregate.py keys a week's trend baseline on this string.
    """
    m = MIXED_RE.match(policy)
    return m.group(1).split(';') if m else [policy]


def mixture(pairs: list[str]) -> str:
    """The one-word identifier of a timeout-policy mixture of PAIRS, each `<dir>=<policy>`.

    gremlins-aggregate.py reads a tracker cell back by its first word, so the
    identifier holds no whitespace: module dirs (mutation_cost.DIR_PART) and
    policies (POLICY_RE) hold none of `[];` either, so it reads back whole.
    """
    return f'mixed[{";".join(sorted(pairs))}]'


def policy_identifier(per_module: list[dict]) -> str:
    """The one timeout policy every module of PER_MODULE ran under, else an identifier of the mapping."""
    policies = {m['timeout_policy'] for m in per_module}
    if len(policies) == 1:
        return policies.pop()
    return mixture([f'{m["dir"]}={m["timeout_policy"]}' for m in per_module])


def result_doc(go_module: str, files: list[dict], per_module: list[dict]) -> dict:
    module_modes = {m['mode'] for m in per_module}
    counts = counts_from_files(files)['counts']
    return {
        **gremlins_doc(go_module, files),
        # Not part of gremlins' schema (readers ignore unknown keys).
        'modules': per_module,
        'mode': module_modes.pop() if len(module_modes) == 1 else 'mixed',
        'timeout_policy': policy_identifier(per_module),
        # The mutants a test judged neither way, which a reader needs to see
        # beside the score: gremlins_doc carries only what the score is from.
        'mutants_timed_out': counts['timed_out'],
        'mutants_run_timed_out': counts['run_timed_out'],
        'mutants_errored': counts['errored'],
    }


MODULE_COUNTERS = (
    'mutants_total',
    'mutants_killed',
    'mutants_lived',
    'mutants_not_covered',
    'mutants_not_viable',
    'mutants_timed_out',
    'mutants_run_timed_out',
    'mutants_errored',
    'dropped_nested_mutations',
)


def shard_module(m: dict) -> dict:
    """One module row of a shard result, with every field this script accumulates present.

    A shard document recorded before a field existed holds no key for it, and a
    replay of such an attempt must aggregate rather than raise: an absent policy
    is the one those runs had (ABSENT_POLICY), an absent mode reads as
    per-package, and an absent counter counted nothing.
    """
    out = dict(m)
    # The ledger is one container's record, which this fold spans: the record
    # reads each shard's own from the artifact that shard uploaded.
    out.pop('ledger', None)
    out['timeout_policy'] = m.get('timeout_policy') or ABSENT_POLICY
    out['mode'] = m.get('mode') or 'per-package'
    for key in MODULE_COUNTERS:
        out[key] = m.get(key) or 0
    return out


def merge_shards(docs: list[dict]) -> dict:
    """Fold one attempt's shard results (each this script's output) into one result.

    Shards mutate disjoint files, so their files are concatenated and the
    counters re-derived; a file in two shards would count its verdicts twice,
    so it is refused, as is a shard whose own totals do not add up.
    """
    problems: list[str] = []
    files: list[dict] = []
    seen: dict[str, int] = {}
    modules: dict[str, dict] = {}
    shard_policies: dict[str, list[str]] = {}
    go_module = ''
    for n, doc in enumerate(docs, start=1):
        problems += self_check(f'shard {n}', doc, counts_from_files(doc.get('files') or []))
        go_module = go_module or doc.get('go_module') or ''
        for fe in doc.get('files') or []:
            name = fe.get('file_name') or ''
            if name in seen:
                problems.append(f'[shard {n}] {name} was measured by shard {seen[name]} too')
                continue
            seen[name] = n
            files.append(fe)
        for row in doc.get('modules') or []:
            m = shard_module(row)
            acc = modules.get(m['dir'])
            if acc is None:
                modules[m['dir']] = m
                shard_policies[m['dir']] = policy_parts(m['timeout_policy'])
                continue
            for key in MODULE_COUNTERS:
                acc[key] += m[key]
            if acc['mode'] != m['mode']:
                acc['mode'] = 'mixed'
            # Within the module's own identifier: its shards ran under one budget
            # each, which is this module's property, not the attempt's. HOW MANY
            # shards ran under each is part of it, so the mapping keeps one member
            # per shard: a module whose shards ran A,A,B and one that ran A,B,B
            # share no trend baseline.
            shard_policies[m['dir']] += policy_parts(m['timeout_policy'])
    if problems:
        raise SystemExit('gremlins-merge: shards do not add up: ' + '; '.join(problems))
    for m in modules.values():
        parts = shard_policies[m['dir']]
        m['timeout_policy'] = parts[0] if len(set(parts)) == 1 else mixture(parts)
        c = {
            'killed': m['mutants_killed'],
            'lived': m['mutants_lived'],
            'not_covered': m['mutants_not_covered'],
        }
        m['test_efficacy'] = round(efficacy(c), 4)
        m['mutations_coverage'] = round(mutant_coverage(c), 4)
    return result_doc(go_module, files, list(modules.values()))


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        '--module',
        action='append',
        required=True,
        metavar='DIR=PATH',
        help='a module directory this shard ran, with the manifest '
        'scripts/gremlins-run.sh wrote in the results directory given that run, '
        'repeatable once per module',
    )
    p.add_argument(
        '--skip-module',
        action='append',
        default=[],
        metavar='DIR',
        help='module directory this shard did not run (repeatable)',
    )
    p.add_argument(
        '--ledger',
        action='append',
        required=True,
        metavar='DIR=PATH',
        help='a module directory this shard ran, with the supervisor ledger '
        'scripts/gremlins-container.sh captured off its container stderr, '
        'repeatable once per module',
    )
    p.add_argument('--out', required=True, type=Path, help='merged JSON destination')
    args = p.parse_args()

    ledger_args = [mutation_cost.parse_module_arg(x, '--ledger') for x in args.ledger]
    ledgers = dict(ledger_args)
    pairs = [mutation_cost.parse_module_arg(m) for m in args.module]
    ran = sorted({dir_ for dir_, _ in pairs})
    # The ledger is the host's capture of a module's passes, written outside the slot's
    # mounts, so a module merged without one is accounted for by nothing outside it.
    if len(ledgers) != len(ledger_args) or sorted(ledgers) != ran:
        raise SystemExit(
            f'each module this shard ran carries one supervisor ledger, got '
            f'{sorted(ledgers)} for {ran}'
        )
    modules = [read_manifest(dir_, path, ledgers[dir_]) for dir_, path in pairs]
    skipped = [d.rstrip('/') or '.' for d in args.skip_module]
    # One manifest holds every pass of its module, and a skipped module ran in no
    # pass at all, so naming a directory both ways, or twice, is a caller's mistake.
    dirs = [m.dir for m in modules]
    if len(set(dirs)) != len(dirs) or set(dirs) & set(skipped) or len(set(skipped)) != len(skipped):
        raise SystemExit(
            f'each module directory is either run or skipped once, got {dirs} and {skipped}'
        )

    merged = merge(modules, skipped)
    args.out.write_text(json.dumps(merged))
    c = merged
    workflow_commands.say(
        t'[merged] modules={len(dirs)} passes={sum(len(m.passes) for m in modules)} '
        t'killed={c["mutants_killed"]} lived={c["mutants_lived"]} '
        t'not_covered={c["mutants_not_covered"]} efficacy={c["test_efficacy"]:.1f}% '
        t'coverage={c["mutations_coverage"]:.1f}% -> {args.out}',
        file=sys.stderr,
    )
    return 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
