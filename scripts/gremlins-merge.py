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
1. Reads each module's one gremlins report, which scripts/gremlins-run.sh wrote
   beside its manifest. A manifest naming another module than the one the caller
   gave it, and a report that is gone, empty, oversized or not a regular file all
   exit 1, and any other file in the directory is ignored.
2. Holds that report to the ledger the host captured outside the container: its
   digest, the mutants the run registered before its first test and the count of
   test processes its verdicts rest on.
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

# The one basename scripts/gremlins-run.sh gives a module's gremlins report.
REPORT_NAME = 'gremlins-out-report.json'

# The document scripts/gremlins-run.sh's coverage run analyses the module into
# before the pass runs, whose digest the supervisor channel seals.
INVENTORY_NAME = 'gremlins-inventory.json'

# A mutant charged to a `go test` the witness counted, which ended in a verdict:
# NOT_VIABLE included, a mutant that go test could not build. NOT COVERED, SKIPPED
# and a dry run's RUNNABLE start none (internal/engine/executor.go:459-472 at v0.10.2).
# ERRORED stays out, whether or not a test process started: it reached no verdict,
# so counting it as executed would let a pass claim more verdicts than the ledger
# counted test processes for, and let gremlins-shard.COMPLETED price a mutant that
# produced no measure.
EXECUTED_STATUSES = frozenset({'KILLED', 'LIVED', 'TIMED_OUT', 'RUN_TIMED_OUT', 'NOT_VIABLE'})

# Identities a refusal names before counting the rest: enough to find the file.
NAMED_IDENTITIES = 3


# The supervisor ledger the runner writes to fd 2 and the container captures
# outside every mount: the coverage state and mode, the pool, launch and budget a
# cost record is priced from, the digests of the inventory and of the report, and
# one row per test process launched. The measured phases write elsewhere, so
# everything else is held to these rows.
LEDGER_COVER = re.compile(r'^#cover\t([a-z]+)\t([a-z]+)$')
LEDGER_FIELD = re.compile(r'^#(workers|launch|policy|inventory|report)\t([^\t]+)$')
LEDGER_TEST = '#test\t'
LEDGER_FIELDS = ('cover', 'workers', 'launch', 'policy', 'inventory', 'report')
DIGEST = re.compile(r'^[0-9a-f]{64}$')


def read_ledger(dir_: str, path: Path) -> dict:
    """What the supervisor ledger records of one module's run.

    Each field a publisher reads owns exactly one row. A second row is refused
    whether it agrees with the first or not, because two records leave which one
    the run wrote unknown, and a row that is missing is refused as well:
    fail-closed holds only while the one record outside the container is read as
    one.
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
    fields: dict[str, list[str]] = {}
    tests = 0
    for row in raw.decode(errors='replace').splitlines():
        if row.startswith(LEDGER_TEST):
            tests += 1
            continue
        if cover := LEDGER_COVER.match(row):
            fields.setdefault('cover', []).append('\t'.join(cover.groups()))
        elif field := LEDGER_FIELD.match(row):
            fields.setdefault(field.group(1), []).append(field.group(2))
    for name in LEDGER_FIELDS:
        got = fields.get(name) or []
        if len(got) != 1:
            raise SystemExit(
                f'[{dir_}] {path} records {len(got)} #{name} row(s), not the one its run writes '
                'outside the container'
            )
    for name in ('inventory', 'report'):
        if not DIGEST.match(fields[name][0]):
            raise SystemExit(
                f'[{dir_}] {path} seals the {name} with {fields[name][0]!r:.200}, which is no '
                'digest of it'
            )
    return {
        **{name: got[0] for name, got in fields.items()},
        'cover': fields['cover'][0].split('\t'),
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

    scripts/gremlins-run.sh analyses the module once with --dry-run before the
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
    report: Path
    led: dict
    inventory: frozenset[tuple]


def read_manifest(expected: str, path: Path, ledger: Path) -> Module:
    """One module's manifest, reconciled against the ledger the host captured outside it.

    EXPECTED is the module directory the caller gave the run that wrote PATH, and
    it is the one every result is filed under. scripts/gremlins-run.sh writes the
    document inside the measured container, beside the report: `{"module": DIR,
    "mode": MODE, "timeout_policy": POLICY}`. A manifest naming another module or a
    budget the supervisor LEDGER did not record is refused before the report is
    opened, because the container can write its own manifest.
    """
    try:
        data = mutation_cost.load_json(path)
    except OSError as exc:
        raise SystemExit(
            f'{path} cannot be read, so no run of its module is on record: {exc}'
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
    led = read_ledger(dir_, ledger)
    if policy != led['policy']:
        raise SystemExit(
            f'[{dir_}] {path} records the budget {policy!r:.200}, not the '
            f'{led["policy"]!r:.200} the supervisor ledger recorded for the run'
        )
    return Module(
        dir=dir_,
        mode=mode,
        policy=policy,
        report=path.parent / REPORT_NAME,
        led=led,
        inventory=read_inventory(dir_, path.parent / INVENTORY_NAME, led['inventory']),
    )


def load_report(mod: Module) -> dict:
    """MOD's gremlins report, as the digest its run sealed on the supervisor channel names it.

    One number for the whole repo is derived from these files, so a report that is
    gone, empty, past the largest input or anything but a regular file, and one
    whose bytes changed after its ledger row was written, fail the attempt rather
    than counting as a silent zero.
    """
    dir_, path, digest = mod.dir, mod.report, mod.led['report']
    try:
        raw = mutation_cost.read_regular(path)
    except OSError as exc:
        raise SystemExit(f'[{dir_}] {path} is not a regular file this run wrote: {exc}') from exc
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {path} is past the largest report read: {exc}') from exc
    if hashlib.sha256(raw).hexdigest() != digest:
        raise SystemExit(
            f'[{dir_}] {path} does not hash to the {digest[:12]} its run sealed, so its '
            'bytes changed after the pass recorded them'
        )
    try:
        data = json.loads(raw.decode())
    except ValueError as exc:
        raise SystemExit(f'[{dir_}] {path} is not valid JSON: {exc}') from exc
    if not isinstance(data, dict) or 'files' not in data:
        raise SystemExit(f"[{dir_}] {path} is not a gremlins result (no 'files' key)")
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
    """A mutant's position and type, which identify it within its file."""
    return (mutation.get('line'), mutation.get('column'), (mutation.get('type') or '').upper())


def reconciled_report(mod: Module) -> tuple[dict, list[str]]:
    """MOD's report and what does not add up in it.

    The report is self-checked, held to the whole inventory the run registered
    before its first test, and its verdicts are bounded by the test processes the
    ledger counted (EXECUTED_STATUSES).
    """
    dir_, data = mod.dir, load_report(mod)
    files = data.get('files') or []
    problems = self_check(dir_, data, counts_from_files(files))
    got = identities(data)
    if extra := got - mod.inventory:
        problems.append(
            f'[{dir_}] its report names {named(extra)}, which the inventory this run '
            'registered does not hold'
        )
    if lost := mod.inventory - got:
        problems.append(
            f'[{dir_}] its report holds {len(got)} of the {len(mod.inventory)} mutants this run '
            f'registered before its first test, leaving {named(lost)} unaccounted for'
        )
    executed = sum(
        norm_status(m.get('status')) in EXECUTED_STATUSES
        for fe in files
        for m in fe.get('mutations') or []
    )
    if executed > mod.led['tests']:
        problems.append(
            f'[{dir_}] its report judges {executed} executed mutant(s) and the supervisor ledger '
            f'counted {mod.led["tests"]} test process(es), so {executed - mod.led["tests"]} '
            'verdict(s) rest on no test run at all'
        )
    return data, problems


def merge(modules: list[Module], skipped: list[str] = ()) -> dict:
    all_dirs = [m.dir for m in modules] + list(skipped)
    merged_files: list[dict] = []
    per_module = []
    problems: list[str] = []
    root_module_name = ''

    for mod in modules:
        dir_, mode, policy = mod.dir, mod.mode, mod.policy
        data, report_problems = reconciled_report(mod)
        problems += report_problems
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
                # the record is minted from: the state and mode its coverage
                # profile was read in.
                'ledger': {'cover': mod.led['cover']},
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
    # The ledger is the host's capture of a module's run, written outside the slot's
    # mounts, so a module merged without one is accounted for by nothing outside it.
    if len(ledgers) != len(ledger_args) or sorted(ledgers) != ran:
        raise SystemExit(
            f'each module this shard ran carries one supervisor ledger, got '
            f'{sorted(ledgers)} for {ran}'
        )
    modules = [read_manifest(dir_, path, ledgers[dir_]) for dir_, path in pairs]
    skipped = [d.rstrip('/') or '.' for d in args.skip_module]
    # A skipped module has no manifest, so naming a directory both ways, or twice,
    # is a caller's mistake.
    dirs = [m.dir for m in modules]
    if len(set(dirs)) != len(dirs) or set(dirs) & set(skipped) or len(set(skipped)) != len(skipped):
        raise SystemExit(
            f'each module directory is either run or skipped once, got {dirs} and {skipped}'
        )

    merged = merge(modules, skipped)
    args.out.write_text(json.dumps(merged))
    c = merged
    workflow_commands.say(
        t'[merged] modules={len(dirs)} '
        t'killed={c["mutants_killed"]} lived={c["mutants_lived"]} '
        t'not_covered={c["mutants_not_covered"]} efficacy={c["test_efficacy"]:.1f}% '
        t'coverage={c["mutations_coverage"]:.1f}% -> {args.out}',
        file=sys.stderr,
    )
    return 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
