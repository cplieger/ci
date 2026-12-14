#!/usr/bin/env python3
"""Pin the contract of the gremlins measurement scripts; exit 0 = pass.

gremlins-scope.py writes each module's config with its deeper modules excluded,
gremlins-merge.py folds one result per Go module into one per-attempt result,
gremlins-aggregate.py turns the attempts into the tracker body, history and
badge, and gremlins-run.sh's coefficient and mode decision are extracted and
run. Nothing else executes them before the weekly run publishes their number.
"""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import gh_stub  # noqa: E402
import mutation_cost  # noqa: E402
import workflow_commands  # noqa: E402

_spec = importlib.util.spec_from_file_location('gremlins_aggregate', HERE / 'gremlins-aggregate.py')
gremlins_aggregate = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gremlins_aggregate)
MERGE = HERE / 'gremlins-merge.py'
AGGREGATE = HERE / 'gremlins-aggregate.py'
RUNNER = HERE / 'gremlins-run.sh'
# gremlins-run.sh's own `. gha-log.sh`, run before any function extracted from it.
GHA_LOG = f'. {shlex.quote(str(HERE / "gha-log.sh"))}\n'
SCOPE = HERE / 'gremlins-scope.py'
SHARD = HERE / 'gremlins-shard.py'
SUMMARY = HERE / 'mutation-summary.py'
CONTAINER = HERE / 'gremlins-container.sh'
PREPARE = HERE / 'gremlins-prepare.sh'
WORKFLOW = HERE.parent / '.github' / 'workflows' / 'weekly-gremlins.yaml'
REPO_WORKFLOW = HERE.parent / '.github' / 'workflows' / 'mutation-gremlins-repo.yaml'
CENTRAL = HERE.parent / 'configs' / 'gremlins.yaml'

FAILURES: list[str] = []


def check(name: str, *, ok: bool, detail: str = '') -> None:
    if ok:
        print(f'  PASS  {name}')
    else:
        print(f'  FAIL  {name}')
        # A detail carries mutant positions, filenames and captured output from
        # the scripts under test, so it reaches the log through the escaping
        # helper: a replayed '##[' would otherwise let a failing assertion issue
        # a workflow command from the harness itself.
        if detail:
            workflow_commands.say_lines(detail)
        FAILURES.append(name)


def result(module: str, files: list[tuple[str, list[tuple[str, str]]]]) -> dict:
    """Build a gremlins v0.6.0 --output document with self-consistent totals.

    files: [(file_name, [(status, mutator_type), ...]), ...]

    The counters and percentages follow internal/report: mutants_total is
    killed+lived+not_viable (TIMED OUT / SKIPPED / ERRORED are in no counter),
    efficacy is killed/(killed+lived) and 0 when nothing was killed, coverage is
    (killed+lived)/(killed+lived+not_covered).
    """
    counts = {
        'KILLED': 0,
        'LIVED': 0,
        'NOT COVERED': 0,
        'NOT VIABLE': 0,
        'TIMED OUT': 0,
        'SKIPPED': 0,
        'ERRORED': 0,
    }
    stats: dict[str, int] = {}
    out_files = []
    for name, muts in files:
        out_files.append(
            {
                'file_name': name,
                'mutations': [
                    {'type': t, 'status': s, 'line': 10 + i, 'column': 3}
                    for i, (s, t) in enumerate(muts)
                ],
            }
        )
        for s, t in muts:
            counts[s] += 1
            stats[STAT_KEY[t]] = stats.get(STAT_KEY[t], 0) + 1
    killed, lived = counts['KILLED'], counts['LIVED']
    nc, nv = counts['NOT COVERED'], counts['NOT VIABLE']
    return {
        'go_module': module,
        'test_efficacy': (killed / (killed + lived) * 100) if killed else 0.0,
        'mutations_coverage': ((killed + lived) / (killed + lived + nc) * 100)
        if killed + lived
        else 0.0,
        'mutants_total': killed + lived + nv,
        'mutants_killed': killed,
        'mutants_lived': lived,
        'mutants_not_viable': nv,
        'mutants_not_covered': nc,
        'elapsed_time': 12.5,
        'mutator_statistics': stats,
        'files': out_files,
    }


EXECUTED_STATUSES = frozenset({'KILLED', 'LIVED', 'TIMED OUT', 'NOT VIABLE'})


def inventory_doc(docs: list[dict | None], extra: tuple = ()) -> dict:
    """The document gremlins-run.sh analyses a module into before its first test.

    Its identities are every mutant the passes report, which is what a healthy run
    registers, plus EXTRA (file, line, column, type) rows no report accounts for.
    """
    files: dict[str, list[dict]] = {}
    for doc in docs:
        for fe in (doc or {}).get('files') or []:
            for m in fe['mutations']:
                files.setdefault(fe['file_name'], []).append(
                    {
                        'type': m['type'],
                        'status': 'NOT COVERED',
                        'line': m['line'],
                        'column': m['column'],
                    }
                )
    for name, line, column, type_ in extra:
        files.setdefault(name, []).append(
            {'type': type_, 'status': 'NOT COVERED', 'line': line, 'column': column}
        )
    if not files:
        # A run registers its inventory before the first pass, so a fixture whose
        # passes reported nothing still has one to answer to.
        files['a.go'] = [
            {'type': 'ARITHMETIC_BASE', 'status': 'NOT COVERED', 'line': 1, 'column': 1}
        ]
    return {
        'go_module': 'example.com/m',
        'files': [{'file_name': n, 'mutations': ms} for n, ms in files.items()],
    }


def ledger_text(
    claimed: int,
    outcomes: list[tuple[int, str, str | None]],
    *,
    cover: tuple[str, str] | None = ('covered', 'set'),
    policy: str | None = 'min60-coef3',
    inventory: str | None = None,
    tests: int = 0,
) -> str:
    """The supervisor ledger rows gremlins-run.sh writes on fd 2 for one module's run.

    cover=None leaves the coverage row out, policy=None the three launch rows and
    inventory=None the inventory seal, which is how a ledger recording less than a
    run does is driven.
    """
    rows = [f'#passes\t{claimed}\n']
    if cover is not None:
        rows.append(f'#cover\t{cover[0]}\t{cover[1]}\n')
    if policy is not None:
        rows += ['#workers\t2\n', '#launch\t1\n', f'#policy\t{policy}\n']
    if inventory is not None:
        rows.append(f'#inventory\t{inventory}\n')
    rows += ['#test\tunleash\n'] * tests
    for n, outcome, digest in outcomes:
        rows.append(f'#pass\t{n}\t{outcome}' + (f'\t{digest}\n' if digest else '\n'))
    return ''.join(rows)


STAT_KEY = {
    'ARITHMETIC_BASE': 'arithmetic_base',
    'CONDITIONALS_BOUNDARY': 'conditionals_boundary',
    'CONDITIONALS_NEGATION': 'conditionals_negation',
    'INVERT_BITWISE': 'invert_bitwise',
    'INVERT_BWASSIGN': 'invert_bitwise_assignments',
    'INVERT_LOGICAL': 'invert_logical',
    'INVERT_LOOPCTRL': 'invert_loop_ctrl',
}


def recount(doc: dict, files: list[dict]) -> dict:
    """DOC with FILES and the counters internal/report derives from them."""
    counts: dict[str, int] = {}
    stats: dict[str, int] = {}
    for fe in files:
        for m in fe['mutations']:
            counts[m['status']] = counts.get(m['status'], 0) + 1
            stats[STAT_KEY[m['type']]] = stats.get(STAT_KEY[m['type']], 0) + 1
    killed, lived = counts.get('KILLED', 0), counts.get('LIVED', 0)
    nc, nv = counts.get('NOT COVERED', 0), counts.get('NOT VIABLE', 0)
    return {
        **doc,
        'test_efficacy': (killed / (killed + lived) * 100) if killed else 0.0,
        'mutations_coverage': ((killed + lived) / (killed + lived + nc) * 100)
        if killed + lived
        else 0.0,
        'mutants_total': killed + lived + nv,
        'mutants_killed': killed,
        'mutants_lived': lived,
        'mutants_not_viable': nv,
        'mutants_not_covered': nc,
        'mutator_statistics': stats,
        'files': files,
    }


def whole_passes(docs: list[dict | None]) -> list[dict | None]:
    """Each pass's document as gremlins writes one: every mutant of the module in it.

    A pass executes only the mutants its own coverage profile covers and reports
    every other one of the module as NOT COVERED (gremlins-merge.py PASS_RANK), so
    passes naming disjoint mutants would make a report that folds fewer identities
    than the run registered look like a normal one.
    """
    seen: dict[str, dict[tuple, dict]] = {}
    for doc in docs:
        for fe in (doc or {}).get('files') or []:
            for m in fe['mutations']:
                seen.setdefault(fe['file_name'], {}).setdefault(
                    (m['line'], m['column'], m['type']),
                    {
                        'type': m['type'],
                        'status': 'NOT COVERED',
                        'line': m['line'],
                        'column': m['column'],
                    },
                )
    out: list[dict | None] = []
    for doc in docs:
        if doc is None or not (doc.get('files') or []):
            out.append(doc)
            continue
        mine = {
            fe['file_name']: {(m['line'], m['column'], m['type']): m for m in fe['mutations']}
            for fe in doc.get('files') or []
        }
        files = [
            {
                'file_name': name,
                'mutations': [mine.get(name, {}).get(k, base) for k, base in muts.items()],
            }
            for name, muts in seen.items()
        ]
        held = {(name, *k) for name, muts in mine.items() for k in muts}
        whole = {(name, *k) for name, muts in seen.items() for k in muts}
        # A document that already names every mutant of the module keeps its own
        # bytes, counters and all: a fixture about a counter that does not add up
        # must reach the merge as it was written.
        out.append(doc if held == whole else recount(doc, files))
    return out


COST_LINE = re.compile(
    r'^\s*(KILLED|LIVED|TIMED OUT|NOT VIABLE)\s+(\S+) at (.+):(\d+):(\d+)(?: \[[^]]*\])?\s*$'
)


def mutant_line(
    status: str, type_: str, file: str, pos: str, decl: str = 'Fn', with_id: bool = True
) -> str:
    """One per-mutant line in the bytes gremlins prints it in, for a fixture to carry.

    internal/report/report.go:412-416 at v0.8.0 pads the status to 12 columns
    (:499-501), then the type, the position and the mutant's id. The pinned binary
    over a four-mutant module printed
    `      KILLED ARITHMETIC_BASE at add.go:4:11 [add.go:Add:ARITHMETIC_BASE#1]`,
    `     ERRORED ARITHMETIC_BASE at calc.go:4:11 [calc.go:Calc:ARITHMETIC_BASE#1]`.
    with_id=False is the same line at v0.7.0, which had no id to append.
    """
    tail = f' [{file}:{decl}:{type_}#1]' if with_id else ''
    return f'{" " * max(12 - len(status), 0)}{status} {type_} at {file}:{pos}{tail}'


def history_args(
    art: Path, expected: tuple[str, ...] | None = None, sha: str | None = None
) -> dict:
    """The record's provenance for a library-level history() call.

    With no EXPECTED the module set is the one the staged results name, which is
    what the plan job's output holds for them.
    """
    if expected is None:
        dirs: set[str] = set()
        for out in art.rglob('gremlins-out.json'):
            doc = json.loads(out.read_text())
            dirs |= {m['dir'] for m in doc.get('modules') or [] if isinstance(m, dict)}
        expected = tuple(sorted(dirs))
    return {
        'sha': FIXTURE_SHA if sha is None else sha,
        'expected': list(expected),
        'refused': [],
        'grid': json.loads(grid_of(art)),
    }


def history_record(art: Path, expected: str = '.', refused: str = '[]') -> list[str]:
    """The provenance a `history` run is held to: the plan's commit and refusals, and the grid.

    A week whose artifacts the record cannot reconcile keeps last week's prices,
    so a fixture that means to be priced carries the commit its artifacts record
    and one grid leg per artifact staged under ART.
    """
    return [
        '--sha',
        FIXTURE_SHA,
        '--expected-modules',
        expected,
        '--refused',
        refused,
        '--grid',
        grid_of(art),
    ]


def cost_argv(
    pairs: list[tuple[str, Path]],
    *,
    policy: str = 'min60-coef3',
    workers: int = 2,
    launch: str = '1',
    passes: int = 1,
    keep: bool = True,
    ledgers: bool = True,
) -> list[str]:
    """`costs` arguments for each (module, times file) of PAIRS.

    Writes, beside each times file, the supervisor ledger the host captured for
    that module (the pool size, the launch time and the budget its measures were
    taken under) and, once, the merged result the run folded: its verdicts are the
    completions a measure may be kept for. keep=False writes a merged result
    holding none of them, which is a week whose completions the host never saw,
    and ledgers=False leaves the ledger arguments out.
    """
    files: list[dict] = []
    args: list[str] = []
    for dir_, times in pairs:
        # Attached, as the run step passes them: a module directory named -h is
        # a positional value, never an option of the reader.
        args.append(f'--module={dir_}={times}')
        for line in times.read_text().splitlines() if times.is_file() else []:
            _, _, text = line.partition('\t')
            if m := COST_LINE.match(text):
                name = m.group(3) if dir_ == '.' else f'{dir_}/{m.group(3)}'
                files.append(
                    {
                        'file_name': name,
                        'mutations': [
                            {
                                'type': m.group(2),
                                'status': m.group(1),
                                'line': int(m.group(4)),
                                'column': int(m.group(5)),
                            }
                        ],
                    }
                )
        if not ledgers:
            continue
        rec = times.with_name(f'{times.name}.ledger')
        rec.write_text(
            ledger_text(
                passes,
                [(n, 'report', None) for n in range(1, passes + 1)],
                policy=policy,
                inventory='0' * 64,
            )
            .replace('#workers\t2\n', f'#workers\t{workers}\n')
            .replace('#launch\t1\n', f'#launch\t{launch}\n')
        )
        args.append(f'--ledger={dir_}={rec}')
    doc = pairs[0][1].with_name('merged-for-costs.json')
    doc.write_text(
        json.dumps({'modules': [{'dir': d} for d, _ in pairs], 'files': files if keep else []})
    )
    return [*args, '--merged', str(doc)]


def executed_count(docs: list[dict | None]) -> int:
    """The mutants DOCS report a verdict for, which is one test process each."""
    return sum(
        1
        for doc in docs
        for fe in (doc or {}).get('files') or []
        for m in fe['mutations']
        if m['status'] in EXECUTED_STATUSES
    )


def host_ledger(
    results: Path,
    ledger: Path,
    docs: list[dict | None],
    *,
    reports: dict[int, Path] | None = None,
    policy: str = 'min60-coef3',
) -> None:
    """The inventory a run registered and the ledger the host captured off its stderr.

    DOCS are the documents the module's passes reported, None for a pass that
    exited without one, and REPORTS the file whose bytes a pass's row seals where
    it is not the pass's own report in RESULTS.
    """
    inventory = results / 'gremlins-inventory.json'
    inventory.write_text(json.dumps(inventory_doc(docs)))
    rows = []
    for n, doc in enumerate(docs, start=1):
        path = (reports or {}).get(n, results / f'gremlins-out-pass-{n}.json')
        sealed = (
            hashlib.sha256(path.read_bytes()).hexdigest()
            if doc is not None and path.is_file() and not path.is_symlink()
            else None
        )
        rows.append((n, 'report' if doc is not None else 'unknown', sealed))
    ledger.write_text(
        ledger_text(
            len(docs),
            rows,
            policy=policy,
            inventory=hashlib.sha256(inventory.read_bytes()).hexdigest(),
            tests=executed_count(docs),
        )
    )


def repass_ledger(ledger: Path, rows: str) -> None:
    """Replace a ledger's pass rows with ROWS, keeping the rows that seal the run.

    The coverage, launch and inventory rows name bytes on disk, so a case about
    which outcomes a pass reached leaves them as the run wrote them.
    """
    kept = [r for r in ledger.read_text().splitlines(keepends=True) if not r.startswith('#pass\t')]
    ledger.write_text(''.join(kept) + rows)


def manifest(
    tmp: Path,
    dir_: str,
    docs: list[dict | None],
    mode: str | None = 'per-package',
    ids: list[str] | None = None,
    names: list[str] | None = None,
    policy: str | None = 'min60-coef3',
    outcomes: list[str] | None = None,
    launch: int | None = None,
    starts: int | None = None,
    ledger: int | None = None,
    ledger_outcomes: list[str] | None = None,
    no_ledger: bool = False,
    cover: tuple[str, str] | None = ('covered', 'set'),
    tests: int | None = None,
    extra_inventory: tuple = (),
    seal: bool = True,
    ledger_policy: str | None = None,
) -> list[str]:
    """Write one module's pass reports, the manifest gremlins-run.sh records for them,
    its times file and the supervisor ledger the host captured off its stderr.

    docs: one gremlins document per pass, None for a pass that exited without one.
    mode=None and policy=None omit their key, as a manifest from a run that
    recorded neither would. ids, names and outcomes override the pass ids, report
    file names and recorded outcomes the runner would use, launch the pass count
    its times header recorded at launch (len(docs)) and starts the number of
    `#start` rows that header carries (one per pass). ledger and ledger_outcomes
    override the launch count and the outcomes the supervisor ledger recorded,
    and no_ledger leaves the ledger out of the arguments altogether. cover is the
    coverage state and mode that ledger seals, tests the number of test processes
    it counted (the executed mutants of every pass by default), extra_inventory
    mutant identities the run registered that no report accounts for, seal=False
    a ledger whose inventory digest names other bytes, and ledger_policy a budget
    the ledger recorded other than the manifest's.
    """
    where = tmp / 'results' / (dir_ if dir_ != '.' else 'root')
    where.mkdir(parents=True, exist_ok=True)
    docs = whole_passes(docs)
    passes = []
    for n, doc in enumerate(docs, start=1):
        name = names[n - 1] if names else f'gremlins-out-pass-{n}.json'
        if doc is not None:
            (where / name).write_text(json.dumps(doc))
        passes.append(
            {
                'id': ids[n - 1] if ids else f'pass {n}',
                'report': name,
                'outcome': outcomes[n - 1]
                if outcomes
                else ('unknown' if doc is None else 'report'),
            }
        )
    doc = {'module': dir_, 'passes': passes}
    if mode is not None:
        doc['mode'] = mode
    if policy is not None:
        doc['timeout_policy'] = policy
    (where / 'manifest.json').write_text(json.dumps(doc))
    said = len(docs) if launch is None else launch
    opened = said if starts is None else starts
    (where / 'gremlins-out.json.times').write_text(
        f'#passes\t{said}\n'
        + ''.join(f'#start\t17.{n}\n#end\t18.{n}\n' for n in range(1, opened + 1))
    )
    inventory = where / 'gremlins-inventory.json'
    inventory.write_text(json.dumps(inventory_doc(docs, extra_inventory)))
    digest = hashlib.sha256(inventory.read_bytes()).hexdigest()
    ran = sum(
        1
        for doc in docs
        for fe in (doc or {}).get('files') or []
        for m in fe['mutations']
        if m['status'] in EXECUTED_STATUSES
    )
    args = ['--module', f'{dir_}={where / "manifest.json"}']
    if no_ledger:
        return args
    claimed = said if ledger is None else ledger
    recorded = []
    for n, entry in enumerate(passes, start=1):
        outcome = ledger_outcomes[n - 1] if ledger_outcomes else entry['outcome']
        report = where / entry['report']
        sealed = (
            hashlib.sha256(report.read_bytes()).hexdigest()
            if outcome == 'report' and report.is_file()
            else None
        )
        if outcome != 'pending':
            recorded.append((n, outcome, sealed))
    # A ledger claiming more passes than the manifest lists records an outcome for
    # each of them: the shortened pair is the manifest's, not the ledger's.
    recorded += [(n, 'report', None) for n in range(len(passes) + 1, claimed + 1)]
    supervisor = tmp / 'supervisor'
    supervisor.mkdir(parents=True, exist_ok=True)
    rec = supervisor / f'{dir_.replace("/", "=")}.ledger'
    rec.write_text(
        ledger_text(
            claimed,
            recorded,
            cover=cover,
            policy=ledger_policy or (policy if policy is not None else 'suite-product'),
            inventory=digest if seal else 'f' * 64,
            tests=ran if tests is None else tests,
        )
    )
    return [*args, '--ledger', f'{dir_}={rec}']


def run_merge(
    tmp: Path,
    modules: list[tuple[str, dict | None]],
    out_name: str = 'merged.json',
    modes: dict[str, str | None] | None = None,
    skip: tuple[str, ...] = (),
    policies: dict[str, str | None] | None = None,
):
    """Write each module's one-pass manifest (None = a pass that found no mutants) and merge.

    modes: {dir: mode} for the manifest, a value of None leaving the mode out.
    policies: {dir: timeout policy}, the same way.
    skip: module dirs passed as --skip-module (not run in this shard).
    """
    args = [arg for d in skip for arg in ('--skip-module', d)]
    for dir_, data in modules:
        mode = (modes or {}).get(dir_, 'per-package')
        policy = (policies or {}).get(dir_, 'min60-coef3')
        args += manifest(
            tmp,
            dir_,
            [data],
            mode=mode.strip() if mode else mode,
            policy=policy.strip() if policy else policy,
        )
    out = tmp / out_name
    proc = subprocess.run(
        [sys.executable, str(MERGE), '--out', str(out), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    merged = json.loads(out.read_text()) if proc.returncode == 0 and out.exists() else None
    return proc, merged


# ---------------------------------------------------------------------------
# gremlins-merge.py
# ---------------------------------------------------------------------------
def test_merge_takes_a_repo_of_nested_modules_with_no_root(tmp: Path) -> None:
    keyenc = result('github.com/cplieger/go/keyenc', [('k.go', [('KILLED', 'ARITHMETIC_BASE')])])
    jsonx = result('github.com/cplieger/go/jsonx', [('j.go', [('LIVED', 'INVERT_LOGICAL')])])
    proc, merged = run_merge(tmp, [('keyenc', keyenc), ('jsonx', jsonx)])
    check(
        "nested only: cplieger/go's modules merge with no root module",
        ok=proc.returncode == 0
        and merged is not None
        and [m['dir'] for m in merged['modules']] == ['keyenc', 'jsonx']
        and (merged['mutants_killed'], merged['mutants_lived']) == (1, 1)
        and sorted(f['file_name'] for f in merged['files']) == ['jsonx/j.go', 'keyenc/k.go'],
        detail=proc.stderr[-300:],
    )
    one, merged = run_merge(tmp, [('keyenc', keyenc)], out_name='one.json', skip=('jsonx',))
    check(
        'nested only: a one-module call merges that module and skips the rest',
        ok=one.returncode == 0 and merged is not None and merged['mutants_killed'] == 1,
        detail=one.stderr[-300:],
    )


def test_single_module_is_identity(tmp: Path) -> None:
    """A repo with no nested module must publish exactly what gremlins said.

    ~40 cplieger repos are single-module, so this is the path the merge
    takes almost every time: it must not shift a single number.
    """
    root = result(
        'github.com/cplieger/thing/v2',
        [
            (
                'thing.go',
                [
                    ('KILLED', 'ARITHMETIC_BASE'),
                    ('LIVED', 'CONDITIONALS_BOUNDARY'),
                    ('NOT COVERED', 'INVERT_LOOPCTRL'),
                    ('NOT VIABLE', 'INVERT_BWASSIGN'),
                ],
            ),
            ('other.go', [('KILLED', 'CONDITIONALS_NEGATION'), ('TIMED OUT', 'ARITHMETIC_BASE')]),
        ],
    )
    proc, merged = run_merge(tmp, [('.', root)])
    check('single module: merge succeeds', ok=proc.returncode == 0, detail=proc.stderr)
    if merged is None:
        return
    same = all(
        merged[k] == root[k]
        for k in (
            'go_module',
            'mutants_total',
            'mutants_killed',
            'mutants_lived',
            'mutants_not_viable',
            'mutants_not_covered',
            'mutator_statistics',
        )
    )
    check(
        'single module: counters unchanged',
        ok=same,
        detail=f'{ {k: merged[k] for k in ("mutants_total", "mutants_killed")} }',
    )
    check(
        'single module: efficacy unchanged',
        ok=abs(merged['test_efficacy'] - root['test_efficacy']) < 0.001,
        detail=f'{merged["test_efficacy"]} vs {root["test_efficacy"]}',
    )
    check(
        'single module: coverage unchanged',
        ok=abs(merged['mutations_coverage'] - root['mutations_coverage']) < 0.001,
        detail=f'{merged["mutations_coverage"]} vs {root["mutations_coverage"]}',
    )
    check(
        'single module: mutation positions preserved',
        ok=sorted(f['file_name'] for f in merged['files']) == ['other.go', 'thing.go'],
    )


def default_mutators_config(tmp: Path) -> tuple[str, ...]:
    """--config args for a config that runs gremlins' default mutators, as legacy rows did."""
    cfg = tmp / 'default-mutators.yaml'
    cfg.write_text('silent: false\n')
    return ('--config', str(cfg))


def name_modules(art: Path, dirs: tuple[str, ...] = ('.',)) -> None:
    """Give every attempt under ART the module rows gremlins-merge.py writes for it.

    These fixtures are raw gremlins documents, and the record is minted from what
    the merge wrote per module: its directory, every counter it reports, the
    budget its shards ran under and the supervisor ledger the host captured. The
    run step's own state record goes beside them, which is where the
    host-observed status of each module comes from.
    """
    for out in sorted(art.rglob('gremlins-out.json')):
        doc = json.loads(out.read_text())
        policy = doc.get('timeout_policy') or 'suite-product'
        doc['modules'] = merged_rows(dirs, doc, policy)
        out.write_text(json.dumps(doc))
        staged_states(out.parent, dirs)


def merged_rows(dirs: tuple[str, ...], counters: dict, policy: str = 'min60-coef3') -> list[dict]:
    """The module rows gremlins-merge.py writes into a result, one per directory of DIRS.

    Each carries every counter it reports and the supervisor ledger the host
    captured for that module, which is what the record is minted from.
    """
    return [
        {
            'dir': d,
            'timeout_policy': policy,
            **{
                f'mutants_{k}': counters.get(f'mutants_{k}', 0)
                for k in ('total', 'killed', 'lived', 'not_covered', 'not_viable', 'timed_out')
            },
            'ledger': {'passes': 1, 'rows': [[1, 'report']], 'cover': ['covered', 'set']},
        }
        for d in dirs
    ]


def staged_states(a: Path, dirs: tuple[str, ...] = ('.',)) -> None:
    """The run step's own state record beside a result: every module it saw end whole."""
    (a / 'gremlins-modules.json').write_text(
        json.dumps({'modules': [{'module': d, 'state': 'completed'} for d in dirs]})
    )


def staged_result(a: Path, dirs: tuple[str, ...] = ('.',), judged: int = 1) -> None:
    """The merged result and the module state record the run job uploads in an artifact."""
    (a / 'gremlins-out.json').write_text(
        json.dumps(
            {
                'files': [],
                'modules': merged_rows(dirs, {'mutants_total': judged, 'mutants_killed': judged}),
            }
        )
    )
    staged_states(a, dirs)


def done_of(times: str) -> set[tuple[str, str]]:
    """Every (file, position) a recorded `.times` holds a mutant completion for."""
    out = set()
    for line in times.splitlines():
        _, _, text = line.partition('\t')
        if m := COST_LINE.match(text):
            out.add((m.group(3), f'{m.group(4)}:{m.group(5)} {m.group(2)}'))
    return out


def grid_of(art: Path) -> str:
    """The shard job's matrix for the attempts staged under ART."""
    rows = []
    for meta_path in sorted(art.rglob('meta.json')):
        meta = json.loads(meta_path.read_text())
        row = {'repo': meta.get('repo'), 'attempt': meta.get('attempt')}
        if 'shards' in meta:
            row |= {'shard': int(meta['shard']), 'shards': int(meta['shards'])}
        rows.append(row)
    return json.dumps(rows)


def attempt_dir(art: Path, repo: str, attempt: int) -> Path:
    """Stage one downloaded attempt artifact: the directory AND its meta.json.

    The aggregate script attributes an attempt to a repo by reading the meta.json
    the artifact carries, never by parsing the directory name, because
    actions/download-artifact only creates that directory when more than one
    artifact matched its pattern. Fixtures must carry the file for the same reason
    the real upload does.
    """
    d = art / f'gremlins-{repo}-{attempt}'
    d.mkdir(parents=True)
    (d / 'meta.json').write_text(
        json.dumps({'repo': repo, 'attempt': str(attempt), 'sha': FIXTURE_SHA})
    )
    return d


def test_upstream_fixture_roundtrips(tmp: Path) -> None:
    """The recompute must reproduce a REAL gremlins document, not just ours.

    Values are gremlins v0.6.0's own internal/report/testdata/normal_output.json:
    4 killed, 3 lived, 2 not viable, 3 not covered -> 57.142857% efficacy, 70%
    coverage. If gremlins ever changes how it counts, this fails here rather
    than publishing a number nobody checked.
    """
    upstream = {
        'go_module': 'example.com/go/module',
        'test_efficacy': 57.14285714285714,
        'mutations_coverage': 70,
        'mutants_total': 9,
        'mutants_killed': 4,
        'mutants_lived': 3,
        'mutants_not_viable': 2,
        'mutants_not_covered': 3,
        'elapsed_time': 142.123,
        'mutator_statistics': {'arithmetic_base': 1, 'conditionals_boundary': 1},
        'files': [
            {
                'file_name': 'file1.go',
                'mutations': [
                    {'type': 'ARITHMETIC_BASE', 'status': 'KILLED', 'line': 1, 'column': 1},
                    {'type': 'CONDITIONALS_BOUNDARY', 'status': 'KILLED', 'line': 2, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'LIVED', 'line': 3, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'NOT COVERED', 'line': 4, 'column': 1},
                ],
            },
            {
                'file_name': 'file2.go',
                'mutations': [
                    {'type': 'ARITHMETIC_BASE', 'status': 'KILLED', 'line': 1, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'KILLED', 'line': 2, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'LIVED', 'line': 3, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'LIVED', 'line': 4, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'NOT COVERED', 'line': 5, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'NOT VIABLE', 'line': 6, 'column': 1},
                ],
            },
            {
                'file_name': 'file3.go',
                'mutations': [
                    {'type': 'ARITHMETIC_BASE', 'status': 'NOT COVERED', 'line': 1, 'column': 1},
                    {'type': 'ARITHMETIC_BASE', 'status': 'NOT VIABLE', 'line': 2, 'column': 1},
                ],
            },
        ],
    }
    # mutator_statistics is asserted separately by the self-check; strip it so
    # this case pins the counters and percentages only.
    del upstream['mutator_statistics']
    proc, merged = run_merge(tmp, [('.', upstream)], out_name='upstream.json')
    check('upstream fixture: merge succeeds', ok=proc.returncode == 0, detail=proc.stderr)
    if merged is None:
        return
    check(
        'upstream fixture: efficacy 57.14%',
        ok=abs(merged['test_efficacy'] - 57.14285714285714) < 0.001,
        detail=str(merged['test_efficacy']),
    )
    check(
        'upstream fixture: coverage 70%',
        ok=abs(merged['mutations_coverage'] - 70) < 0.001,
        detail=str(merged['mutations_coverage']),
    )
    check(
        'upstream fixture: total 9',
        ok=merged['mutants_total'] == 9,
        detail=str(merged['mutants_total']),
    )


def test_nested_module_is_measured_not_counted_uncovered(tmp: Path) -> None:
    """The envx defect, end to end.

    Root run: 5 killed / 1 lived of its own, plus a nested module's 4 files
    analysed and uncovered because a root `go test ./...` cannot run them.
    Nested run: the same code measured by its own suite, 4 killed.

    Merged, the nested mutants must count as killed (not as uncovered noise),
    the root's copies must be dropped exactly once, and paths must stay
    repo-relative.
    """
    root = result(
        'github.com/cplieger/envx/v2',
        [
            (
                'envx.go',
                [
                    ('KILLED', 'ARITHMETIC_BASE'),
                    ('KILLED', 'CONDITIONALS_BOUNDARY'),
                    ('KILLED', 'CONDITIONALS_NEGATION'),
                    ('KILLED', 'INVERT_LOOPCTRL'),
                    ('KILLED', 'INVERT_BWASSIGN'),
                    ('LIVED', 'ARITHMETIC_BASE'),
                ],
            ),
            ('yamlenv/yamlenv.go', [('NOT COVERED', 'ARITHMETIC_BASE')] * 3),
            ('yamlenv/parse.go', [('NOT COVERED', 'CONDITIONALS_BOUNDARY')]),
        ],
    )
    nested = result(
        'github.com/cplieger/envx/yamlenv/v2',
        [
            ('yamlenv.go', [('KILLED', 'ARITHMETIC_BASE')] * 3),
            ('parse.go', [('KILLED', 'CONDITIONALS_BOUNDARY')]),
        ],
    )
    check(
        'nested: root run alone reports 60% coverage (the defect)',
        ok=abs(root['mutations_coverage'] - 60.0) < 0.001,
        detail=str(root['mutations_coverage']),
    )

    proc, merged = run_merge(tmp, [('.', root), ('yamlenv', nested)], out_name='nested.json')
    check('nested: merge succeeds', ok=proc.returncode == 0, detail=proc.stderr)
    if merged is None:
        return
    check(
        'nested: merged coverage is 100% (no module-boundary uncovered)',
        ok=abs(merged['mutations_coverage'] - 100.0) < 0.001,
        detail=str(merged['mutations_coverage']),
    )
    check(
        'nested: merged efficacy is weighted, not averaged',
        ok=abs(merged['test_efficacy'] - 9 / 10 * 100) < 0.001,
        detail=str(merged['test_efficacy']),
    )
    check(
        'nested: killed = 5 root + 4 nested',
        ok=merged['mutants_killed'] == 9,
        detail=str(merged['mutants_killed']),
    )
    check(
        'nested: no uncovered mutants survive the merge',
        ok=merged['mutants_not_covered'] == 0,
        detail=str(merged['mutants_not_covered']),
    )
    names = sorted(f['file_name'] for f in merged['files'])
    check(
        'nested: paths stay repo-relative and unduplicated',
        ok=names == ['envx.go', 'yamlenv/parse.go', 'yamlenv/yamlenv.go'],
        detail=str(names),
    )
    dropped = {m['dir']: m['dropped_nested_mutations'] for m in merged['modules']}
    check(
        'nested: per-module split records the 4 dropped root copies',
        ok=dropped == {'.': 4, 'yamlenv': 0},
        detail=str(dropped),
    )


def test_nested_verdict_in_root_run_is_fatal(tmp: Path) -> None:
    """Dropping a nested file that carries a real verdict must fail loudly.

    The drop is only safe because an uncovered mutant is never executed. If a
    root run ever DOES kill a mutant in a nested module, silently dropping it
    would bias the number, so the attempt has to go red instead.
    """
    root = result(
        'github.com/cplieger/envx/v2',
        [
            ('envx.go', [('KILLED', 'ARITHMETIC_BASE')]),
            ('yamlenv/yamlenv.go', [('KILLED', 'ARITHMETIC_BASE')]),
        ],
    )
    nested = result(
        'github.com/cplieger/envx/yamlenv/v2',
        [
            ('yamlenv.go', [('KILLED', 'ARITHMETIC_BASE')]),
        ],
    )
    proc, _ = run_merge(tmp, [('.', root), ('yamlenv', nested)], out_name='verdict.json')
    check('nested verdict in root run: exits non-zero', ok=proc.returncode != 0)
    check(
        'nested verdict in root run: says which file and status',
        ok='yamlenv/yamlenv.go' in proc.stderr and 'KILLED' in proc.stderr,
        detail=proc.stderr[-300:],
    )
    check(
        'nested verdict in root run: blames the scope exclusion',
        ok='gremlins-scope.py' in proc.stderr,
        detail=proc.stderr[-300:],
    )


def test_inconsistent_input_is_fatal(tmp: Path) -> None:
    """A gremlins result whose own totals disagree with its mutant list.

    This is the schema-drift guard: it fires if a future gremlins version counts
    differently, instead of publishing a number derived from a formula that no
    longer matches the tool.
    """
    root = result(
        'github.com/cplieger/thing/v2',
        [
            ('thing.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'ARITHMETIC_BASE')]),
        ],
    )
    root['mutants_killed'] = 7
    proc, _ = run_merge(tmp, [('.', root)], out_name='inconsistent.json')
    check('inconsistent input: exits non-zero', ok=proc.returncode != 0)
    check(
        'inconsistent input: names the field',
        ok='mutants_killed' in proc.stderr,
        detail=proc.stderr[-300:],
    )


def test_missing_module_output_is_unmeasured_not_zero(tmp: Path) -> None:
    """gremlins v0.8.0 writes no file for a module with no mutant, and none for a lost one.

    internal/report/report.go:84-87 newReport returns no report for an empty mutant
    list, and Do (369-380) logs instead of writing.
    """
    root = result(
        'github.com/cplieger/thing/v2',
        [
            ('thing.go', [('KILLED', 'ARITHMETIC_BASE')]),
        ],
    )
    proc, merged = run_merge(tmp, [('.', root), ('tools', None)], out_name='missing.json')
    check(
        'missing module output: a module whose pass wrote no report fails the attempt, naming it',
        ok=proc.returncode != 0
        and merged is None
        and '[tools] pass 1' in proc.stderr
        and 'unmeasured, not zero' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )


def test_module_nested_in_nested(tmp: Path) -> None:
    """Three levels: each mutant must land in exactly one bucket."""
    root = result(
        'github.com/cplieger/thing/v2',
        [
            ('thing.go', [('KILLED', 'ARITHMETIC_BASE')]),
            ('a/a.go', [('NOT COVERED', 'ARITHMETIC_BASE')]),
            ('a/b/b.go', [('NOT COVERED', 'ARITHMETIC_BASE')]),
        ],
    )
    mid = result(
        'github.com/cplieger/thing/a/v2',
        [
            ('a.go', [('KILLED', 'ARITHMETIC_BASE')]),
            ('b/b.go', [('NOT COVERED', 'ARITHMETIC_BASE')]),
        ],
    )
    leaf = result(
        'github.com/cplieger/thing/a/b/v2',
        [
            ('b.go', [('KILLED', 'ARITHMETIC_BASE')]),
        ],
    )
    proc, merged = run_merge(tmp, [('.', root), ('a', mid), ('a/b', leaf)], out_name='deep.json')
    check('nested-in-nested: merge succeeds', ok=proc.returncode == 0, detail=proc.stderr)
    if merged is None:
        return
    names = sorted(f['file_name'] for f in merged['files'])
    check(
        'nested-in-nested: every file counted once',
        ok=names == ['a/a.go', 'a/b/b.go', 'thing.go'],
        detail=str(names),
    )
    check(
        'nested-in-nested: all three killed, none uncovered',
        ok=(merged['mutants_killed'], merged['mutants_not_covered']) == (3, 0),
        detail=f'{merged["mutants_killed"]}/{merged["mutants_not_covered"]}',
    )


def exclude_patterns(config: str) -> list[str]:
    """The quoted `unleash.exclude-files` entries of a gremlins config."""
    m = re.search(r'^  exclude-files:[ \t]*\n((?:(?:    .*|[ \t]*)\n)*)', config, re.MULTILINE)
    return re.findall(r"^    - '([^']*)'", m.group(1), re.MULTILINE) if m else []


def gremlins_scope(module_root: Path, config: Path | None = None) -> list[str]:
    """The files gremlins v0.6.0 mutates when run in module_root under CONFIG, by default
    module_root's own .gremlins.yaml (where the container's read-only bind places it).

    Mirrors internal/engine/engine.go Run: every non-test .go file under the
    module root, minus those whose module-relative path an exclude-files regexp
    matches (internal/exclusion/rules.go uses regexp.MatchString, unanchored).
    """
    patterns = [
        # Go's \x{h} escape is Python's \U form.
        re.compile(re.sub(r'\\x\{([0-9a-f]+)\}', lambda m: f'\\U{int(m[1], 16):08x}', p))
        for p in exclude_patterns((config or module_root / '.gremlins.yaml').read_text())
    ]
    out = []
    for p in sorted(module_root.rglob('*.go')):
        # Go's regexp reads a byte that is not UTF-8 as U+FFFD.
        rel = os.fsencode(p.relative_to(module_root).as_posix()).decode(errors='replace')
        if rel.startswith('.git/') or rel.endswith('_test.go'):
            continue
        if not any(r.search(rel) for r in patterns):
            out.append(rel)
    return out


def animap_fixture(repo: Path) -> None:
    """A root module importing an in-tree nested module through a replace (animap's shape)."""
    files = {
        'go.mod': (
            'module github.com/cplieger/animap\n\ngo 1.26\n\n'
            'require github.com/cplieger/animap/mapread v0.0.0\n\n'
            'replace github.com/cplieger/animap/mapread => ./mapread\n'
        ),
        'animap.go': 'package animap\n',
        'animap_test.go': 'package animap\n',
        'cmd/animap/main.go': 'package main\n',
        'cmd/animap/verify.go': 'package main\n\nimport _ "github.com/cplieger/animap/mapread"\n',
        'mapreader/reader.go': 'package mapreader\n',
        'mapread/go.mod': 'module github.com/cplieger/animap/mapread\n\ngo 1.26\n',
        'mapread/encode.go': 'package mapread\n',
        'mapread/decode.go': 'package mapread\n',
        'mapread/encode_test.go': 'package mapread\n',
        'static/ui/go.mod': 'module github.com/cplieger/animap/static/ui\n\ngo 1.26\n',
        'static/ui/ui.go': 'package ui\n',
    }
    commit_fixture(repo, files)


def commit_fixture(repo: Path, files: dict[str, str], message: str = 'fixture') -> str:
    """Write files into the git repo at repo (created when missing), commit them, return the SHA."""
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    git = ['git', '-C', str(repo), '-c', 'user.name=t', '-c', 'user.email=t@t']
    if not (repo / '.git').exists():
        subprocess.run(['git', 'init', '-q', str(repo)], check=True)
    subprocess.run([*git, 'add', '--', *files], check=True)
    subprocess.run([*git, 'commit', '-qm', message], check=True)
    return subprocess.run(
        [*git, 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True
    ).stdout.strip()


def run_scope(
    target: Path, *modules: str, config: Path = CENTRAL, excludes: tuple[str, ...] = ()
) -> subprocess.CompletedProcess:
    """gremlins-scope.py over the modules of the tree TARGET, each config written to
    <TARGET>.config/<index>/ and then placed at TARGET/<module>/.gremlins.yaml, where
    gremlins-container.sh's read-only bind shows it to the container."""
    out = target.with_name(f'{target.name}.config')
    shutil.rmtree(out, ignore_errors=True)
    for i in range(len(modules)):
        (out / str(i)).mkdir(parents=True)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCOPE),
            '--config',
            str(config),
            '--out-dir',
            str(out),
            *(f'--slot={d}={i}' for i, d in enumerate(modules)),
            *(f'--exclude-dir={d}' for d in excludes),
            '--',
            *modules,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        for i, d in enumerate(modules):
            (target / d).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(out / str(i) / '.gremlins.yaml', target / d / '.gremlins.yaml')
    return proc


def prepared_scope(tmp: Path, slot: int, module: str) -> list[str]:
    """What gremlins mutates in the prepared MODULE at SLOT: the pinned tree under the
    config gremlins-prepare.sh wrote to prep/config/<slot>/.

    The tree is extracted from tmp/source the way gremlins-container.sh builds work/<slot>,
    at the sha the prepare step reported, because the clone carries no working tree of the
    measured repository at all and its HEAD is still the default branch.
    """
    sha = dict(line.split('=', 1) for line in (tmp / 'github-output').read_text().splitlines())[
        'sha'
    ]
    tree = tmp / f'archived-{slot}'
    shutil.rmtree(tree, ignore_errors=True)
    tree.mkdir(parents=True)
    archive = subprocess.run(
        ['git', '-C', str(tmp / 'source'), 'archive', sha],
        capture_output=True,
        check=True,
    ).stdout
    subprocess.run(['tar', '-x', '-C', str(tree)], input=archive, check=True)
    return gremlins_scope(tree / module, tmp / 'prep' / 'config' / str(slot) / '.gremlins.yaml')


def prepare(
    tmp: Path,
    repo: str,
    *args: str,
    extra_env: dict[str, str] | None = None,
    owner: str = 'cplieger',
    full: str | None = None,
) -> tuple[subprocess.CompletedProcess, dict]:
    """Run gremlins-prepare.sh as OWNER's ci from a ci-checkout-shaped tmp, cloning
    tmp/src/<repo>.git; FULL replaces the OWNER/REPO argument.

    git's url.insteadOf sends the script's own https://github.com/<OWNER>/ URL
    to the local bare repo, and the other known owner's to a missing one, so the
    script runs exactly as the jobs call it and a clone under the wrong owner fails.
    Returns the process and the GITHUB_OUTPUT it wrote.
    """
    for name, dest in (('scripts', HERE), ('configs', CENTRAL.parent)):
        if not (tmp / name).exists():
            (tmp / name).symlink_to(dest)
    (tmp / 'gitconfig').write_text(
        ''.join(
            f'[url "file://{tmp}/{"src" if o == owner else "elsewhere"}/"]\n'
            f'\tinsteadOf = https://github.com/{o}/\n'
            for o in ('cplieger', 'escarcelle')
        )
    )
    out = tmp / 'github-output'
    out.write_text('')
    env = {
        **os.environ,
        'GIT_CONFIG_GLOBAL': str(tmp / 'gitconfig'),
        'GIT_CONFIG_NOSYSTEM': '1',
        'GITHUB_OUTPUT': str(out),
        'GITHUB_REPOSITORY_OWNER': owner,
        'GITHUB_REPOSITORY': f'{owner}/ci',
        **(extra_env or {}),
    }
    proc = subprocess.run(
        ['bash', str(PREPARE), f'{owner}/{repo}' if full is None else full, *args],
        cwd=tmp,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, dict(line.split('=', 1) for line in out.read_text().splitlines())


def publish_fixture(tmp: Path, repo: str, work: Path) -> None:
    """Make the fixture repo at work the bare tmp/src/<repo>.git that prepare clones."""
    (tmp / 'src').mkdir(exist_ok=True)
    subprocess.run(
        ['git', 'clone', '-q', '--bare', str(work), str(tmp / 'src' / f'{repo}.git')], check=True
    )


def nested_only_fixture(work: Path, modules: list[str], *, root: bool) -> None:
    """A repository of nested Go modules, as cplieger/go is, with a root module too when ROOT."""
    work.mkdir(parents=True)

    def run(*a: str) -> None:
        subprocess.run(['git', '-C', str(work), *a], check=True, capture_output=True)

    run('init', '-q')
    (work / 'README.md').write_text('fixture\n')
    if root:
        (work / 'go.mod').write_text('module example.com/r\n\ngo 1.26\n')
        (work / 'r.go').write_text('package r\n')
    for m in modules:
        (work / m).mkdir(parents=True)
        (work / m / 'go.mod').write_text(f'module example.com/go/{m}\n\ngo 1.26\n')
        (work / m / 'm.go').write_text('package m\n\nfunc One() int { return 1 }\n')
    run('add', '.')
    run('-c', 'user.email=t@t', '-c', 'user.name=t', 'commit', '-qm', 'fixture')


def test_prepare_clones_the_repository_of_the_running_ci_s_owner(tmp: Path) -> None:
    work = tmp / 'work'
    nested_only_fixture(work, [], root=True)
    publish_fixture(tmp, 'r', work)
    for owner in ('cplieger', 'escarcelle'):
        shutil.rmtree(tmp / 'source', ignore_errors=True)
        proc, outputs = prepare(tmp, 'r', owner=owner)
        check(
            f'prepare owner: run as {owner}, it clones {owner}/r and measures it',
            ok=proc.returncode == 0 and outputs.get('modules') == '.',
            detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
        )
    for owner, words in (
        ('evil', 'names evil, which is not one of the known owners cplieger, escarcelle'),
        ('', 'is empty, so the owner whose repositories this serves is unknown'),
    ):
        shutil.rmtree(tmp / 'source', ignore_errors=True)
        proc, outputs = prepare(tmp, 'r', owner=owner, extra_env={'GITHUB_REPOSITORY': ''})
        check(
            f'prepare owner: a run as {owner or "no owner"} is refused before any clone, '
            'naming GITHUB_REPOSITORY_OWNER',
            ok=proc.returncode == 2
            and f'::error::GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY) {words}' in proc.stderr
            and not (tmp / 'source').exists()
            and outputs == {},
            detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
        )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    subprocess.run(
        ['git', 'clone', '-q', '--no-checkout', str(work), str(tmp / 'source')], check=True
    )
    proc, outputs = prepare(tmp, 'r', extra_env={'SOURCE_READY': '1'})
    check(
        "prepare owner: the caller's own checkout is measured with nothing cloned",
        ok=proc.returncode == 0 and outputs.get('modules') == '.',
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )
    proc, outputs = prepare(tmp, 'r', owner='evil', extra_env={'SOURCE_READY': '1'})
    check(
        "prepare owner: a third owner's call is refused even from the caller's own checkout",
        ok=proc.returncode == 2
        and '::error::GITHUB_REPOSITORY_OWNER (or GITHUB_REPOSITORY) names evil' in proc.stderr
        and outputs == {},
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    for full in (
        'cplieger/../../github/docs',
        'cplieger/../x',
        'cplieger/a/b',
        'cplieger/..',
        'cplieger/.',
        'cplieger/',
        '',
        'escarcelle/r',
        'r',
    ):
        proc, outputs = prepare(tmp, 'r', full=full)
        words = (
            '1: full'
            if full == ''
            else f'::error::{full} is not <owner>/<name> under cplieger, the owner this ci serves'
        )
        check(
            f'prepare owner: {full!r} is not one repository of the running owner, so it is '
            'refused with no clone',
            ok=proc.returncode != 0
            and words in proc.stderr
            and not (tmp / 'source').exists()
            and outputs == {},
            detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
        )


def test_prepare_seeds_the_root_only_when_it_has_a_go_mod(tmp: Path) -> None:
    for repo, root, want in (('go', False, 'jsonx keyenc'), ('knell', True, '. jsonx keyenc')):
        work = tmp / f'work-{repo}'
        nested_only_fixture(work, ['keyenc', 'jsonx'], root=root)
        publish_fixture(tmp, repo, work)
        shutil.rmtree(tmp / 'source', ignore_errors=True)
        proc, outputs = prepare(tmp, repo)
        check(
            f'prepare seeding: {repo} ({"a" if root else "no"} root go.mod) measures {want}',
            ok=proc.returncode == 0 and outputs.get('modules') == want,
            detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
        )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    one, got = prepare(tmp, 'go', extra_env={'GREMLINS_MODULE': 'keyenc'})
    check(
        'prepare seeding: a one-module call on a nested-only repo measures that module and lists '
        'the others untested, with no root among them',
        ok=one.returncode == 0
        and got.get('modules') == 'keyenc'
        and got.get('untested') == 'jsonx',
        detail=f'rc={one.returncode} {got!r} {one.stderr[-300:]}',
    )
    work = tmp / 'work-none'
    nested_only_fixture(work, [], root=False)
    publish_fixture(tmp, 'none', work)
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    none, _ = prepare(tmp, 'none')
    check(
        'prepare seeding: a repo with no Go module fails, naming it',
        ok=none.returncode != 0 and 'none has no Go module to measure' in none.stdout,
        detail=f'rc={none.returncode} {none.stdout[-300:]} {none.stderr[-300:]}',
    )
    work = tmp / 'work-goless'
    nested_only_fixture(work, ['keyenc'], root=True)
    commit_fixture(work, {'empty/go.mod': 'module example.com/r/empty\n\ngo 1.26\n'}, 'goless')
    publish_fixture(tmp, 'goless', work)
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    goless, outputs = prepare(tmp, 'goless')
    check(
        'prepare seeding: the discovery log names the directories it skips and measures through '
        'gha_say, as the pruned and measured lines beside it do',
        ok=goless.returncode == 0
        and '- skip: empty (no tracked .go files' in goless.stdout
        and '- modules to measure: . keyenc' in goless.stdout,
        detail=f'rc={goless.returncode} {outputs!r} {goless.stdout[-400:]}',
    )
    work = tmp / 'work-spaced'
    nested_only_fixture(work, ['my mod'], root=False)
    publish_fixture(tmp, 'spaced', work)
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    spaced, outputs = prepare(tmp, 'spaced')
    refused = json.loads(outputs.get('refused') or 'null')
    check(
        'prepare seeding: a nested-only repo whose every module dir is refused fails, '
        'writing the refused dir for its record',
        ok=spaced.returncode != 0
        and (outputs.get('modules'), outputs.get('untested')) == ('', '')
        and isinstance(refused, list)
        and [r.get('dir') for r in refused] == ['my mod']
        and 'has no Go module to measure' not in spaced.stdout,
        detail=f'rc={spaced.returncode} {outputs!r} {spaced.stdout[-300:]}',
    )
    (tmp / 'hostile').mkdir()
    hostile, _ = prepare(tmp / 'hostile', 'go##[error]x')
    log = hostile.stdout + hostile.stderr
    check(
        'prepare seeding: a repo argument that is no repository name is refused before any '
        'clone, inside one annotation line, so it reaches the log as no command of its own',
        ok=hostile.returncode == 2
        and hostile.stdout == ''
        and hostile.stderr
        == '::error::cplieger/go##[error]x is not <owner>/<name> under cplieger, the owner '
        'this ci serves\n'
        and not (tmp / 'hostile' / 'source').exists(),
        detail=f'rc={hostile.returncode} {log[-400:]!r}',
    )


def test_prepare_measures_the_callers_own_checkout(tmp: Path) -> None:
    """A call for the calling repository hands prepare that repository's own checkout.

    Nothing is published at tmp/src and source/ keeps no remote, so a clone or a
    fetch would fail here: the measurement proves prepare attempts neither. That
    is all a private repository's checkout can offer, because it keeps no
    credential for a second git call.
    """
    work = tmp / 'work'
    nested_only_fixture(work, ['keyenc'], root=True)
    sha = subprocess.run(
        ['git', '-C', str(work), 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True
    ).stdout.strip()
    subprocess.run(['git', 'clone', '-q', str(work), str(tmp / 'source')], check=True)
    subprocess.run(
        ['git', '-C', str(tmp / 'source'), 'remote', 'remove', 'origin'],
        check=True,
        capture_output=True,
    )
    proc, outputs = prepare(tmp, 'knell', extra_env={'SOURCE_READY': '1', 'PLANNED_SHA': sha})
    check(
        "prepare source: the caller's own checkout measures the pinned commit, cloning and "
        'fetching nothing',
        ok=proc.returncode == 0
        and outputs.get('sha') == sha
        and outputs.get('modules') == '. keyenc',
        detail=f'rc={proc.returncode} {outputs!r} {proc.stdout[-300:]} {proc.stderr[-300:]}',
    )
    shutil.rmtree(tmp / 'source')
    missing, outputs = prepare(tmp, 'knell', extra_env={'SOURCE_READY': '1'})
    check(
        'prepare source: a call told the source is ready with no checkout at source/ refuses it',
        ok=missing.returncode == 2
        and 'source/ holds no checkout' in missing.stdout
        and not outputs,
        detail=f'rc={missing.returncode} {outputs!r} {missing.stdout[-300:]}',
    )
    subprocess.run(['git', 'clone', '-q', str(work), str(tmp / 'source')], check=True)
    subprocess.run(
        ['git', '-C', str(tmp / 'source'), 'remote', 'remove', 'origin'],
        check=True,
        capture_output=True,
    )
    head, outputs = prepare(tmp, 'knell', extra_env={'SOURCE_READY': '1'})
    check(
        "prepare source: with no commit pinned, the checkout's own HEAD is the commit measured, "
        'which is the arm the plan job takes',
        ok=head.returncode == 0
        and outputs.get('sha') == sha
        and outputs.get('modules') == '. keyenc',
        detail=f'rc={head.returncode} {outputs!r} {head.stdout[-300:]} {head.stderr[-300:]}',
    )


def test_prepare_scopes_root_run_off_nested_module(tmp: Path) -> None:
    """The animap failure, through gremlins-prepare.sh's own discovery and config sync.

    The root tests compile mapread/*.go through the replace, so a root run that
    mutates them records real verdicts the merge must refuse. The root's
    gremlins scope has to stop at the nested module's directory, and at the
    static/ui module discovery prunes and so never measures.
    """
    check('prepare: scripts/gremlins-prepare.sh exists', ok=PREPARE.exists())
    (tmp / 'work').mkdir()
    animap_fixture(tmp / 'work')
    publish_fixture(tmp, 'animap', tmp / 'work')
    proc, outputs = prepare(tmp, 'animap')
    head = subprocess.run(
        ['git', '-C', str(tmp / 'work'), 'rev-parse', 'HEAD'],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    check(
        'prepare scope: measures the root and mapread, not the pruned module, at the head',
        ok=proc.returncode == 0
        and outputs
        == {
            'sha': head,
            'modules': '. mapread',
            'untested': '',
            'refused': '[]',
            # The central config sets neither scalar, so the run is given
            # gremlins' own default build and the whole-module selection.
            'tags': '',
            'coverpkg': '',
        },
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )
    if proc.returncode != 0:
        return
    for module, want in (('mapread', 'mapread'), ('.', '.')):
        shutil.rmtree(tmp / 'source')
        one, got = prepare(tmp, 'animap', extra_env={'GREMLINS_MODULE': module})
        check(
            f'prepare scope: the module input {module!r} measures that module alone',
            ok=one.returncode == 0
            and got.get('modules') == want
            and got.get('untested') == ' '.join(d for d in ('.', 'mapread') if d != want),
            detail=f'rc={one.returncode} {got!r} {one.stderr[-300:]}',
        )
    shutil.rmtree(tmp / 'source')
    bad, _ = prepare(tmp, 'animap', extra_env={'GREMLINS_MODULE': 'nope'})
    check(
        'prepare scope: a module input naming no measurable module fails',
        ok=bad.returncode != 0 and 'the module input names no measurable Go module' in bad.stdout,
        detail=f'rc={bad.returncode} {bad.stdout[-300:]}',
    )
    shutil.rmtree(tmp / 'source')
    proc, _ = prepare(tmp, 'animap')
    check(
        'prepare scope: a repo with a root module and a nested one prepares',
        ok=proc.returncode == 0,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    git_config = (tmp / 'source' / '.git' / 'config').read_text()
    check(
        'prepare scope: no auth header is written into the clone',
        ok='extraheader' not in git_config,
    )
    root_scope = prepared_scope(tmp, 0, '.')
    check(
        'prepare scope: the root run mutates no file of the nested module',
        ok=root_scope == ['animap.go', 'cmd/animap/verify.go', 'mapreader/reader.go'],
        detail=str(root_scope),
    )
    check(
        'prepare scope: the pruned module gets no config of its own',
        ok=sorted(p.name for p in (tmp / 'prep' / 'config').iterdir()) == ['0', '1'],
    )
    nested_scope = prepared_scope(tmp, 1, 'mapread')
    check(
        'prepare scope: the nested run still mutates its own files',
        ok=nested_scope == ['decode.go', 'encode.go'],
        detail=str(nested_scope),
    )
    check(
        'prepare scope: a leaf module gets the central config unchanged',
        ok=(tmp / 'prep' / 'config' / '1' / '.gremlins.yaml').read_text() == CENTRAL.read_text(),
    )


def test_prepare_refuses_a_module_entry_key_refuses_and_measures_the_rest(tmp: Path) -> None:
    """mutation_cost.entry_key's rule, as Stryker's discover applies it: refused, named, excluded."""
    (tmp / 'work').mkdir()
    animap_fixture(tmp / 'work')
    odd = 'odd dir:x'
    # A name that is not UTF-8: byte 0xff, surrogateescaped as a str path.
    raw = 'raw\udcffdir'
    commit_fixture(
        tmp / 'work',
        {
            **{
                f'{d}/go.mod': f'module example.com/{n}\n\ngo 1.26\n'
                for d, n in ((odd, 'odd'), (raw, 'raw'))
            },
            **{f'{d}/{n}.go': f'package {n}\n' for d, n in ((odd, 'odd'), (raw, 'raw'))},
        },
    )
    publish_fixture(tmp, 'animap', tmp / 'work')
    proc, outputs = prepare(tmp, 'animap')
    refused = json.loads(outputs.get('refused') or 'null')
    check(
        'prepare refused: the other modules are measured and each refused one is listed with its reason',
        ok=proc.returncode == 0
        and outputs.get('modules') == '. mapread'
        and refused
        == [
            {
                'dir': odd,
                'reason': f'directory {odd!r} is not a relative path of [A-Za-z0-9._-] names',
            },
            {'dir': 'raw\\xffdir', 'reason': "directory 'raw\\\\xffdir' is not UTF-8"},
        ],
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )
    check(
        'prepare refused: the refusal is an error annotation naming the dir',
        ok=f'::error::animap: directory {odd!r} is not a relative path'
        in proc.stdout + proc.stderr,
        detail=(proc.stdout + proc.stderr)[-400:],
    )
    if proc.returncode != 0:
        return
    root_scope = prepared_scope(tmp, 0, '.')
    check(
        'prepare refused: the root run mutates no file of the refused module',
        ok=root_scope == ['animap.go', 'cmd/animap/verify.go', 'mapreader/reader.go'],
        detail=str(root_scope),
    )
    shutil.rmtree(tmp / 'source')
    one, got = prepare(tmp, 'animap', extra_env={'GREMLINS_MODULE': 'mapread'})
    check(
        'prepare refused: a one-module call lists no refusal of a dir it does not test',
        ok=one.returncode == 0 and got.get('refused') == '[]' and got.get('modules') == 'mapread',
        detail=f'rc={one.returncode} {got!r}',
    )


def test_scope_excludes_every_deeper_module(tmp: Path) -> None:
    """Containment at every level, with '.' escaped so a dotted dir matches only itself."""
    for d in ('a.b/c', 'tools'):
        (tmp / d).mkdir(parents=True)
    proc = run_scope(tmp, '.', 'a.b', 'a.b/c', 'tools')
    check('scope nesting: succeeds', ok=proc.returncode == 0, detail=proc.stderr[-300:])
    if proc.returncode != 0:
        return
    central = exclude_patterns(CENTRAL.read_text())
    added = {
        d: [
            p
            for p in exclude_patterns((tmp / d / '.gremlins.yaml').read_text())
            if p not in central
        ]
        for d in ('.', 'a.b', 'a.b/c', 'tools')
    }
    check(
        'scope nesting: each copy adds exactly its deeper modules',
        ok=added
        == {'.': [r'^a\.b/', r'^a\.b/c/', '^tools/'], 'a.b': ['^c/'], 'a.b/c': [], 'tools': []},
        detail=str(added),
    )
    root = [re.compile(p) for p in added['.']]
    check(
        'scope nesting: a dotted dir does not swallow its look-alikes',
        ok=not any(r.search(f) for r in root for f in ('aXb/x.go', 'x/a.b/y.go', 'toolsx/z.go')),
    )
    check(
        'scope nesting: the central entries all survive',
        ok=all(p in exclude_patterns((tmp / '.gremlins.yaml').read_text()) for p in central),
    )


def test_scope_excludes_an_unmeasured_module(tmp: Path) -> None:
    """An --exclude-dir module is cut from every outer module and gets no copy."""
    (tmp / 'x' / 'static' / 'y').mkdir(parents=True)
    proc = run_scope(tmp, '.', 'x', excludes=('x/static/y',))
    check('scope unmeasured: succeeds', ok=proc.returncode == 0, detail=proc.stderr[-300:])
    if proc.returncode != 0:
        return
    central = exclude_patterns(CENTRAL.read_text())
    added = {
        d: [
            p
            for p in exclude_patterns((tmp / d / '.gremlins.yaml').read_text())
            if p not in central
        ]
        for d in ('.', 'x')
    }
    check(
        'scope unmeasured: each outer copy excludes it',
        ok=added == {'.': ['^x/', '^x/static/y/'], 'x': ['^static/y/']},
        detail=str(added),
    )
    check(
        'scope unmeasured: it gets no config of its own',
        ok=not (tmp / 'x' / 'static' / 'y' / '.gremlins.yaml').exists(),
    )


def test_scope_takes_a_dash_dir_as_a_module(tmp: Path) -> None:
    """Discover's charset admits a leading '-'; it must reach the script as a dir, not an option."""
    (tmp / '-h').mkdir()
    proc = run_scope(tmp, '.', '-h')
    written = proc.returncode == 0 and (tmp / '-h' / '.gremlins.yaml').is_file()
    check(
        'scope dash dir: succeeds and writes -h/.gremlins.yaml',
        ok=written,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    if not written:
        return
    check(
        'scope dash dir: the root copy excludes it',
        ok='^-h/' in exclude_patterns((tmp / '.gremlins.yaml').read_text()),
    )
    work = tmp / 'work'
    commit_fixture(
        work,
        {
            'go.mod': 'module example.com/dash\n',
            'dash.go': 'package dash\n',
            '-h/go.mod': 'module example.com/dash/h\n',
            '-h/h.go': 'package h\n',
        },
    )
    publish_fixture(tmp, 'dash', work)
    proc, outputs = prepare(tmp, 'dash')
    check(
        'scope dash dir: prepare discovers it and scopes it as a dir',
        ok=proc.returncode == 0
        and outputs.get('modules') == '. -h'
        and (tmp / 'prep' / 'config' / '1' / '.gremlins.yaml').is_file()
        and '^-h/'
        in exclude_patterns((tmp / 'prep' / 'config' / '0' / '.gremlins.yaml').read_text()),
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )


def test_prepare_pins_a_shard_to_its_plan(tmp: Path) -> None:
    """A shard clones the commit its plan sized and mutates its files; the plan job the head."""
    work = tmp / 'work'
    sized = commit_fixture(
        work,
        {
            'go.mod': 'module example.com/pin\n',
            'pin.go': 'package pin\n',
            'a/a.go': 'package a\n',
            'b/b.go': 'package b\n',
        },
    )
    head = commit_fixture(work, {'c/c.go': 'package c\n'}, message='after the plan')
    publish_fixture(tmp, 'pin', work)
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'pin',
                'sha': sized,
                'shards': 2,
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'workers': 4,
                        'setup_secs': 1.0,
                        'shards': [1, 2],
                        'packages': {},
                        'files': {
                            f: {'runnable': 1, 'prior_secs': 1.0, 'shard': n}
                            for f, n in (('pin.go', 1), ('a/a.go', 1), ('b/b.go', 2))
                        },
                    }
                },
            }
        )
    )
    proc, outputs = prepare(tmp, 'pin', str(plan), '2')
    check(
        'prepare pin: a shard resolves the commit its plan sized and materialises no working '
        'tree of it',
        ok=proc.returncode == 0
        and outputs.get('sha') == sized
        and sorted(p.name for p in (tmp / 'source').iterdir()) == ['.git'],
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )
    if proc.returncode == 0:
        check(
            'prepare pin: the shard mutates only the files its plan gives it',
            ok=prepared_scope(tmp, 0, '.') == ['b/b.go'],
            detail=str(prepared_scope(tmp, 0, '.')),
        )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    proc, outputs = prepare(tmp, 'pin')
    check(
        'prepare pin: the plan job measures the head, whole',
        ok=proc.returncode == 0
        and outputs.get('sha') == head
        and prepared_scope(tmp, 0, '.') == ['a/a.go', 'b/b.go', 'c/c.go', 'pin.go'],
        detail=f'rc={proc.returncode} {outputs!r} {proc.stderr[-300:]}',
    )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    proc, _ = prepare(tmp, 'pin', str(plan))
    check(
        'prepare pin: a plan without its shard fails before cloning',
        ok=proc.returncode != 0 and not (tmp / 'source').exists(),
        detail=proc.stderr[-300:],
    )


def test_prepare_clones_anonymously(tmp: Path) -> None:
    """The clone and the plan fetch carry no auth header, even with GH_TOKEN set."""
    work = tmp / 'work'
    sized = commit_fixture(
        work, {'go.mod': 'module example.com/anon\n', 'anon.go': 'package anon\n'}
    )
    publish_fixture(tmp, 'anon', work)
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'anon',
                'sha': sized,
                'shards': 1,
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'workers': 4,
                        'setup_secs': 1.0,
                        'shards': [1],
                        'packages': {},
                        'files': {'anon.go': {'runnable': 1, 'prior_secs': 1.0, 'shard': 1}},
                    }
                },
            }
        )
    )
    log = tmp / 'seen.log'
    bindir = tmp / 'bin'
    bindir.mkdir()
    (bindir / 'git').write_text(
        '#!/usr/bin/env bash\n'
        'h=no; case "$*" in *extraheader*|*AUTHORIZATION*) h=yes;; esac\n'
        'sub=; for a in "$@"; do case "$a" in clone|fetch|checkout|rev-parse|ls-files) sub=$a; break;; esac; done\n'
        f'printf "git %s header=%s\\n" "$sub" "$h" >>{str(log)!r}\n'
        f'exec {shutil.which("git")!r} "$@"\n'
    )
    (bindir / 'git').chmod(0o755)
    proc, outputs = prepare(
        tmp,
        'anon',
        str(plan),
        '1',
        extra_env={'PATH': f'{bindir}:{os.environ["PATH"]}', 'GH_TOKEN': 'stand-in-credential'},
    )
    seen = log.read_text().splitlines() if log.exists() else []
    check(
        'prepare anonymous: the clone and the plan fetch run without a header',
        ok=proc.returncode == 0
        and outputs.get('sha') == sized
        and 'git clone header=no' in seen
        and 'git fetch header=no' in seen
        and not any('header=yes' in line for line in seen),
        detail=f'rc={proc.returncode} {seen} {proc.stderr[-300:]}',
    )
    git_config = (tmp / 'source' / '.git' / 'config').read_text() if proc.returncode == 0 else ''
    check(
        'prepare anonymous: the clone records no credential',
        ok=proc.returncode == 0 and 'stand-in-credential' not in git_config,
    )


# ---------------------------------------------------------------------------
# configs/gremlins.yaml: only keys gremlins reads
# ---------------------------------------------------------------------------
# The keys gremlins v0.8.0 lets a config file set: internal/configuration/
# unknownkeys.go knownKeys, which is configuration.go's key constants less
# UnleashMutantKey, plus MutantTypeEnabledKey per mutator.Types. unleash.mutant is
# a flag only, so a config file setting it is refused and it stays out of this
# table. v0.8.0 refuses a config file with an unknown key itself (Init ->
# checkConfigFile) and its published schema sets additionalProperties false, so
# this table is no longer the only gate, only the one that fails in CI rather than
# in a weekly run.
GREMLINS_LAYOUT = {
    'silent': None,
    'unleash': {
        'dry-run': None,
        'output-statuses': None,
        'output': None,
        'tags': None,
        'coverpkg': None,
        'workers': None,
        'test-cpu': None,
        'timeout-coefficient': None,
        'integration': None,
        'exclude-files': None,
        'diff': None,
        'timeout-min': None,
        'coverage-profile': None,
        'coverage-elapsed': None,
        'output-diff-statuses': None,
        'ci-output': None,
        'coverage-profile-out': None,
        'cross-package': None,
        'fail-on': None,
        'map-workers': None,
        'test-memory-limit': None,
        'test-selection': None,
        'timeout-max': None,
        'threshold': {'efficacy': None, 'mutant-coverage': None},
    },
    'mutants': {name: {'enabled': None} for name in gremlins_aggregate.GREMLINS_MUTATORS},
}


def unread_keys(config: object, layout: dict, prefix: str = '') -> list[str]:
    """Dotted paths in config that gremlins never reads under layout."""
    if not isinstance(config, dict):
        return []
    out = []
    for key, value in config.items():
        path = f'{prefix}{key}'
        if key not in layout:
            out.append(path)
        elif isinstance(layout[key], dict):
            out += unread_keys(value, layout[key], f'{path}.')
    return out


def test_central_config_keys_are_read(tmp: Path) -> None:
    pinned = re.search(r'^\s*GREMLINS_VERSION: (\S+)$', REPO_WORKFLOW.read_text(), re.MULTILINE)
    check(
        'central config: the key table matches the pinned gremlins',
        ok=bool(pinned) and pinned.group(1) == 'v0.8.0',
        detail=f'workflow pins {pinned and pinned.group(1)}: re-check GREMLINS_LAYOUT and '
        'gremlins-aggregate.GREMLINS_MUTATORS against that release, then update the pin here',
    )
    config = gremlins_aggregate.load_config(CENTRAL.read_text())
    unread = unread_keys(config, GREMLINS_LAYOUT)
    check('central config: every key is one gremlins reads', ok=not unread, detail=str(unread))
    entries = (config.get('mutants') or {}).values()
    check(
        'central config: every mutants entry sets a bool enabled',
        ok=all(isinstance(e, dict) and isinstance(e.get('enabled'), bool) for e in entries),
    )
    enabled = gremlins_aggregate.enabled_mutators(config)
    check(
        'central config: gremlins runs every mutator type',
        ok=enabled == set(gremlins_aggregate.GREMLINS_MUTATORS),
        detail=f'off: {sorted(set(gremlins_aggregate.GREMLINS_MUTATORS) - enabled)}',
    )
    nested = gremlins_aggregate.load_config(
        'unleash:\n  mutants:\n    invert-logical:\n      enabled: true\n'
    )
    check(
        'central config: a mutants block nested under unleash is caught',
        ok=unread_keys(nested, GREMLINS_LAYOUT) == ['unleash.mutants']
        and gremlins_aggregate.enabled_mutators(nested) == gremlins_aggregate.DEFAULT_MUTATORS,
    )


def test_scope_refuses_what_it_cannot_scope(tmp: Path) -> None:
    (tmp / 'sub').mkdir()
    bare = tmp / 'bare.yaml'
    bare.write_text('unleash:\n  threshold:\n    efficacy: 0\n')
    proc = run_scope(tmp, '.', 'sub', config=bare)
    check(
        'scope refusal: a config without one exclude-files anchor exits non-zero',
        ok=proc.returncode != 0 and 'exclude-files' in proc.stderr,
        detail=proc.stderr[-300:],
    )
    proc = run_scope(tmp, '.', 'a b')
    check(
        'scope refusal: a dir outside the safe charset exits non-zero',
        ok=proc.returncode != 0 and 'characters' in proc.stderr,
        detail=proc.stderr[-300:],
    )
    proc = run_scope(tmp, '.', excludes=("a b\n'c.d",))
    written = (tmp / '.gremlins.yaml').read_text() if proc.returncode == 0 else ''
    check(
        'scope: an --exclude-dir of any characters is excluded as an escaped Go regexp',
        ok="    - '^a\\x{20}b\\x{a}\\x{27}c\\.d/'\n" in written,
        detail=proc.stderr[-300:] + written[-300:],
    )


# ---------------------------------------------------------------------------
# gremlins-aggregate.py — the merged document must still parse downstream
# ---------------------------------------------------------------------------
def test_aggregate_consumes_merged_output(tmp: Path) -> None:
    """A merged document must drive the body, the rolling table and the badge.

    The whole reason the merge happens in the run job (rather than the aggregate
    script growing a per-module mode) is that a repo keeps ONE artifact per
    attempt and ONE published number. This proves the chain holds.
    """
    art = tmp / 'artifacts'
    for attempt in (1, 2, 3):
        d = attempt_dir(art, 'envx', attempt)
        root = result(
            'github.com/cplieger/envx/v2',
            [
                (
                    'envx.go',
                    [
                        ('KILLED', 'ARITHMETIC_BASE'),
                        ('KILLED', 'CONDITIONALS_BOUNDARY'),
                        ('LIVED', 'CONDITIONALS_NEGATION'),
                    ],
                ),
                ('yamlenv/yamlenv.go', [('NOT COVERED', 'ARITHMETIC_BASE')]),
            ],
        )
        nested = result(
            'github.com/cplieger/envx/yamlenv/v2',
            [
                ('yamlenv.go', [('KILLED', 'ARITHMETIC_BASE')]),
            ],
        )
        proc, merged = run_merge(
            tmp, [('.', root), ('yamlenv', nested)], out_name=f'attempt-{attempt}.json'
        )
        if merged is None:
            check(f'aggregate: attempt {attempt} merged', ok=False, detail=proc.stderr)
            return
        (d / 'gremlins-out.json').write_text(json.dumps(merged))
        staged_states(d, ('.', 'yamlenv'))

    badge = tmp / 'badge.json'
    attempts_marker = tmp / 'attempts.txt'
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            # Both modules of the repo: the record is of the whole repository, so
            # a result naming a module the plan did not expect is as fatal as one
            # missing (measurement.py R3).
            '--expected-modules',
            '. yamlenv',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'envx',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-08-23 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--badge-file',
            str(badge),
            '--attempts-marker-file',
            str(attempts_marker),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check('aggregate: exits 0 on merged input', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    if proc.returncode != 0:
        return
    body = proc.stdout
    check(
        'aggregate: read all three attempts',
        ok=attempts_marker.read_text() == '3',
        detail=attempts_marker.read_text(),
    )
    check(
        'aggregate: efficacy is the merged 75%',
        ok='75.0% efficacy' in body,
        detail=body.splitlines()[4] if len(body.splitlines()) > 4 else body[:200],
    )
    check(
        'aggregate: coverage is 100% (nested module measured)', ok='100.0% mutant coverage' in body
    )
    check(
        'aggregate: nested path renders repo-relative in the live-mutant list',
        ok='`envx.go`' in body,
    )
    check(
        'aggregate: badge written',
        ok=badge.exists() and 'mutation' in badge.read_text(),
        detail=badge.read_text() if badge.exists() else 'missing',
    )


def test_aggregate_flags_disagreeing_verdicts(tmp: Path) -> None:
    """docker-rsync-scheduler's signature: three attempts, three different survivors.

    All three of its live mutants are equivalent, so none can be killed; each
    attempt nonetheless reported a different single survivor and called the other
    two killed. The mean is then noise, and a 100% week is a measurement failure
    rather than a perfect score, so the body must say so.
    """
    art = tmp / 'artifacts-flaky'
    survivors = ['a.go', 'b.go', 'c.go']
    for attempt, lived_in in enumerate(survivors, start=1):
        d = attempt_dir(art, 'rsync', attempt)
        files = [
            (f, [('LIVED' if f == lived_in else 'KILLED', 'ARITHMETIC_BASE')]) for f in survivors
        ]
        (d / 'gremlins-out.json').write_text(json.dumps(result('github.com/cplieger/x/v2', files)))
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'rsync',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-08-23 22:00',
            '--run-url',
            'https://example.invalid/run/1',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check('disagreeing verdicts: exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'disagreeing verdicts: body carries the caution',
        ok='Verdicts disagree' in proc.stdout,
        detail=proc.stdout[:600],
    )
    check(
        'disagreeing verdicts: caution names the worker-interference cause',
        ok='workers' in proc.stdout.lower(),
    )


def test_aggregate_tells_a_mode_difference_from_a_flaky_verdict(tmp: Path) -> None:
    """A verdict that differs only between modes is the modes' difference, not a flaky test.

    A disagreement inside one mode reads as a flaky verdict.
    """

    def week(
        name: str,
        attempts: list[tuple[str, dict[str, str], list]],
        dirs: tuple[str, ...] = ('.',),
    ) -> subprocess.CompletedProcess:
        """Aggregate one week of ATTEMPTS, each (attempt mode, each module's mode, files)."""
        art = tmp / f'art-{name}'
        for n, (mode, _, files) in enumerate(attempts, start=1):
            doc = result('github.com/cplieger/x/v2', files)
            doc['mode'] = mode
            (attempt_dir(art, 'x', n) / 'gremlins-out.json').write_text(json.dumps(doc))
        name_modules(art, dirs)
        for n, (_, modes, _) in enumerate(attempts, start=1):
            out = art / f'gremlins-x-{n}' / 'gremlins-out.json'
            doc = json.loads(out.read_text())
            for row in doc['modules']:
                row['mode'] = modes.get(row['dir'], doc['mode'])
            out.write_text(json.dumps(doc))
        return subprocess.run(
            [
                sys.executable,
                str(AGGREGATE),
                '--ci-repository',
                'cplieger/ci',
                '--expected-modules',
                ' '.join(dirs),
                '--refused',
                '[]',
                '--sha',
                FIXTURE_SHA,
                '--grid',
                grid_of(art),
                '--repo',
                'x',
                '--artifacts-dir',
                str(art),
                '--week',
                '2026-12-07 00:20',
                '--run-url',
                'https://github.com/cplieger/ci/actions/runs/1',
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    def mutants(first: str, second: str = 'LIVED') -> list:
        return [('a.go', [(first, 'CONDITIONALS_NEGATION'), (second, 'ARITHMETIC_BASE')])]

    split_label = (
        '<summary>Mode difference — KILLED in the runs of one mode, LIVED in the runs of '
        'another — 1</summary>'
    )
    cross = week(
        'cross',
        [
            ('integration', {}, mutants('KILLED')),
            ('per-package', {}, mutants('LIVED')),
            ('integration', {}, mutants('KILLED')),
        ],
    )
    check(
        'mode difference: a mutant KILLED under integration and LIVED under per-package is a '
        'mode difference naming each run mode, with no flaky verdict',
        ok=cross.returncode == 0
        and '**Verdicts differ between modes.** The 3 runs ran integration, per-package, '
        'integration, and 1 mutant came back KILLED in the runs of one mode and LIVED in the '
        'runs of another.'
        in cross.stdout
        and 'a mode difference, not a flaky test' in cross.stdout
        and 'Verdicts disagree' not in cross.stdout
        and 'Rare flake' not in cross.stdout.split('## How to read')[0]
        and split_label in cross.stdout
        and '- L10 — CONDITIONALS_NEGATION — LIVED under per-package, KILLED under integration'
        in cross.stdout
        and 'Solid gap — LIVED in all 3 runs (known coverage hole) — 1' in cross.stdout,
        detail=f'rc={cross.returncode} {cross.stdout[:1500]} {cross.stderr[-300:]}',
    )
    same = week(
        'same',
        [
            ('integration', {}, mutants('KILLED')),
            ('integration', {}, mutants('LIVED')),
            ('per-package', {}, mutants('LIVED')),
        ],
    )
    check(
        'mode difference: a mutant KILLED and LIVED inside one mode is a flaky verdict, '
        'whatever another mode saw, and the caution names each run mode',
        ok=same.returncode == 0
        and '**Verdicts disagree across attempts.** 1 mutant came back' in same.stdout
        and 'The 3 runs ran integration, integration, per-package.' in same.stdout
        and 'Verdicts differ between modes' not in same.stdout
        and 'Weakly flaky — LIVED in 2 of 3 runs, KILLED in the others — 1' in same.stdout
        and 'Mode difference —' not in same.stdout,
        detail=f'rc={same.returncode} {same.stdout[:1500]} {same.stderr[-300:]}',
    )
    one_mode = week(
        'one-mode',
        [
            ('integration', {}, mutants('KILLED')),
            ('integration', {}, mutants('LIVED')),
            ('integration', {}, mutants('KILLED')),
        ],
    )
    check(
        'mode difference: a week run in one mode reads a disagreement as a rare flake',
        ok=one_mode.returncode == 0
        and '**Verdicts disagree across attempts.** 1 mutant came back' in one_mode.stdout
        and 'Rare flake — LIVED in 1 of 3 runs, KILLED in the others — 1' in one_mode.stdout
        and 'The 3 runs ran' not in one_mode.stdout
        and 'Verdicts differ between modes' not in one_mode.stdout,
        detail=f'rc={one_mode.returncode} {one_mode.stdout[:1500]} {one_mode.stderr[-300:]}',
    )
    split_tools = {'.': 'integration', 'tools': 'per-package'}
    modules = week(
        'modules',
        [
            (
                'mixed',
                split_tools,
                [
                    ('a.go', [('KILLED', 'ARITHMETIC_BASE')]),
                    *[('tools/t.go', [('LIVED', 'INVERT_LOGICAL')])],
                ],
            ),
            (
                'integration',
                {},
                [
                    ('a.go', [('KILLED', 'ARITHMETIC_BASE')]),
                    ('tools/t.go', [('KILLED', 'INVERT_LOGICAL')]),
                ],
            ),
            (
                'mixed',
                split_tools,
                [
                    ('a.go', [('KILLED', 'ARITHMETIC_BASE')]),
                    ('tools/t.go', [('LIVED', 'INVERT_LOGICAL')]),
                ],
            ),
        ],
        dirs=('.', 'tools'),
    )
    check(
        "mode difference: a module's own mode decides, so a mutant of a module that switched "
        'modes inside mixed attempts is a mode difference, and each run names its modules',
        ok=modules.returncode == 0
        and 'The 3 runs ran mixed (.=integration, tools=per-package), integration, mixed '
        '(.=integration, tools=per-package), and 1 mutant came back'
        in modules.stdout
        and '- L10 — INVERT_LOGICAL — LIVED under per-package, KILLED under integration'
        in modules.stdout
        and 'Verdicts disagree' not in modules.stdout,
        detail=f'rc={modules.returncode} {modules.stdout[:1500]} {modules.stderr[-300:]}',
    )


def test_aggregate_flags_sudden_perfect_week(tmp: Path) -> None:
    """A jump from live mutants to a flawless 100% with no test change."""
    art = tmp / 'artifacts-perfect'
    for attempt in (1, 2, 3):
        d = attempt_dir(art, 'rsync', attempt)
        (d / 'gremlins-out.json').write_text(
            json.dumps(
                result(
                    'github.com/cplieger/x/v2',
                    [
                        (
                            'a.go',
                            [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'CONDITIONALS_BOUNDARY')],
                        ),
                    ],
                )
            )
        )
    existing = tmp / 'existing.md'
    existing.write_text(
        '# Gremlins mutation testing tracker\n\n'
        '## Rolling 12-week history\n'
        '<!-- gremlins-data -->\n'
        '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy |\n'
        '|---|---|---|---|---|---|\n'
        '| 2026-08-16 22:00 | 40.0% | ±0.0% | 100.0% | 3 | -0.0% |\n'
        '<!-- /gremlins-data -->\n'
    )
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'rsync',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-08-23 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--existing-body-file',
            str(existing),
            *default_mutators_config(tmp),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check('sudden perfect week: exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'sudden perfect week: body carries the caution',
        ok='A jump to 100% efficacy' in proc.stdout,
        detail=proc.stdout[:600],
    )
    check('sudden perfect week: history row preserved', ok='2026-08-16 22:00' in proc.stdout)


def test_aggregate_never_names_an_older_week_as_last_week(tmp: Path) -> None:
    """An unreadable newest row must silence the caution, not promote an older row.

    The newest row here is the legacy fused-delta shape this repo wrote before
    2026-06-22 (da611ef): five columns, with the efficacy delta inside the
    live-mutants cell. Reading the live counts into a list and taking [0] would
    skip that row and print the week BELOW it as "last week", so the caution
    would name 7 live mutants for a week that reported none of them.
    """
    art = tmp / 'artifacts-legacy-row'
    for attempt in (1, 2, 3):
        d = attempt_dir(art, 'rsync', attempt)
        (d / 'gremlins-out.json').write_text(
            json.dumps(
                result(
                    'github.com/cplieger/x/v2',
                    [
                        (
                            'a.go',
                            [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'CONDITIONALS_BOUNDARY')],
                        ),
                    ],
                )
            )
        )
    existing = tmp / 'existing.md'
    existing.write_text(
        '# Gremlins mutation testing tracker\n\n'
        '## Rolling 12-week history\n'
        '<!-- gremlins-data -->\n'
        '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy |\n'
        '|---|---|---|---|---|---|\n'
        '| 2026-08-16 22:00 | 40.0% | ±0.0% | 100.0% | 3 +28.5% |\n'
        '| 2026-08-09 22:00 | 11.5% | ±0.0% | 100.0% | 7 | -0.0% |\n'
        '<!-- /gremlins-data -->\n'
    )
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'rsync',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-08-23 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--existing-body-file',
            str(existing),
            *default_mutators_config(tmp),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check('unreadable newest row: exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'unreadable newest row: caution does not name the older week',
        ok='7 live mutant' not in proc.stdout,
        detail=proc.stdout[:800],
    )
    check(
        'unreadable newest row: jump caution stays silent',
        ok='jump to 100%' not in proc.stdout.lower(),
        detail=proc.stdout[:800],
    )
    check(
        'unreadable newest row: both history rows preserved',
        ok='2026-08-16 22:00' in proc.stdout and '2026-08-09 22:00' in proc.stdout,
    )


def test_aggregate_reads_last_week_from_the_newest_row(tmp: Path) -> None:
    """With a readable newest row, the caution quotes THAT row's count."""
    art = tmp / 'artifacts-newest-row'
    for attempt in (1, 2, 3):
        d = attempt_dir(art, 'rsync', attempt)
        (d / 'gremlins-out.json').write_text(
            json.dumps(
                result(
                    'github.com/cplieger/x/v2',
                    [
                        (
                            'a.go',
                            [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'CONDITIONALS_BOUNDARY')],
                        ),
                    ],
                )
            )
        )
    existing = tmp / 'existing.md'
    existing.write_text(
        '# Gremlins mutation testing tracker\n\n'
        '## Rolling 12-week history\n'
        '<!-- gremlins-data -->\n'
        '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy |\n'
        '|---|---|---|---|---|---|\n'
        '| 2026-08-16 22:00 | 40.0% | ±0.0% | 100.0% | 3 | +28.5% |\n'
        '| 2026-08-09 22:00 | 11.5% | ±0.0% | 100.0% | 7 | -0.0% |\n'
        '<!-- /gremlins-data -->\n'
    )
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'rsync',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-08-23 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--existing-body-file',
            str(existing),
            *default_mutators_config(tmp),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check('newest row read: exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'newest row read: caution quotes the newest row count',
        ok='3 live mutant' in proc.stdout,
        detail=proc.stdout[:800],
    )
    check(
        'newest row read: caution does not quote the older row count',
        ok='7 live mutant' not in proc.stdout,
        detail=proc.stdout[:800],
    )


def test_aggregate_quiet_on_a_stable_week(tmp: Path) -> None:
    """No caution when every attempt agrees and the score is not a jump to 100%."""
    art = tmp / 'artifacts-stable'
    for attempt in (1, 2, 3):
        d = attempt_dir(art, 'stable', attempt)
        (d / 'gremlins-out.json').write_text(
            json.dumps(
                result(
                    'github.com/cplieger/x/v2',
                    [
                        (
                            'a.go',
                            [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')],
                        ),
                    ],
                )
            )
        )
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'stable',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-08-23 22:00',
            '--run-url',
            'https://example.invalid/run/1',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check('stable week: exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'stable week: no caution line',
        ok='Verdicts disagree' not in proc.stdout and 'measurement failure' not in proc.stdout,
        detail=proc.stdout[:400],
    )


def test_aggregate_rerun_replaces_its_own_row(tmp: Path) -> None:
    """One run contributes ONE row, even when its aggregate runs twice.

    This job is a dependent of `run` with `if: always()`, so re-running a failed
    matrix entry re-runs the aggregate too. Both attempts aggregate the SAME
    artifacts for every entry that did not re-run, so a second row is one
    measurement counted twice in the rolling mean. Measured before the fix: run
    28756935137 wrote 2026-07-06 01:31 and 2026-07-07 23:28 into 24 trackers,
    and stryker run 32570714460 did the same to 9.
    """
    art = tmp / 'artifacts-rerun'
    d = attempt_dir(art, 'rerun', 1)
    (d / 'gremlins-out.json').write_text(
        json.dumps(
            result(
                'github.com/cplieger/x/v2',
                [
                    ('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')]),
                ],
            )
        )
    )

    name_modules(art)

    def run(week: str, run_id: str, existing: Path | None) -> str:
        args = [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'rerun',
            '--artifacts-dir',
            str(art),
            '--week',
            week,
            '--run-url',
            f'https://github.com/cplieger/ci/actions/runs/{run_id}',
        ]
        if existing:
            args += ['--existing-body-file', str(existing)]
        p = subprocess.run(args, capture_output=True, text=True, check=False)
        check(
            f'rerun fixture: aggregate exits 0 ({week})',
            ok=p.returncode == 0,
            detail=p.stderr[-400:],
        )
        return p.stdout

    def rows(body: str) -> list[str]:
        m = re.search(r'<!-- gremlins-data -->(.*?)<!-- /gremlins-data -->', body, re.DOTALL)
        return [ln for ln in (m.group(1).splitlines() if m else []) if re.match(r'^\| 20', ln)]

    first = tmp / 'b1.md'
    first.write_text(run('2026-07-06 01:31', '28756935137', None))
    check(
        'rerun: attempt 1 writes one row',
        ok=len(rows(first.read_text())) == 1,
        detail=str(rows(first.read_text())),
    )

    second = tmp / 'b2.md'
    second.write_text(run('2026-07-07 23:28', '28756935137', first))
    got = rows(second.read_text())
    check(
        'rerun: same run REPLACES its row rather than adding one', ok=len(got) == 1, detail=str(got)
    )
    check(
        'rerun: the retained row carries the later timestamp',
        ok=bool(got) and '2026-07-07 23:28' in got[0],
        detail=str(got),
    )

    third = tmp / 'b3.md'
    third.write_text(run('2026-08-21 15:35', '32460445600', second))
    got3 = rows(third.read_text())
    check(
        'rerun: a DIFFERENT run appends, so real history still accumulates',
        ok=len(got3) == 2,
        detail=str(got3),
    )


def test_aggregate_reads_a_flat_single_artifact(tmp: Path) -> None:
    """A run whose pattern matched ONE artifact extracts flat, and must still count.

    actions/download-artifact documents that a single matched artifact is
    "extracted directly to the specified path", so no per-artifact directory
    exists. The old glob was `gremlins-{repo}-*/gremlins-out.json` and the old repo
    discovery parsed those directory names, so this layout silently yielded zero
    attempts, published no badge, updated no tracker issue and reported success.
    """
    art = tmp / 'artifacts'
    art.mkdir(parents=True)
    (art / 'meta.json').write_text(json.dumps({'repo': 'solo', 'attempt': '1', 'sha': FIXTURE_SHA}))
    (art / 'gremlins-out.json').write_text(
        json.dumps(
            result(
                'github.com/cplieger/x/v2',
                [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')])],
            )
        )
    )
    badge = tmp / 'badge.json'
    marker = tmp / 'attempts.txt'
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'solo',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-09-13 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--badge-file',
            str(badge),
            '--attempts-marker-file',
            str(marker),
        ],
        capture_output=True,
        text=True,
    )
    check('flat layout: aggregate exits 0', ok=proc.returncode == 0, detail=proc.stderr)
    check(
        'flat layout: the one attempt is found',
        ok='found 1 attempt files' in proc.stderr,
        detail=proc.stderr,
    )
    check(
        'flat layout: the attempts marker is 1',
        ok=marker.is_file() and marker.read_text().strip() == '1',
    )
    check('flat layout: a badge is written', ok=badge.is_file() and badge.stat().st_size > 0)
    check('flat layout: the body carries a row', ok='| 2026-09-13 22:00 |' in proc.stdout)


def test_aggregate_skips_an_attempt_it_cannot_attribute(tmp: Path) -> None:
    """No meta.json means the file cannot be tied to a repo, so it is not guessed at.

    Attributing it by directory name is exactly the dependency that broke, and
    counting it against the requested repo would put another repo's mutants in this
    repo's tracker.
    """
    art = tmp / 'artifacts'
    orphan = art / 'gremlins-solo-1'
    orphan.mkdir(parents=True)
    (orphan / 'gremlins-out.json').write_text(
        json.dumps(result('github.com/cplieger/x/v2', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])]))
    )
    # The week was planned all the same, so the record names the leg it waited for.
    planned = json.dumps([{'repo': 'solo', 'attempt': '1'}])
    badge = tmp / 'badge.json'
    marker = tmp / 'attempts.txt'
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            planned,
            '--repo',
            'solo',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-09-13 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--badge-file',
            str(badge),
            '--attempts-marker-file',
            str(marker),
        ],
        capture_output=True,
        text=True,
    )
    check('unattributable attempt: aggregate exits 0', ok=proc.returncode == 0, detail=proc.stderr)
    check(
        'unattributable attempt: it is not counted',
        ok='found 0 attempt files' in proc.stderr,
        detail=proc.stderr,
    )
    check(
        'unattributable attempt: the record names the planned leg nothing arrived for',
        ok='attempt 1 shard 1 of 1 was planned and no artifact of it arrived' in proc.stdout,
        detail=proc.stdout[:400],
    )
    check(
        'unattributable attempt: no badge is written, so a good one survives',
        ok=not badge.is_file() or badge.stat().st_size == 0,
    )


def test_aggregate_ignores_another_repos_attempt(tmp: Path) -> None:
    """Every artifact of the run is downloaded, so the repo filter is load-bearing."""
    art = tmp / 'artifacts'
    mine = attempt_dir(art, 'mine', 1)
    (mine / 'gremlins-out.json').write_text(
        json.dumps(result('github.com/cplieger/x/v2', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])]))
    )
    theirs = attempt_dir(art, 'theirs', 1)
    (theirs / 'gremlins-out.json').write_text(
        json.dumps(result('github.com/cplieger/y/v2', [('b.go', [('LIVED', 'ARITHMETIC_BASE')])]))
    )
    marker = tmp / 'attempts.txt'
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'mine',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-09-13 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--attempts-marker-file',
            str(marker),
        ],
        capture_output=True,
        text=True,
    )
    check('repo filter: aggregate exits 0', ok=proc.returncode == 0, detail=proc.stderr)
    check(
        "repo filter: only this repo's attempt is counted",
        ok='found 1 attempt files' in proc.stderr,
        detail=proc.stderr,
    )


def test_aggregate_publishes_no_figure_the_record_did_not_reconcile(tmp: Path) -> None:
    """The record gates a figure; aggregate()'s own fold of the same artifacts produces it.

    merge_shards refuses an attempt whose shards measured one file twice, and
    mint() reads none of its within-attempt checks, so that attempt leaves the
    fold while the record still mints. Publishing then writes the 0.0% of an
    empty fold over a week the record called measured.
    """
    art = tmp / 'artifacts'
    for n in (1, 2):
        d = art / f'gremlins-twice-1-shard{n}'
        d.mkdir(parents=True)
        (d / 'meta.json').write_text(
            json.dumps(
                {'repo': 'twice', 'attempt': '1', 'shard': n, 'shards': '2', 'sha': FIXTURE_SHA}
            )
        )
        (d / 'gremlins-out.json').write_text(
            json.dumps(
                result(
                    'github.com/cplieger/x/v2',
                    [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')])],
                )
            )
        )
    name_modules(art)
    badge = tmp / 'badge.json'
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'twice',
            '--artifacts-dir',
            str(art),
            '--week',
            '2026-09-13 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--badge-file',
            str(badge),
        ],
        capture_output=True,
        text=True,
    )
    check('attempt-set gate: aggregate exits 0', ok=proc.returncode == 0, detail=proc.stderr)
    check(
        'attempt-set gate: the fold drops the attempt the record reconciled',
        ok='found 0 attempt files' in proc.stderr,
        detail=proc.stderr,
    )
    check(
        'attempt-set gate: the body names the attempts no figure of it stands on',
        ok="0 of this week's 1 reconciled attempt(s) folded into a score" in proc.stdout
        and 'is not a measurement of the whole repository' in proc.stdout,
        detail=proc.stdout[:400],
    )
    check(
        'attempt-set gate: no badge is written, so a good one survives',
        ok=not badge.is_file() or badge.stat().st_size == 0,
    )
    check(
        'attempt-set gate: the week rolls no row into the history',
        ok='| 2026-09-13 22:00 |' not in proc.stdout,
        detail=proc.stdout[:400],
    )


def shell_function(name: str) -> str:
    """gremlins-run.sh's own `name` function source, or '' when it has none."""
    m = re.search(rf'^{name}\(\) {{\n.*?^}}\n', RUNNER.read_text(), re.MULTILINE | re.DOTALL)
    return m.group(0) if m else ''


def deadline_src() -> str:
    """gremlins-run.sh's own kill grace, deadline selection and expiry classifiers.

    Every bounded phase of the runner reads these, so a test that drives one runs
    the real block rather than a prelude of its own.
    """
    m = re.search(
        r'^KILL_GRACE=\d+$.*?^deadline_rc\(\) \{$.*?^\}$',
        RUNNER.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    return m.group(0) + '\n' if m else ''


def call_shell(
    name: str,
    *args: str,
    deps: tuple[str, ...] = (),
    prelude: str = '',
    env: dict[str, str] | None = None,
) -> tuple[str, subprocess.CompletedProcess]:
    """Run gremlins-run.sh's own `name` (after `prelude` and `deps`) under its shell options.

    Returns the extracted `name` source, empty when it or a dep was not found.
    """
    srcs = [shell_function(fn) for fn in (*deps, name)]
    body = prelude + '\n'.join(srcs)
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            f'set -euo pipefail\n{GHA_LOG}{body}\n{name} "$@"',
            name,
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    return srcs[-1] if all(srcs) else '', proc


def test_timeout_coefficient_scales_with_workers(tmp: Path) -> None:
    src, _ = call_shell('timeout_coefficient', '1')
    check('coefficient: function extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    for workers, want in (('4', '12'), ('2', '6'), ('1', '3')):
        _, proc = call_shell('timeout_coefficient', workers)
        check(
            f'coefficient: {workers} worker(s) -> {want}',
            ok=proc.returncode == 0 and proc.stdout.strip() == want,
            detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
        )


def test_integration_decision(tmp: Path) -> None:
    src, _ = call_shell('integration_wanted', '1', '1', '1', '1')
    check('integration: function extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    _, proc = call_shell('integration_wanted', '60', '20', '4', '350')
    check(
        'integration: under a quarter of the cap -> integration',
        ok=proc.returncode == 0,
        detail=f'rc={proc.returncode} err={proc.stderr!r}',
    )
    check(
        'integration: prints the estimate and the budget',
        ok=proc.stdout.strip() == 'estimate=300s budget=5250s',
        detail=repr(proc.stdout),
    )
    _, proc = call_shell('integration_wanted', '100', '419', '4', '350')
    check(
        'integration: over a quarter of the cap -> per-package',
        ok=proc.returncode == 1,
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    _, proc = call_shell('integration_wanted', '5250', '4', '4', '350')
    check(
        'integration: exactly a quarter of the cap -> per-package',
        ok=proc.returncode == 1,
        detail=f'rc={proc.returncode} out={proc.stdout!r}',
    )
    _, proc = call_shell('integration_wanted', '60', '20', '1', '350')
    check(
        'integration: divides by the workers gremlins is given',
        ok=proc.returncode == 0 and proc.stdout.strip() == 'estimate=1200s budget=5250s',
        detail=repr(proc.stdout),
    )
    for label, args in (
        ('suite unmeasured', ('', '20', '4', '350')),
        ('dry run gave no count', ('60', '', '4', '350')),
        ('cap missing', ('60', '20', '4', '')),
        ('non-numeric count', ('60', '2O', '4', '350')),
        ('leading zero, which bash would read as octal', ('60', '08', '4', '350')),
        ('zero workers', ('60', '20', '0', '350')),
        ('wrong arity', ('60', '20', '4')),
    ):
        _, proc = call_shell('integration_wanted', *args)
        check(
            f'integration: measurement failed ({label}) -> per-package',
            ok=proc.returncode == 1 and proc.stdout == '' and proc.stderr == '',
            detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
        )


def test_runner_mode_selection(tmp: Path) -> None:
    guards = ''.join(re.findall(r'^: "\$\{.*\n', RUNNER.read_text(), re.MULTILINE))
    check(
        'runner mode: env guards extracted from gremlins-run.sh',
        ok='OUT:?' in guards,
        detail=repr(guards),
    )
    base = {
        'PATH': '/usr/bin:/bin',
        **dict.fromkeys(
            (
                'WORKERS_MAX',
                'GOMEM_MAX_MB',
                'GOMEM_SOLO_MB',
                'PROBE_TIMEOUT',
                'OUT',
                'SEED_ROOT',
                'SCRATCH',
                'PLAN_DIR',
                'PLAN_DEADLINE',
            ),
            'x',
        ),
    }
    src, proc = call_shell(
        'select_mode', '60', '20', '4', deps=('integration_wanted',), prelude=guards, env=base
    )
    check('runner mode: select_mode extracted from gremlins-run.sh', ok=bool(src))
    check(
        'runner mode: no cap passes the env guards and keeps per-package',
        ok=proc.returncode == 0 and proc.stdout == 'per-package\n',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    check(
        'runner mode: no cap is logged as unmeasured',
        ok=proc.stderr == 'mode=per-package (suite=60s mutants=20 workers=4 cap=unmeasured)\n',
        detail=repr(proc.stderr),
    )
    _, proc = call_shell(
        'select_mode',
        '60',
        '20',
        '4',
        deps=('integration_wanted',),
        prelude=guards,
        env={**base, 'JOB_TIMEOUT_MINUTES': ''},
    )
    check(
        'runner mode: an empty cap keeps per-package',
        ok=proc.returncode == 0 and proc.stdout == 'per-package\n',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    _, proc = call_shell(
        'select_mode',
        '60',
        '20',
        '4',
        deps=('integration_wanted',),
        prelude=guards,
        env={**base, 'JOB_TIMEOUT_MINUTES': '350'},
    )
    check(
        'runner mode: under the cap -> integration, logged with its inputs',
        ok=proc.returncode == 0
        and proc.stdout == 'integration\n'
        and proc.stderr
        == 'mode=integration (suite=60s mutants=20 workers=4 cap=350min estimate=300s '
        'budget=5250s)\n',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    _, proc = call_shell(
        'select_mode',
        '',
        '',
        '1',
        deps=('integration_wanted',),
        prelude=guards,
        env={**base, 'JOB_TIMEOUT_MINUTES': '350'},
    )
    check(
        'runner mode: unmeasured suite -> per-package, logged as unmeasured',
        ok=proc.returncode == 0
        and proc.stdout == 'per-package\n'
        and proc.stderr
        == 'mode=per-package (suite=unmeasured mutants=unmeasured workers=1 cap=350min)\n',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    run_role = {k: v for k, v in base.items() if k not in ('PLAN_DIR', 'PLAN_DEADLINE')}
    _, proc = call_shell(
        'select_mode',
        '60',
        '20',
        '4',
        deps=('integration_wanted',),
        prelude=guards,
        env={**run_role, 'JOB_TIMEOUT_MINUTES': '350'},
    )
    check(
        'runner mode: a mutation run with no plan mode runs per-package where the cost fits '
        'integration, logged with why',
        ok=proc.returncode == 0
        and proc.stdout == 'per-package\n'
        and proc.stderr.startswith('mode=per-package (no plan mode: '),
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )


def test_retired_patch_machinery_is_gone(tmp: Path) -> None:
    """The pinned release carries both fixes the patches held, so the build is retired.

    Unused is not gone: a patch file, the env that listed one, the clone it was
    applied to or the self-ci job that ran its tests would each come back to life
    at the next version bump, and the bump is what this suite has to survive.
    """
    runner = RUNNER.read_text()
    container = CONTAINER.read_text()
    self_ci = (HERE.parent / '.github' / 'workflows' / 'self-ci.yaml').read_text()
    check(
        'retired patches: no patch, no patch probe and no patch job are left',
        ok=not list(HERE.glob('gremlins-*.patch'))
        and not (HERE / 'test-gremlins-patches.sh').exists()
        and 'gremlins-patches' not in self_ci,
        detail=str([p.name for p in HERE.glob('gremlins-*.patch')]),
    )
    leftovers = [
        word
        for word in ('GREMLINS_PATCHES', 'git apply', 'clone_gremlins', 'gremlins-src', '.patch')
        if word in runner or word in container
    ]
    check(
        'retired patches: nothing clones, patches or builds gremlins from a source tree',
        ok=not leftovers,
        detail=str(leftovers),
    )
    check(
        'retired patches: the pinned release is installed by version and mounted into each container',
        ok='go install "github.com/go-gremlins/gremlins/cmd/gremlins@${GREMLINS_VERSION}"'
        in container
        and '-v "${gremlins_bin}/gremlins":/usr/local/bin/gremlins:ro' in container
        and '"golang:${GREMLINS_BUILD_GO_VERSION}"' in container,
        detail=container[-500:],
    )
    # The matchString of cplieger/.github default.json's "Workflow + composite-action tool
    # version pins" manager, verbatim: a marked key it cannot match is a pin nothing bumps,
    # and only a key ending in VERSION matches.
    fleet_manager = re.compile(
        r'#\s*renovate:\s*datasource=(?P<datasource>[a-z-]+)\s+depName=(?P<depName>[^\s]+)'
        r'(\s+versioning=(?P<versioning>[a-z-]+))?\s*\n\s*[A-Z_]*VERSION[=:]\s*[\'"]?'
        r'(?P<currentValue>[^\'"\s]+)'
    )
    workflow = REPO_WORKFLOW.read_text()
    tracked = {
        re.search(r'([A-Z_]*VERSION)[=:]', m.group(0)).group(1)
        for m in fleet_manager.finditer(workflow)
    }
    frozen = [
        workflow[start:].splitlines()[1].strip()
        for start in (m.start() for m in re.finditer(r'#\s*renovate:', workflow))
        if not fleet_manager.match(workflow, start)
    ]
    check(
        "retired patches: the build image is its own pin, because the release's Go floor is "
        "not the measured module's",
        ok={'GREMLINS_VERSION', 'GREMLINS_BUILD_GO_VERSION'} <= tracked and not frozen,
        detail=f'tracked={sorted(tracked)} frozen={frozen}',
    )
    check(
        'retired patches: the build image pin is read where the release pin is',
        ok=': "${GREMLINS_VERSION:?}" "${GREMLINS_BUILD_GO_VERSION:?}"' in container,
    )


def test_merge_records_the_mode(tmp: Path) -> None:
    root = result(
        'github.com/cplieger/envx/v2',
        [
            ('envx.go', [('KILLED', 'ARITHMETIC_BASE')]),
            ('yamlenv/yamlenv.go', [('NOT COVERED', 'ARITHMETIC_BASE')]),
        ],
    )
    nested = result(
        'github.com/cplieger/envx/yamlenv/v2',
        [
            ('yamlenv.go', [('KILLED', 'ARITHMETIC_BASE')]),
        ],
    )
    _, merged = run_merge(tmp, [('.', root)], out_name='m1.json', modes={'.': 'integration\n'})
    check(
        'merge mode: one integration module -> integration',
        ok=merged is not None and merged['mode'] == 'integration',
        detail=str(merged and merged.get('mode')),
    )
    _, merged = run_merge(
        tmp,
        [('.', root), ('yamlenv', nested)],
        out_name='m2.json',
        modes={'.': 'integration\n', 'yamlenv': 'per-package\n'},
    )
    check(
        'merge mode: modules that differ -> mixed',
        ok=merged is not None
        and merged['mode'] == 'mixed'
        and [m['mode'] for m in merged['modules']] == ['integration', 'per-package'],
        detail=str(merged and merged.get('modules')),
    )
    _, merged = run_merge(tmp, [('.', root)], out_name='m3.json', modes={'.': None})
    check(
        'merge mode: a manifest that records no mode -> per-package',
        ok=merged is not None and merged['mode'] == 'per-package',
        detail=str(merged and merged.get('mode')),
    )
    proc, _ = run_merge(tmp, [('.', root)], out_name='m4.json', modes={'.': 'sharded\n'})
    check(
        'merge mode: an unknown mode fails the attempt',
        ok=proc.returncode != 0 and 'sharded' in proc.stderr,
        detail=proc.stderr[-300:],
    )
    proc, merged = merge_passes(
        tmp, manifest(tmp, 'whole', [root], mode='integration'), out_name='m5.json'
    )
    check(
        'merge mode: a module run whole keeps the mode its manifest names',
        ok=merged is not None and merged['mode'] == 'integration',
        detail=f'rc={proc.returncode} {merged and merged.get("mode")} {proc.stderr[-200:]}',
    )
    # The budget each mutant ran under travels the same way, because the score
    # moves with it: a mutant given less time comes back TIMED OUT, which
    # gremlins counts in neither side of the efficacy fraction.
    slow = result(
        'github.com/cplieger/envx/v2',
        [
            (
                'envx.go',
                [
                    ('KILLED', 'ARITHMETIC_BASE'),
                    ('TIMED OUT', 'INVERT_LOGICAL'),
                    ('TIMED OUT', 'INVERT_BITWISE'),
                ],
            )
        ],
    )
    _, merged = run_merge(tmp, [('.', slow)], out_name='p1.json', policies={'.': 'suite-coef3\n'})
    check(
        'merge policy: the module and the attempt carry the timeout policy its manifest names, '
        'with the timed-out mutants beside the score',
        ok=merged is not None
        and merged['timeout_policy'] == 'suite-coef3'
        and [m['timeout_policy'] for m in merged['modules']] == ['suite-coef3']
        and merged['mutants_timed_out'] == 2
        and merged['mutants_total'] == 1,
        detail=str(merged and (merged.get('timeout_policy'), merged.get('mutants_timed_out'))),
    )
    _, merged = run_merge(
        tmp,
        [('.', root), ('yamlenv', nested)],
        out_name='p2.json',
        policies={'.': 'suite-coef3', 'yamlenv': 'min60-coef3'},
    )
    check(
        'merge policy: modules bounded differently carry the mapping itself, so two weeks that '
        'exchange budgets between modules cannot read as one policy',
        ok=merged is not None
        and merged['timeout_policy'] == 'mixed[.=suite-coef3;yamlenv=min60-coef3]',
        detail=str(merged and merged.get('timeout_policy')),
    )
    _, merged = run_merge(tmp, [('.', root)], out_name='p3.json', policies={'.': None})
    check(
        'merge policy: a manifest that records no policy -> the suite product the retired patch '
        'bounded a mutant by',
        ok=merged is not None and merged['timeout_policy'] == 'suite-product',
        detail=str(merged and merged.get('timeout_policy')),
    )
    proc, _ = run_merge(tmp, [('.', root)], out_name='p4.json', policies={'.': '60s'})
    check(
        'merge policy: an unknown policy fails the attempt',
        ok=proc.returncode != 0 and '60s' in proc.stderr,
        detail=proc.stderr[-300:],
    )


MODE_HISTORY = (
    '# Gremlins mutation testing tracker\n\n'
    '## Rolling 12-week history\n'
    '<!-- gremlins-data -->\n'
    '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy | Mode '
    '| Mutators |\n'
    '|---|---|---|---|---|---|---|---|\n'
    '| 2026-09-27 22:00 | 90.0% | ±0.0% | 60.0% | 2 | +0.0% | per-package | all | <!-- run:3 -->\n'
    '| 2026-09-20 22:00 | 90.0% | ±0.0% | 60.0% | 2 | — | per-package | all | <!-- run:2 -->\n'
    '<!-- /gremlins-data -->\n'
)


def aggregate_week(
    tmp: Path,
    name: str,
    mode: str,
    files: list,
    existing: str,
    run_id: str,
    config: tuple[str, ...] = (),
    policy: str | None = None,
) -> tuple[subprocess.CompletedProcess, str]:
    art = tmp / f'art-{name}'
    for attempt in (1, 2, 3):
        doc = result('github.com/cplieger/x/v2', files)
        doc['mode'] = mode
        if policy is not None:
            doc['timeout_policy'] = policy
        (attempt_dir(art, 'sw', attempt) / 'gremlins-out.json').write_text(json.dumps(doc))
    body = tmp / f'existing-{name}.md'
    body.write_text(existing)
    marker = tmp / f'regression-{name}.txt'
    name_modules(art)
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(art),
            '--repo',
            'sw',
            '--artifacts-dir',
            str(art),
            '--week',
            f'2026-10-{int(run_id):02d} 22:00',
            '--run-url',
            f'https://github.com/cplieger/ci/actions/runs/{run_id}',
            '--existing-body-file',
            str(body),
            '--regression-marker-file',
            str(marker),
            *config,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, marker.read_text() if marker.exists() else ''


def test_aggregate_marks_a_mode_switch(tmp: Path) -> None:
    half = [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')])]
    proc, flag = aggregate_week(tmp, 'control', 'per-package', half, MODE_HISTORY, '4')
    check('mode switch: control week exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'mode switch: the same drop without a switch raises the label',
        ok=flag == 'true',
        detail=flag,
    )
    check(
        'mode switch: control row records per-package with no switch mark',
        ok='| per-package | all | suite-product | 0 | 0 | <!-- run:4 -->' in proc.stdout,
        detail=proc.stdout[:900],
    )

    proc, flag = aggregate_week(tmp, 'switch', 'integration', half, MODE_HISTORY, '4')
    check('mode switch: switch week exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:])
    check(
        'mode switch: the row marks the switch and the expected jump',
        ok='| integration (switched from per-package; score jump expected) | all | suite-product '
        '| 0 | 0 | <!-- run:4 -->' in proc.stdout,
        detail=proc.stdout[:900],
    )
    check('mode switch: the switch week does not raise the label', ok=flag == 'false', detail=flag)
    check(
        'mode switch: the header says why',
        ok='Mode switched from per-package to integration' in proc.stdout,
        detail=proc.stdout[:900],
    )

    # Re-aggregating the same run must still see the switch, not its own row.
    rerun, flag = aggregate_week(tmp, 'rerun', 'integration', half, proc.stdout, '4')
    check(
        'mode switch: a re-aggregate of the switch run keeps the mark',
        ok='(switched from per-package; score jump expected) | all | suite-product | 0 '
        '| 0 | <!-- run:4 -->'
        in rerun.stdout
        and rerun.stdout.count('<!-- run:4 -->') == 1
        and flag == 'false',
        detail=rerun.stdout[:900],
    )

    after, flag = aggregate_week(tmp, 'after', 'integration', half, proc.stdout, '5')
    check(
        'mode switch: the next week in the new mode is unmarked',
        ok='| integration | all | suite-product | 0 | 0 | <!-- run:5 -->' in after.stdout,
        detail=after.stdout[:900],
    )
    check(
        'mode switch: the next week compares only integration rows', ok=flag == 'false', detail=flag
    )

    perfect = [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'CONDITIONALS_BOUNDARY')])]
    proc, _ = aggregate_week(tmp, 'perfect', 'integration', perfect, MODE_HISTORY, '4')
    check(
        'mode switch: a switch to 100% is not called a measurement failure',
        ok='jump to 100%' not in proc.stdout.lower() and 'Mode switched' in proc.stdout,
        detail=proc.stdout[:900],
    )


# The rows the weekly runner wrote while configs/gremlins.yaml nested its
# mutants block under unleash: no Mutators cell, and gremlins' default types.
LEGACY_HISTORY = (
    '# Gremlins mutation testing tracker\n\n'
    '## Rolling 12-week history\n'
    '<!-- gremlins-data -->\n'
    '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy | Mode |\n'
    '|---|---|---|---|---|---|---|\n'
    '| 2026-09-27 22:00 | 90.0% | ±0.0% | 60.0% | 2 | +0.0% | per-package | <!-- run:3 -->\n'
    '| 2026-09-20 22:00 | 90.0% | ±0.0% | 60.0% | 2 | — | per-package | <!-- run:2 -->\n'
    '<!-- /gremlins-data -->\n'
)


def test_aggregate_starts_a_baseline_when_the_mutators_change(tmp: Path) -> None:
    half = [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'INVERT_LOGICAL')])]
    legacy = default_mutators_config(tmp)
    proc, flag = aggregate_week(tmp, 'm-control', 'per-package', half, LEGACY_HISTORY, '4', legacy)
    check(
        'mutator switch: control week exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:]
    )
    check(
        'mutator switch: the same drop on the same mutators raises the label',
        ok=flag == 'true',
        detail=flag,
    )
    check(
        'mutator switch: control row records the default set unmarked',
        ok='| per-package | default | suite-product | 0 | 0 | <!-- run:4 -->' in proc.stdout,
        detail=proc.stdout[:900],
    )

    proc, flag = aggregate_week(tmp, 'm-switch', 'per-package', half, LEGACY_HISTORY, '4')
    check(
        'mutator switch: the first all-mutators week exits 0',
        ok=proc.returncode == 0,
        detail=proc.stderr[-400:],
    )
    check(
        'mutator switch: the row marks the switch',
        ok='| per-package | all (switched from default; score shift expected) | suite-product '
        '| 0 | 0 | <!-- run:4 -->' in proc.stdout,
        detail=proc.stdout[:900],
    )
    check(
        'mutator switch: the first all-mutators week does not raise the label',
        ok=flag == 'false',
        detail=flag,
    )
    check(
        'mutator switch: the header says why',
        ok='Mutators switched from default to all' in proc.stdout
        and '**Trend**' not in proc.stdout,
        detail=proc.stdout[:900],
    )

    rerun, flag = aggregate_week(tmp, 'm-rerun', 'per-package', half, proc.stdout, '4')
    check(
        'mutator switch: a re-aggregate of the switch run keeps the mark',
        ok='all (switched from default; score shift expected) | suite-product | 0 | 0 | <!-- run:4 -->'
        in rerun.stdout
        and rerun.stdout.count('<!-- run:4 -->') == 1
        and flag == 'false',
        detail=rerun.stdout[:900],
    )

    worse = [
        (
            'a.go',
            [
                ('KILLED', 'ARITHMETIC_BASE'),
                ('LIVED', 'INVERT_LOGICAL'),
                ('LIVED', 'INVERT_BITWISE'),
                ('LIVED', 'INVERT_LOOPCTRL'),
            ],
        )
    ]
    after, flag = aggregate_week(tmp, 'm-after', 'per-package', worse, proc.stdout, '5')
    check(
        'mutator switch: the next week on all mutators is unmarked',
        ok='| per-package | all | suite-product | 0 | 0 | <!-- run:5 -->' in after.stdout,
        detail=after.stdout[:900],
    )
    check(
        'mutator switch: the next week compares against the new baseline only',
        ok=flag == 'true' and '-25.0% from 12-week mean (50.0%)' in after.stdout,
        detail=after.stdout[:900],
    )

    perfect = [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'INVERT_LOGICAL')])]
    proc, _ = aggregate_week(tmp, 'm-perfect', 'per-package', perfect, LEGACY_HISTORY, '4')
    check(
        'mutator switch: a switch to 100% is not called a measurement failure',
        ok='jump to 100%' not in proc.stdout.lower() and 'Mutators switched' in proc.stdout,
        detail=proc.stdout[:900],
    )


# The rows the weekly runner wrote while every mutant was bounded by the whole
# suite's own measured time: no Timeout policy and no Timed out cell.
POLICY_HISTORY = (
    '# Gremlins mutation testing tracker\n\n'
    '## Rolling 12-week history\n'
    '<!-- gremlins-data -->\n'
    '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy | Mode '
    '| Mutators |\n'
    '|---|---|---|---|---|---|---|---|\n'
    '| 2026-09-27 22:00 | 80.0% | ±0.0% | 100.0% | 2 | +0.0% | per-package | all | <!-- run:3 -->\n'
    '| 2026-09-20 22:00 | 80.0% | ±0.0% | 100.0% | 2 | — | per-package | all | <!-- run:2 -->\n'
    '<!-- /gremlins-data -->\n'
)


def test_aggregate_starts_a_baseline_when_the_timeout_policy_changes(tmp: Path) -> None:
    """A mutant's time budget is part of what the week measured, so a change rebases the series."""
    killed = [('KILLED', 'ARITHMETIC_BASE')] * 5
    lived = [('LIVED', 'INVERT_LOGICAL')] * 2
    # The three the shorter budget no longer judges: gremlins counts a TIMED OUT
    # mutant in neither side of the fraction, so 8/10 reads as 5/7.
    timed_out = [('TIMED OUT', 'CONDITIONALS_BOUNDARY')] * 3
    week = [('a.go', killed + lived + timed_out)]

    proc, flag = aggregate_week(tmp, 'p-control', 'per-package', week, POLICY_HISTORY, '4')
    check(
        'timeout policy: control week exits 0', ok=proc.returncode == 0, detail=proc.stderr[-400:]
    )
    check(
        'timeout policy: the same drop under the same policy raises the label',
        ok=flag == 'true',
        detail=flag,
    )
    check(
        'timeout policy: control row records the suite product unmarked, with its timed-out count',
        ok='| per-package | all | suite-product | 3 | 0 | <!-- run:4 -->' in proc.stdout,
        detail=proc.stdout[:1200],
    )

    proc, flag = aggregate_week(
        tmp, 'p-switch', 'per-package', week, POLICY_HISTORY, '4', policy='min60-coef3'
    )
    check(
        'timeout policy: the first week under the new budget exits 0',
        ok=proc.returncode == 0,
        detail=proc.stderr[-400:],
    )
    check(
        'timeout policy: the row marks the switch and counts the mutants it could not judge',
        ok='| per-package | all | min60-coef3 (switched from suite-product; score shift expected) '
        '| 3 | 0 | <!-- run:4 -->' in proc.stdout,
        detail=proc.stdout[:1200],
    )
    check(
        'timeout policy: the switch week raises no regression and compares against nothing',
        ok=flag == 'false' and '**Trend**' not in proc.stdout,
        detail=f'{flag} {proc.stdout[:600]}',
    )
    check(
        'timeout policy: the header says why',
        ok='Timeout policy switched from suite-product to min60-coef3' in proc.stdout,
        detail=proc.stdout[:1200],
    )

    rerun, flag = aggregate_week(
        tmp, 'p-rerun', 'per-package', week, proc.stdout, '4', policy='min60-coef3'
    )
    check(
        'timeout policy: a re-aggregate of the switch run keeps the mark',
        ok='min60-coef3 (switched from suite-product; score shift expected) | 3 | 0 | <!-- run:4 -->'
        in rerun.stdout
        and rerun.stdout.count('<!-- run:4 -->') == 1
        and flag == 'false',
        detail=rerun.stdout[:1200],
    )

    # The live count still sits at cell 4 of the wider row, which is what the
    # jump-to-100% caution reads for LAST week.
    flawless = [('a.go', [('KILLED', 'ARITHMETIC_BASE')] * 7)]
    after, flag = aggregate_week(
        tmp, 'p-after', 'per-package', flawless, proc.stdout, '5', policy='min60-coef3'
    )
    check(
        'timeout policy: the next week under the new budget is unmarked and keeps the new baseline',
        ok='| per-package | all | min60-coef3 | 0 | 0 | <!-- run:5 -->' in after.stdout
        and flag == 'false',
        detail=f'{flag} {after.stdout[:1200]}',
    )
    check(
        "timeout policy: the two new columns leave last week's live count where its reader "
        'indexes it',
        ok='Last week reported 2 live mutant(s)' in after.stdout,
        detail=after.stdout[:1200],
    )


def test_aggregate_counts_the_mutants_it_could_not_judge(tmp: Path) -> None:
    """v0.8.0's ERRORED is a verdict the week never got, so the row says so beside the score."""
    killed = [('KILLED', 'ARITHMETIC_BASE')] * 5
    lived = [('LIVED', 'INVERT_LOGICAL')] * 2
    errored = [('ERRORED', 'CONDITIONALS_BOUNDARY')] * 2
    week = [('a.go', killed + lived + errored)]

    proc, _ = aggregate_week(tmp, 'e-count', 'per-package', week, POLICY_HISTORY, '4')
    check(
        'errored: the week carries the mutants gremlins could not judge in their own column, '
        'which the header names and the legend reads',
        ok=proc.returncode == 0
        and '| per-package | all | suite-product | 0 | 2 | <!-- run:4 -->' in proc.stdout
        and '| Timed out | Errored |' in proc.stdout
        and 'week measured before this column existed, not a week without them.' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[:1400]}',
    )
    # POLICY_HISTORY's rows were written before the column: a 0 there would
    # assert that week counted none, which nothing measured.
    older = [r for r in proc.stdout.splitlines() if '<!-- run:3 -->' in r]
    cells = [c.strip() for c in older[0].split('|') if c.strip()] if older else []
    check(
        'errored: a row written before the column reads as absent and gains no measured zero',
        ok=len(older) == 1
        and cells[-1] == '<!-- run:3 -->'
        and gremlins_aggregate.row_cell(cells, 10, 'absent') == 'absent',
        detail=str(cells),
    )

    timed_out = [('TIMED OUT', 'CONDITIONALS_BOUNDARY')] * 3
    solo, _ = aggregate_week(
        tmp, 'e-solo', 'per-package', [('a.go', killed + errored)], POLICY_HISTORY, '4'
    )
    both, _ = aggregate_week(
        tmp, 'e-both', 'per-package', [('a.go', killed + timed_out + errored)], POLICY_HISTORY, '4'
    )
    check(
        'errored: a week with no survivor names the mutants that reached no verdict instead of '
        'claiming the suite killed every one',
        ok='every mutant killed by the test suite this week' not in solo.stdout
        and 'None lived, and 2 mutant(s) errored in at least one attempt, so the suite was '
        'never shown to catch those.'
        in solo.stdout,
        detail=solo.stdout[:1400],
    )
    check(
        'errored: a week that both timed out and errored names each count, so neither hides '
        'behind the other',
        ok='None lived, and 3 mutant(s) timed out and 2 mutant(s) errored in at least one '
        'attempt, so the suite was never shown to catch those.' in both.stdout,
        detail=both.stdout[:1400],
    )


def test_enabled_mutators_follows_gremlins(tmp: Path) -> None:
    """gremlins' configuration.Get[bool] reads a non-bool as false and an absent key as the default."""
    em = gremlins_aggregate.enabled_mutators
    default = gremlins_aggregate.DEFAULT_MUTATORS
    cases = {
        'no mutants key keeps the defaults': ({}, default),
        'an explicit false turns a default type off': (
            {'mutants': {'arithmetic-base': {'enabled': False}}},
            default - {'arithmetic-base'},
        ),
        'a string is not true': ({'mutants': {'invert-logical': {'enabled': 'true'}}}, default),
        'a non-bool turns a default type off': (
            {'mutants': {'arithmetic-base': {'enabled': 'yes'}}},
            default - {'arithmetic-base'},
        ),
        'a null enabled keeps the default': (
            {'mutants': {'arithmetic-base': {'enabled': None}}},
            default,
        ),
        'an entry without enabled keeps the default': (
            {'mutants': {'invert-logical': True, 'arithmetic-base': {}}},
            default,
        ),
        'a top-level entry turns a type on': (
            {'mutants': {'invert-logical': {'enabled': True}}},
            default | {'invert-logical'},
        ),
    }
    for name, (config, want) in cases.items():
        check(f'enabled mutators: {name}', ok=em(config) == want, detail=str(sorted(em(config))))
    for word in ('yes', 'on', 'y', 'True'):
        doc = gremlins_aggregate.load_config(f'mutants:\n  invert-logical:\n    enabled: {word}\n')
        value = doc['mutants']['invert-logical']['enabled']
        on = word == 'True'
        check(
            f'enabled mutators: YAML 1.2 reads enabled: {word} as gremlins does',
            ok=isinstance(value, bool) == on and ('invert-logical' in em(doc)) == on,
            detail=repr(value),
        )
    label = gremlins_aggregate.mutators_label
    check(
        'mutators label: all, default, and a sorted list otherwise',
        ok=label(frozenset(gremlins_aggregate.GREMLINS_MUTATORS)) == 'all'
        and label(default) == 'default'
        and label(frozenset({'invert-logical', 'arithmetic-base'}))
        == 'arithmetic-base+invert-logical'
        and label(frozenset()) == 'none',
    )
    proc = subprocess.run(
        [
            sys.executable,
            str(AGGREGATE),
            '--ci-repository',
            'cplieger/ci',
            '--expected-modules',
            '.',
            '--refused',
            '[]',
            '--sha',
            FIXTURE_SHA,
            '--grid',
            grid_of(tmp),
            '--repo',
            'x',
            '--artifacts-dir',
            str(tmp),
            '--week',
            '2026-10-04 22:00',
            '--run-url',
            'https://example.invalid/run/1',
            '--config',
            str(tmp / 'missing.yaml'),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'mutators label: an unreadable --config fails loudly',
        ok=proc.returncode == 1 and 'cannot read' in proc.stderr,
        detail=proc.stderr[-300:],
    )


# ---------------------------------------------------------------------------
# gremlins-shard.py and the shard wiring: a module whose mutants exceed one job
# ---------------------------------------------------------------------------
def load_script(name: str, path: Path):
    """Import a dash-named script as a module; None when it does not exist yet."""
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# deadset-go at 8ea1867, the tree run 42520923530 cloned. Per package: RUNNABLE
# and NOT COVERED from a per-package dry run under that run's config, and the
# milliseconds gremlins-run.sh's time_package_mutants measured on a 4-CPU slice
# of a shared host (None: no row). The env is that run's attempt 1: the suite
# and dry-run count from its mode line, setup from job start to it.
DEADSET_GO = {
    'module': 'github.com/cplieger/deadset-go/v2',
    'env': {
        'workers': '4',
        'mode': 'per-package',
        'suite_secs': '132',
        'mutants': '5632',
        'setup_secs': '500',
    },
    'packages': {
        'cmd/deadset-go': (228, 58, 132755),
        'internal/buildconstraint': (48, 20, 737),
        'internal/config': (167, 10, 1576),
        'internal/conventions': (52, 50, 547),
        'internal/deps': (57, 1, 2183),
        'internal/edges': (10, 1, 894),
        'internal/exempt': (1576, 274, 27768),
        'internal/facts': (62, 719, 2384),
        'internal/failure': (10, 5, 416),
        'internal/findings': (969, 110, 39016),
        'internal/gotypes': (0, 11, 195),
        'internal/inventory': (52, 181, 1304),
        'internal/jsondoc': (5, 0, 532),
        'internal/liveness': (391, 76, 19247),
        'internal/load': (586, 129, 10337),
        'internal/matrix': (29, 10, 1375),
        'internal/memory': (136, 63, 1224),
        'internal/resolve': (0, 65, 693),
        'internal/roots': (43, 199, 1284),
        'internal/run': (98, 172, 3452),
        'internal/scope': (40, 2, 972),
        'internal/suppress': (47, 3, 3023),
    },
}
# Never measured, every package is priced at PRIOR_ERROR times its probe, so the three
# slowest each pass a shard alone and the rest fill two more. Run 42520923530 spent 163
# min in internal/exempt alone.
FIXTURE_SHARDS = 5
# Wall minutes on 4 workers of the slow packages run 42520923530's attempt 1
# finished, from its log. internal/conventions (1.2 min) is left out: 4 hangs at
# the 60 s floor are most of it, and the projection has no term for hangs.
RUN_42520923530_MINUTES = {
    'internal/exempt': 162.9,
    'internal/findings': 96.9,
    'cmd/deadset-go': 32.0,
    'internal/liveness': 23.4,
}
CI_CAP_MINUTES = 350
FIXTURE_SHA = '8ea1867888623f3fab42af9c0404571c0ae8e851'


def dry_file(pkg: str, runnable: int, uncovered: int) -> dict:
    """A dry run's entry of PKG's x.go: RUNNABLE mutants on lines 1 up, then UNCOVERED ones."""
    return {
        'file_name': 'x.go' if pkg == '.' else f'{pkg}/x.go',
        'mutations': [
            {'type': 'ARITHMETIC_BASE', 'status': status, 'line': i + 1, 'column': 1}
            for i, status in enumerate(['RUNNABLE'] * runnable + ['NOT COVERED'] * uncovered)
        ],
    }


def keys(n: int, start: int = 1) -> list[str]:
    """dry_file's first N runnable mutant keys from line START, as a cost record holds them."""
    return [f'{i}:1 ARITHMETIC_BASE' for i in range(start, start + n)]


def write_plan_dir(d: Path, module: str, env: dict | None, packages: dict | None) -> None:
    """The files gremlins-run.sh writes under PLAN_DIR, built from a fixture.

    env None: no files (the module's container failed). A None value: no such
    line ('sized': None is a plan that stopped early). packages None: no dry run
    report (gremlins writes none for a module with no mutants).
    """
    d.mkdir(parents=True)
    if env is None:
        return
    lines = {**env, 'sized': env.get('sized', '1')}
    (d / 'plan.env').write_text(''.join(f'{k}={v}\n' for k, v in lines.items() if v is not None))
    if env.get('mode') != 'per-package':
        if packages is not None:
            files = [
                dry_file(pkg, runnable, uncovered)
                for pkg, (runnable, uncovered, _) in packages.items()
            ]
            (d / 'dry-run.json').write_text(json.dumps({'go_module': module, 'files': files}))
        return
    if packages is None:
        (d / 'mutant-ms.tsv').write_text(f'{module}\t900\n')
        return
    files, times = [], []
    for pkg, (runnable, uncovered, mutant_ms) in packages.items():
        files.append(dry_file(pkg, runnable, uncovered))
        if mutant_ms is not None:
            times.append(f'{module if pkg == "." else f"{module}/{pkg}"}\t{mutant_ms}\n')
    (d / 'dry-run.json').write_text(json.dumps({'go_module': module, 'files': files}))
    (d / 'mutant-ms.tsv').write_text(''.join(times))


def run_shard(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(SHARD), *args], capture_output=True, text=True, check=False
    )


def plan_repo(
    tmp: Path,
    repo: str,
    modules: dict[str, tuple[str, dict | None, dict | None]],
    exits: dict[str, str] | None = None,
) -> tuple[subprocess.CompletedProcess, dict | None]:
    """Size fixture plan dirs with `gremlins-shard.py plan`, then plan the run with `matrix`.

    modules: {dir: (go module, env, packages)}. exits gives a module the status the
    host observed for its sizing container, 0 for every module left out. The run plan
    comes back only when the sizing exits 0; written_plan reads one planned from a
    failed sizing anyway, as the shard job does, and sizing_of the plan job's own output.
    """
    args = []
    for dir_, (module, env, packages) in modules.items():
        d = tmp / f'plan-{repo}' / dir_.replace('/', '_')
        write_plan_dir(d, module, env, packages)
        args.append(f'--module={dir_}={d}')
        args.append(f'--sizing-exit={dir_}={(exits or {}).get(dir_, "0")}')
    plans = tmp / f'plans-{repo}' / f'shard-plan-{repo}'
    plans.mkdir(parents=True)
    proc = run_shard(
        'plan', '--repo', repo, '--sha', FIXTURE_SHA, *args, '--out', str(plans / 'plan.json')
    )
    if (plans / 'plan.json').exists():
        planned = run_shard(
            'matrix',
            '--repo',
            repo,
            '--plan',
            str(plans / 'plan.json'),
            '--sha',
            FIXTURE_SHA,
            '--attempts',
            '1',
            '--out-plan',
            str(tmp / f'run-plans-{repo}' / f'{repo}.json'),
        )
        if planned.returncode != 0:
            raise SystemExit(f'matrix failed: {planned.stderr[-400:]}')
        proc.stderr += planned.stderr
    plan = written_plan(tmp, repo)
    return proc, plan if proc.returncode == 0 else None


def written_plan(tmp: Path, repo: str) -> dict | None:
    out = tmp / f'run-plans-{repo}' / f'{repo}.json'
    return json.loads(out.read_text()) if out.exists() else None


def sizing_of(tmp: Path, repo: str) -> dict:
    return json.loads((tmp / f'plans-{repo}' / f'shard-plan-{repo}' / 'plan.json').read_text())


def planned_sizing(tmp: Path, repo: str) -> dict:
    """sizing_of, or {} when the planner wrote no plan at all: a call it refused outright
    leaves no document, which is not the same reading as a module it left unsized."""
    out = tmp / f'plans-{repo}' / f'shard-plan-{repo}' / 'plan.json'
    return json.loads(out.read_text()) if out.exists() else {}


def by_package(module: dict) -> dict[str, dict]:
    """A one-file-per-package fixture module's files, keyed by package dir."""
    return {f.rsplit('/', 1)[0] if '/' in f else '.': e for f, e in module['files'].items()}


def fixture_work_secs(packages: dict) -> dict[str, float]:
    """Each package's projected worker-seconds, never measured: RUNNABLE x its mutant time x PRIOR_ERROR."""
    dearest = max((c for *_, c in packages.values() if c is not None), default=0)
    return {
        pkg: runnable * (ms if ms is not None else dearest) / 1000 * mutation_cost.PRIOR_ERROR
        for pkg, (runnable, _, ms) in packages.items()
    }


def test_shard_projects_deadset_go_past_one_job(tmp: Path) -> None:
    check('shard: scripts/gremlins-shard.py exists', ok=SHARD.exists())
    env, packages = DEADSET_GO['env'], DEADSET_GO['packages']
    proc, plan = plan_repo(tmp, 'deadset-go', {'.': (DEADSET_GO['module'], env, packages)})
    check(
        'shard projection: plan succeeds',
        ok=plan is not None,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    if plan is None:
        return
    work = fixture_work_secs(packages)
    # The module's own setup, its suite, and the fixed allowance for the steps
    # outside the run (gremlins-shard.py JOB_OVERHEAD_SECS), which no record
    # measures and every shard pays.
    setup = (
        float(env['setup_secs'])
        + float(env['suite_secs'])
        + load_script('gremlins_shard', SHARD).JOB_OVERHEAD_SECS
    )
    one_job = (setup + sum(work.values()) / int(env['workers'])) / 60
    check(
        'shard projection: one job is setup + suite + sum(RUNNABLE x mutant time x PRIOR_ERROR) / workers',
        ok=abs(plan['one_job_minutes'] - one_job) < 0.1,
        detail=f'{plan["one_job_minutes"]} vs {one_job:.1f}',
    )
    check(
        'shard projection: one job would pass the cap run 42520923530 was cancelled at',
        ok=plan['one_job_minutes'] > CI_CAP_MINUTES,
        detail=str(plan['one_job_minutes']),
    )
    got = by_package(plan['modules']['.'])
    with_mutants = {p for p, (r, n, *_) in packages.items() if r + n}
    check(
        'shard projection: every package with a mutant is assigned, none twice',
        ok=set(got) == with_mutants and all(isinstance(v['shard'], int) for v in got.values()),
        detail=str(sorted(set(got) ^ with_mutants)),
    )
    k = plan['shards']
    check(
        f'shard projection: deadset-go needs {FIXTURE_SHARDS} shards',
        ok=k == FIXTURE_SHARDS,
        detail=str(k),
    )
    projected = {p: e['work_secs'] / 60 for p, e in got.items()}
    check(
        'shard projection: no package projects under its wall time in run 42520923530',
        ok=all(projected[p] >= observed for p, observed in RUN_42520923530_MINUTES.items()),
        detail=str({p: round(projected[p], 1) for p in RUN_42520923530_MINUTES}),
    )
    check(
        'shard projection: every shard ends by the top that runner speed and the job limit allow, '
        'but one running a package alone, which no count shortens',
        ok=len(plan['projected_minutes']) == k
        and plan['top_minutes'] == round(mutation_cost.TOP_SECS / 60, 1)
        and all(
            m <= plan['top_minutes'] or sum(e['shard'] == n for e in got.values()) == 1
            for n, m in enumerate(plan['projected_minutes'], start=1)
        ),
        detail=str(plan['projected_minutes']),
    )
    loads = [0.0] * k
    for pkg, entry in got.items():
        loads[entry['shard'] - 1] += work[pkg] / int(env['workers'])
    check(
        'shard projection: each shard projects its own packages plus one setup',
        ok=all(
            abs((setup + w) / 60 - m) < 0.1
            for w, m in zip(loads, plan['projected_minutes'], strict=False)
        ),
        detail=f'{[round((setup + w) / 60, 1) for w in loads]} vs {plan["projected_minutes"]}',
    )
    check(
        'shard projection: the two slowest packages land in different shards',
        ok=got['internal/exempt']['shard'] != got['internal/findings']['shard'],
    )
    items = [
        mutation_cost.Item('.', p, w / int(env['workers']))
        for p, w in work.items()
        if sum(packages[p][:2])
    ]
    fewer = mutation_cost.pack(items, k - 1, {'.': setup})
    check(
        "shard projection: one shard fewer would end past the band's top",
        ok=max(b.load for b in fewer) > plan['top_minutes'] * 60,
        detail=str([round(b.load / 60, 1) for b in fewer]),
    )


RECORDED_RUN = HERE / 'testdata' / 'mutation-cost' / 'deadset-go-42584241747.json.gz'
RECORDED_COMPLETION = re.compile(r'^\s*(?:KILLED|LIVED|TIMED OUT|NOT VIABLE) \S+ at (\S+):\d+:\d+$')


def recorded_file_secs(times: str) -> dict[str, float]:
    """Worker-seconds per file of one recorded shard, independently of mutation_cost.py.

    A pass's first mutant line is where its analysis ended, so it is charged
    nothing and every later completion carries the wall time since the line
    before it, times the 4 workers.
    """
    out: dict[str, float] = {}
    prev = None
    for row in times.splitlines():
        stamp, _, line = row.partition('\t')
        if stamp.startswith('#'):
            continue
        if m := RECORDED_COMPLETION.match(line):
            if prev is not None:
                out[m.group(1)] = out.get(m.group(1), 0.0) + (float(stamp) - prev) * 4
            prev = float(stamp)
    return out


def test_shard_plans_a_recorded_run_from_its_costs(tmp: Path) -> None:
    """Run 42584241747 (deadset-go, 4 package shards x 3 attempts) priced from its own costs.

    The fixture holds that run's plan inputs (its per-package probe and the dry
    run's per-file mutants, from attempt 1's results) and, per attempt and
    shard, every mutant completion its job log timestamped, as
    gremlins-run.sh's stamp_lines records them.
    """
    import gzip

    fx = json.loads(gzip.open(RECORDED_RUN, 'rt').read())
    d = tmp / 'plan-dir'
    d.mkdir()
    (d / 'plan.env').write_text(''.join(f'{k}={v}\n' for k, v in fx['env'].items()) + 'sized=1\n')
    (d / 'dry-run.json').write_text(json.dumps(fx['dry_run']))
    (d / 'mutant-ms.tsv').write_text(''.join(f'{k}\t{v}\n' for k, v in fx['mutant_ms'].items()))
    plans = tmp / 'plans' / 'shard-plan-deadset-go'
    plans.mkdir(parents=True)
    target = tmp / 'source'
    sources = {f['file_name']: f'package x // {f["file_name"]}\n' for f in fx['dry_run']['files']}
    commit_fixture(
        target, {**sources, 'go.mod': 'module x\n', 'internal/load/x_test.go': 'package x\n'}
    )
    blob_dir = tmp / 'prep-blobs'

    def size(out: Path) -> subprocess.CompletedProcess:
        # The prepare phase's own blob map at the commit the module is sized at, taken
        # from the clone's HEAD and recorded under the sha the plan names.
        head = subprocess.run(
            ['git', '-C', str(target), 'rev-parse', 'HEAD'],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
        blob_dir.mkdir(exist_ok=True)
        mapped = run_shard(
            'blobmap',
            *('--source', str(target), '--sha', head, '--module', '.'),
            *('--out', str(blob_dir / '0.json')),
        )
        if mapped.returncode != 0:
            return mapped
        doc = json.loads((blob_dir / '0.json').read_text())
        (blob_dir / '0.json').write_text(json.dumps({**doc, 'sha': fx['sha']}))
        return run_shard(
            'plan',
            *('--repo', 'deadset-go', '--sha', fx['sha'], '--module', f'.={d}'),
            *('--sizing-exit=.=0', '--blobs', str(blob_dir), '--out', str(out)),
        )

    proc = size(plans / 'plan.json')
    blobs = (
        json.loads((plans / 'plan.json').read_text())['modules']['.'].get('blobs', {})
        if proc.returncode == 0
        else {}
    )
    check(
        "recorded run: the plan job sizes the module and records each sized file's git blob",
        ok=proc.returncode == 0
        and sorted(blobs) == sorted(sources)
        and all(mutation_cost.GIT_BLOB.fullmatch(b) for b in blobs.values()),
        detail=proc.stderr[-400:] + str(sorted(set(blobs) ^ set(sources))[:5]),
    )
    art = tmp / 'artifacts'
    measured: dict[str, dict[str, float]] = {}
    shard_mod = load_script('gremlins_shard', SHARD)
    # The budget, the pool and the launch a run of this mode and pool records on
    # the supervisor channel today; the recorded header rows price nothing.
    policy = shard_mod.policy_of(fx['env']['mode'], int(fx['env']['workers']))
    for key, times in sorted(fx['times'].items()):
        attempt, shard = key[1], key[3]
        (tmp / f'{key}.times').write_text(times)
        launch = next(
            (r.split('\t')[1] for r in times.splitlines() if r.startswith('#launch\t')), '0'
        )
        a = art / f'gremlins-deadset-go-{attempt}-shard{shard}'
        a.mkdir(parents=True)
        (a / 'meta.json').write_text(
            json.dumps(
                {
                    'repo': 'deadset-go',
                    'attempt': attempt,
                    'shard': shard,
                    'shards': '4',
                    'sha': fx['sha'],
                }
            )
        )
        proc = run_shard(
            'costs',
            *cost_argv(
                [('.', tmp / f'{key}.times')],
                policy=policy,
                workers=int(fx['env']['workers']),
                launch=launch,
            ),
            '--out',
            str(a / 'gremlins-costs.json'),
        )
        staged_result(a)
        check(
            f'recorded run: shard {key} records its costs',
            ok=proc.returncode == 0,
            detail=proc.stderr[-300:],
        )
        measured.setdefault(attempt, {}).update(recorded_file_secs(times))
    history = tmp / 'history'
    proc = run_shard(
        'history',
        '--repo',
        'deadset-go',
        '--artifacts-dir',
        str(art),
        '--plan',
        str(plans / 'plan.json'),
        '--sha',
        fx['sha'],
        '--expected-modules',
        '.',
        '--refused',
        '[]',
        '--grid',
        grid_of(art),
        '--out',
        str(history / 'deadset-go.json'),
    )
    check(
        'recorded run: the aggregate job folds every attempt into one history',
        ok=proc.returncode == 0 and (history / 'deadset-go.json').exists(),
        detail=proc.stderr[-300:],
    )
    plan_path = tmp / 'run-plans' / 'plan.json'
    proc = run_shard(
        'matrix',
        '--repo',
        'deadset-go',
        '--plan',
        str(plans / 'plan.json'),
        '--sha',
        fx['sha'],
        '--attempts',
        '3',
        '--history',
        str(history / 'deadset-go.json'),
        '--out-plan',
        str(plan_path),
    )
    check(
        'recorded run: the shard job writes the run plan',
        ok=proc.returncode == 0 and plan_path.exists(),
        detail=proc.stderr[-400:],
    )
    if not plan_path.exists():
        return
    plan = json.loads(plan_path.read_text())
    files = plan['modules']['.']['files']
    dry = {f['file_name'] for f in fx['dry_run']['files']}
    check(
        'recorded run: every file of the dry run is in exactly one shard',
        ok=set(files) == dry
        and all(1 <= f.get('shard', 0) <= plan['shards'] for f in files.values()),
        detail=str(sorted(set(files) ^ dry)[:5]),
    )
    exempt = {f['shard'] for p, f in files.items() if p.startswith('internal/exempt/')}
    check(
        'recorded run: internal/exempt, over the target alone, is split by file',
        ok=len(exempt) > 1,
        detail=str(exempt),
    )
    by_pkg: dict[str, float] = {}
    for p, f in files.items():
        by_pkg[p.rsplit('/', 1)[0]] = by_pkg.get(p.rsplit('/', 1)[0], 0.0) + f['work_secs']
    probe = {
        p: n * fx['mutant_ms'][f'{fx["go_module"]}/{p}'] / 1000 / 4
        for p, n in (('cmd/deadset-go', 228), ('internal/load', 586))
    }
    check(
        'recorded run: history prices cmd/deadset-go under its probe and internal/load over it',
        ok=by_pkg['cmd/deadset-go'] < probe['cmd/deadset-go'] / 2
        and by_pkg['internal/load'] > probe['internal/load'] * 1.4,
        detail=f'{ {p: round(by_pkg[p]) for p in probe} } vs probe { {p: round(v) for p, v in probe.items()} }',
    )
    setup = json.loads((history / 'deadset-go.json').read_text())['modules']['.']['setup_secs']
    attempts = []
    for _, secs in sorted(measured.items()):
        loads = [setup] * plan['shards']
        for p, f in files.items():
            loads[f['shard'] - 1] += secs.get(p, 0.0) / 4
        attempts.append([load / 60 for load in loads])
    faults = mutation_cost.bar_faults(plan['projected_minutes'], attempts)
    check(
        f"recorded run: the run ends within {mutation_cost.BAND:.0%} of its projection, no shard's mean "
        f'more than {mutation_cost.BAND:.0%} over, and every attempt by {mutation_cost.SAFE_JOB_MINUTES} min',
        ok=not faults,
        detail=f'{faults} {[[round(x, 1) for x in a] for a in attempts]} vs {plan["projected_minutes"]}',
    )
    edited = 'cmd/deadset-go/analyze.go'
    commit_fixture(target, {edited: 'package x // edited\n'})
    procs = [size(plans / 'edited.json')]
    edited_sha = json.loads((plans / 'edited.json').read_text())['sha']
    pinned = ('--sha', edited_sha, '--attempts', '3')
    procs.append(
        run_shard(
            'matrix',
            *('--repo', 'deadset-go', '--plan', str(plans / 'edited.json'), *pinned),
            *(
                '--history',
                str(history / 'deadset-go.json'),
                '--out-plan',
                str(tmp / 'edited.json'),
            ),
        )
    )
    procs.append(
        run_shard(
            'matrix',
            *('--repo', 'deadset-go', '--plan', str(plans / 'edited.json'), *pinned),
            *('--out-plan', str(tmp / 'first.json')),
        )
    )
    check(
        'recorded run: the edited tree plans, and its matrix plans with and without history',
        ok=all(p.returncode == 0 for p in procs),
        detail=' | '.join(f'rc={p.returncode} {p.stderr[-200:]}' for p in procs),
    )
    again = json.loads((tmp / 'edited.json').read_text())['modules']['.']['files']
    sized = json.loads((plans / 'edited.json').read_text())['modules']['.']['files'][edited]
    check(
        'recorded run: a file whose blob changed since its measure is priced at its prior times '
        'PRIOR_ERROR, the rest from history',
        ok=again[edited]['cost'] == 'prior'
        and again[edited]['work_secs']
        == round(sized['prior_secs'] * mutation_cost.PRIOR_ERROR / 4, 1)
        and {f['cost'] for p, f in again.items() if p != edited}
        == {f['cost'] for f in files.values()},
        detail=f'{again.get(edited)} {sized}',
    )
    first = json.loads((tmp / 'first.json').read_text())['modules']['.']['files']
    sizes = json.loads((plans / 'edited.json').read_text())['modules']['.']['files']
    for label, priced in (('no history', first), ('its own history, one file edited', again)):
        off = [
            p
            for p, f in priced.items()
            if f['cost'] == 'prior'
            and abs(f['work_secs'] - sizes[p]['prior_secs'] * mutation_cost.PRIOR_ERROR / 4) > 0.05
        ]
        check(
            f'recorded run, {label}: every file priced from its prior costs its prior times '
            'PRIOR_ERROR, never a rate taken from other files',
            ok=not off and any(f['cost'] == 'prior' for f in priced.values()),
            detail=str(off[:5]),
        )
    old = [setup] * 4
    for p in files:
        old[fx['old_plan_shards'][p.rsplit('/', 1)[0]] - 1] += measured['2'].get(p, 0.0) / 4
    check(
        "recorded run: the run's own package plan, under the same measure, overshot its 240-min target by 15%",
        ok=max(old) > 240 * 60 * 1.15,
        detail=str([round(x / 60, 1) for x in old]),
    )


def test_runner_stamps_each_output_line(tmp: Path) -> None:
    src = shell_function('stamp_lines')
    check('runner stamps: stamp_lines extracted from gremlins-run.sh', ok=bool(src))
    text = RUNNER.read_text()
    check(
        'runner stamps: the record opens on the pass count the run undertook, every pass opens '
        'with its own start row and closes with its end row, and every pass pipes both of '
        "gremlins' streams through stamp_lines",
        ok='printf \'#passes\\t%s\\n\' "${#passes[@]}" >"${OUT}.times"' in text
        and re.search(
            r'printf \'#start\\t%s\\n\' "\$\{EPOCHREALTIME/,/\.\}" >>"\$\{OUT\}\.times"',
            text,
        )
        is not None
        and re.search(
            r'printf \'#end\\t%s\\n\' "\$\{EPOCHREALTIME/,/\.\}" >>"\$\{OUT\}\.times"',
            text,
        )
        is not None
        and re.search(
            r'"\$\{limit\[@\]\}" gremlins unleash .*--output "\$\{doc\}" \. 2>&1 \| '
            r'stamp_lines "\$\{OUT\}\.times" \|\| rc=\$\?',
            text,
            re.DOTALL,
        )
        is not None
        and re.search(r'^unleash_mutants$', text, re.MULTILINE) is not None,
    )
    if not src:
        return
    rec = tmp / 'out.times'
    rec.write_text('#workers\t4\n')
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{src}\n'
                f'printf "a b\\n  KILLED x\\nlast" | stamp_lines "$1" "$2"'
            ),
            'bash',
            str(rec),
            str(tmp / 'none-1'),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    rows = rec.read_text().splitlines()
    check(
        'runner stamps: every line reaches the log through gha_say, the unterminated last one too',
        ok=proc.returncode == 0 and proc.stdout == '- a b\n-   KILLED x\n- last\n',
        detail=repr(proc.stdout),
    )
    check(
        'runner stamps: each line is appended behind its epoch time, after what the file held',
        ok=rows[0] == '#workers\t4'
        and [r.split('\t', 1)[1] for r in rows[1:]] == ['a b', '  KILLED x', 'last']
        and all(re.fullmatch(r'\d{10}\.\d+', r.split('\t', 1)[0]) for r in rows[1:]),
        detail=str(rows),
    )
    # A mutant's position names the measured repository's own file, so gremlins'
    # stream is target-controlled output like the logs the other phases replay.
    rec.write_text('')
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{src}\n'
                'printf "::error::pwned\\n##[warning]x\\n" | stamp_lines "$1" "$2"'
            ),
            'bash',
            str(rec),
            str(tmp / 'none-2'),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    rows = rec.read_text().splitlines()
    check(
        "runner stamps: gremlins' own stream says nothing the runner reads as a command, and the "
        'record keeps the raw line',
        ok=proc.returncode == 0
        and proc.stdout == '- ::error::pwned\n- #%23[warning]x\n'
        and [r.split('\t', 1)[1] for r in rows] == ['::error::pwned', '##[warning]x'],
        detail=f'out={proc.stdout!r} rows={rows}',
    )
    rec.write_text('')
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            f'set -euo pipefail\n{GHA_LOG}{src}\n{{ echo x; exit 7; }} | stamp_lines "$1" "$2"',
            'bash',
            str(rec),
            str(tmp / 'none-3'),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "runner stamps: under pipefail the run keeps gremlins' exit status",
        ok=proc.returncode == 7,
        detail=str(proc.returncode),
    )


def test_runner_logs_both_of_gremlins_streams(tmp: Path) -> None:
    """gremlins writes on both handles, and both carry the measured repository's text.

    v0.8.0 runs the target's `go mod download` on its own stdout and stderr on every
    pass, profile reuse included (internal/coverage/coverage.go:189 Run and :254
    runFromProfile both call downloadModules at :316), and
    log.Init(color.Output, color.Error) (cmd/gremlins/main.go) gives the error logger
    stderr, where a mutant position and the repository's own //nomutant text land.
    """
    srcs = [shell_function(fn) for fn in UNLEASH_FUNCS]
    check(
        'runner streams: unleash_mutants, stamp_lines and the deadline block extracted',
        ok=all(srcs) and bool(deadline_src()),
    )
    if not all(srcs) or not deadline_src():
        return
    bin_dir = tmp / 'bin'
    bin_dir.mkdir()
    (bin_dir / 'gremlins').write_text(
        '#!/bin/sh\nfor a in "$@"; do case "${last:-}" in --output) o="$a" ;; esac; last="$a"; done\n'
        'printf \'{"files":[]}\\n\' >"$o"\n'
        'echo "Reusing coverage profile /tmp/1.profile (test run took 1s)"\n'
        "printf '::error::pwned\\n##[warning]x\\n' >&2\n"
        # An uncovered mutant costs nothing and is where this pass dispatched, so
        # the completion below is one a measure prices (gremlins-shard.py
        # module_costs leaves a pass's first reported line unpriced).
        f'echo "{mutant_line("NOT COVERED", "INVERT_LOGICAL", "a1.go", "1:1")}"\n'
        f'echo "{mutant_line("KILLED", "ARITHMETIC_BASE", "a1.go", "3:4")}"\n'
        'printf \'%s\\n\' "go: downloading example.com/dep v1.2.3" >&2\n'
    )
    (bin_dir / 'gremlins').chmod(0o755)
    out = tmp / 'out.json'
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{deadline_src()}{"".join(srcs)}\n{RUN_PATHS}'
                'workers=2 coefficient=3 mode=per-package MUTANT_TIMEOUT_MIN=60s MODULE_REL=.\n'
                'timeout_policy_base=min60\nPOLICY=min60-coef3\nunleash_flags=(--coverpkg ./...)\n'
                "mode_flags=()\ntimeout_flags=()\npasses=($'/tmp/1.profile\\t1s')\n"
                'unleash_mutants'
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, 'PATH': f'{bin_dir}:{os.environ["PATH"]}', 'OUT': str(out)},
    )
    log = (proc.stdout + proc.stderr).splitlines()
    rows = [r.split('\t', 1)[1] for r in Path(f'{out}.times').read_text().splitlines()]
    check(
        "runner streams: gremlins' stderr says nothing the step log reads as a command, and the "
        'line the cost parser reads is kept raw',
        ok=proc.returncode == 0
        and '- ::error::pwned' in log
        and '- #%23[warning]x' in log
        and '- go: downloading example.com/dep v1.2.3' in log
        and not any(line.startswith('##[') or line == '::error::pwned' for line in log)
        and '::error::pwned' in rows
        and mutant_line('KILLED', 'ARITHMETIC_BASE', 'a1.go', '3:4') in rows,
        detail=f'rc={proc.returncode} log={log} rows={rows}',
    )
    costs = tmp / 'costs.json'
    rec = run_shard('costs', *cost_argv([('.', Path(f'{out}.times'))]), '--out', str(costs))
    doc = json.loads(costs.read_text()) if rec.returncode == 0 else {}
    check(
        'runner streams: the interleaved stderr rows price nothing, so the record is the same '
        'one mutant',
        ok=sorted(doc.get('modules', {}).get('.', {}).get('files', {}).get('a1.go', {}))
        == ['3:4 ARITHMETIC_BASE'],
        detail=f'{doc} {rec.stderr[-200:]}',
    )


REPLAY_RUN = HERE / 'testdata' / 'mutation-cost' / 'deadset-go-43328219246.json.gz'


def test_shard_replays_a_recorded_run_per_mutant(tmp: Path) -> None:
    """Run 43328219246 (deadset-go, 5 shards x 3 attempts) replayed per mutant.

    The fixture holds that run's sizing, each file's runnable mutant keys (every
    one completed in each attempt) and, per attempt and shard, each completion
    its job log timestamped, with the launch set so the record's setup is the
    one that shard's cost artifact measured.
    """
    import contextlib
    import gzip
    import io

    shard = load_script('gremlins_shard', SHARD)
    fx = json.loads(gzip.open(REPLAY_RUN, 'rt').read())
    sizing = fx['sizing']
    files = sizing['modules']['.']['files']
    art = tmp / 'artifacts'
    per: dict[str, dict[str, dict[str, list[float]]]] = {}
    setups = []
    for key, times in sorted(fx['times'].items()):
        attempt, n = key[1], key[3]
        rec_path = tmp / f'{key}.times'
        rec_path.write_text(times)
        led = tmp / f'{key}.ledger'
        launch = next(
            (r.split('\t')[1] for r in times.splitlines() if r.startswith('#launch\t')), '0'
        )
        led.write_text(
            ledger_text(
                1,
                [(1, 'report', None)],
                policy=shard.policy_of(
                    sizing['modules']['.']['mode'], int(sizing['modules']['.']['workers'])
                ),
                inventory='0' * 64,
            )
            .replace('#workers\t2\n', f'#workers\t{sizing["modules"]["."]["workers"]}\n')
            .replace('#launch\t1\n', f'#launch\t{launch}\n')
        )
        rec = shard.module_costs('.', rec_path, led, done_of(times))
        setups.append(rec['setup_secs'])
        for path, secs in rec['files'].items():
            per.setdefault(attempt, {}).setdefault(path, {}).update(secs)
        a = art / f'gremlins-deadset-go-{attempt}-shard{n}'
        a.mkdir(parents=True)
        (a / 'meta.json').write_text(
            json.dumps(
                {
                    'repo': 'deadset-go',
                    'attempt': attempt,
                    'shard': n,
                    'shards': '5',
                    **({'sha': sizing['sha']} if 'sha' in sizing else {}),
                }
            )
        )
        (a / 'gremlins-costs.json').write_text(json.dumps({'modules': {'.': rec}}))
        staged_result(a)
    plan_path = tmp / 'plan.json'
    plan_path.write_text(json.dumps(sizing))
    history = shard.history(
        'deadset-go',
        art,
        None,
        plan_path,
        sha=sizing.get('sha'),
        expected=['.'],
        refused=[],
        grid=json.loads(grid_of(art)),
    )
    measured = history['modules']['.']['files']
    # One mutant per pass is the line its dispatch stamp came off, and that one
    # is unmeasured by design (gremlins-shard.py module_costs): it is priced from
    # its package prior instead of at the zero gap between its line and itself.
    passes_per_shard = 1
    unpriced = sum(
        f['runnable'] - sum(len(v) for v in measured.get(p, {}).get('secs', {}).values())
        for p, f in files.items()
    )
    check(
        'replay: every runnable mutant has one measure, its mean over the three attempts, bar '
        "the one mutant per pass whose own completion carried that pass's dispatch stamp",
        ok=all(
            sum(len(v) for v in measured.get(p, {}).get('secs', {}).values()) <= f['runnable']
            for p, f in files.items()
        )
        and 0 <= unpriced <= len(fx['times']) // 3 * passes_per_shard
        and history['slowdown'] is not None,
        detail=f'unpriced={unpriced} '
        + str([p for p, f in files.items() if p not in measured and f['runnable']][:5]),
    )

    def replay(plan: dict) -> list[list[float]]:
        """Each attempt's minutes per shard of PLAN from what the attempt measured of its mutants."""
        setup = sum(setups) / len(setups)
        out = []
        for attempt in sorted(per):
            jobs = [setup] * plan['shards']
            for p, f in plan['modules']['.']['files'].items():
                secs = sum(v for vs in per[attempt].get(p, {}).values() for v in vs)
                jobs[f['shard'] - 1] += secs / sizing['modules']['.']['workers']
            out.append([j / 60 for j in jobs])
        return out

    bound = mutation_cost.BOUND_SECS / 60
    for label, hist in (('its own history', history), ('no history', None)):
        with contextlib.redirect_stderr(io.StringIO()):
            plan, _ = shard.assign(sizing, hist)
        attempts = replay(plan)
        slowest = max(max(a) for a in attempts)
        held: dict[int, list[str]] = {}
        for p, f in plan['modules']['.']['files'].items():
            held.setdefault(f['shard'], []).append(f'.:{p}')
        # A shard projected past the bound runs one estimated file alone under its job's deadline.
        over = [
            n
            for n, m in enumerate(plan['projected_minutes'], start=1)
            if m is not None and m > bound
        ]
        check(
            f'replay: planned from {label}, every job of every attempt ends by '
            f'{mutation_cost.SAFE_JOB_MINUTES} min, every shard holds a file and only a lone '
            'estimate passes the bound',
            ok=slowest <= mutation_cost.SAFE_JOB_MINUTES
            and shard.valid_plan(plan) == ''
            and all(len(held.get(n, [])) == 1 and held[n][0] in plan['deadline'] for n in over)
            and (hist is None or not over),
            detail=f'{plan["shards"]} shards, slowest {slowest:.1f} {plan["projected_minutes"]}',
        )
        if hist is not None:
            costs = {f['cost'] for f in plan['modules']['.']['files'].values()}
            faults = mutation_cost.bar_faults(plan['projected_minutes'], attempts)
            check(
                'replay: priced from its own measures, the plan meets the bar on its own attempts',
                ok=costs <= {'measured', 'partial'} and faults == [],
                detail=f'{costs} {faults}',
            )


def test_runner_stops_at_the_run_deadline_with_its_costs_on_record(tmp: Path) -> None:
    srcs = [shell_function(fn) for fn in UNLEASH_FUNCS]
    check(
        'runner deadline: unleash_mutants, limit_to_deadline and the deadline block extracted '
        'from gremlins-run.sh',
        ok=all(srcs) and bool(deadline_src()),
    )
    if not all(srcs) or not deadline_src():
        return
    bin_dir = tmp / 'bin'
    bin_dir.mkdir()
    # Each stub run names the mutants of the pass whose profile it was given, as
    # gremlins does: the pass's own, and the other pass's as NOT COVERED.
    (bin_dir / 'gremlins').write_text(
        '#!/bin/bash\nfor a in "$@"; do case "${last:-}" in --coverage-profile) p="$a";; '
        '--output) o="$a";; esac; last="$a"; done\n'
        'n=$(basename "$p" .profile)\n'
        'printf \'{"files":[]}\\n\' >"$o"\n'
        'echo "Reusing coverage profile ${p} (test run took 1s)"\n'
        # An uncovered mutant costs nothing and is where the pass dispatched, so
        # the two completions behind it are the ones a measure prices.
        f'echo "{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "other.go", "1:2")}"\n'
        f'echo "{mutant_line("KILLED", "ARITHMETIC_BASE", "a${n}.go", "3:4")}"\n'
        f'echo "{mutant_line("LIVED", "ARITHMETIC_BASE", "a${n}.go", "5:6")}"\n'
        'exec sleep "${STUB_SLEEP:-0}"\n'
    )
    (bin_dir / 'gremlins').chmod(0o755)
    out = tmp / 'out.json'

    def run(
        deadline: str, sleep: str, passes: int = 1
    ) -> tuple[subprocess.CompletedProcess, float]:
        out.with_name('out.json.times').unlink(missing_ok=True)
        out.with_name('manifest.json').unlink(missing_ok=True)
        for stale in tmp.glob('out-pass-*.json'):
            stale.unlink()
        listed = ' '.join(f"$'/tmp/{n}.profile\\t1s'" for n in range(1, passes + 1))
        started = time.monotonic()
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{deadline_src()}{"".join(srcs)}\n{RUN_PATHS}'
                    'workers=2 coefficient=3 mode=per-package MUTANT_TIMEOUT_MIN=60s MODULE_REL=.\n'
                    'timeout_policy_base=min60\nPOLICY=min60-coef3\n'
                    'unleash_flags=(--coverpkg ./...)\ntimeout_flags=()\n'
                    f'mode_flags=()\npasses=({listed})\nunleash_mutants'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'PATH': f'{bin_dir}:{os.environ["PATH"]}',
                'OUT': str(out),
                'RUN_DEADLINE': deadline,
                'STUB_SLEEP': sleep,
            },
        )
        return proc, time.monotonic() - started

    proc, took = run(str(int(time.time()) + 64), '120')
    check(
        'runner deadline: a pass still running at the deadline is stopped there with exit 124',
        ok=proc.returncode == 124 and took < 30,
        detail=f'rc={proc.returncode} {took:.1f}s {proc.stderr[-200:]}',
    )
    costs = tmp / 'costs.json'
    rec = run_shard('costs', *cost_argv([('.', Path(f'{out}.times'))]), '--out', str(costs))
    doc = json.loads(costs.read_text()) if rec.returncode == 0 else {}
    check(
        'runner deadline: the stopped pass leaves a cost record of the mutants it finished',
        ok=sorted(doc.get('modules', {}).get('.', {}).get('files', {}).get('a1.go', {}))
        == ['3:4 ARITHMETIC_BASE', '5:6 ARITHMETIC_BASE'],
        detail=f'{doc} {rec.stderr[-200:]}',
    )
    proc, _ = run(str(int(time.time()) - 1), '0')
    check(
        'runner deadline: a deadline already passed runs no pass and exits 124',
        ok=proc.returncode == 124
        and 'run deadline passed' in proc.stdout
        and not out.with_name('out.json.times').exists(),
        detail=f'rc={proc.returncode} {proc.stdout[-200:]}',
    )
    proc, _ = run('', '0')
    check(
        'runner deadline: with no deadline the pass runs to its end',
        ok=proc.returncode == 0 and 'LIVED' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stderr[-200:]}',
    )
    phase = out.with_name('out.phase')
    check(
        'runner deadline: the first pass marks the module as mutating, so a module stopped here '
        'is not recorded as stopped in its coverage run',
        ok=phase.exists() and phase.read_text() == 'mutating\n',
        detail=phase.read_text() if phase.exists() else f'{phase} missing',
    )
    proc, _ = run('', '0', passes=3)
    docs = sorted(p.name for p in tmp.glob('out-pass-*.json'))
    recorded = json.loads(out.with_name('manifest.json').read_text())
    check(
        'runner deadline: every pass of the module writes its own result, and the manifest '
        'records the three of them under the module, mode and timeout policy that ran them',
        ok=proc.returncode == 0
        and docs == ['out-pass-1.json', 'out-pass-2.json', 'out-pass-3.json']
        and recorded
        == {
            'module': '.',
            'mode': 'per-package',
            'timeout_policy': 'min60-coef3',
            'passes': [
                {'id': f'pass {n}', 'report': f'out-pass-{n}.json', 'outcome': 'report'}
                for n in (1, 2, 3)
            ],
        }
        and proc.stdout.count('KILLED') == 3,
        detail=f'rc={proc.returncode} {docs} {recorded} {proc.stdout[-200:]}',
    )
    bounds = [
        r.split('\t', 1)
        for r in out.with_name('out.json.times').read_text().splitlines()
        if r.startswith(('#start', '#end'))
    ]
    check(
        'runner deadline: a fractional start and end row bound each pass, so a pass that '
        'reported no mutant still has a duration to charge',
        ok=[k for k, _ in bounds] == ['#start', '#end'] * 3
        and all(re.fullmatch(r'\d{10}\.\d+', v) for _, v in bounds),
        detail=str(bounds),
    )
    # 65 s leaves the first pass a 5 s bound (the deadline less the kill grace)
    # and nothing for the second, so the run stops between the two.
    proc, took = run(str(int(time.time()) + 65), '4', passes=3)
    rec = run_shard('costs', *cost_argv([('.', Path(f'{out}.times'))]), '--out', str(costs))
    doc = json.loads(costs.read_text()) if rec.returncode == 0 else {}
    measured = sorted(doc.get('modules', {}).get('.', {}).get('files', {}))
    check(
        'runner deadline: a deadline between two passes stops the run at 124, with the passes '
        'it finished on record',
        ok=proc.returncode == 124
        and took < 30
        and measured == ['a1.go']
        and not (tmp / 'out-pass-3.json.mode').exists(),
        detail=f'rc={proc.returncode} {took:.1f}s {measured} {proc.stdout[-200:]}',
    )
    container = CONTAINER.read_text()
    check(
        'runner deadline: the container hands RUN_DEADLINE to a run, never to a plan',
        ok='[ -z "${RUN_DEADLINE:-}" ] || role_env+=(-e RUN_DEADLINE="${RUN_DEADLINE}")'
        in container,
    )


def at(secs: dict, blob: str = 'a' * 40) -> dict:
    """A cost history's entry of one file: its measures per mutant key at BLOB."""
    return {'blob': blob, 'secs': secs}


def under(mode: str, workers: int) -> str:
    """The timeout policy a module of MODE on WORKERS runs under.

    A measure belongs to the budget its mutant ran under, so a history record
    must carry this word for next week's plan to price from it at all
    (gremlins-shard.py policy_of and assign).
    """
    return load_script('gremlins_shard', SHARD).policy_of(mode, workers)


def test_shard_history_carries_each_unmeasured_file_from_the_last_run(tmp: Path) -> None:
    art = tmp / 'artifacts'
    for n, doc in (
        (
            1,
            {
                'modules': {
                    '.': {
                        'workers': 4,
                        'setup_secs': 100.0,
                        'files': {'a.go': {'1:1 X': [8.0]}},
                    }
                }
            },
        ),
        (2, {'modules': [1]}),
        (3, {'modules': {'.': 'junk'}}),
    ):
        d = art / f'gremlins-r-1-shard{n}'
        d.mkdir(parents=True)
        (d / 'meta.json').write_text(
            json.dumps({'repo': 'r', 'attempt': '1', 'shard': n, 'shards': '3', 'sha': FIXTURE_SHA})
        )
        (d / 'gremlins-costs.json').write_text(json.dumps(doc))
        # The merged result and state record of the same shard: a week the record
        # cannot reconcile is priced from nothing at all.
        staged_result(d, ('.', 'tools'))
    prev = tmp / 'prev.json'
    prev.write_text(
        json.dumps(
            {
                'repo': 'r',
                'modules': {
                    '.': {
                        'files': {
                            'a.go': at({'1:1 X': [50.0], '2:1 X': [5.0]}),
                            'b.go': at({'1:1 X': [30.0]}),
                            'gone.go': at({'1:1 X': [1.0]}),
                            'edited.go': at({'1:1 X': [1.0]}),
                        },
                        'setup_secs': 90.0,
                    },
                    'tools': {'files': {'t.go': at({'1:1 X': [4.0]})}, 'setup_secs': 20.0},
                    'removed': {'files': {'r.go': at({'1:1 X': [4.0]})}, 'setup_secs': 20.0},
                },
            }
        )
    )
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'r',
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'files': {'a.go': {}, 'b.go': {}, 'c.go': {}, 'edited.go': {}},
                        'blobs': {
                            **dict.fromkeys(('a.go', 'b.go', 'c.go'), 'a' * 40),
                            'edited.go': 'b' * 40,
                        },
                    },
                    'tools': {'mode': 'integration', 'files': {}, 'blobs': {'t.go': 'a' * 40}},
                },
            }
        )
    )
    out = tmp / 'h.json'
    proc = run_shard(
        'history',
        '--repo',
        'r',
        '--artifacts-dir',
        str(art),
        '--previous',
        str(prev),
        '--plan',
        str(plan),
        *history_record(art, '. tools'),
        '--out',
        str(out),
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 and out.exists() else {}
    check(
        'shard history: a record whose modules are not an object is skipped, not a crash',
        ok=proc.returncode == 0,
        detail=proc.stderr[-300:],
    )
    check(
        "shard history: this run's measure of a mutant wins, an unmeasured mutant keeps its last "
        'at its blob, an edited or deleted file goes',
        ok=doc.get('modules', {}).get('.')
        == {
            'files': {'a.go': at({'1:1 X': [8.0], '2:1 X': [5.0]}), 'b.go': at({'1:1 X': [30.0]})},
            'setup_secs': 100.0,
            # No cost record of this run named a policy, so its measures read as
            # the one those runs had (gremlins-merge.ABSENT_POLICY).
            'timeout_policy': 'suite-product',
        },
        detail=str(doc),
    )
    check(
        'shard history: a module this run never measured keeps its history, a removed one goes',
        ok=doc.get('modules', {}).get('tools')
        == {
            'files': {'t.go': at({'1:1 X': [4.0]})},
            'setup_secs': 20.0,
            'timeout_policy': 'suite-product',
        }
        and 'removed' not in doc.get('modules', {}),
        detail=str(doc),
    )
    proc = run_shard(
        'history',
        '--repo',
        'r',
        '--artifacts-dir',
        str(art),
        '--previous',
        str(tmp / 'none'),
        '--plan',
        str(tmp / 'none'),
        *history_record(art, '. tools'),
        '--out',
        str(out),
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        "shard history: with no previous history or plan, no file's version is known, so only "
        'the setup is kept',
        ok=doc.get('modules', {}).get('.')
        == {'files': {}, 'setup_secs': 100.0, 'timeout_policy': 'suite-product'},
        detail=f'{doc} {proc.stderr[-200:]}',
    )


def test_shard_costs_read_the_stamped_record(tmp: Path) -> None:
    rec = tmp / 'm.times'
    rec.write_text(
        '#start\t1100.0\n'
        '1001.0\tbuilding\n'
        '1100.0\tReusing coverage profile /tmp/gremlins-cov/1.profile (test run took 1.2s)\n'
        f'1101.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "a.go", "1:2")}\n'
        f'1110.0\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4")}\n'
        f'1130.0\t{mutant_line("LIVED", "INVERT_LOGICAL", "pkg/b.go", "5:6")}\n'
        f'1131.0\t{mutant_line("TIMED OUT", "INVERT_LOGICAL", "pkg/b.go", "7:8")}\n'
        'junk line\n'
        '1140.0\tMutation testing completed in 40s\n'
    )
    out = tmp / 'costs.json'
    proc = run_shard(
        'costs',
        *cost_argv([('.', rec), ('gone', tmp / 'none.times')], launch='1000.0'),
        '--out',
        str(out),
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        'shard costs: each run mutant is charged its gap from the mutant line before it, '
        "times the workers, the pass's first mutant line ending its analysis",
        ok=doc.get('modules', {}).get('.')
        == {
            # Measured setup alone: the fixed job allowance is the plan's to add
            # (gremlins-shard.py JOB_OVERHEAD_SECS), not a measure of this run.
            'setup_secs': 101.0,
            'files': {
                'a.go': {'3:4 ARITHMETIC_BASE': [18.0]},
                'pkg/b.go': {'5:6 INVERT_LOGICAL': [40.0], '7:8 INVERT_LOGICAL': [2.0]},
            },
            # The budget the supervisor ledger recorded for the run.
            'timeout_policy': 'min60-coef3',
        },
        detail=f'{doc} {proc.stderr[-300:]}',
    )
    check(
        'shard costs: a module with no record is left out with a warning',
        ok='gone' not in doc.get('modules', {}) and 'module gone: no cost record' in proc.stderr,
        detail=proc.stderr[-300:],
    )
    rec.write_text('#start\t1100.0\n')
    proc = run_shard('costs', *cost_argv([('.', rec)], workers=0), '--out', str(out))
    check(
        'shard costs: a ledger with no worker count is no record, and a job that measured no '
        'build records its build as unknown, never as 0 s',
        ok=proc.returncode == 0
        and json.loads(out.read_text()) == {'job': {'build_secs': None}, 'modules': {}},
        detail=proc.stderr[-300:],
    )
    proc = run_shard('costs', *cost_argv([('.', rec)], ledgers=False), '--out', str(out))
    check(
        'shard costs: a module whose supervisor ledger was not passed is priced by nothing',
        ok=proc.returncode == 0
        and json.loads(out.read_text()) == {'job': {'build_secs': None}, 'modules': {}}
        and 'module .: no cost record' in proc.stderr,
        detail=proc.stderr[-300:],
    )


def test_shard_costs_charge_each_pass_from_its_own_start(tmp: Path) -> None:
    """A pass's startup is charged to no mutant.

    Every pass re-analyses the whole module and reports every mutant outside its
    profile before it runs one, and charging each completion the gap since the
    previous one would land that startup on the pass's first mutant — the same
    mutant every week, in the record next week's shards are sized from.
    """
    rec = tmp / 'passes.times'
    rec.write_text(
        '#start\t1010.0\n'
        '1010.0\tReusing coverage profile /tmp/gremlins-cov/1.profile (test run took 1.2s)\n'
        f'1016.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "a.go", "1:2")}\n'
        f'1016.5\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4")}\n'
        f'1018.5\t{mutant_line("LIVED", "ARITHMETIC_BASE", "a.go", "5:6")}\n'
        '#end\t1019.0\n'
        '#start\t1040.0\n'
        '1040.0\tReusing coverage profile /tmp/gremlins-cov/2.profile (test run took 3.4s)\n'
        f'1041.0\t{mutant_line("KILLED", "INVERT_LOGICAL", "b.go", "1:2")}\n'
        f'1046.0\t{mutant_line("KILLED", "INVERT_LOGICAL", "b.go", "7:8")}\n'
        '#end\t1046.5\n'
        '#start\t1050.0\n'
        '1050.0\tReusing coverage profile /tmp/gremlins-cov/3.profile (test run took 1s)\n'
        '#end\t1062.0\n'
    )
    out = tmp / 'costs.json'
    proc = run_shard(
        'costs', *cost_argv([('.', rec)], launch='1000.0', passes=3), '--out', str(out)
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        'shard costs: a pass charges from its first mutant line, so the 6 s it spent analysing '
        'lands in setup and not on the mutant that came out of it, the 21 s between passes is '
        "nobody's, and a pass that reported no mutant at all is setup whole",
        ok=doc.get('modules', {}).get('.')
        == {
            'setup_secs': 10.0 + 6.0 + 12.0,
            'files': {
                'a.go': {'3:4 ARITHMETIC_BASE': [1.0], '5:6 ARITHMETIC_BASE': [4.0]},
                'b.go': {'7:8 INVERT_LOGICAL': [10.0]},
            },
            'timeout_policy': 'min60-coef3',
        },
        detail=f'{doc} {proc.stderr[-300:]}',
    )
    # Pass 2 above opens on a completion, so its own duration is unknown: the
    # mutant that line reports takes no sample at all, where charging it the gap
    # between its own line and itself priced it at zero every week.
    check(
        "shard costs: the mutant a pass's first reported line names is priced by no measure, "
        'rather than by the zero gap between that line and itself',
        ok='1:2 INVERT_LOGICAL'
        not in doc.get('modules', {}).get('.', {}).get('files', {}).get('b.go', {}),
        detail=str(doc.get('modules', {}).get('.', {}).get('files', {}).get('b.go')),
    )
    # The expensive case the zero priced wrong: one 40 s survivor, reported
    # first, with a cheap mutant behind it.
    slow = tmp / 'slow.times'
    slow.write_text(
        '#start\t1000.0\n'
        '1000.0\tReusing coverage profile /tmp/gremlins-cov/1.profile (test run took 1s)\n'
        f'1040.0\t{mutant_line("LIVED", "INVERT_LOGICAL", "slow.go", "1:2")}\n'
        f'1041.0\t{mutant_line("KILLED", "INVERT_LOGICAL", "slow.go", "3:4")}\n'
        '#end\t1041.5\n'
    )
    out = tmp / 'slow-costs.json'
    proc = run_shard(
        'costs', *cost_argv([('.', slow)], workers=1, launch='1000.0'), '--out', str(out)
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    rec = doc.get('modules', {}).get('.', {})
    check(
        'shard costs: a 40 s survivor reported first is neither priced at zero nor charged to '
        "the job's setup, and the mutant behind it keeps its own second",
        ok=rec.get('files') == {'slow.go': {'3:4 INVERT_LOGICAL': [1.0]}}
        and rec.get('setup_secs') == 0.0
        and rec.get('timeout_policy') == 'min60-coef3',
        detail=f'{doc} {proc.stderr[-300:]}',
    )
    # v0.8.0 prints an ERRORED line for a mutant it tried to judge and could not,
    # which is one of the lines REPORTED matches and none of COMPLETION's.
    errored = tmp / 'errored.times'
    errored.write_text(
        '#start\t1000.0\n'
        '1000.0\tReusing coverage profile /tmp/gremlins-cov/1.profile (test run took 1s)\n'
        f'1010.0\t{mutant_line("ERRORED", "ARITHMETIC_BASE", "a.go", "1:2")}\n'
        f'1012.0\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4")}\n'
        '#end\t1013.0\n'
    )
    out = tmp / 'errored-costs.json'
    proc = run_shard(
        'costs', *cost_argv([('.', errored)], workers=1, launch='1000.0'), '--out', str(out)
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    rec = doc.get('modules', {}).get('.', {})
    check(
        'shard costs: an ERRORED line is where its pass stopped analysing, so the 10 s before '
        'it is setup and the mutant judged after it keeps its own 2 s, while the errored mutant '
        'is priced by no measure',
        ok=rec.get('files') == {'a.go': {'3:4 ARITHMETIC_BASE': [2.0]}}
        and rec.get('setup_secs') == 10.0,
        detail=f'{doc} {proc.stderr[-300:]}',
    )
    only = tmp / 'errored-only.times'
    only.write_text(
        '#start\t2000.0\n'
        '2000.0\tReusing coverage profile /tmp/gremlins-cov/1.profile (test run took 1s)\n'
        f'2010.0\t{mutant_line("ERRORED", "ARITHMETIC_BASE", "a.go", "1:2")}\n'
        '#end\t2040.0\n'
    )
    out = tmp / 'errored-only-costs.json'
    proc = run_shard(
        'costs', *cost_argv([('.', only)], workers=1, launch='2000.0'), '--out', str(out)
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    rec = doc.get('modules', {}).get('.', {})
    check(
        'shard costs: the 30 s a pass spent on the mutant that errored is charged to that pass '
        'and not to the setup every job pays, and prices nothing',
        ok=rec.get('files') == {} and rec.get('setup_secs') == 10.0,
        detail=f'{doc} {proc.stderr[-300:]}',
    )


def test_shard_costs_read_a_legacy_record(tmp: Path) -> None:
    """A record the runner wrote before it opened each pass with a '#start' row.

    Such a record holds one pass, which gremlins opened where it reported the
    coverage it had gathered, and its lines predate the mutant id v0.8.0 appends,
    which is why the readers take that tail as optional; next week's plan still
    prices every file in it, and a record with neither row is still no record.
    """
    rec = tmp / 'legacy.times'
    body = (
        '1010.0\tGathering coverage... done in 3m2s\n'
        f'1016.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "a.go", "1:2", with_id=False)}\n'
        f'1016.5\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4", with_id=False)}\n'
        f'1018.5\t{mutant_line("LIVED", "ARITHMETIC_BASE", "a.go", "5:6", with_id=False)}\n'
        '1020.0\tMutation testing completed in 10s\n'
    )
    rec.write_text(body)
    out = tmp / 'costs.json'
    proc = run_shard('costs', *cost_argv([('.', rec)], launch='1000.0'), '--out', str(out))
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    stamped = tmp / 'stamped.times'
    stamped.write_text(f'#start\t1010.0\n{body}#end\t1020.5\n')
    other = tmp / 'stamped.json'
    run_shard('costs', *cost_argv([('.', stamped)], launch='1000.0'), '--out', str(other))
    check(
        'shard costs: a legacy record charges its one pass from the coverage line that opened '
        'it, for the costs the same run would record today',
        ok=doc.get('modules', {}).get('.')
        == {
            'setup_secs': 10.0 + 6.0,
            'files': {'a.go': {'3:4 ARITHMETIC_BASE': [1.0], '5:6 ARITHMETIC_BASE': [4.0]}},
            'timeout_policy': 'min60-coef3',
        }
        and doc.get('modules') == json.loads(other.read_text()).get('modules'),
        detail=f'{doc} {proc.stderr[-300:]}',
    )
    rec.write_text(f'1016.5\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4")}\n')
    proc = run_shard('costs', *cost_argv([('.', rec)], launch='1000.0'), '--out', str(out))
    check(
        'shard costs: a record with neither a start row nor a coverage line is no record',
        ok=proc.returncode == 0
        and json.loads(out.read_text())['modules'] == {}
        and 'module .: no cost record' in proc.stderr,
        detail=f'{out.read_text()[:200]} {proc.stderr[-300:]}',
    )


def test_shard_bin_pack_longest_first(tmp: Path) -> None:
    shard = mutation_cost

    def assignment(bins) -> list[list[str]]:
        return [sorted(it.unit for it in b.items) for b in bins]

    items = [
        shard.Item('.', name, work)
        for name, work in (
            ('p1', 1),
            ('p7', 7),
            ('p3', 3),
            ('p6', 6),
            ('p2', 2),
            ('p5', 5),
            ('p4', 4),
        )
    ]
    bins = shard.pack(items, 2, {'.': 0})
    check(
        'bin pack: longest first into the least loaded shard, ties to the lower index',
        ok=assignment(bins) == [['p3', 'p4', 'p7'], ['p1', 'p2', 'p5', 'p6']]
        and [b.load for b in bins] == [14, 14],
        detail=str(assignment(bins)),
    )
    check(
        'bin pack: a setup every shard pays does not change the packing',
        ok=assignment(shard.pack(items, 2, {'.': 100})) == assignment(bins),
    )
    check(
        'bin pack: the same input packs the same way',
        ok=assignment(shard.pack(list(reversed(items)), 2, {'.': 0})) == assignment(bins),
    )
    mixed = [
        shard.Item('x', 'a', 5),
        shard.Item('x', 'b', 5),
        shard.Item('y', 'c', 10),
        shard.Item('x', 'z', 0),
    ]
    bins = shard.pack(mixed, 2, {'x': 100, 'y': 0})
    check(
        'bin pack: a second setup keeps a module whole when splitting it buys nothing',
        ok=assignment(bins) == [['c'], ['a', 'b', 'z']],
        detail=str(assignment(bins)),
    )
    k, bins = shard.choose(items, {'.': 0}, 15)
    check(
        'bin pack: the fewest shards that land in the band around the target',
        ok=k == 2,
        detail=str(k),
    )
    k, bins = shard.choose(items, {'.': 0}, 6)
    check(
        'bin pack: an item past the band runs alone, and no shard of several items passes the top',
        ok=k == 5 and sorted(b.load for b in bins) == [5, 5, 5, 6, 7],
        detail=f'{k} {[b.load for b in bins]}',
    )
    k, bins = shard.choose([], {'.': 0}, 6)
    check('bin pack: no items is one shard', ok=k == 1 and len(bins) == 1)


SMALL_PACKAGES = {
    '.': (40, 3, 9000),
    'internal/a': (20, 0, 2500),
    'internal/b': (0, 4, None),
    'internal/c': (7, 1, None),
}
SMALL_ENV = {
    'workers': '4',
    'mode': 'per-package',
    'suite_secs': '9',
    'mutants': '400',
    'setup_secs': '120',
}


def test_shard_small_module_stays_one_unchanged_job(tmp: Path) -> None:
    proc, plan = plan_repo(
        tmp, 'small', {'.': ('github.com/cplieger/small/v2', SMALL_ENV, SMALL_PACKAGES)}
    )
    check('one shard: plan succeeds', ok=plan is not None, detail=proc.stderr[-400:])
    if plan is None:
        return
    check(
        'one shard: a module under the target gets one shard',
        ok=plan['shards'] == 1,
        detail=str(plan['shards']),
    )
    check(
        'one shard: a package with no timing row costs as much as the dearest one',
        ok=sizing_of(tmp, 'small')['modules']['.']['packages']['internal/c']['mutant_secs'] == 9.0
        and plan['modules']['.']['files']['internal/c/x.go']['prior_secs'] == 7 * 9.0,
        detail=str(plan['modules']['.']['files'].get('internal/c/x.go')),
    )
    plans = tmp / 'plans'
    plans.mkdir()
    small = sizing_of(tmp, 'small')
    (plans / 'plan.json').write_text(json.dumps(small))
    proc = run_shard(
        'matrix',
        '--repo',
        'small',
        '--plan',
        str(plans / 'plan.json'),
        '--sha',
        small['sha'],
        '--attempts',
        '3',
    )
    matrix = json.loads(proc.stdout) if proc.returncode == 0 else None
    check(
        'one shard: its matrix entries are the unsharded ones, each pinned to the commit the '
        'plan sized',
        ok=matrix == [{'repo': 'small', 'attempt': n, 'sha': small['sha']} for n in (1, 2, 3)],
        detail=f'rc={proc.returncode} {proc.stdout[:300]} {proc.stderr[-300:]}',
    )
    integration = {
        'workers': '4',
        'mode': 'integration',
        'suite_secs': '30',
        'mutants': '300',
        'setup_secs': '200',
    }
    # Its dry report lists the 300 mutants the plan prices: a report keying fewer
    # than the module paid for is unsized, never a module with no work.
    proc, plan = plan_repo(
        tmp, 'integ', {'.': ('github.com/cplieger/integ/v2', integration, {'.': (300, 0, None)})}
    )
    check(
        'one shard: an integration module plans from the run inputs alone',
        ok=plan is not None
        and plan['shards'] == 1
        and abs(
            plan['one_job_minutes']
            - (
                200
                + 30
                + load_script('gremlins_shard', SHARD).JOB_OVERHEAD_SECS
                + 30 * 300 * mutation_cost.PRIOR_ERROR / 4
            )
            / 60
        )
        < 0.1,
        detail=f'{plan and plan["one_job_minutes"]} {proc.stderr[-300:]}',
    )


def test_shard_never_splits_an_integration_module(tmp: Path) -> None:
    heavy = {
        'workers': '4',
        'mode': 'integration',
        'suite_secs': '60',
        'mutants': '1200',
        'setup_secs': '300',
    }
    modules = {
        '.': ('github.com/cplieger/multi/v2', heavy, {'.': (1200, 0, None)}),
        'tools': ('github.com/cplieger/multi/tools', DEADSET_GO['env'], DEADSET_GO['packages']),
    }
    proc, plan = plan_repo(tmp, 'multi', modules)
    check('integration item: plan succeeds', ok=plan is not None, detail=proc.stderr[-400:])
    if plan is None:
        return
    root = plan['modules']['.']
    check(
        'integration item: the integration module runs whole in exactly one shard',
        ok=len(root['shards']) == 1 and root['files'] == {},
        detail=str(root),
    )
    tools = plan['modules']['tools']
    used = {e['shard'] for e in tools['files'].values()}
    check(
        'integration item: the per-package module lists the shards its files use',
        ok=sorted(used) == tools['shards'],
        detail=f'{sorted(used)} vs {tools["shards"]}',
    )


def matrix_of(tmp: Path, plan: dict) -> tuple[subprocess.CompletedProcess, list | None]:
    plans = tmp / f'matrix-plans-{plan["repo"]}'
    plans.mkdir()
    (plans / 'plan.json').write_text(json.dumps(plan))
    proc = run_shard(
        'matrix',
        '--repo',
        plan['repo'],
        '--plan',
        str(plans / 'plan.json'),
        '--sha',
        plan.get('sha') or FIXTURE_SHA,
        '--attempts',
        '1',
    )
    return proc, json.loads(proc.stdout) if proc.returncode == 0 else None


def test_shard_runs_a_module_with_no_dry_report_alone(tmp: Path) -> None:
    deadset = (DEADSET_GO['module'], DEADSET_GO['env'], DEADSET_GO['packages'])
    proc, plan = plan_repo(
        tmp, 'zero', {'.': deadset, 'empty': ('github.com/cplieger/zero/empty', SMALL_ENV, None)}
    )
    plan = plan or written_plan(tmp, 'zero')
    check(
        'no dry report: a per-package module with no dry run report is planned unsized, '
        'never priced at zero',
        ok=plan is not None
        and 'module empty could not be sized' in proc.stdout + proc.stderr
        and plan['modules']['empty'].get('mode') is None,
        detail=f'rc={proc.returncode} {plan and plan["modules"].get("empty")} {proc.stderr[-400:]}',
    )
    if plan is None:
        return
    empty = plan['modules']['empty']
    others = set(plan['modules']['.']['shards'])
    check(
        'no dry report: the module runs whole in exactly one shard of its own',
        ok=len(empty['shards']) == 1 and not set(empty['shards']) & others,
        detail=f'{empty} {sorted(others)}',
    )


def test_shard_falls_back_for_a_module_it_cannot_size(tmp: Path) -> None:
    deadset = (DEADSET_GO['module'], DEADSET_GO['env'], DEADSET_GO['packages'])
    _, alone = plan_repo(tmp, 'alone', {'.': deadset})
    untimed = {'internal/a': (20, 0, None)}
    proc, _ = plan_repo(
        tmp,
        'gap',
        {
            '.': deadset,
            'failed': ('github.com/cplieger/gap/failed', None, None),
            'stopped': (
                'github.com/cplieger/gap/stopped',
                {**SMALL_ENV, 'sized': None},
                SMALL_PACKAGES,
            ),
            'untimed': ('github.com/cplieger/gap/untimed', SMALL_ENV, untimed),
        },
    )
    plan = written_plan(tmp, 'gap')
    unsized = ('failed', 'stopped', 'untimed')
    check(
        'unsized module: the planner fails and names each module it could not size',
        ok=proc.returncode != 0
        and all(f'module {d} ' in proc.stderr for d in unsized)
        and '::error::' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-600:]}',
    )
    check('unsized module: it still writes the plan', ok=plan is not None and alone is not None)
    if plan is None or alone is None:
        return
    shard = load_script('gremlins_shard', SHARD)
    check(
        'unsized module: the plan is valid',
        ok=shard.valid_plan(plan) == '',
        detail=shard.valid_plan(plan),
    )
    k = alone['shards']
    check(
        'unsized module: the sized module shards exactly as it does alone',
        ok=plan['modules']['.']['files'] == alone['modules']['.']['files']
        and plan['modules']['.']['shards'] == list(range(1, k + 1)),
        detail=str(plan['modules']['.']['shards']),
    )
    own = [plan['modules'][d] for d in unsized]
    check(
        'unsized module: each runs whole and unmeasured in a shard of its own',
        ok=plan['shards'] == k + 3
        and sorted(e['shards'][0] for e in own) == [k + 1, k + 2, k + 3]
        and all(
            len(e['shards']) == 1
            and e['files'] == {}
            and e['mode'] is None
            and e['workers'] is None
            for e in own
        ),
        detail=str(own),
    )
    check(
        'unsized module: its shard has no projection',
        ok=plan['projected_minutes'][:k] == alone['projected_minutes']
        and plan['projected_minutes'][k:] == [None] * 3,
        detail=str(plan['projected_minutes']),
    )
    path = tmp / 'gap.json'
    path.write_text(json.dumps(plan))
    proc = run_shard(
        'modules',
        '--plan',
        str(path),
        '--shard',
        str(k + 1),
        '--modules',
        '. failed stopped untimed',
    )
    check(
        'unsized module: its shard runs it with no plan mode or workers and skips the rest',
        ok=proc.returncode == 0
        and proc.stdout.splitlines() == ['skip .', 'run failed', 'skip stopped', 'skip untimed'],
        detail=f'{proc.stdout!r} {proc.stderr[-300:]}',
    )
    proc, matrix = matrix_of(tmp, plan)
    check(
        'unsized module: the repo still shards',
        ok=matrix is not None and len(matrix) == k + 3,
        detail=f'{matrix} {proc.stderr[-300:]}',
    )
    proc, _ = plan_repo(
        tmp,
        'tiny',
        {
            '.': ('github.com/cplieger/tiny', SMALL_ENV, SMALL_PACKAGES),
            'failed': ('github.com/cplieger/tiny/failed', None, None),
        },
    )
    plan = written_plan(tmp, 'tiny')
    check(
        'unsized module: in a repo that fits one job it still gets a shard of its own',
        ok=proc.returncode != 0
        and plan is not None
        and plan['shards'] == 2
        and plan['modules']['failed']['shards'] == [2]
        and shard.valid_plan(plan) == '',
        detail=f'{plan and plan["modules"]} {proc.stderr[-300:]}',
    )
    for label, entry in (
        ('a mode without workers', {'mode': 'per-package', 'workers': None}),
        ('workers without a mode', {'mode': None, 'workers': 4}),
        ('an unknown mode', {'mode': 'sharded', 'workers': 4}),
    ):
        bad = json.loads(path.read_text())
        bad['modules']['failed'].update(entry)
        check(
            f'unsized module: a plan entry with {label} is refused',
            ok=shard.valid_plan(bad) != '',
            detail=str(entry),
        )


def call_matrix(
    tmp: Path, repo: str, doc: object = None, history: str | None = None, attempts: int = 3
) -> tuple[subprocess.CompletedProcess, list | None, dict | None]:
    """`gremlins-shard.py matrix` for one repo as the shard job runs it: DOC as its sizing
    (None: no plan), HISTORY as its cost history's text; the matrix and run plan back."""
    d = tmp / f'call-{len(list(tmp.iterdir()))}'
    d.mkdir()
    args = ['--plan', str(d / 'sizing.json'), '--out-plan', str(d / 'plan.json')]
    if doc is not None:
        (d / 'sizing.json').write_text(doc if isinstance(doc, str) else json.dumps(doc))
    if history is not None:
        (d / 'history.json').write_text(history)
        args += ['--history', str(d / 'history.json')]
    claimed = str(doc.get('sha')) if isinstance(doc, dict) else ''
    # The prepared commit is the host's own output, never the plan document's claim.
    sha = claimed if re.fullmatch(r'[0-9a-f]{40}', claimed) else FIXTURE_SHA
    proc = subprocess.run(
        [
            sys.executable,
            str(SHARD),
            'matrix',
            '--repo',
            repo,
            '--sha',
            sha,
            '--attempts',
            str(attempts),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    matrix = json.loads(proc.stdout) if proc.returncode == 0 else None
    plan = json.loads((d / 'plan.json').read_text()) if (d / 'plan.json').exists() else None
    return proc, matrix, plan


def test_shard_matrix_falls_back_to_one_job(tmp: Path) -> None:
    proc, plan = plan_repo(
        tmp, 'deadset-go', {'.': (DEADSET_GO['module'], DEADSET_GO['env'], DEADSET_GO['packages'])}
    )
    if plan is None:
        check('matrix: deadset-go plan', ok=False, detail=proc.stderr[-400:])
        return
    sized = sizing_of(tmp, 'deadset-go')
    gap = json.loads(json.dumps({**sized, 'repo': 'gap'}))
    gap['modules']['.']['files']['internal/exempt/x.go']['prior_secs'] = -99
    spaced = json.loads(json.dumps({**sized, 'repo': 'spaced'}))
    spaced['modules']['.']['files']['a b/x.go'] = spaced['modules']['.']['files'].pop(
        'internal/exempt/x.go'
    )
    k = plan['shards']
    _, matrix, _ = call_matrix(tmp, 'deadset-go', sized)
    check(
        'matrix: attempt x shard for a sharded repo',
        ok=matrix
        == [
            {'repo': 'deadset-go', 'attempt': a, 'shard': s, 'shards': k, 'sha': sized['sha']}
            for a in (1, 2, 3)
            for s in range(1, k + 1)
        ],
        detail=str(matrix)[:400],
    )
    one = [{'repo': 'x', 'attempt': a, 'sha': FIXTURE_SHA} for a in (1, 2, 3)]
    for repo, doc, says in (
        ('thing', None, 'thing: no shard plan, so each attempt runs in one job'),
        ('bad', {**sized, 'repo': 'bad', 'sha': 'HEAD; rm -rf /'}, 'bad: shard plan refused (sha'),
        ('gap', gap, "gap: shard plan refused (module '.' file 'internal/exempt/x.go'"),
        ('spaced', spaced, "spaced: shard plan refused (module '.' has file 'a b/x.go'"),
        ('other', sized, "other: shard plan refused (it names repo 'deadset-go')"),
        ('torn', '{"repo": "torn", "sha"', 'torn: its shard plan failed to load (JSONDecodeError'),
    ):
        proc, matrix, out = call_matrix(tmp, repo, doc)
        check(
            f'matrix: {repo} runs one job per attempt and says why',
            ok=matrix == [{**r, 'repo': repo} for r in one] and out is None and says in proc.stderr,
            detail=f'{matrix} {proc.stderr[-400:]}',
        )
    shard = load_script('gremlins_shard', SHARD)
    off = json.loads(json.dumps(plan))
    off['modules']['.']['files']['internal/exempt/x.go']['shard'] = 99
    check(
        'matrix: a run plan that gives a file a shard its module does not run is refused',
        ok='99' in shard.valid_plan(off),
        detail=shard.valid_plan(off),
    )
    proc, _ = plan_repo(
        tmp, 'spaced-dry', {'.': ('github.com/cplieger/spaced', SMALL_ENV, {'a b': (3, 0, 500)})}
    )
    spaced_plan = written_plan(tmp, 'spaced-dry')
    check(
        'matrix: the planner fails on a dry run listing a file it cannot scope, '
        'and runs that module whole',
        ok=proc.returncode != 0
        and "'a b/x.go'" in proc.stderr
        and spaced_plan is not None
        and spaced_plan['modules']['.']['files'] == {}
        and spaced_plan['modules']['.']['mode'] is None,
        detail=f'{spaced_plan} {proc.stderr[-300:]}',
    )
    proc, _, _ = call_matrix(tmp, 'a\n::stop-commands::x', None)
    check(
        'matrix: a repository name outside the key characters fails the call, escaped',
        ok=proc.returncode != 0 and '::stop-commands::x' not in proc.stderr.split('\n')[1:],
        detail=proc.stderr[-300:],
    )


HOSTILE_PRICES = (1e300, 0, -1, float('nan'), 10**400, None, 'x', 1.7e308)


def hostile_sizing(repo: str, variant: int) -> dict:
    """A plan job's sizing as the target's code could write it: 300 files, priced by VARIANT."""
    price = HOSTILE_PRICES[variant % len(HOSTILE_PRICES)]
    files = {
        f'p{i}/x.go': {
            'runnable': 2**53 if variant % 3 == 0 else 100,
            **({} if price is None else {'prior_secs': price}),
        }
        for i in range(300)
    }
    return {
        'repo': repo,
        'sha': FIXTURE_SHA,
        'modules': {
            '.': {
                'mode': 'per-package',
                'workers': 10**400 if variant == 5 else 4,
                'setup_secs': 1e308 if variant % 4 == 1 else 60.0,
                'packages': {},
                'files': files,
            }
        },
    }


def hostile_history(variant: int) -> str:
    """A cost history as each shard's stamped record could leave it, the JSON text included."""
    price = HOSTILE_PRICES[(variant + 3) % len(HOSTILE_PRICES)]
    rows = {
        f'p{i}/x.go': {'secs': price, 'mutants': 10**400 if i % 5 == 0 else 1} for i in range(300)
    }
    return json.dumps(
        {
            'repo': 'r',
            'modules': {'.': {'files': rows, 'setup_secs': price}},
            'build_secs': price,
        }
    )


def test_shard_matrix_stays_within_the_cap_whatever_the_prices(tmp: Path) -> None:
    """The target's code writes every price the shard job reads: the probe, and the record each shard stamps."""
    results = {}
    started = time.monotonic()
    for i in range(16):
        repo = f'r{i}'
        doc = hostile_sizing(repo, i)
        if i % 2 == 0:
            for f in doc['modules']['.']['files'].values():
                f.update(runnable=100, prior_secs=3.6e5)
        history = hostile_history(i).replace('"repo": "r"', f'"repo": "{repo}"')
        try:
            results[repo] = call_matrix(tmp, repo, doc, history)
        except subprocess.TimeoutExpired:
            check(f'hostile prices: {repo} ends', ok=False, detail='still running after 120 s')
            return
    check(
        'hostile prices: every plan ends, planned or failed, and in seconds',
        ok=all(
            p.returncode in (0, 1) and 'Traceback' not in p.stderr for p, _, _ in results.values()
        )
        and time.monotonic() - started < 120,
        detail=str({r: p.stderr[-200:] for r, (p, _, _) in results.items() if p.returncode > 1}),
    )
    per_attempt = mutation_cost.MATRIX_LIMIT // 3
    outcomes = {}
    for r, (p, m, plan) in results.items():
        if p.returncode == 0:
            k = {e.get('shards', 1) for e in m}
            sized = [x for x in (plan or {}).get('projected_minutes') or [] if x is not None]
            bound = mutation_cost.BOUND_SECS / 60
            lone = set((plan or {}).get('deadline') or [])
            outcomes[r] = (
                len(k) == 1
                and 1 <= next(iter(k)) <= per_attempt
                and len(m) == 3 * next(iter(k))
                and (all(x <= bound for x in sized) or bool(lone))
            )
        else:
            outcomes[r] = f'::error::{r}: ' in p.stderr and 'so its plan fails' in p.stderr
    check(
        'hostile prices: every repo runs all 3 attempts within the run matrix, each job within the '
        'bound or alone under its deadline, or its plan fails, named',
        ok=all(outcomes.values()),
        detail=str({r: results[r][0].stderr[-300:] for r, ok in outcomes.items() if not ok}),
    )
    capped_doc = {
        'repo': 'wide',
        'sha': FIXTURE_SHA,
        'modules': {
            '.': {
                'mode': 'per-package',
                'workers': 1,
                'setup_secs': 60.0,
                'packages': {},
                # 30 files at 70 min each: 16 shards keep the bound but not the band's top.
                'files': {
                    f'p{i}/x.go': {
                        'runnable': 10,
                        'prior_secs': 70 * 60 / mutation_cost.PRIOR_ERROR,
                    }
                    for i in range(30)
                },
            }
        },
    }
    wide = call_matrix(tmp, 'wide', capped_doc)
    results['wide'] = wide
    capped = [r for r, (_, _, plan) in results.items() if plan and plan.get('capped')]
    check(
        'hostile prices: a repo whose band wants more than MAX_SHARDS that keep the bound runs '
        'capped, and says so',
        ok='wide' in capped
        and wide[2]['shards'] == mutation_cost.MAX_SHARDS
        and all(f'::warning::{r}: runs in ' in results[r][0].stderr for r in capped),
        detail=f'{capped} {wide[0].stderr[-300:]}',
    )
    check(
        'hostile prices: an over-range measured price is refused and that file priced from its probe',
        ok=any('refused' in p.stderr for p, _, _ in results.values()),
    )
    summary = tmp / 'summary.md'
    plan_file = tmp / 'capped.json'
    plan_file.write_text(json.dumps(results[capped[0]][2] if capped else {}))
    named = subprocess.run(
        [
            sys.executable,
            str(SHARD),
            'capped',
            '--repo',
            capped[0] if capped else 'r0',
            '--plan',
            str(plan_file),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, 'GITHUB_STEP_SUMMARY': str(summary)},
    )
    check(
        'hostile prices: the record job names a capped repo with a warning in its summary',
        ok=named.returncode == 0
        and '::warning::' in named.stderr
        and summary.exists()
        and 'runs in' in summary.read_text(),
        detail=f'{named.returncode} {named.stderr[-300:]}',
    )
    quiet = run_shard('capped', '--repo', 'none', '--plan', str(tmp / 'none.json'))
    check(
        'hostile prices: a repo with no capped plan names nothing',
        ok=quiet.returncode == 0 and '::warning::' not in quiet.stdout + quiet.stderr,
        detail=quiet.stderr[-300:],
    )


def three_module_plan(tmp: Path) -> Path:
    """A plan whose root files split across two shards, one package's two files apart, beside an integration module."""
    doc = {
        'repo': 'tree',
        'sha': FIXTURE_SHA,
        'shards': 2,
        'one_job_minutes': 400.0,
        'projected_minutes': [200.0, 200.0],
        'modules': {
            '.': {
                'mode': 'per-package',
                'workers': 4,
                'setup_secs': 60.0,
                'shards': [1, 2],
                'packages': {},
                'files': {
                    f: {'runnable': 1, 'prior_secs': 1.0, 'shard': s}
                    for f, s in (
                        ('root.go', 1),
                        ('a/a.go', 2),
                        ('a/a2.go', 1),
                        ('a/b/b.go', 1),
                        ('c.d/c.go', 2),
                        ('cXd/look.go', 1),
                    )
                },
            },
            'tools': {
                'mode': 'integration',
                'workers': 2,
                'setup_secs': 60.0,
                'mutants': 10,
                'prior_secs': 100.0,
                'shards': [2],
                'packages': {},
                'files': {},
            },
        },
    }
    path = tmp / 'plan.json'
    path.write_text(json.dumps(doc))
    return path


def test_shard_lists_each_shards_modules(tmp: Path) -> None:
    plan = three_module_plan(tmp)
    got = {}
    for n in (1, 2):
        proc = run_shard('modules', '--plan', str(plan), '--shard', str(n), '--modules', '. tools')
        got[n] = proc.stdout.splitlines() if proc.returncode == 0 else proc.stderr
    check(
        'shard modules: each shard runs its modules in their planned mode and worker count, '
        'and skips the rest',
        ok=got
        == {
            1: ['run . per-package 4', 'skip tools'],
            2: ['run . per-package 4', 'run tools integration 2'],
        },
        detail=str(got),
    )
    for label, workers in (('zero', 0), ('missing', None), ('not a number', '4'), ('a bool', True)):
        doc = json.loads(plan.read_text())
        if workers is None:
            del doc['modules']['tools']['workers']
        else:
            doc['modules']['tools']['workers'] = workers
        bad = tmp / 'bad-workers.json'
        bad.write_text(json.dumps(doc))
        proc = run_shard('modules', '--plan', str(bad), '--shard', '1', '--modules', '. tools')
        check(
            f'shard modules: a plan whose worker count is {label} is refused',
            ok=proc.returncode != 0 and 'workers' in proc.stderr,
            detail=proc.stderr[-300:],
        )
    proc = run_shard('modules', '--plan', str(plan), '--shard', '1', '--modules', '. tools extra')
    check(
        'shard modules: a module set that differs from the plan fails the shard',
        ok=proc.returncode != 0 and 'extra' in proc.stderr,
        detail=proc.stderr[-300:],
    )
    proc = run_shard('modules', '--plan', str(plan), '--shard', '3', '--modules', '. tools')
    check(
        'shard modules: a shard the plan does not have fails',
        ok=proc.returncode != 0,
        detail=proc.stderr[-300:],
    )


def test_shard_scope_partitions_the_module(tmp: Path) -> None:
    plan = three_module_plan(tmp)
    target = tmp / 'target'
    for name in (
        'root.go',
        'a/a.go',
        'a/a2.go',
        'a/b/b.go',
        'a/b/b_test.go',
        'c.d/c.go',
        'cXd/look.go',
        'tools/t.go',
    ):
        (target / name).parent.mkdir(parents=True, exist_ok=True)
        (target / name).write_text('package x\n')
    proc = run_scope(target, '.', 'tools')
    whole = gremlins_scope(target) if proc.returncode == 0 else []
    scopes = {}
    for n in (1, 2):
        proc = subprocess.run(
            [
                sys.executable,
                str(SCOPE),
                '--config',
                str(CENTRAL),
                '--out-dir',
                str(target.with_name('target.config')),
                '--slot=.=0',
                '--slot=tools=1',
                '--plan',
                str(plan),
                '--shard',
                str(n),
                '--',
                '.',
                'tools',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        scopes[n] = (
            gremlins_scope(target, target.with_name('target.config') / '0' / '.gremlins.yaml')
            if proc.returncode == 0
            else proc.stderr[-300:]
        )
    check(
        "shard scope: each shard mutates only its own files, a package's two files in two "
        'shards and a dotted dir only itself',
        ok=scopes
        == {1: ['a/a2.go', 'a/b/b.go', 'cXd/look.go', 'root.go'], 2: ['a/a.go', 'c.d/c.go']},
        detail=str(scopes),
    )
    union = sorted(f for s in scopes.values() if isinstance(s, list) for f in s)
    check(
        'shard scope: the shards together mutate exactly what one job does, once each',
        ok=union == whole,
        detail=f'{union} vs {whole}',
    )
    check(
        'shard scope: the nested module stays excluded from every shard',
        ok=all('tools/t.go' not in s for s in scopes.values()),
    )


def test_merge_skips_a_module_the_shard_did_not_run(tmp: Path) -> None:
    root = result('github.com/cplieger/envx/v2', [('envx.go', [('KILLED', 'ARITHMETIC_BASE')])])
    proc, merged = run_merge(
        tmp, [('.', root)], out_name='skip.json', modes={'.': 'per-package\n'}, skip=('yamlenv',)
    )
    check('skip module: merge succeeds', ok=merged is not None, detail=proc.stderr[-300:])
    if merged is None:
        return
    check(
        'skip module: a skipped module adds no entry and no mode',
        ok=[m['dir'] for m in merged['modules']] == ['.'] and merged['mode'] == 'per-package',
        detail=str(merged['modules']),
    )
    nested = result(
        'github.com/cplieger/envx/yamlenv/v2', [('y.go', [('LIVED', 'ARITHMETIC_BASE')])]
    )
    proc, merged = run_merge(
        tmp,
        [('yamlenv', nested)],
        out_name='skiproot.json',
        modes={'yamlenv': 'integration\n'},
        skip=('.',),
    )
    check(
        'skip module: a shard that skips the root module still merges',
        ok=merged is not None
        and merged['mode'] == 'integration'
        and [f['file_name'] for f in merged['files']] == ['yamlenv/y.go'],
        detail=proc.stderr[-300:],
    )
    proc, _ = run_merge(tmp, [('.', root)], out_name='skipdup.json', skip=('.',))
    check('skip module: a module both run and skipped is refused', ok=proc.returncode != 0)


def shard_docs(tmp: Path) -> tuple[dict, list[dict]]:
    """One job's merged result for a two-module repo, and the same work split over two shards."""
    files = {
        'envx.go': [
            ('KILLED', 'ARITHMETIC_BASE'),
            ('LIVED', 'CONDITIONALS_BOUNDARY'),
            ('TIMED OUT', 'INVERT_LOGICAL'),
        ],
        'parse/parse.go': [('KILLED', 'CONDITIONALS_NEGATION'), ('NOT COVERED', 'INVERT_LOOPCTRL')],
        'walk/walk.go': [('LIVED', 'ARITHMETIC_BASE'), ('NOT VIABLE', 'INVERT_BWASSIGN')],
    }
    nested = {'y.go': [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'INVERT_LOGICAL')]}
    mod, sub = 'github.com/cplieger/envx/v2', 'github.com/cplieger/envx/yamlenv/v2'
    modes = {'.': 'per-package\n', 'yamlenv': 'integration\n'}
    _, whole = run_merge(
        tmp,
        [('.', result(mod, list(files.items()))), ('yamlenv', result(sub, list(nested.items())))],
        out_name='whole.json',
        modes=modes,
    )
    _, s1 = run_merge(
        tmp,
        [('.', result(mod, [(f, files[f]) for f in ('envx.go', 'walk/walk.go')]))],
        out_name='s1.json',
        modes=modes,
        skip=('yamlenv',),
    )
    _, s2 = run_merge(
        tmp,
        [
            ('.', result(mod, [('parse/parse.go', files['parse/parse.go'])])),
            ('yamlenv', result(sub, list(nested.items()))),
        ],
        out_name='s2.json',
        modes=modes,
    )
    return whole, [s1, s2]


def test_merge_shards_reads_as_one_job(tmp: Path) -> None:
    merge_mod = load_script('gremlins_merge_shards', MERGE)
    has = hasattr(merge_mod, 'merge_shards')
    check('merge shards: gremlins-merge.py has merge_shards', ok=has)
    if not has:
        return
    whole, shards = shard_docs(tmp)
    if whole is None or None in shards:
        check('merge shards: fixture merged', ok=False)
        return
    merged = merge_mod.merge_shards(shards)
    keys = (
        'go_module',
        'mutants_total',
        'mutants_killed',
        'mutants_lived',
        'mutants_not_viable',
        'mutants_not_covered',
        'mutator_statistics',
        'mode',
    )
    check(
        'merge shards: counters, statistics and mode equal one job',
        ok={k: merged[k] for k in keys} == {k: whole[k] for k in keys},
        detail=f'{ {k: merged[k] for k in keys} } vs { {k: whole[k] for k in keys} }',
    )
    check(
        'merge shards: efficacy and coverage equal one job',
        ok=abs(merged['test_efficacy'] - whole['test_efficacy']) < 1e-9
        and abs(merged['mutations_coverage'] - whole['mutations_coverage']) < 1e-9,
    )
    check(
        'merge shards: every file once, as one job lists them',
        ok=sorted(merged['files'], key=lambda f: f['file_name'])
        == sorted(whole['files'], key=lambda f: f['file_name']),
    )

    # The ledger a module row carries is one container's record, and this fold
    # spans the shards': the record reads each shard's own off its own artifact.
    def rows(doc: dict) -> list[dict]:
        return sorted(
            ({k: v for k, v in m.items() if k != 'ledger'} for m in doc['modules']),
            key=lambda m: m['dir'],
        )

    check(
        'merge shards: per-module counters sum across shards',
        ok=rows(merged) == rows(whole),
        detail=f'{rows(merged)} vs {rows(whole)}',
    )
    check(
        'merge shards: a module row folded across shards carries no one shard as its ledger',
        ok=all('ledger' not in m for m in merged['modules'])
        and all('ledger' in m for m in whole['modules']),
        detail=f'{merged["modules"][0].keys()} vs {whole["modules"][0].keys()}',
    )
    try:
        merge_mod.merge_shards([shards[0], shards[0]])
        refused = ''
    except SystemExit as exc:
        refused = str(exc)
    check(
        'merge shards: a file measured in two shards is refused',
        ok='envx.go' in refused,
        detail=refused[-300:],
    )
    bad = json.loads(json.dumps(shards[1]))
    bad['mutants_killed'] += 1
    try:
        merge_mod.merge_shards([shards[0], bad])
        refused = ''
    except SystemExit as exc:
        refused = str(exc)
    check(
        'merge shards: a shard whose totals disagree with its files is refused',
        ok='mutants_killed' in refused,
        detail=refused[-300:],
    )


def test_aggregate_merges_shards_per_attempt(tmp: Path) -> None:
    whole, shards = shard_docs(tmp)
    if whole is None or None in shards:
        check('aggregate shards: fixture merged', ok=False)
        return

    # The grid is the shard job's, so it keeps every leg this week planned
    # whatever arrived: a leg read back off the artifacts could not miss one.
    def aggregate_run(art: Path, grid: str | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                sys.executable,
                str(AGGREGATE),
                '--ci-repository',
                'cplieger/ci',
                '--expected-modules',
                '. yamlenv',
                '--refused',
                '[]',
                '--sha',
                FIXTURE_SHA,
                '--grid',
                grid_of(art) if grid is None else grid,
                '--repo',
                'envx',
                '--artifacts-dir',
                str(art),
                '--week',
                '2026-11-15 22:00',
                '--run-url',
                'https://example.invalid/run/9',
                '--badge-file',
                str(art / 'badge.json'),
                '--attempts-marker-file',
                str(art / 'attempts.txt'),
            ],
            capture_output=True,
            text=True,
            check=False,
        )

    one = tmp / 'one-job'
    for attempt in (1, 2, 3):
        d = attempt_dir(one, 'envx', attempt)
        (d / 'gremlins-out.json').write_text(json.dumps(whole))
        staged_states(d, ('.', 'yamlenv'))
    split = tmp / 'sharded'
    for attempt in (1, 2, 3):
        for n, doc in enumerate(shards, start=1):
            d = split / f'gremlins-envx-{attempt}-shard{n}'
            d.mkdir(parents=True)
            (d / 'meta.json').write_text(
                json.dumps(
                    {
                        'repo': 'envx',
                        'attempt': str(attempt),
                        'shard': str(n),
                        'shards': '2',
                        'sha': FIXTURE_SHA,
                    }
                )
            )
            (d / 'gremlins-out.json').write_text(json.dumps(doc))
            staged_states(d, ('.', 'yamlenv'))
    planned = grid_of(split)
    want, got = aggregate_run(one), aggregate_run(split, planned)
    check('aggregate shards: exits 0', ok=got.returncode == 0, detail=got.stderr[-400:])
    check(
        'aggregate shards: the tracker body reads exactly as one job per attempt',
        ok=got.stdout == want.stdout and bool(want.stdout),
        detail=got.stdout[:600],
    )
    check(
        'aggregate shards: the badge reads exactly as one job per attempt',
        ok=(split / 'badge.json').read_text() == (one / 'badge.json').read_text(),
    )
    check(
        'aggregate shards: three attempts counted, not six',
        ok=(split / 'attempts.txt').read_text() == '3',
    )
    (split / 'gremlins-envx-3-shard2' / 'gremlins-out.json').write_text('{"gremlins_error": true}')
    got = aggregate_run(split, planned)
    check(
        'aggregate shards: an attempt whose shard reported nothing leaves the week unmeasured, '
        'not two thirds of it measured',
        ok=got.returncode == 0
        and 'is not a measurement of the whole repository' in got.stdout
        and 'attempt 3 shard 2 of 2 names no module of its own' in got.stdout
        and '| 2026-11-15 22:00 |' not in got.stdout,
        detail=f'{(split / "attempts.txt").read_text()} {got.stdout[:800]}',
    )
    for p in (split / 'gremlins-envx-3-shard2').iterdir():
        p.unlink()
    (split / 'gremlins-envx-3-shard2').rmdir()
    got = aggregate_run(split, planned)
    check(
        'aggregate shards: an attempt missing a shard leaves the week unmeasured, with its own '
        'leg named',
        ok=got.returncode == 0
        and (split / 'attempts.txt').read_text() == '2'
        and 'attempt 3 shard 2 of 2 was planned and no artifact of it arrived' in got.stdout
        and '| 2026-11-15 22:00 |' not in got.stdout,
        detail=f'{(split / "attempts.txt").read_text()} {got.stdout[:800]}',
    )


def test_runner_takes_the_mode_the_plan_set(tmp: Path) -> None:
    guards = ''.join(re.findall(r'^: "\$\{.*\n', RUNNER.read_text(), re.MULTILINE))
    base = {
        'PATH': '/usr/bin:/bin',
        **dict.fromkeys(
            (
                'WORKERS_MAX',
                'GOMEM_MAX_MB',
                'GOMEM_SOLO_MB',
                'PROBE_TIMEOUT',
                'OUT',
                'SEED_ROOT',
                'SCRATCH',
            ),
            'x',
        ),
        'JOB_TIMEOUT_MINUTES': '350',
        'GREMLINS_WORKERS': '4',
    }
    _, proc = call_shell(
        'select_mode',
        '60',
        '20',
        '4',
        deps=('integration_wanted',),
        prelude=guards,
        env={**base, 'GREMLINS_MODE': 'per-package'},
    )
    check(
        'runner forced mode: the plan overrides a fitting integration estimate',
        ok=proc.returncode == 0
        and proc.stdout == 'per-package\n'
        and proc.stderr == 'mode=per-package (set by the shard plan)\n',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    _, proc = call_shell(
        'select_mode',
        '',
        '',
        '4',
        deps=('integration_wanted',),
        prelude=guards,
        env={**base, 'GREMLINS_MODE': 'integration'},
    )
    check(
        'runner forced mode: integration without a dry-run count',
        ok=proc.returncode == 0 and proc.stdout == 'integration\n',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    _, proc = call_shell(
        'select_mode',
        '60',
        '20',
        '4',
        deps=('integration_wanted',),
        prelude=guards,
        env={**base, 'GREMLINS_MODE': 'sharded'},
    )
    check(
        'runner forced mode: an unknown mode fails',
        ok=proc.returncode != 0 and proc.stdout == '' and 'sharded' in proc.stderr,
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
    )
    unpaired = {k: v for k, v in base.items() if k != 'GREMLINS_WORKERS'}
    for label, extra in (
        ("a plan mode without the plan's workers", {'GREMLINS_MODE': 'per-package'}),
        ("the plan's workers without its mode", {'GREMLINS_WORKERS': '4'}),
    ):
        _, proc = call_shell(
            'select_mode',
            '60',
            '20',
            '4',
            deps=('integration_wanted',),
            prelude=guards,
            env={**unpaired, **extra},
        )
        check(
            f'runner forced mode: {label} is refused',
            ok=proc.returncode != 0 and proc.stdout == '',
            detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr!r}',
        )


def test_workflow_every_attempt_runs_the_mode_the_plan_chose(tmp: Path) -> None:
    """Every attempt of a week runs each module in the mode its plan measured, sharded or not.

    The container stub is the mutation run's own select_mode at 17 s of suite,
    1185 mutants and 4 workers under a 350-minute cap, a cost that fits integration.
    """
    import workflow_replay as wr

    jobs = workflow_jobs()
    proc, one = plan_repo(tmp, 'one', {'.': ('github.com/cplieger/one', SMALL_ENV, SMALL_PACKAGES)})
    plan_repo(
        tmp,
        'two',
        {
            '.': ('github.com/cplieger/two', SMALL_ENV, SMALL_PACKAGES),
            'failed': ('github.com/cplieger/two/failed', None, None),
        },
    )
    two = written_plan(tmp, 'two')
    check(
        'plan mode: the fixtures plan a per-package module in one shard, and beside an unsized '
        'module in two',
        ok=one is not None
        and one['shards'] == 1
        and one['modules']['.']['mode'] == 'per-package'
        and two is not None
        and two['shards'] == 2
        and two['modules']['.']['mode'] == 'per-package',
        detail=f'{one and one["shards"]} {two and two["shards"]} {proc.stderr[-300:]}',
    )
    if one is None or two is None:
        return

    build = next(s for s in jobs['shard']['steps'] if s.get('name') == 'Build the run matrix')
    for label, sizing, want in (
        ('a plan it accepted', sizing_of(tmp, 'one'), '1'),
        ('no plan', None, ''),
    ):
        work = tmp / f'build-{want or "none"}'
        (work / 'sizing').mkdir(parents=True)
        (work / 'scripts').symlink_to(HERE)
        if sizing is not None:
            (work / 'sizing' / 'plan.json').write_text(json.dumps(sizing))
        built = subprocess.run(
            ['bash', '-c', build.get('run', 'false')],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(work),
                'REPO': 'one',
                'KEY': 'one',
                'SHA': FIXTURE_SHA,
                'GITHUB_OUTPUT': str(work / 'output'),
            },
        )
        outputs = (
            dict(line.split('=', 1) for line in (work / 'output').read_text().splitlines())
            if (work / 'output').exists()
            else {}
        )
        check(
            f'plan mode: the shard job says whether it wrote a run plan, for {label}',
            ok=built.returncode == 0
            and outputs.get('run_plan') == want
            and (work / 'run-plans' / 'plan.json').exists() == bool(want)
            and jobs['shard'].get('outputs', {}).get('run_plan')
            == '${{ steps.matrix.outputs.run_plan }}',
            detail=f'rc={built.returncode} {outputs.get("run_plan")!r} {built.stderr[-300:]}',
        )

    download = next(
        (s for s in jobs['run']['steps'] if s.get('name') == 'Download the run plan'), {}
    )

    def downloads(matrix: dict, run_plan: str) -> bool:
        contexts = {'matrix': matrix, 'needs': {'shard': {'outputs': {'run_plan': run_plan}}}}
        return wr.Scope(contexts, {}, []).condition(download.get('if'))

    check(
        'plan mode: every attempt downloads the run plan the shard job wrote, sharded or not, '
        'and an unsharded one with none downloads nothing',
        ok=downloads({'attempt': 2}, '1')
        and downloads({'attempt': 2, 'shard': 1, 'shards': 2}, '1')
        and not downloads({'attempt': 2}, '')
        and jobs['run'].get('env', {}).get('RUN_PLAN') == '${{ needs.shard.outputs.run_plan }}',
        detail=f'{download.get("if")!r} {jobs["run"].get("env")}',
    )

    gremlins_step = next(
        (
            s.get('run', '')
            for s in jobs['run']['steps']
            if s.get('name', '').startswith('Run gremlins')
        ),
        '',
    )
    ran = tmp / 'run'
    stub_tools(ran / 'scripts', {})
    (ran / 'scripts' / 'gremlins-shard.py').write_text(
        shard_stub(
            'if sys.argv[1] == "modules":\n'
            f'    sys.exit(subprocess.run([sys.executable, {str(SHARD)!r}, *sys.argv[1:]]).returncode)\n'
        )
    )
    (ran / 'scripts' / 'gremlins-container.sh').write_text(
        f'{GHA_LOG}{shell_function("integration_wanted")}{shell_function("select_mode")}'
        'chosen=$(select_mode 17 1185 4 2>/dev/null)\n'
        'printf \'%s|%s|%s|%s\\n\' "$1" "${GREMLINS_MODE}" "${GREMLINS_WORKERS}" "${chosen}" '
        '>>container.log\n'
    )
    (ran / 'scripts' / 'gremlins-merge.py').write_text(
        'import sys\nopen("merge.args", "w").write(" ".join(sys.argv[1:]))\n'
    )
    for label, matrix, plan, modules, want in (
        (
            (
                "a second unsharded attempt runs the plan's per-package where its own cost "
                'picks integration'
            ),
            {'repo': 'x', 'attempt': 2},
            one,
            '.',
            ['.|per-package|4|per-package'],
        ),
        (
            (
                'an unsharded attempt with no run plan runs per-package where its own cost fits '
                'integration'
            ),
            {'repo': 'x', 'attempt': 2},
            None,
            '.',
            ['.|||per-package'],
        ),
        (
            "a shard runs its shard plan's per-package where its own cost picks integration",
            {'repo': 'x', 'attempt': 2, 'shard': 1, 'shards': 2},
            two,
            '. failed',
            ['.|per-package|4|per-package'],
        ),
        (
            (
                'a shard runs the module its plan could not size per-package where its own cost '
                'fits integration'
            ),
            {'repo': 'x', 'attempt': 2, 'shard': 2, 'shards': 2},
            two,
            '. failed',
            ['failed|||per-package'],
        ),
    ):
        for name in ('container.log', 'merge.args', 'shard.args'):
            (ran / name).unlink(missing_ok=True)
        shutil.rmtree(ran / 'plan', ignore_errors=True)
        if plan is not None:
            (ran / 'plan').mkdir()
            (ran / 'plan' / 'plan.json').write_text(json.dumps(plan))
        body = wr.Scope(
            {
                'matrix': matrix,
                'needs': {'setup': {'outputs': {'key': 'x'}}},
                'inputs': {'repository': 'x', 'module': ''},
            },
            {},
            [],
        ).render(gremlins_step)
        replayed = subprocess.run(
            ['bash', '-c', body.replace('/tmp/gremlins-out.json', str(ran / 'out.json'))],
            cwd=ran,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(ran),
                'REPO': 'x',
                'MODULES': modules,
                'JOB_TIMEOUT_MINUTES': '350',
                **stamped_deadline('run', '350'),
                'SHARDS': str(matrix.get('shards', '')),
                'SHARD': str(matrix.get('shard', '')),
                'RUN_PLAN': '' if plan is None else '1',
            },
        )
        got = (
            (ran / 'container.log').read_text().splitlines()
            if (ran / 'container.log').exists()
            else []
        )
        check(
            f'plan mode: {label}',
            ok=replayed.returncode == 0 and got == want,
            detail=f'rc={replayed.returncode} {got} {replayed.stdout[-300:]} {replayed.stderr[-300:]}',
        )


def test_runner_names_a_plan_mode_that_overruns_its_cap(tmp: Path) -> None:
    """An attempt that cannot finish the run plan's mode by its run deadline says so.

    The plan's mode is what every attempt of the week measures, so the deadline that
    stops one is a capacity problem the plan must size for, named with the mode and
    what the attempt measured by then.
    """
    check(
        'capacity: unleash_mutants and the deadline block extracted from gremlins-run.sh',
        ok=bool(shell_function('unleash_mutants')) and bool(deadline_src()),
    )
    src = deadline_src() + ''.join(shell_function(fn) for fn in UNLEASH_FUNCS)
    now = int(time.time())
    two_done = (
        f'echo "{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "1:2")}"\n'
        f'echo "{mutant_line("LIVED", "INVERT_LOGICAL", "a.go", "3:4")}"\n'
        f'echo "{mutant_line("NOT COVERED", "INVERT_LOGICAL", "a.go", "5:6")}"\n'
    )
    held = 'trap "" TERM\ni=0\nwhile [ "$i" -lt 20 ]; do sleep 1; i=$((i + 1)); done'
    plan_mode = {'GREMLINS_MODE': 'integration', 'GREMLINS_WORKERS': '4'}
    for label, gremlins, deadline, env, want in (
        (
            "the deadline stopping a pass of the plan's mode",
            two_done + held,
            str(now + 64),
            plan_mode,
            (
                r'::error::a capacity problem: integration mode, which the run plan set for '
                r'every attempt, does not fit inside the run deadline \(the 350-minute cap '
                r'less the upload reserve\), where 2 mutants finished in \d+s of mutating at '
                r'4 workers'
            ),
        ),
        (
            "the deadline passing before the first pass of the plan's mode",
            'exit 0',
            str(now - 1),
            plan_mode,
            r'::error::a capacity problem: integration mode, .* where 0 mutants finished in 0s of',
        ),
        (
            'the deadline stopping a mode the attempt chose itself',
            two_done + held,
            str(now + 64),
            {},
            None,
        ),
    ):
        where = tmp / f'pass-{len(env)}-{deadline}'
        bin_dir = where / 'bin'
        bin_dir.mkdir(parents=True)
        log = where / 'gremlins.log'
        (bin_dir / 'gremlins').write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{log}"\n{gremlins}\n')
        (bin_dir / 'gremlins').chmod(0o755)
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{src}\n{RUN_PATHS}'
                    'workers=4 coefficient=12 mode=integration MODULE_REL=.\n'
                    'timeout_policy_base=suite\nPOLICY=suite-coef12\n'
                    'unleash_flags=(--coverpkg ./...)\ntimeout_flags=()\nmode_flags=(--integration)\n'
                    "passes=($'/cov/1.profile\\t1s')\nunleash_mutants"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'PATH': f'{bin_dir}:/usr/bin:/bin',
                'OUT': str(where / 'out.json'),
                'RUN_DEADLINE': deadline,
                'JOB_TIMEOUT_MINUTES': '350',
                **env,
            },
        )
        calls = log.read_text().splitlines() if log.exists() else []
        named = re.search(want, proc.stdout) if want else 'a capacity problem' in proc.stdout
        check(
            f'capacity: {label} fails as the deadline, '
            + (
                'named a capacity problem with the mode and its measured cost'
                if want
                else 'named no capacity problem'
            ),
            ok=proc.returncode == 124 and bool(named) == bool(want),
            detail=f'rc={proc.returncode} {calls} {proc.stdout[-500:]}',
        )


def stub_tools(d: Path, tools: dict[str, str]) -> str:
    """Write each `name: sh body` as an executable in d; returns a PATH with d first."""
    d.mkdir(parents=True, exist_ok=True)
    if d.name == 'scripts':
        # Both sourced fragments, so a script copied into d finds what it sources.
        for frag in ('gha-log.sh', 'gremlins-cid.sh'):
            if not (d / frag).exists():
                (d / frag).symlink_to(HERE / frag)
    for name, body in tools.items():
        (d / name).write_text(f'#!/bin/sh\n{body}\n')
        (d / name).chmod(0o755)
    return f'{d}:/usr/bin:/bin'


def shard_stub(extra: str = '') -> str:
    """A gremlins-shard.py stub recording its arguments in shard.args, plus EXTRA's branches.

    `phase` runs the real script: the phase reader is the host's only guard on a
    marker a measured container wrote, so a replay of the run step exercises the
    production reader even where every other subcommand is stubbed out.
    """
    return (
        'import os, subprocess, sys\n'
        'open("shard.args", "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
        'if sys.argv[1] == "phase":\n'
        f'    sys.exit(subprocess.run([sys.executable, {str(SHARD)!r}, *sys.argv[1:]]).returncode)\n'
    ) + extra


PROBE_FUNCS = (
    'copy_tree',
    'fresh_tree',
    'limit_to_deadline',
    'deadline_go',
    'probe_bound',
    'mark_phase',
    'probe_phase',
    'probe_expired',
    'probe_soft_capped',
    'probe_failed',
    'probe_recorded',
    'choose_workers',
)


def probe_src() -> str:
    """choose_workers with every runner function it calls, or '' when one is missing.

    An extraction short of one of them runs a probe whose bound or whose download
    is a command that does not exist, which `set -e` turns into a pass.
    """
    srcs = [deadline_src(), *(shell_function(fn) for fn in PROBE_FUNCS)]
    return ''.join(srcs) if all(srcs) else ''


def test_runner_probe_pair_killed_at_its_own_bound_is_a_soft_timeout(tmp: Path) -> None:
    """A probe half `timeout -k` had to KILL at its own bound timed out; it was not interfered with.

    KILL_GRACE is shortened to 1 s so the real escalation lands within the test,
    and the functions are joined without probe_src's all-present guard, so the
    same arms run against a runner that has no probe_soft_capped. PROBE_TIMEOUT
    stays well above the second-granularity clock probe_soft_capped compares
    against: at 2 s a loaded host spends the whole bound starting the half, so
    its instant kill reads as one at the bound and the second case stops failing.
    """
    src = ''.join([deadline_src(), *(shell_function(fn) for fn in PROBE_FUNCS)])
    src = src.replace('KILL_GRACE=60\n', 'KILL_GRACE=1\n', 1)
    check('runner soft cap: KILL_GRACE found in the deadline helpers', ok='KILL_GRACE=1\n' in src)
    count = tmp / 'tests'
    # The solo suite passes; each pair half then ignores TERM, or kills itself at once.
    path = stub_tools(
        tmp / 'bin',
        {
            'go': f'[ "$1" = test ] || exit 0\nn=$(cat "{count}" 2>/dev/null || echo 0)\n'
            f'echo $((n + 1)) >"{count}"\n[ "$n" -ge 1 ] || exit 0\n'
            '[ -z "${PAIR_SELF_KILL:-}" ] || kill -9 $$\n'
            'trap "" TERM\ni=0\nwhile [ "$i" -lt 20 ]; do sleep 1; i=$((i + 1)); done',
            'gremlins': 'exit 1',
        },
    )
    (tmp / 'mod').mkdir()

    def run(extra: dict[str, str]) -> subprocess.CompletedProcess:
        count.unlink(missing_ok=True)
        return subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n'
                    'printf "workers=%s\\n" "${workers}"'
                ),
            ],
            cwd=tmp / 'mod',
            env={
                'PATH': path,
                'HOME': str(tmp),
                'WORKERS_MAX': '4',
                'GOMEM_MAX_MB': '3000',
                'GOMEM_SOLO_MB': '12000',
                'PROBE_TIMEOUT': '6',
                'SEED_ROOT': '.',
                'MODULE_REL': '.',
                'GREMLINS_WORKERS': '',
                **extra,
            },
            capture_output=True,
            text=True,
            check=False,
        )

    proc = run({})
    check(
        "runner soft cap: a pair half timeout's -k KILLed at its own bound keeps every worker, "
        'on the timed-out warning, rather than forcing one worker for interference',
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=4\n')
        and 'concurrency probe timed out' in proc.stdout
        and 'forcing --workers 1' not in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-400:]!r} {proc.stderr[-200:]!r}',
    )
    proc = run({'PAIR_SELF_KILL': '1'})
    check(
        'runner soft cap: a pair half KILLed from elsewhere before its bound still reads as '
        'interference and runs one worker',
        ok=proc.returncode == 0 and proc.stdout.endswith('workers=1\n'),
        detail=f'rc={proc.returncode} {proc.stdout[-400:]!r}',
    )


def test_runner_shard_takes_the_plans_workers(tmp: Path) -> None:
    src = probe_src()
    check('runner workers: choose_workers extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    log, state = tmp / 'go.log', tmp / 'solo-passed'
    # The solo suite passes and every later run fails, as a suite that cannot
    # share /tmp with a copy of itself does.
    path = stub_tools(
        tmp / 'bin',
        {
            'go': f'echo "$*" >>"{log}"\ncase "$1" in test) [ -e "{state}" ] && exit 1; '
            f'touch "{state}" ;; esac\nexit 0',
            'gremlins': 'exit 1',
        },
    )
    (tmp / 'mod').mkdir()
    env = {
        'PATH': path,
        'HOME': str(tmp),
        'WORKERS_MAX': '4',
        'GOMEM_MAX_MB': '3000',
        'GOMEM_SOLO_MB': '12000',
        'PROBE_TIMEOUT': '60',
        'SEED_ROOT': '.',
        'MODULE_REL': '.',
    }

    def run(extra: dict[str, str]) -> subprocess.CompletedProcess:
        log.unlink(missing_ok=True)
        state.unlink(missing_ok=True)
        return subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n'
                    'printf "workers=%s GOMEMLIMIT=%s\\n" "${workers}" "${GOMEMLIMIT}"'
                ),
            ],
            cwd=tmp / 'mod',
            env={**env, **extra},
            capture_output=True,
            text=True,
            check=False,
        )

    proc = run({'GREMLINS_WORKERS': '4', 'GREMLINS_MODE': 'per-package'})
    check(
        "runner workers: a shard given the plan's count runs at it without probing",
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=4 GOMEMLIMIT=3000MiB\n')
        and not log.exists(),
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r} go={log.exists() and log.read_text()!r}',
    )
    proc = run({'GREMLINS_WORKERS': '1', 'GREMLINS_MODE': 'per-package'})
    check(
        'runner workers: a plan count of 1 takes the heap the container sized for it',
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=1 GOMEMLIMIT=3000MiB\n')
        and not log.exists(),
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r}',
    )
    proc = run({})
    check(
        'runner workers: with no plan count a suite that fails beside itself runs at 1 worker',
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=1 GOMEMLIMIT=12000MiB\n')
        and log.exists()
        and log.read_text().count('test') == 3,
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r} go={log.exists() and log.read_text()!r}',
    )


def test_runner_probes_a_module_that_only_builds_in_place(tmp: Path) -> None:
    """A module whose `replace` leaves its own directory (a generator built against its
    live parent) is probed and timed in a copy of the pinned seed, at MODULE_REL inside it, so
    the replace resolves there as it does in place."""
    src = probe_src()
    check('runner in-place module: choose_workers extracted', ok=bool(src))
    if not src:
        return
    rel = 'chart/internal/gen'
    root = tmp / 'tree'
    (root / rel).mkdir(parents=True)
    (root / 'go.mod').write_text('module example.com/chart\n')
    (root / 'chart').mkdir(exist_ok=True)
    (root / 'chart' / 'go.mod').write_text('module example.com/chart\n')
    (root / rel / 'go.mod').write_text(
        'module example.com/chart/internal/gen\n\nreplace example.com/chart => ../..\n'
    )
    seen = tmp / 'cwd.log'
    # The stub answers every call, so the probe reaches its concurrent phase; what the
    # case reads is where each call ran and what the copy holds beside the module.
    path = stub_tools(
        tmp / 'bin',
        {
            # `../..` is what the module's replace names, so the stub records whether
            # the run can see it from where it runs.
            'go': f'printf "%s %s\\n" "$(pwd)" "$([ -f ../../go.mod ] && echo parent || echo none)" >>"{seen}"\nexit 0',
            'gremlins': f'printf "%s %s\\n" "$(pwd)" "$([ -f ../../go.mod ] && echo parent || echo none)" >>"{seen}"\nexit 1',
        },
    )
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n'
                'printf "workers=%s\\n" "${workers}"'
            ),
        ],
        cwd=root / rel,
        env={
            'PATH': path,
            'HOME': str(tmp),
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '60',
            'SEED_ROOT': str(root),
            'MODULE_REL': rel,
            # The sizing role, whose probe runs every phase, the dry run included.
            'PLAN_DIR': str(tmp / 'plan'),
            'PLAN_DEADLINE': '',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    ran = seen.read_text().splitlines() if seen.exists() else []
    copies = {line.split(' ')[0] for line in ran if line.startswith('/tmp/probe-tree-')}
    check(
        'runner in-place module: the probe runs at the module path inside each copy, one per phase',
        ok=proc.returncode == 0
        and copies == {f'/tmp/probe-tree-{half}/{rel}' for half in ('solo', 'pair', 'dry')},
        detail=f'rc={proc.returncode} ran={ran} err={proc.stderr[-200:]}',
    )
    check(
        'runner in-place module: every copy is given up once its phase is over',
        ok=not list(Path('/tmp').glob('probe-tree-*')),
        detail=str(sorted(p.name for p in Path('/tmp').glob('probe-tree-*'))),
    )
    # What makes the run resolve: the parent the replace names is there to be read.
    check(
        'runner in-place module: the replace target resolves inside the copy',
        ok=bool(copies)
        and all(line.endswith(' parent') for line in ran if line.startswith('/tmp/probe-tree-')),
        detail=f'ran={ran}',
    )


def test_runner_plan_probe_ends_by_the_deadline(tmp: Path) -> None:
    srcs = [shell_function('plan_time_left'), probe_src()]
    text = RUNNER.read_text()
    check(
        'runner plan deadline: plan_time_left runs right before choose_workers',
        ok=all(srcs)
        and re.search(r'^plan_time_left\nchoose_workers$', text, re.MULTILINE) is not None,
    )
    if not all(srcs):
        return
    log = tmp / 'go.log'
    path = stub_tools(tmp / 'bin', {'go': f'echo "$*" >>"{log}"', 'gremlins': 'exit 1'})
    (tmp / 'mod').mkdir()
    env = {
        'PATH': path,
        'HOME': str(tmp),
        'WORKERS_MAX': '4',
        'GOMEM_MAX_MB': '3000',
        'GOMEM_SOLO_MB': '12000',
        'PROBE_TIMEOUT': '600',
        'SEED_ROOT': '.',
        'MODULE_REL': '.',
    }

    def run(extra: dict[str, str]) -> subprocess.CompletedProcess:
        log.unlink(missing_ok=True)
        return subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{"".join(srcs)}\n'
                    'plan_time_left\nprintf "probe=%s\\n" "${PROBE_TIMEOUT}"\nchoose_workers'
                ),
            ],
            cwd=tmp / 'mod',
            env={**env, **extra},
            capture_output=True,
            text=True,
            check=False,
        )

    now = int(time.time())
    proc = run({'PLAN_DIR': str(tmp), 'PLAN_DEADLINE': str(now - 1)})
    check(
        'runner plan deadline: a plan past its deadline exits before the probe, as the deadline '
        'exhaustion it is (124), never as a failure of its own',
        ok=proc.returncode == 124
        and '::error::' in proc.stdout
        and 'probe=' not in proc.stdout
        and not log.exists(),
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r} go={log.exists() and log.read_text()!r}',
    )
    proc = run({'PLAN_DIR': str(tmp), 'PLAN_DEADLINE': str(now + 2)})
    check(
        'runner plan deadline: under 3 s left is past it, so no probe phase gets timeout 0',
        ok=proc.returncode == 124 and not log.exists(),
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r}',
    )
    proc = run({'PLAN_DIR': str(tmp), 'PLAN_DEADLINE': str(now + 90)})
    probe = re.search(r'^probe=(\d+)$', proc.stdout, re.MULTILINE)
    check(
        'runner plan deadline: each of the three probe phases gets a third of the time left',
        ok=proc.returncode == 0 and probe is not None and 28 <= int(probe.group(1)) <= 30,
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r}',
    )
    proc = run({'PLAN_DIR': str(tmp), 'PLAN_DEADLINE': str(now + 3600)})
    check(
        'runner plan deadline: a PROBE_TIMEOUT under the share is kept',
        ok=proc.returncode == 0 and 'probe=600\n' in proc.stdout,
        detail=f'out={proc.stdout[-300:]!r}',
    )
    proc = run({})
    check(
        'runner plan deadline: a run with no plan keeps PROBE_TIMEOUT',
        ok=proc.returncode == 0 and 'probe=600\n' in proc.stdout,
        detail=f'out={proc.stdout[-300:]!r}',
    )


def container_layout(work: Path, module: str, slot: str, gover: str = '1.26.1') -> str:
    """What gremlins-prepare.sh leaves in WORK for MODULE at SLOT: the commit in source/,
    its Go version in prep/images.tsv and its config in prep/config/SLOT/. Returns the sha."""
    gomod = 'go.mod' if module == '.' else f'{module}/go.mod'
    text = f'module example.com/m\n\ngo {gover}\n'
    if (work / 'source' / gomod).is_file() and (work / 'source' / gomod).read_text() == text:
        sha = subprocess.run(
            ['git', '-C', str(work / 'source'), 'rev-parse', 'HEAD'],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    else:
        sha = commit_fixture(work / 'source', {gomod: text})
    rows = work / 'prep' / 'images.tsv'
    rows.parent.mkdir(parents=True, exist_ok=True)
    kept = [
        r
        for r in (rows.read_text().splitlines() if rows.exists() else [])
        if r.split('\t')[0] != slot
    ]
    rows.write_text(''.join(f'{r}\n' for r in [*kept, f'{slot}\t{gover}']))
    config = work / 'prep' / 'config' / slot
    config.mkdir(parents=True, exist_ok=True)
    (config / '.gremlins.yaml').write_text(CENTRAL.read_text())
    return sha


def run_container(
    tmp: Path,
    extra: dict[str, str],
    fail_install: bool = False,
    slot: str = '0',
    module: str = '.',
    role: str = 'run',
) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run gremlins-container.sh for MODULE at SLOT in ROLE with a stub docker.

    Returns the process and the module run's args. The stub appends every
    `docker run` to container/docker-runs.log behind a `--- end` line, names the
    process that launched the build and that one's own parent in
    container/install-parent.log, and writes
    the binary into the mount the build was given, the way the real build does,
    so a second call finds it there. fail_install makes that build exit 1
    instead; a BUILD_SLEEP in EXTRA holds it that many seconds first.
    """
    work = tmp / 'container'
    sha = container_layout(work, module, slot)
    args = work / 'docker-run.args'
    args.unlink(missing_ok=True)
    install = (
        '    exit 1\n'
        if fail_install
        else (
            '    sleep "${BUILD_SLEEP:-0}"\n'
            '    for a in "$@"; do\n'
            '      case "$a" in *:/out) d="${a%:/out}"; mkdir -p "$d"; : >"$d/gremlins"; '
            'chmod 0755 "$d/gremlins" ;; esac\n'
            '    done\n'
        )
    )
    path = stub_tools(
        tmp / 'container-bin',
        {
            'docker': (
                '[ "$1" = run ] || exit 0\nshift\n'
                f'{{ printf "%s\\n" "$@"; printf -- "--- end\\n"; }} >>"{work / "docker-runs.log"}"\n'
                'case " $* " in\n'
                '  *" go install "*)\n'
                "    gp=$(awk '{print $4}' /proc/$PPID/stat)\n"
                f'    printf "%s/%s\\n" "$(cat /proc/$PPID/comm)" "$(cat /proc/$gp/comm)" '
                f'>>"{work / "install-parent.log"}"\n'
                f'{install}'
                '    ;;\n'
                f'  *) printf "%s\\n" "$@" >"{args}"\n'
                '    for a in "$@"; do case "$a" in *:/work) '
                f'ls -A "${{a%:/work}}" >"{work / "work-listing.txt"}" ;; esac; done ;;\n'
                'esac'
            ),
        },
    )
    proc = subprocess.run(
        ['bash', str(CONTAINER), module, slot, role],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': path,
            'GREMLINS_VERSION': 'v1.2.3',
            'GREMLINS_BUILD_GO_VERSION': '1.27.4',
            'PROBE_TIMEOUT': '600',
            'JOB_TIMEOUT_MINUTES': '350',
            'PLANNED_SHA': sha,
            **extra,
        },
    )
    return proc, args.read_text().splitlines() if args.exists() else []


def docker_runs(tmp: Path) -> list[list[str]]:
    """Each `docker run` the stub recorded, as its argument list."""
    log = tmp / 'container' / 'docker-runs.log'
    if not log.exists():
        return []
    runs: list[list[str]] = [[]]
    for line in log.read_text().splitlines():
        if line == '--- end':
            runs.append([])
            continue
        runs[-1].append(line)
    return [r for r in runs if r]


def test_container_builds_the_pinned_gremlins_once_and_mounts_it(tmp: Path) -> None:
    """The binary comes from `go install <version>` in a Go image of its own.

    gremlins declares a newer Go than a module under measurement may, so it
    cannot be built in that module's image, and it is built once per job: a
    second module finds the binary the first left behind.
    """
    (tmp / 'container' / 'docker-runs.log').unlink(missing_ok=True)
    proc, args = run_container(tmp, {})
    runs = docker_runs(tmp)
    build = next((r for r in runs if 'install' in r), [])
    bin_path = tmp / 'container' / 'gremlins-bin'
    staged = next((a for a in build if a.endswith(':/out')), '')
    check(
        'container build: the pinned release is installed in the pinned Go image, into a '
        'staging mount of its own, and published at the binary path once it completed',
        ok=proc.returncode == 0
        and build[:3] == ['--rm', '--cidfile', f'{tmp / "container"}/gremlins-build-run-0.cid']
        and staged.startswith(f'{bin_path}.tmp-')
        and not Path(staged.removesuffix(':/out')).exists()
        and (bin_path / 'gremlins').is_file()
        and 'golang:1.27.4' in build
        and build[-3:] == ['go', 'install', 'github.com/go-gremlins/gremlins/cmd/gremlins@v1.2.3']
        and 'GOBIN=/out' in build
        and 'GOTOOLCHAIN=auto' in build,
        detail=f'rc={proc.returncode} {build} {proc.stderr[-300:]}',
    )
    check(
        'container build: the module container gets that binary read-only and no patch mount',
        ok=f'{bin_path}/gremlins:/usr/local/bin/gremlins:ro' in args
        and not any('patch' in a for a in args)
        and not any(a.startswith(('GREMLINS_PATCHES', 'GREMLINS_VERSION')) for a in args),
        detail=str(args),
    )
    proc, args = run_container(tmp, {})
    builds = [r for r in docker_runs(tmp) if 'install' in r]
    check(
        'container build: a second module of the same job reuses the binary instead of rebuilding',
        ok=proc.returncode == 0
        and len(builds) == 1
        and f'{bin_path}/gremlins:/usr/local/bin/gremlins:ro' in args,
        detail=f'rc={proc.returncode} builds={len(builds)}',
    )


def test_container_retries_a_bounded_build_and_annotates_its_failure(tmp: Path) -> None:
    """A proxy or registry flake costs a retry, not a module's measurement.

    The source build this replaced retried its clone and download with backoff
    and bounded each; an exit with no `::error::` line leaves the next reader
    the diagnosis.
    """
    (tmp / 'container' / 'docker-runs.log').unlink(missing_ok=True)
    (tmp / 'container' / 'install-parent.log').unlink(missing_ok=True)
    shutil.rmtree(tmp / 'container' / 'gremlins-bin', ignore_errors=True)
    proc, args = run_container(tmp, {'READBACK_SLEEP': '0'}, fail_install=True)
    builds = [r for r in docker_runs(tmp) if 'install' in r]
    parents = (tmp / 'container' / 'install-parent.log').read_text().split()
    out = proc.stdout + proc.stderr
    check(
        'container build: a failing install is retried before the module is given up',
        ok=proc.returncode != 0 and args == [] and len(builds) == 5,
        detail=f'rc={proc.returncode} builds={len(builds)} args={args} {out[-300:]!r}',
    )
    check(
        'container build: every attempt runs under a timeout, like the source build it replaced, '
        "with the bound's own recorder between them",
        ok=len(parents) == 5 and all(p.endswith('/timeout') for p in parents),
        detail=str(parents),
    )
    check(
        'container build: the failure annotates with the version and the image it could not build',
        ok='::error::gremlins v1.2.3 did not install in golang:1.27.4' in out,
        detail=out[-400:],
    )


def test_container_passes_the_plans_workers(tmp: Path) -> None:
    proc, args = run_container(tmp, {})
    sized = next((a for a in args if a.startswith('WORKERS_MAX=')), '')
    check(
        'container workers: an unsharded run sizes its own workers and passes no plan count',
        ok=proc.returncode == 0
        and bool(sized)
        and not any(a.startswith('GREMLINS_WORKERS=') for a in args),
        detail=f'rc={proc.returncode} {args} {proc.stderr[-300:]}',
    )
    proc, args = run_container(tmp, {'GREMLINS_WORKERS': '3', 'GREMLINS_MODE': 'per-package'})
    gomem = next((a for a in args if a.startswith('GOMEM_MAX_MB=')), '=0')
    check(
        "container workers: a shard passes the plan's count as its workers and sizes the heap for it",
        ok=proc.returncode == 0
        and 'GREMLINS_WORKERS=3' in args
        and 'WORKERS_MAX=3' in args
        and int(gomem.split('=')[1]) >= 1024,
        detail=f'rc={proc.returncode} {args} {proc.stderr[-300:]}',
    )
    for bad in ('0', '4x', '-1', '08'):
        proc, args = run_container(tmp, {'GREMLINS_WORKERS': bad, 'GREMLINS_MODE': 'per-package'})
        check(
            f'container workers: a plan count of {bad!r} is refused before docker runs',
            ok=proc.returncode != 0
            and args == []
            and 'GREMLINS_WORKERS' in proc.stderr + proc.stdout,
            detail=f'rc={proc.returncode} {args} {proc.stdout[-200:]} {proc.stderr[-200:]}',
        )


def test_container_counts_its_build_once_into_the_job_cost(tmp: Path) -> None:
    """The gremlins build is the job's cost, not a module's.

    One job builds the binary once and mounts it into every module's container,
    so a record per module would charge a two-module shard two builds, and next
    week's band would hold none of the one it pays.
    """
    (tmp / 'container' / 'docker-runs.log').unlink(missing_ok=True)
    shutil.rmtree(tmp / 'container' / 'gremlins-bin', ignore_errors=True)
    secs = tmp / 'container' / 'gremlins-build-secs'
    secs.unlink(missing_ok=True)
    first, _ = run_container(tmp, {'BUILD_SLEEP': '2'})
    measured = secs.read_text().strip() if secs.exists() else ''
    second, _ = run_container(tmp, {'BUILD_SLEEP': '2'})
    builds = [r for r in docker_runs(tmp) if 'install' in r]
    check(
        'container build: the job records the seconds its one build took, and the module that '
        'finds the binary already built leaves the figure alone',
        ok=first.returncode == 0
        and second.returncode == 0
        and len(builds) == 1
        and measured.isdigit()
        and int(measured) >= 2
        and secs.read_text().strip() == measured,
        detail=f'rc={first.returncode}/{second.returncode} builds={len(builds)} {measured!r}',
    )
    mounts = [
        a.split(':')[0] for r in docker_runs(tmp) for a in r if a.startswith('/') and ':' in a
    ]
    check(
        'host paths: the build figure the cost record reads lies outside every mount a container '
        'receives, so no container can plant the file that read follows',
        ok=measured.isdigit()
        and bool(mounts)
        and not (tmp / 'container' / 'gremlins-bin' / 'build-secs').exists()
        and not any(secs == Path(m) or secs.is_relative_to(m) for m in mounts),
        detail=f'{secs} {measured!r} mounts={mounts}',
    )
    if not measured.isdigit():
        return
    records = []
    for m, name in (('.', 'a.go'), ('nested', 'b.go')):
        rec = tmp / f'{name}.times'
        rec.write_text(
            '#start\t1010.0\n'
            f'1012.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", name, "1:2")}\n'
            f'1014.0\t{mutant_line("KILLED", "ARITHMETIC_BASE", name, "3:4")}\n#end\t1015.0\n'
        )
        records.append((m, rec))
    out = tmp / 'job-costs.json'
    proc = run_shard(
        'costs', *cost_argv(records, launch='1000.0'), '--build-secs', measured, '--out', str(out)
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        "shard costs: the build is recorded once as the job's own cost, beside one cost record "
        'per module of the shard',
        ok=doc.get('job') == {'build_secs': float(measured)}
        and sorted(doc.get('modules', {})) == ['.', 'nested']
        and [sorted(r['files']) for _, r in sorted(doc['modules'].items())] == [['a.go'], ['b.go']],
        detail=f'{str(doc)[:300]} {proc.stderr[-200:]}',
    )
    art = tmp / 'job-artifacts'
    for attempt, build in (('1', 300), ('2', 500)):
        a = art / f'gremlins-r-{attempt}'
        a.mkdir(parents=True)
        (a / 'meta.json').write_text(
            json.dumps({'repo': 'r', 'attempt': attempt, 'shard': '1', 'shards': '1'})
        )
        (a / 'gremlins-costs.json').write_text(
            json.dumps({'job': {'build_secs': build}, 'modules': doc['modules']})
        )
    hist = tmp / 'job-history.json'
    proc = run_shard(
        'history', '--repo', 'r', '--artifacts-dir', str(art), *history_record(art), '--out',
        str(hist),
    )  # fmt: skip
    history = json.loads(hist.read_text()) if hist.exists() else {}
    shard = load_script('gremlins_shard', SHARD)
    check(
        'shard history: the build keeps its mean over the jobs that built it, as a measure the '
        'history holds or refuses',
        ok=proc.returncode == 0
        and history.get('build_secs') == 400.0
        and shard.history_fault(history, 'r') == ''
        and 'build_secs' in shard.history_fault({**history, 'build_secs': -1}, 'r'),
        detail=f'rc={proc.returncode} {history.get("build_secs")} {proc.stderr[-200:]}',
    )
    sizing = {
        'repo': 'r',
        'sha': FIXTURE_SHA,
        'modules': {
            '.': {
                'mode': 'per-package',
                'workers': 1,
                'setup_secs': 60.0,
                'packages': {},
                'files': {f'p{i}/x.go': {'runnable': 1, 'prior_secs': 400.0} for i in range(6)},
            }
        },
    }
    plans = []
    for build in (None, 1200):
        text = json.dumps(
            {'repo': 'r', 'modules': {}, **({} if build is None else {'build_secs': build})}
        )
        _, _, plan = call_matrix(tmp, 'r', sizing, text, attempts=1)
        plans.append(plan)
    plain, narrowed = plans
    check(
        'shard plan: the build this job measured is charged into every shard, so the work splits '
        'instead of filling a job the build has to fit in too, and each published projection '
        'carries it',
        ok=plain is not None
        and narrowed is not None
        # The band's top is the whole job either way; what the build changes is
        # every shard's starting load, so the projection names it.
        and narrowed['top_minutes'] == plain['top_minutes']
        and (plain['shards'], narrowed['shards']) == (1, 2)
        and all(m >= 1200 / 60 for m in narrowed['projected_minutes'])
        and max(narrowed['projected_minutes']) < max(plain['projected_minutes'])
        and max(plain['projected_minutes']) < mutation_cost.TOP_SECS / 60,
        detail=str(
            [
                None if p is None else (p['shards'], p['top_minutes'], p['projected_minutes'])
                for p in plans
            ]
        ),
    )


def time_mutants(
    src: str, mod: Path, deadline: int, gocache: Path
) -> tuple[subprocess.CompletedProcess, dict]:
    """Run the extracted time_package_mutants in mod; returns the process and its rows by path."""
    env = {**os.environ, 'GOFLAGS': '', 'GOCACHE': str(gocache), 'GOTOOLCHAIN': 'local'}
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            f'set -euo pipefail\n{GHA_LOG}{src}\ntime_package_mutants {deadline}',
        ],
        cwd=mod,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    rows = [line.split('\t') for line in proc.stdout.splitlines()]
    return proc, {r[0]: int(r[1]) if len(r) == 2 and r[1].isdigit() else r[1:] for r in rows}


def write_module(mod: Path, files: dict[str, str]) -> None:
    for name, text in files.items():
        (mod / name).parent.mkdir(parents=True, exist_ok=True)
        (mod / name).write_text(text)


SLEEP_TEST = (
    'package {pkg}\n\nimport (\n\t"testing"\n\t"time"\n)\n\n'
    'func TestWait(t *testing.T) {{ time.Sleep({secs} * time.Second) }}\n'
)


def test_runner_times_each_package_mutant(tmp: Path) -> None:
    src = shell_function('time_package_mutants')
    check('runner mutant times: time_package_mutants extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    mod = tmp / 'mod'
    write_module(
        mod,
        {
            'go.mod': 'module example.com/m\n\ngo 1.21\n',
            'm.go': 'package m\n\nfunc M() int { return 1 }\n',
            'sub/s.go': 'package sub\n\nfunc S() int { return 2 }\n',
            'sub/s_test.go': 'package sub\n\nimport "testing"\n\nfunc TestS(t *testing.T) {}\n',
            'broken/b.go': 'package broken\n\nfunc B() int { return 3 }\n',
            'broken/b_test.go': 'package broken\n\nimport "testing"\n\n'
            'func TestB(t *testing.T) { t.Fatal("red") }\n',
            'onlytests/x_test.go': 'package onlytests\n',
            'wait/w.go': 'package wait\n\nfunc W() int { return 4 }\n',
            'wait/w_test.go': SLEEP_TEST.format(pkg='wait', secs=2),
        },
    )
    before = {p: p.read_text() for p in mod.rglob('*') if p.is_file()}
    proc, rows = time_mutants(src, mod, int(time.time()) + 600, tmp / 'gocache')
    check(
        'runner mutant times: one millisecond row per package whose tests pass',
        ok=proc.returncode == 0
        and list(rows) == ['example.com/m', 'example.com/m/sub', 'example.com/m/wait']
        and all(isinstance(ms, int) and ms > 0 for ms in rows.values()),
        detail=f'rc={proc.returncode} {rows} {proc.stderr[-300:]}',
    )
    check(
        'runner mutant times: a test that waits is charged at least its wall time',
        ok=isinstance(rows.get('example.com/m/wait'), int) and rows['example.com/m/wait'] >= 2000,
        detail=str(rows.get('example.com/m/wait')),
    )
    check(
        'runner mutant times: every file is left as it was',
        ok={p: p.read_text() for p in mod.rglob('*') if p.is_file()} == before,
    )
    proc, rows = time_mutants(src, mod, int(time.time()) - 1, tmp / 'gocache')
    check(
        'runner mutant times: past the plan deadline no package is timed, and it says so',
        ok=proc.returncode == 0
        and rows == {}
        and 'deadline' in proc.stderr
        and {p: p.read_text() for p in mod.rglob('*') if p.is_file()} == before,
        detail=f'rc={proc.returncode} {rows} {proc.stderr[-300:]}',
    )
    bad = tmp / 'badmod'
    write_module(
        bad,
        {
            'go.mod': 'module example.com/b\n\ngo 1.21\n',
            'b.go': 'package b\n\nimport _ "nope/##[error]x"\n',
        },
    )
    proc, rows = time_mutants(src, bad, int(time.time()) + 600, tmp / 'gocache')
    check(
        'runner mutant times: the package path go list refuses says nothing the runner reads '
        'as a command, and the plan rows stay on stdout',
        ok=proc.returncode == 1
        and rows == {}
        and '#%23[' in proc.stderr
        and '##[' not in proc.stderr
        and '##[' not in proc.stdout,
        detail=f'rc={proc.returncode} {rows} out={proc.stdout!r} {proc.stderr[-300:]}',
    )


def test_runner_marks_a_finished_plan(tmp: Path) -> None:
    text = RUNNER.read_text()
    # The sizing role's own block, not the deadline selection that opens on the
    # same condition.
    block = re.search(
        r'^if \[ -n "\$\{PLAN_DIR:-\}" \]; then\n  printf \'workers=(.*?)^fi$',
        text,
        re.MULTILINE | re.DOTALL,
    )
    tail = [line.strip() for line in block.group(1).splitlines()][-2:] if block else []
    check(
        'runner plan: the plan says it finished only as its last write before exiting',
        ok=tail == ['printf \'sized=1\\n\' >>"${PLAN_DIR}/plan.env"', 'exit 0']
        and text.count('sized=') == 1,
        detail=str(tail),
    )


def workflow_jobs(path: Path = REPO_WORKFLOW) -> dict:
    import yaml

    return yaml.safe_load(path.read_text())['jobs']


def stamped_deadline(job: str, minutes: str, path: Path = REPO_WORKFLOW) -> dict[str, str]:
    """What JOB's first step writes to GITHUB_ENV for a job cap of MINUTES, which every later
    step of the job then reads as its environment; {} when that step writes nothing."""
    step = workflow_jobs(path)[job]['steps'][0]
    with tempfile.TemporaryDirectory() as d:
        github_env = Path(d) / 'env'
        subprocess.run(
            ['bash', '-c', step.get('run', 'true')],
            capture_output=True,
            check=False,
            env={
                **os.environ,
                **dict.fromkeys(step.get('env', {}), minutes),
                'GITHUB_ENV': str(github_env),
            },
        )
        lines = github_env.read_text().splitlines() if github_env.exists() else []
    return dict(line.split('=', 1) for line in lines if '=' in line)


def test_self_ci_smokes_the_mounted_binary(tmp: Path) -> None:
    """The build-and-mount pairing has no probe without a Docker daemon, so CI owns it.

    scripts/gremlins-container.sh builds the release in its own image and mounts
    the binary into the module's, which may be several Go releases older. Nothing
    in this suite can start a container, so the self-ci job is the check, and the
    assertions here are on its shape and the script's.
    """
    self_ci = HERE.parent / '.github' / 'workflows' / 'self-ci.yaml'
    smoke = HERE / 'gremlins-smoke.sh'
    jobs = workflow_jobs(self_ci)
    job = jobs.get('gremlins-smoke') or {}
    check(
        'smoke job: self-ci runs the mounted binary beside the measurement probes',
        ok=bool(job) and bool(smoke.exists()),
        detail=f'jobs={sorted(jobs)} script={smoke.exists()}',
    )
    if not job or not smoke.exists():
        return
    steps = job.get('steps') or []
    checkout = [st for st in steps if str(st.get('uses') or '').startswith('actions/checkout@')]
    block = re.search(r'^  gremlins-smoke:\n(?:(?:    .*)?\n)+', self_ci.read_text(), re.MULTILINE)
    pinned = block and re.search(r'uses: actions/checkout@[0-9a-f]{40} # v[0-9]', block.group(0))
    check(
        'smoke job: it checks out with a pinned action and leaves no token behind',
        ok=len(checkout) == 1
        and pinned is not None
        and (checkout[0].get('with') or {}).get('persist-credentials') is False,
        detail=str(checkout),
    )
    cap = job.get('timeout-minutes')
    check(
        'smoke job: the run is bounded and asks for nothing but a read',
        ok=isinstance(cap, int)
        and 0 < cap <= 30
        and job.get('permissions') == {'contents': 'read'},
        detail=f'timeout={cap} permissions={job.get("permissions")} runs-on={job.get("runs-on")}',
    )
    invoked = [
        call
        for st in steps
        for call in re.findall(r'(?:bash|sh|python3) scripts/\S+', str(st.get('run') or ''))
    ]
    check(
        'smoke job: the only script it runs is the smoke script',
        ok=invoked == ['bash scripts/gremlins-smoke.sh'],
        detail=str(invoked),
    )
    pins = [
        st.get('run') or ''
        for st in steps
        if 'mutation-gremlins-repo.yaml' in (st.get('run') or '')
    ]
    check(
        'smoke job: both pins are read out of the weekly runner, so Renovate bumps one place',
        ok=len(pins) == 1
        and 'GREMLINS_VERSION' in pins[0]
        and 'GREMLINS_BUILD_GO_VERSION' in pins[0]
        and 'GREMLINS_VERSION:' not in str(job.get('env') or ''),
        detail=str(pins),
    )
    # The guard that names the moved pin only runs if the assignment survives a
    # miss: under the step's own errexit a bare `grep | head -1` ends the step
    # first, so the step's real body is driven here against a runner copy.
    pin_root = tmp / 'pins'
    (pin_root / '.github' / 'workflows').mkdir(parents=True)
    (pin_root / 'scripts').mkdir()
    (pin_root / 'scripts' / 'gha-log.sh').symlink_to(HERE / 'gha-log.sh')
    runner = REPO_WORKFLOW.read_text()

    def run_pin_step(text: str, name: str) -> tuple[subprocess.CompletedProcess, str]:
        (pin_root / '.github' / 'workflows' / REPO_WORKFLOW.name).write_text(text)
        exported = pin_root / f'{name}.env'
        exported.write_text('')
        proc = subprocess.run(
            ['bash', '--norc', '--noprofile', '-c', pins[0]],
            cwd=pin_root,
            capture_output=True,
            text=True,
            check=False,
            env={'PATH': '/usr/bin:/bin', 'GITHUB_ENV': str(exported)},
        )
        return proc, exported.read_text()

    read, exported = run_pin_step(runner, 'both')
    check(
        'smoke job: the pin step exports both pins out of the weekly runner',
        ok=read.returncode == 0
        and re.search(r'^GREMLINS_VERSION=v[0-9]', exported, re.MULTILINE) is not None
        and re.search(r'^GREMLINS_BUILD_GO_VERSION=[0-9]', exported, re.MULTILINE) is not None,
        detail=f'rc={read.returncode} env={exported!r} {read.stderr[-200:]}',
    )
    missing, _ = run_pin_step(
        re.sub(r'^ +GREMLINS_BUILD_GO_VERSION:.*\n', '', runner, flags=re.MULTILINE),
        'missing',
    )
    check(
        'smoke job: a runner that pins no build image fails the step with the key named',
        ok=missing.returncode == 1
        and '::error::GREMLINS_BUILD_GO_VERSION is not pinned in the weekly gremlins runner'
        in missing.stdout,
        detail=f'rc={missing.returncode} {missing.stdout[-300:]} {missing.stderr[-200:]}',
    )

    text = smoke.read_text()
    fallback = re.search(r'"\$\{gover:-([0-9.]+)\}"', PREPARE.read_text())
    build = re.search(r'GREMLINS_BUILD_GO_VERSION: "([0-9.]+)"', REPO_WORKFLOW.read_text())
    check(
        'smoke script: the binary is mounted read-only into a consumer image older than the '
        'image it was built in',
        ok=fallback is not None
        and build is not None
        and tuple(int(n) for n in fallback.group(1).split('.'))
        < tuple(int(n) for n in build.group(1).split('.'))[: len(fallback.group(1).split('.'))]
        and '-v "${bin}/gremlins":/usr/local/bin/gremlins:ro' in text
        and '"${CONSUMER_IMAGE}"' in text,
        detail=f'fallback={fallback and fallback.group(1)} build={build and build.group(1)}',
    )
    # A floor copied into the smoke script would keep passing after a bump to the
    # fallback gremlins-prepare.sh records, proving a pairing no module runs. The
    # script resolves it from that file, so a run under a stub docker is what
    # shows the two cannot drift: it fails on the missing KILLED line, naming the
    # image it resolved.
    smoked = subprocess.run(
        ['bash', '--norc', '--noprofile', str(smoke)],
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': stub_tools(tmp / 'smoke-bin', {'docker': 'exit 0'}),
            'TMPDIR': str(tmp),
            'GREMLINS_VERSION': 'v0.0.0',
            'GREMLINS_BUILD_GO_VERSION': '1.99',
        },
    )
    resolved = re.search(r'no result document under golang:([0-9.]+)', smoked.stdout)
    check(
        'smoke script: the consumer floor is read out of gremlins-prepare.sh, so bumping that '
        'fallback moves what this run proves',
        ok=fallback is not None
        and resolved is not None
        and resolved.group(1) == fallback.group(1)
        and re.search(r'^CONSUMER_IMAGE=golang:[0-9]', text, re.MULTILINE) is None,
        detail=f'resolved={resolved and resolved.group(1)} {smoked.stdout[-200:]}',
    )
    # The floor is the whole point of the run, so an unreadable fallback stops it
    # rather than falling back to a tag of its own.
    fake = tmp / 'scripts'
    fake_path = stub_tools(fake, {'docker': 'exit 0'})
    shutil.copy(smoke, fake / 'gremlins-smoke.sh')
    (fake / 'gremlins-prepare.sh').write_text('printf "%s" "${gover}"\n')
    floorless = subprocess.run(
        ['bash', '--norc', '--noprofile', str(fake / 'gremlins-smoke.sh')],
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': fake_path,
            'TMPDIR': str(tmp),
            'GREMLINS_VERSION': 'v0.0.0',
            'GREMLINS_BUILD_GO_VERSION': '1.99',
        },
    )
    check(
        'smoke script: a prepare script naming no fallback Go version stops the run instead of '
        'smoking a floor of its own',
        ok=floorless.returncode == 1
        and '::error::gremlins-prepare.sh names no fallback Go version' in floorless.stdout,
        detail=f'rc={floorless.returncode} {floorless.stdout[-200:]} {floorless.stderr[-200:]}',
    )
    check(
        'smoke script: it installs the pinned release by version and refuses to pass without a '
        'killed mutant',
        ok='go install "github.com/go-gremlins/gremlins/cmd/gremlins@${GREMLINS_VERSION}"' in text
        and ': "${GREMLINS_VERSION:?}" "${GREMLINS_BUILD_GO_VERSION:?}"' in text
        # The verdict is parsed out of the result document, never grepped from a
        # log a "KILLED: 0" line satisfies.
        and 'assert_killed "${src}/out.json" || exit 1' in text
        and "grep -q 'KILLED'" not in text
        and 'mutants_killed' in text
        and text.count('exit 1') >= 3,
        detail=text[-400:],
    )


def test_workflow_plans_then_shards_the_run(tmp: Path) -> None:
    import workflow_replay as wr

    jobs = workflow_jobs()
    check(
        'workflow shards: setup, plan and shard jobs feed the run',
        ok={'setup', 'plan', 'shard', 'run'} <= set(jobs)
        and jobs.get('run', {}).get('needs') == ['setup', 'shard'],
        detail=str(list(jobs)),
    )
    if not {'plan', 'shard', 'run'} <= set(jobs):
        return
    check(
        "workflow shards: the result job needs every other job, so it reports each one's result",
        ok=sorted(jobs['result']['needs']) == sorted(set(jobs) - {'result'}),
        detail=str(jobs['result']['needs']),
    )

    def steps(job: str) -> dict[str, str]:
        return {s['name']: s.get('run', '') for s in jobs[job]['steps'] if 'name' in s}

    plan_steps, run_steps = steps('plan'), steps('run')
    prep = 'Clone the target repo and scope its modules'
    gone = (
        'Clone target repo',
        'Discover Go modules to measure',
        'Sync central .gremlins.yaml (authoritative for the weekly run)',
    )
    check(
        'workflow shards: the plan and run jobs prepare the target through one script',
        ok=all('scripts/gremlins-prepare.sh' in s.get(prep, '') for s in (plan_steps, run_steps))
        and not any(n in s for s in (plan_steps, run_steps) for n in gone),
        detail=f'{plan_steps.get(prep)!r} {run_steps.get(prep)!r}',
    )
    (tmp / 'wire' / 'scripts').mkdir(parents=True)
    stub = tmp / 'wire' / 'scripts' / 'gremlins-prepare.sh'
    stub.write_text('printf \'%s\\n\' "$@" >args\n')
    for label, body, env, want in (
        ('the plan job prepares the head', plan_steps.get(prep, ''), {}, ['cplieger/x']),
        (
            'an unsharded run prepares the head',
            run_steps.get(prep, ''),
            {'SHARDS': '', 'SHARD': ''},
            ['cplieger/x'],
        ),
        (
            'a shard prepares from its plan',
            run_steps.get(prep, ''),
            {'SHARDS': '3', 'SHARD': '2'},
            ['cplieger/x', 'plan/plan.json', '2'],
        ),
    ):
        (tmp / 'wire' / 'args').unlink(missing_ok=True)
        proc = subprocess.run(
            ['bash', '-e', '-c', body],
            cwd=tmp / 'wire',
            env={**os.environ, 'FULL': 'cplieger/x', **env},
            capture_output=True,
            text=True,
            check=False,
        )
        out = tmp / 'wire' / 'args'
        args = out.read_text().splitlines() if proc.returncode == 0 and out.exists() else None
        check(f'workflow shards: {label}', ok=args == want, detail=f'{args} {proc.stderr[-200:]}')
    size = next(
        (s for s in jobs['plan']['steps'] if s.get('name') == "Size each module's mutation work"),
        {},
    )
    cap = '${{ needs.setup.outputs.plan_timeout_minutes }}'
    stamp = jobs['plan']['steps'][0]
    check(
        "workflow shards: the plan deadline derives from the plan job's own cap",
        ok=str(jobs['plan'].get('timeout-minutes'))
        == '${{ fromJSON(needs.setup.outputs.plan_timeout_minutes) }}'
        and stamp.get('env', {}).get('PLAN_TIMEOUT_MINUTES') == cap,
        detail=f'{jobs["plan"].get("timeout-minutes")} {stamp.get("env")}',
    )
    sized = tmp / 'size'
    stub_tools(sized / 'scripts', {})
    (sized / 'scripts' / 'gremlins-container.sh').write_text(
        'printf \'%s|%s|%s|%s\\n\' "$1" "${PLAN_DEADLINE:-}" "${2-}" "${3-}" >>container.log\n'
    )
    (sized / 'scripts' / 'gremlins-shard.py').write_text(
        'import sys\nopen("shard.args", "w").write(" ".join(sys.argv[1:]))\n'
    )
    start = int(time.time())
    proc = subprocess.run(
        ['bash', '-c', size.get('run', 'false')],
        cwd=sized,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            'GITHUB_WORKSPACE': str(sized),
            'REPO': 'x',
            'SHA': FIXTURE_SHA,
            'MODULES': '. tools',
            'JOB_TIMEOUT_MINUTES': '350',
            **stamped_deadline('plan', '90'),
        },
    )
    calls = (
        [line.split('|') for line in (sized / 'container.log').read_text().splitlines()]
        if (sized / 'container.log').exists()
        else []
    )
    deadlines = {int(c[1]) for c in calls if len(c) == 4 and c[1].isdigit()}
    check(
        "workflow shards: every module is sized against one deadline inside the plan job's cap",
        ok=proc.returncode == 0
        and [(c[0], c[2], c[3]) for c in calls] == [('.', '0', 'plan'), ('tools', '1', 'plan')]
        and len(deadlines) == 1
        and start + 50 * 60 <= min(deadlines) <= int(time.time()) + 80 * 60,
        detail=f'rc={proc.returncode} {calls} start={start} {proc.stderr[-300:]}',
    )
    shard_args = (sized / 'shard.args').read_text() if (sized / 'shard.args').exists() else ''
    check(
        'workflow shards: the plan step hands every module to the planner, each with the exit '
        'status the host saw its sizing container return',
        ok=(
            '--module=.=plan/modules/0 --sizing-exit=.=0 '
            '--module=tools=plan/modules/1 --sizing-exit=tools=0'
        )
        in shard_args
        and '--target-minutes' not in shard_args,
        detail=shard_args,
    )
    (sized / 'scripts' / 'gremlins-container.sh').write_text(
        'echo "$1" >>container.log\n[ "$1" != "${FAIL_MODULE:-}" ]\n'
    )
    for label, extra, want_calls, want_errors, want_args in (
        (
            (
                'a module whose sizing fails leaves the rest sized and every module planned, '
                'its own exit on record'
            ),
            {'FAIL_MODULE': '.', **stamped_deadline('plan', '90')},
            ['.', 'tools'],
            ['.'],
            (
                '--module=.=plan/modules/0 --sizing-exit=.=1 '
                '--module=tools=plan/modules/1 --sizing-exit=tools=0'
            ),
        ),
        (
            'no module starts after the plan deadline, and none is passed a status of its own',
            stamped_deadline('plan', '20'),
            [],
            ['.', 'tools'],
            (
                '--module=.=plan/modules/0 --sizing-exit=.=none '
                '--module=tools=plan/modules/1 --sizing-exit=tools=none'
            ),
        ),
    ):
        for name in ('container.log', 'shard.args'):
            (sized / name).unlink(missing_ok=True)
        proc = subprocess.run(
            ['bash', '-c', size.get('run', 'false')],
            cwd=sized,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(sized),
                'REPO': 'x',
                'SHA': FIXTURE_SHA,
                'MODULES': '. tools',
                'JOB_TIMEOUT_MINUTES': '350',
                **extra,
            },
        )
        calls = (
            (sized / 'container.log').read_text().splitlines()
            if (sized / 'container.log').exists()
            else []
        )
        errors = re.findall(r'^::error::.*module (\S+)', proc.stdout, re.MULTILINE)
        shard_args = (sized / 'shard.args').read_text() if (sized / 'shard.args').exists() else ''
        check(
            f'workflow shards: {label}',
            ok=proc.returncode == 0
            and calls == want_calls
            and errors == want_errors
            and want_args in shard_args,
            detail=f'rc={proc.returncode} {calls} {errors} {shard_args!r} {proc.stdout[-300:]}',
        )

    def render(template: str, matrix: dict) -> str:
        contexts = {
            'matrix': matrix,
            'needs': {'setup': {'outputs': {'key': 'x'}}},
            'inputs': {'repository': 'x', 'module': ''},
        }
        return wr.Scope(contexts, {}, []).render(template)

    gremlins_step = next(
        (
            s.get('run', '')
            for s in jobs['run']['steps']
            if s.get('name', '').startswith('Run gremlins')
        ),
        '',
    )
    ran = tmp / 'run'
    stub_tools(ran / 'scripts', {})
    (ran / 'scripts' / 'gremlins-shard.py').write_text(
        shard_stub(
            'if sys.argv[1] == "modules":\n'
            '    print(os.environ.get("PLAN_LINES", "run . per-package 4\\nskip tools"))\n'
        )
    )
    (ran / 'scripts' / 'gremlins-container.sh').write_text(
        'printf \'%s|%s|%s\\n\' "$1" "${GREMLINS_MODE-unset}" "${GREMLINS_WORKERS-unset}" '
        '>>container.log\n'
    )
    (ran / 'scripts' / 'gremlins-merge.py').write_text(
        'import sys\nopen("merge.args", "w").write(" ".join(sys.argv[1:]))\n'
    )
    for label, matrix, env, want_container, want_merge, want_costs in (
        (
            "a shard runs its planned modules at the plan's mode and workers and skips the rest",
            {'repo': 'x', 'attempt': 1, 'shard': 2, 'shards': 3},
            {'SHARDS': '3', 'SHARD': '2', 'RUN_PLAN': '1'},
            ['.|per-package|4'],
            (
                '--skip-module=tools --module=.=results/0/manifest.json '
                '--ledger=.=supervisor/0.ledger'
            ),
            ['.=results/0'],
        ),
        (
            'a shard runs a module the plan could not size with no plan mode or workers',
            {'repo': 'x', 'attempt': 1, 'shard': 2, 'shards': 3},
            {'SHARDS': '3', 'SHARD': '2', 'RUN_PLAN': '1', 'PLAN_LINES': 'skip .\nrun tools'},
            ['tools||'],
            (
                '--skip-module=. --module=tools=results/1/manifest.json '
                '--ledger=tools=supervisor/1.ledger'
            ),
            ['tools=results/1'],
        ),
        (
            'an unsharded attempt with no run plan runs every module with no plan mode or workers',
            {'repo': 'x', 'attempt': 1},
            {'SHARDS': '', 'SHARD': '', 'RUN_PLAN': ''},
            ['.||', 'tools||'],
            (
                '--module=.=results/0/manifest.json --ledger=.=supervisor/0.ledger '
                '--module=tools=results/1/manifest.json --ledger=tools=supervisor/1.ledger'
            ),
            ['.=results/0', 'tools=results/1'],
        ),
        (
            'a one-module call runs that module and skips the ones the module input left out',
            {'repo': 'x', 'attempt': 1},
            {'SHARDS': '', 'SHARD': '', 'RUN_PLAN': '', 'MODULES': 'tools', 'UNTESTED': '.'},
            ['tools||'],
            (
                '--skip-module=. --module=tools=results/0/manifest.json '
                '--ledger=tools=supervisor/0.ledger'
            ),
            ['tools=results/0'],
        ),
    ):
        for name in ('container.log', 'merge.args', 'shard.args'):
            (ran / name).unlink(missing_ok=True)
        body = render(gremlins_step, matrix).replace(
            '/tmp/gremlins-out.json', str(ran / 'out.json')
        )
        proc = subprocess.run(
            ['bash', '-c', body],
            cwd=ran,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(ran),
                'REPO': 'x',
                'MODULES': '. tools',
                'JOB_TIMEOUT_MINUTES': '350',
                **stamped_deadline('run', '350'),
                **env,
            },
        )
        got = (
            (ran / 'container.log').read_text().splitlines()
            if (ran / 'container.log').exists()
            else []
        )
        merge = (ran / 'merge.args').read_text() if (ran / 'merge.args').exists() else ''
        check(
            f'workflow shards: {label}',
            ok=proc.returncode == 0
            and got == want_container
            and merge == f'--out {ran / "out.json"} {want_merge}',
            detail=f'rc={proc.returncode} {got} {merge!r} {proc.stdout[-200:]} {proc.stderr[-200:]}',
        )
        if env['SHARDS']:
            asked = (
                (ran / 'shard.args').read_text().splitlines()
                if (ran / 'shard.args').exists()
                else []
            )
            check(
                "workflow shards: a shard asks its repo's run plan for its own shard's modules",
                ok=asked[:1] == ['modules --plan plan/plan.json --shard 2 --modules=. tools'],
                detail=str(asked),
            )
        asked_costs = [
            line
            for line in (
                (ran / 'shard.args').read_text().splitlines()
                if (ran / 'shard.args').exists()
                else []
            )
            if line.startswith('costs')
        ]
        # Each module the host saw complete, with the ledger its measures are
        # priced from, and the merged result whose verdicts are the completions a
        # measure may be kept for: the reader, not a shell test, decides what
        # absence is, and no build figure where this job measured none.
        want_args = ''.join(
            f'--module={m}/gremlins-out.json.times --ledger={m.split("=")[0]}='
            f'supervisor/{m.rsplit("/", 1)[1]}.ledger '
            for m in want_costs
        )
        check(
            f'workflow shards: with no stamped record ({label}) the costs command is handed every '
            'module the host saw complete, its ledger and the merged result it may price from',
            ok=asked_costs
            == [f'costs {want_args}--merged {ran / "out.json"} --out /tmp/gremlins-costs.json']
            and '::warning::no cost record for x' not in proc.stdout,
            detail=f'{asked_costs} {proc.stdout[-300:]}',
        )
    for name in ('container.log', 'merge.args', 'shard.args'):
        (ran / name).unlink(missing_ok=True)
    (ran / 'results' / '1').mkdir(parents=True)
    (ran / 'results' / '1' / 'gremlins-out.json.times').write_text('#workers\t1\n')
    (ran / 'gremlins-build-secs').write_text('412\n')
    body = render(gremlins_step, {'repo': 'x', 'attempt': 1}).replace(
        '/tmp/gremlins-out.json', str(ran / 'out.json')
    )
    proc = subprocess.run(
        ['bash', '-c', body],
        cwd=ran,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            'GITHUB_WORKSPACE': str(ran),
            'REPO': 'x',
            'MODULES': '. tools',
            'JOB_TIMEOUT_MINUTES': '350',
            **stamped_deadline('run', '350'),
            'SHARDS': '',
            'SHARD': '',
            'RUN_PLAN': '',
        },
    )
    asked = (ran / 'shard.args').read_text().splitlines() if (ran / 'shard.args').exists() else []
    check(
        'workflow shards: each module that ran is handed to the cost record, a stamped one and '
        'an unstamped one alike, with the seconds this job spent building gremlins',
        ok=proc.returncode == 0
        and asked
        == [
            (
                'costs --module=.=results/0/gremlins-out.json.times '
                '--ledger=.=supervisor/0.ledger '
                '--module=tools=results/1/gremlins-out.json.times '
                '--ledger=tools=supervisor/1.ledger '
                f'--build-secs=412 --merged {ran / "out.json"} --out /tmp/gremlins-costs.json'
            )
        ],
        detail=f'{asked} {proc.stdout[-200:]}',
    )
    (ran / 'gremlins-build-secs').unlink()

    upload = next(
        s for s in jobs['run']['steps'] if s.get('uses', '').startswith('actions/upload-artifact')
    )
    unsharded, sharded = (
        {'repo': 'x', 'attempt': 1},
        {'repo': 'x', 'attempt': 1, 'shard': 2, 'shards': 3},
    )
    check(
        'workflow shards: an unsharded job keeps its name and artifact',
        ok=render(jobs['run']['name'], unsharded) == 'run (1)'
        and render(upload['with']['name'], unsharded) == 'gremlins-x-1',
        detail=f'{render(jobs["run"]["name"], unsharded)} {render(upload["with"]["name"], unsharded)}',
    )
    check(
        'workflow shards: a shard job names its shard',
        ok=render(jobs['run']['name'], sharded) == 'run (1, shard 2 of 3)'
        and render(upload['with']['name'], sharded) == 'gremlins-x-1-shard2',
        detail=f'{render(jobs["run"]["name"], sharded)} {render(upload["with"]["name"], sharded)}',
    )
    meta = steps('run')['Record which repo and attempt this artifact is']
    for label, env, want in (
        (
            'an unsharded attempt',
            {'REPO': 'x', 'ATTEMPT': '1', 'SHARD': '', 'SHARDS': ''},
            {'repo': 'x', 'attempt': '1'},
        ),
        (
            'a shard',
            {'REPO': 'x', 'ATTEMPT': '1', 'SHARD': '2', 'SHARDS': '3'},
            {'repo': 'x', 'attempt': '1', 'shard': '2', 'shards': '3'},
        ),
    ):
        out = tmp / 'meta'
        out.mkdir(exist_ok=True)
        body = meta.replace('/tmp/meta.json', str(out / 'meta.json'))
        proc = subprocess.run(
            ['bash', '-c', body],
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            check=False,
        )
        got = json.loads((out / 'meta.json').read_text()) if proc.returncode == 0 else None
        check(
            f'workflow shards: meta.json for {label}',
            ok=got == want,
            detail=f'{got} {proc.stderr[-200:]}',
        )


def test_workflow_carries_costs_between_runs(tmp: Path) -> None:
    jobs = workflow_jobs()

    def step(job: str, name: str) -> dict:
        return next((s for s in jobs[job]['steps'] if s.get('name') == name), {})

    def uploads(job: str) -> list[dict]:
        return [
            s for s in jobs[job]['steps'] if s.get('uses', '').startswith('actions/upload-artifact')
        ]

    def flat(run: str) -> str:
        return re.sub(r'\\\n\s*', '', run).strip()

    fetch = step('shard', 'Fetch the cost history')
    check(
        "workflow costs: the shard job reads the call's history with the run's own token and ref",
        ok=fetch.get('env', {}).get('GH_TOKEN') == '${{ github.token }}'
        and fetch.get('env', {}).get('REF') == '${{ github.ref_name }}'
        and fetch.get('env', {}).get('KEY') == '${{ needs.setup.outputs.key }}'
        and fetch.get('continue-on-error') is True
        and fetch.get('timeout-minutes') == 4
        and jobs['shard'].get('permissions') == {'actions': 'read', 'contents': 'read'}
        and 'CI_SCHEDULE' not in json.dumps(jobs['shard']),
        detail=str(fetch),
    )
    work = tmp / 'fetch'
    stub_tools(work / 'scripts', {})
    (work / 'scripts' / 'mutation-history.sh').write_text('printf \'%s \' "$@" >>calls\n')
    proc = subprocess.run(
        ['bash', '-c', fetch.get('run', 'false')],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, 'GITHUB_WORKSPACE': str(work), 'KEY': 'b-c~tools', 'REF': 'main'},
    )
    calls = (work / 'calls').read_text() if (work / 'calls').exists() else ''
    check(
        "workflow costs: one history lookup, by the call's gremlinscosts key",
        ok=proc.returncode == 0 and calls == 'gremlinscosts-b-c~tools main history costs.json ',
        detail=f'{calls!r} {proc.stderr[-200:]}',
    )
    build = step('shard', 'Build the run matrix')
    check(
        "workflow costs: the matrix plans the call's repo from its history, with no target a caller sets",
        ok='--history history/costs.json' in build.get('run', '')
        and '--out-plan run-plans/plan.json' in build.get('run', '')
        and '--plan sizing/plan.json' in build.get('run', '')
        and 'TARGET_MINUTES' not in json.dumps(build)
        and 'cp history/costs.json run-plans/history.json' in build.get('run', ''),
        detail=build.get('run', '')[-400:],
    )
    plans = 'gremlinsplans-${{ needs.setup.outputs.key }}'
    plans_up = [u['with'] for u in uploads('shard')]
    check(
        'workflow costs: the shard job uploads the run plan the run and record jobs download',
        ok=plans_up
        == [{'name': plans, 'path': 'run-plans', 'if-no-files-found': 'error', 'retention-days': 7}]
        and step('run', 'Download the run plan').get('with') == {'name': plans, 'path': 'plan'}
        and step('record', 'Download the run plan and the history it priced from').get('with')
        == {'name': plans, 'path': 'run-plans'},
        detail=str(plans_up),
    )
    check(
        "workflow costs: the shard job downloads the call's own sizing by name",
        ok=step('shard', 'Download the shard plan').get('with')
        == {'name': 'shard-plan-${{ needs.setup.outputs.key }}', 'path': 'sizing'},
    )
    run_up = uploads('run')[0]['with']['path'].split()
    check(
        "workflow costs: each shard's artifact carries its cost record",
        ok='/tmp/gremlins-costs.json' in run_up,
        detail=str(run_up),
    )
    names = [s.get('name') for s in jobs['record']['steps']]
    record = step('record', "Record this repo's measured costs")
    check(
        'workflow costs: the record job folds the history from the plan and history the shard job used',
        ok=flat(record.get('run', ''))
        == 'python3 scripts/gremlins-shard.py history --repo "$REPO" --artifacts-dir artifacts '
        '--previous run-plans/history.json --plan run-plans/plan.json '
        '--expected-modules="$EXPECTED" --refused "$REFUSED" '
        '--sha "$PREPARED_SHA" --grid "$GRID" --out costs/costs.json'
        and names.index('Download the run plan and the history it priced from')
        < names.index("Record this repo's measured costs")
        and 'CI_SCHEDULE' not in json.dumps(jobs['record'])
        # The plan job's commit, module set and refusals, and the shard job's
        # grid: a week the record refuses keeps last week's prices.
        and jobs['record'].get('needs') == ['setup', 'plan', 'shard', 'run']
        and record.get('env', {}).get('PREPARED_SHA') == '${{ needs.plan.outputs.sha }}'
        and record.get('env', {}).get('GRID') == '${{ needs.shard.outputs.matrix }}',
        detail=f'{names} {record}',
    )
    run_step = step('run', 'Run gremlins (attempt ${{ matrix.attempt }})').get('run', '')
    check(
        'workflow costs: every module of a run stops by one deadline 20 min inside the cap, before the record',
        ok='RUN_DEADLINE=$(' not in run_step
        and run_step.index('"$RUN_DEADLINE"')
        < run_step.index('gremlins-container.sh')
        < run_step.index('gremlins-merge.py')
        < run_step.index('gremlins-shard.py costs')
        and 'if [ "$rc" -eq 124 ]; then' in run_step,
        detail=run_step[:300],
    )
    check(
        'workflow costs: the record and the merge both read the results directory the container '
        'gave each module, never the checkout it measured',
        ok='"--module=${m}=results/${slots[i]}/manifest.json"' in run_step
        and '"--ledger=${m}=supervisor/${slots[i]}.ledger"' in run_step
        and '"--module=${runs[i]}=results/${slots[i]}/gremlins-out.json.times"' in run_step
        and '[ -e ' not in run_step
        and 'target/' not in run_step.split('record_states()')[-1],
        detail=run_step[-600:],
    )
    capped = step('record', 'Name a capped shard plan')
    check(
        'workflow costs: the record job names a capped plan from the run plan it downloaded',
        ok=capped.get('run', '').strip()
        == 'python3 scripts/gremlins-shard.py capped --repo "$REPO" --plan run-plans/plan.json'
        and capped.get('env') == {'REPO': '${{ needs.setup.outputs.repo }}'}
        and names.index('Download the run plan and the history it priced from')
        < names.index('Name a capped shard plan'),
        detail=str(capped),
    )
    check(
        "workflow costs: the history is kept 90 days under the call's own key",
        ok=[u['with'] for u in uploads('record')]
        == [
            {
                'name': 'gremlinscosts-${{ needs.setup.outputs.key }}',
                'path': 'costs/costs.json',
                'if-no-files-found': 'error',
                'retention-days': 90,
            }
        ],
    )
    check(
        'workflow costs: the plan job no longer packs, so it takes no target',
        ok='TARGET_MINUTES' not in json.dumps(jobs['plan']),
    )


def test_workflow_stamps_each_deadline_at_job_entry(tmp: Path) -> None:
    """The run deadline is stamped before the checkout step, so setup spends the reserve and not
    the measurement: a deadline computed mid-job starts a fresh budget after checkout, setup,
    the package install and the clone have already spent part of the job's cap."""
    jobs = workflow_jobs()
    text = REPO_WORKFLOW.read_text()
    for job, var, cap in (
        ('plan', 'PLAN_DEADLINE', 'PLAN_TIMEOUT_MINUTES'),
        ('run', 'RUN_DEADLINE', 'JOB_TIMEOUT_MINUTES'),
    ):
        names = [st.get('name', '') for st in jobs[job]['steps']]
        stamp = next(
            (i for i, st in enumerate(jobs[job]['steps']) if f'{var}=' in st.get('run', '')), -1
        )
        checkout = next((i for i, n in enumerate(names) if n.startswith('Checkout ci')), -1)
        before = int(time.time())
        got = stamped_deadline(job, '90').get(var, '')
        check(
            f'the {job} deadline is stamped before the checkout step, so setup spends the reserve '
            'and not the measurement',
            ok=stamp == 0
            and checkout > 0
            and '$GITHUB_ENV' in jobs[job]['steps'][0].get('run', '')
            and cap in jobs[job]['steps'][0].get('env', {})
            and got.isdigit()
            and before + 70 * 60 <= int(got) <= int(time.time()) + 70 * 60,
            detail=f'stamp={stamp} checkout={checkout} {var}={got!r} {names[:3]}',
        )
    computed = re.findall(r'date \+%s\) \+ \(.*_TIMEOUT_MINUTES', text)
    check(
        'deadline: the workflow computes each deadline once, in its stamp step, and no step '
        'recomputes one mid-job',
        ok=len(computed) == 2
        and all(
            len(re.findall(r'date \+%s\) \+ \(.*_TIMEOUT_MINUTES', st.get('run', '')))
            == (1 if i == 0 and job in ('plan', 'run') else 0)
            for job in jobs
            for i, st in enumerate(jobs[job].get('steps', []))
        ),
        detail=str(computed),
    )


def test_workflow_records_each_assigned_modules_state(tmp: Path) -> None:
    """Which module reached which phase, for a shard that stopped before its last module.

    A module the loop never reached is not a module that passed, and a module killed at
    the deadline cannot say so itself: without this record the artifact of a stopped
    shard says nothing about how far the attempt got.
    """
    import workflow_replay as wr

    jobs = workflow_jobs()
    step = next(
        (s for s in jobs['run']['steps'] if s.get('name', '').startswith('Run gremlins')), {}
    )
    check('workflow states: the run step carries the module loop', ok='run' in step)
    if 'run' not in step:
        return
    template = wr.Scope(
        {
            'matrix': {'repo': 'x', 'attempt': 1},
            'needs': {'setup': {'outputs': {'key': 'x'}}},
            'inputs': {'repository': 'x', 'module': ''},
        },
        {},
        [],
    ).render(step['run'])

    def run_modules(
        where: Path, minutes: str, modules: str = '. b c', path: str = os.environ['PATH']
    ) -> tuple[subprocess.CompletedProcess, dict]:
        """The run step over MODULES, where . finishes and b stops at 124."""
        stub_tools(where / 'scripts', {})
        (where / 'scripts' / 'gremlins-shard.py').write_text(shard_stub())
        (where / 'scripts' / 'gremlins-merge.py').write_text(
            'import sys\nopen("merge.args", "w").write(" ".join(sys.argv[1:]))\n'
        )
        # b leaves the phase marker gremlins-run.sh writes beside its OUT, which the
        # container mounts from the module's own results directory.
        (where / 'scripts' / 'gremlins-container.sh').write_text(
            'printf \'%s|%s\\n\' "$1" "${3-}" >>container.log\nmkdir -p "results/$2"\ncase "$1" in\n'
            '  .) printf \'#workers\\t2\\n\' >"results/$2/gremlins-out.json.times"; exit 0 ;;\n'
            '  b) printf \'coverage\\n\' >"results/$2/gremlins-out.phase"; exit 124 ;;\n'
            'esac\nexit 1\n'
        )
        body = (
            template.replace('/tmp/gremlins-out.json', str(where / 'out.json'))
            .replace('/tmp/gremlins-modules.json', str(where / 'modules.json'))
            .replace('/tmp/gremlins-costs.json', str(where / 'costs.json'))
        )
        proc = subprocess.run(
            ['bash', '-c', body],
            cwd=where,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(where),
                'REPO': 'x',
                'PATH': path,
                'ATTEMPT': '1',
                'MODULES': modules,
                'JOB_TIMEOUT_MINUTES': minutes,
                **stamped_deadline('run', minutes),
                'SHARDS': '',
                'SHARD': '',
                'RUN_PLAN': '',
            },
        )
        states = where / 'modules.json'
        return proc, json.loads(states.read_text()) if states.exists() else {}

    stopped = tmp / 'stopped'
    proc, states = run_modules(stopped, '350')
    launched = (
        (stopped / 'container.log').read_text().split()
        if (stopped / 'container.log').exists()
        else []
    )
    check(
        'workflow states: a shard stopped in its second module records what each assigned '
        'module reached, the phase the stopped one was in, and leaves the third unstarted',
        ok=states
        == {
            'modules': [
                {'module': '.', 'state': 'completed'},
                {'module': 'b', 'state': 'stopped', 'phase': 'coverage', 'exit': 124},
                {'module': 'c', 'state': 'unstarted'},
            ]
        }
        and launched == ['.|run', 'b|run'],
        detail=f'{states} {launched} {proc.stdout[-300:]}',
    )
    asked = (
        (stopped / 'shard.args').read_text().splitlines()
        if (stopped / 'shard.args').exists()
        else []
    )
    out = stopped / 'out.json'
    # Costs are collected after the merge, and a shard stopped at the deadline
    # never reaches it: the week it belongs to is no measurement, so none of its
    # mutants is priced into next week's plan (gremlins-shard.py history).
    check(
        'workflow states: the stopped shard exits 124 with nothing priced and no partial score',
        ok=proc.returncode == 124
        and asked == ['phase --path results/1/gremlins-out.phase']
        and 'stopped at the run deadline' in proc.stdout
        and out.exists()
        and json.loads(out.read_text()) == {'gremlins_error': True}
        and not (stopped / 'merge.args').exists(),
        detail=f'rc={proc.returncode} {asked} {proc.stdout[-300:]}',
    )
    jq = shutil.which('jq') or 'jq'
    # jq refuses the row set that records a completed module, as it would a row it cannot parse.
    refusing = stub_tools(
        tmp / 'refusing-jq',
        {
            'jq': f'in=$(cat)\ncase "$in" in *completed*) exit 5 ;; esac\nprintf "%s" "$in" | {jq} "$@"'
        },
    )
    lost = tmp / 'lost'
    proc, states = run_modules(
        lost, '350', modules='.', path=refusing.replace(':/usr/bin:/bin', f':{os.environ["PATH"]}')
    )
    asked = (lost / 'shard.args').read_text() if (lost / 'shard.args').exists() else ''
    after = [
        st
        for st in jobs['run']['steps']
        if st.get('name', '').startswith(('Record which', 'Upload full'))
    ]
    check(
        'workflow states: a refused state record fails the step after the costs and the upload',
        ok=proc.returncode == 1
        and 'the module state record was refused' in proc.stdout
        and 'the module state record for x (attempt 1) was lost' in proc.stdout
        and 'costs --module=.=results/0/gremlins-out.json.times' in asked
        and (lost / 'merge.args').exists()
        and states == {'modules': [{'module': '.', 'state': 'started'}]}
        and len(after) == 2
        and all(st.get('if') == 'always()' for st in after),
        detail=f'rc={proc.returncode} {states} {asked!r} {proc.stdout[-400:]}',
    )
    spent = tmp / 'spent'
    proc, states = run_modules(spent, '20')
    check(
        'workflow states: with the deadline already spent no module is launched, and the record '
        'says so',
        ok=proc.returncode == 124
        and not (spent / 'container.log').exists()
        and states
        == {
            'modules': [
                {'module': '.', 'state': 'unstarted'},
                {'module': 'b', 'state': 'unstarted'},
                {'module': 'c', 'state': 'unstarted'},
            ]
        }
        and '::error::the run deadline passed before x module . started' in proc.stdout,
        detail=f'rc={proc.returncode} {states} {proc.stdout[-400:]}',
    )
    upload = next(
        (
            s
            for s in jobs['run']['steps']
            if s.get('uses', '').startswith('actions/upload-artifact')
        ),
        {},
    )
    check(
        'workflow states: the attempt uploads the record beside its result',
        ok='/tmp/gremlins-modules.json' in upload.get('with', {}).get('path', '').split(),
        detail=str(upload.get('with', {}).get('path')),
    )
    check(
        'workflow states: the host reads the phase where the runner writes it, beside OUT inside '
        "the results directory the container gives that module's run",
        ok='[ -z "${OUT:-}" ] || printf \'%s\\n\' "$1" >"${OUT%.json}.phase"'
        in shell_function('mark_phase')
        and 'mark_phase coverage' in RUNNER.read_text()
        and 'mark_phase mutating' in RUNNER.read_text()
        and 'results/${slots[i]}/gremlins-out.phase' in step['run']
        and 'role_env=(-v "${results}":/out -e OUT=/out/gremlins-out.json)'
        in CONTAINER.read_text(),
    )


def test_workflow_keeps_the_host_in_charge_of_its_own_paths(tmp: Path) -> None:
    """Every path and every byte the host reads back from a measured container is the host's own.

    A module's results directory, the phase marker in it and the reports its
    manifest names are all read on the host side of the measurement boundary. A
    directory named after the module collides with a nested module named after
    its leaf, a marker the measured suite wrote can be a link to a host file or
    carry a tab into the state record's tab-separated rows, and a manifest can
    name a module or a report that is not its own.
    """
    import workflow_replay as wr

    host_only = 'HOST-ONLY-SENTINEL-4d7b'

    (tmp / 'container' / 'docker-runs.log').unlink(missing_ok=True)
    first, first_args = run_container(tmp, {}, slot='0', module='.out')
    first_out = next((a[: -len(':/out')] for a in first_args if a.endswith(':/out')), '')
    kept = Path(first_out or tmp / 'container') / 'kept.json'
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text('{}')
    second, second_args = run_container(tmp, {}, slot='1', module='.')
    second_out = next((a[: -len(':/out')] for a in second_args if a.endswith(':/out')), '')
    results = tmp / 'container' / 'results'
    check(
        'host paths: the root module and a module named after the old results leaf get disjoint '
        'host directories, so neither run empties what the other wrote',
        ok=first.returncode == 0
        and second.returncode == 0
        and (first_out, second_out) == (str(results / '0'), str(results / '1'))
        and kept.exists(),
        detail=f'{first.returncode} {second.returncode} {first_out} {second_out} {kept.exists()}',
    )
    bad, bad_args = run_container(tmp, {}, slot='../..')
    check(
        'host paths: a result slot that is not a run index is refused before any container runs',
        ok=bad.returncode != 0 and 'is not a run index' in bad.stdout and not bad_args,
        detail=f'rc={bad.returncode} {bad_args} {bad.stdout[-300:]}',
    )
    sizing_role = {'PLAN_DEADLINE': str(int(time.time()) + 600)}
    planned, planned_args = run_container(tmp, sizing_role, slot='0', role='plan')
    plan_mount = next((a[: -len(':/plan')] for a in planned_args if a.endswith(':/plan')), '')
    check(
        'host paths: the sizing role names its plan directory from the same validated slot, so the '
        'directory it empties has no second source',
        ok=planned.returncode == 0
        and plan_mount == str(tmp / 'container' / 'plan' / 'modules' / '0')
        and 'PLAN_DIR=/plan' in planned_args,
        detail=f'rc={planned.returncode} {plan_mount} {planned_args}',
    )
    bad_plan, bad_plan_args = run_container(tmp, sizing_role, slot='../..', role='plan')
    check(
        'host paths: a sizing slot that is not a run index is refused before anything is emptied',
        ok=bad_plan.returncode != 0
        and 'is not a run index' in bad_plan.stdout
        and not bad_plan_args
        and (tmp / 'container' / 'plan' / 'modules' / '0').exists(),
        detail=f'rc={bad_plan.returncode} {bad_plan_args} {bad_plan.stdout[-300:]}',
    )
    deadlineless, deadlineless_args = run_container(tmp, {}, slot='0', role='plan')
    check(
        'host paths: the plan role with no deadline is refused rather than falling through to a '
        'full mutation run',
        ok=deadlineless.returncode != 0
        and 'the plan role has no PLAN_DEADLINE' in deadlineless.stdout
        and not deadlineless_args,
        detail=f'rc={deadlineless.returncode} {deadlineless_args} {deadlineless.stdout[-300:]}',
    )
    for label, role in (
        ('named by neither caller word', 'sizing'),
        ('left empty', ''),
    ):
        unrolled, unrolled_args = run_container(tmp, sizing_role, slot='0', role=role)
        check(
            f'host paths: a role {label} names no container role, so nothing is emptied',
            ok=unrolled.returncode != 0
            and 'is neither plan nor run' in unrolled.stdout
            and not unrolled_args,
            detail=f'rc={unrolled.returncode} {unrolled_args} {unrolled.stdout[-300:]}',
        )

    jobs = workflow_jobs()
    step = next(
        (s for s in jobs['run']['steps'] if s.get('name', '').startswith('Run gremlins')), {}
    )
    check('host paths: the run step carries the module loop', ok='run' in step)
    if 'run' not in step:
        return
    template = wr.Scope(
        {
            'matrix': {'repo': 'x', 'attempt': 1},
            'needs': {'setup': {'outputs': {'key': 'x'}}},
            'inputs': {'repository': 'x', 'module': ''},
        },
        {},
        [],
    ).render(step['run'])

    def replay(name: str, plant: str, stop: bool = True) -> tuple[subprocess.CompletedProcess, str]:
        """The run step over modules `.out .`, each planting PLANT, `.out` stopping when STOP.

        The stub stands in for the container, which writes to the mount it was
        given and knows no host path: it plants its marker under every host name
        the loop could read it by, so what the replay measures is the reader.
        """
        where = tmp / name
        stub_tools(where / 'scripts', {})
        (where / 'sentinel.txt').write_text(f'{host_only}\n')
        (where / 'scripts' / 'gremlins-shard.py').write_text(shard_stub())
        (where / 'scripts' / 'gremlins-merge.py').write_text(
            'import sys\nopen("merge.args", "w").write(" ".join(sys.argv[1:]))\n'
        )
        (where / 'scripts' / 'gremlins-container.sh').write_text(
            'printf \'%s|%s\\n\' "$1" "${2-}" >>container.log\n'
            'for d in "results/$1/.out" "results/${2-slot}"; do\n'
            '  mkdir -p "$d"\n'
            f'  {plant}\n'
            'done\n'
            f'exit {1 if stop else 0}\n'
        )
        proc = subprocess.run(
            ['bash', '-c', template.replace('/tmp/gremlins-', f'{where}/g-')],
            cwd=where,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(where),
                'REPO': 'x',
                'ATTEMPT': '1',
                'MODULES': '.out .',
                'JOB_TIMEOUT_MINUTES': '350',
                **stamped_deadline('run', '350'),
                'SHARDS': '',
                'SHARD': '',
                'RUN_PLAN': '',
            },
        )
        states = where / 'g-modules.json'
        return proc, states.read_text() if states.exists() else ''

    def states_doc(text: str) -> dict:
        try:
            return json.loads(text)
        except ValueError:
            return {}

    linked, text = replay('linked', 'ln -s "${PWD}/sentinel.txt" "$d/gremlins-out.phase"')
    check(
        'host paths: a phase marker replaced by a link to a host file puts none of that file in '
        "the shard's record, says the read was refused, and leaves the module's own exit code on it",
        ok=host_only not in text
        and host_only not in linked.stdout
        and 'is no readable phase marker' in linked.stderr
        and host_only not in linked.stderr
        and states_doc(text)
        == {
            'modules': [
                {'module': '.out', 'state': 'stopped', 'exit': 1},
                {'module': '.', 'state': 'stopped', 'exit': 1},
            ]
        }
        and linked.returncode == 1,
        detail=f'rc={linked.returncode} {text!r:.300} {linked.stdout[-300:]}',
    )
    tabbed, text = replay('tabbed', 'printf \'coverage\\tinjected\\n\' >"$d/gremlins-out.phase"')
    check(
        'host paths: a phase value carrying a tab records no phase and still leaves the record a '
        'document naming every assigned module, each with the state it reached',
        ok=states_doc(text)
        == {
            'modules': [
                {'module': '.out', 'state': 'stopped', 'exit': 1},
                {'module': '.', 'state': 'stopped', 'exit': 1},
            ]
        }
        and tabbed.returncode == 1,
        detail=f'rc={tabbed.returncode} {text!r:.300} {tabbed.stdout[-300:]}',
    )
    allowed, text = replay('allowed', 'printf \'mutating\\n\' >"$d/gremlins-out.phase"')
    check(
        'host paths: a phase the runner does write is still carried into the record',
        ok=states_doc(text).get('modules', [{}])[0]
        == {'module': '.out', 'state': 'stopped', 'phase': 'mutating', 'exit': 1}
        and allowed.returncode == 1,
        detail=f'rc={allowed.returncode} {text!r:.300}',
    )
    piped, _ = replay('piped', 'mkfifo "$d/gremlins-out.json.times"', stop=False)
    asked = tmp / 'piped' / 'shard.args'
    costed = next(
        (ln for ln in (asked.read_text().splitlines() if asked.exists() else []) if 'costs' in ln),
        '',
    )
    check(
        'host paths: a cost record left as a pipe still reaches the reader, so the module is '
        'annotated rather than dropped from the record by the step that collects it',
        ok=piped.returncode == 0
        and '--module=.out=results/0/gremlins-out.json.times' in costed
        and '--module=.=results/1/gremlins-out.json.times' in costed,
        detail=f'rc={piped.returncode} {costed!r:.300} {piped.stdout[-200:]}',
    )

    host_report = result('example.com/m', [(f'{host_only}.go', [('KILLED', 'ARITHMETIC_BASE')])])
    for label, dir_, module, report, link, reason in (
        (
            'a manifest naming a module the run never gave it is refused',
            'elsewhere',
            '../..',
            'gremlins-out-pass-1.json',
            False,
            'not the module this run gave it',
        ),
        (
            'a report named outside the results directory is refused unopened',
            'outside',
            '.',
            '../sentinel.json',
            False,
            'not its own gremlins-out-pass-1.json',
        ),
        (
            'a report replaced by a link to a host file is refused',
            'relinked',
            '.',
            'gremlins-out-pass-1.json',
            True,
            'not a regular file this run wrote',
        ),
    ):
        where = tmp / 'boundary' / dir_
        (where / 'results' / '0').mkdir(parents=True)
        (where / 'results' / '0' / 'gremlins-out.json.times').write_text(
            '#passes\t1\n#start\t17.1\n#end\t18.1\n'
        )
        (where / 'sentinel.json').write_text(json.dumps(host_report))
        # The host's own record of what the run undertook, outside the directory
        # the container writes, so each refusal below is the planted name's. The
        # row seals the bytes of the host file the planted name points at, so a
        # refusal cannot come from the digest instead.
        host_ledger(
            where / 'results' / '0',
            where / 'supervisor.ledger',
            [host_report],
            reports={1: where / 'sentinel.json'},
        )
        (where / 'results' / '0' / 'manifest.json').write_text(
            json.dumps(
                {
                    'module': module,
                    'mode': 'per-package',
                    'timeout_policy': 'min60-coef3',
                    'passes': [{'id': 'pass 1', 'report': report, 'outcome': 'report'}],
                }
            )
        )
        if link:
            (where / 'results' / '0' / 'gremlins-out-pass-1.json').symlink_to(
                where / 'sentinel.json'
            )
        out = where / 'merged.json'
        proc = subprocess.run(
            [
                sys.executable,
                str(MERGE),
                '--out',
                str(out),
                '--module',
                f'.={where / "results" / "0" / "manifest.json"}',
                '--ledger',
                f'.={where / "supervisor.ledger"}',
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            f'host paths: {label}',
            ok=proc.returncode != 0
            and reason in proc.stderr
            and not out.exists()
            and host_only not in proc.stdout
            and host_only not in proc.stderr,
            detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
        )

    # Every fixed basename the host reads back from a directory the measured
    # container writes: a link reaches a host file, and a FIFO blocks any reader
    # that opens it without O_NONBLOCK (mutation_cost.read_regular).
    sentinel_src = tmp / 'reads' / 'sentinel.src'
    sentinel_src.parent.mkdir(parents=True, exist_ok=True)
    # Readable as every format the host reads across the boundary at once: a plan
    # env whose worker count a diagnostic would quote, and a cost record whose
    # pass prices a file of its own. The two shapes ignore each other's lines.
    sentinel_src.write_text(
        f'mode=per-package\nworkers={host_only}\nsetup_secs=10\nsized=1\n'
        f'#workers\t2\n#launch\t1\n#start\t2\n'
        f'0.5\t{mutant_line("KILLED", "ARITHMETIC_BASE", f"{host_only}.go", "1:1")}\n#end\t3\n'
    )
    plants = ('a link to a host file', 'a pipe with no writer')
    plan_env = {'mode': 'per-package', 'workers': '2', 'setup_secs': '10', 'suite_secs': '5'}
    integration_env = {
        'mode': 'integration',
        'workers': '2',
        'setup_secs': '10',
        'suite_secs': '5',
        'mutants': '2',
    }
    report_name = 'gremlins-out-pass-1.json'

    def plant(path: Path, how: str) -> None:
        """Leave at PATH what a measured suite can leave under a name the host reads."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.unlink(missing_ok=True)
        if how == plants[0]:
            path.symlink_to(sentinel_src)
        else:
            os.mkfifo(path)

    def ran(argv: list[str], out: Path) -> tuple[int | None, str, str, str]:
        """ARGV's status, its two streams and OUT's text; status None when its read never returned."""
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=20)
        except subprocess.TimeoutExpired:
            return None, '', '', ''
        return proc.returncode, proc.stdout, proc.stderr, out.read_text() if out.exists() else ''

    def boundary_held(label: str, got: tuple[int | None, str, str, str], recorded: str) -> None:
        """One planted name: the reader returned, quoted no host byte, recorded nothing from it."""
        status, stdout, stderr, text = got
        check(
            f'host paths: {label}',
            ok=status is not None
            and not recorded
            and all(host_only not in s for s in (stdout, stderr, text)),
            detail=f'rc={status} recorded={recorded!r:.200} {stderr[-300:]}',
        )

    def sizing_entry(text: str) -> dict | None:
        """A sizing document's entry for module `.`, or None when it holds none."""
        return (json.loads(text) if text else {}).get('modules', {}).get('.')

    def priced(text: str) -> str:
        """What a sizing document prices for module `.`, as a flat string."""
        entry = sizing_entry(text) or {}
        return ' '.join(sorted(entry.get('files', {}) | entry.get('packages', {})))

    def plan_case(root: Path, mode: str = 'per-package') -> tuple[Path, Path, list[str]]:
        """A finished plan directory in MODE, the sizing it writes and the command that sizes it."""
        d = root / 'plan' / 'modules' / '0'
        env = dict(plan_env if mode == 'per-package' else integration_env)
        write_plan_dir(d, 'example.com/m', env, {'.': (2, 0, 900)})
        out = root / 'plan.json'
        return (
            d,
            out,
            [
                sys.executable,
                str(SHARD),
                'plan',
                '--repo',
                'x',
                '--sha',
                FIXTURE_SHA,
                '--module',
                f'.={d}',
                '--sizing-exit=.=0',
                '--out',
                str(out),
            ],
        )

    def result_case(root: Path) -> Path:
        """A finished module's results directory, as gremlins-container.sh hands one back."""
        d = root / 'results' / '0'
        d.mkdir(parents=True)
        (d / 'gremlins-out.json.times').write_text(
            '#passes\t1\n#start\t2\n'
            f'0.5\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "1:1")}\n#end\t3\n'
        )
        (d / 'manifest.json').write_text(
            json.dumps(
                {
                    'module': '.',
                    'mode': 'per-package',
                    'timeout_policy': 'min60-coef3',
                    'passes': [{'id': 'pass 1', 'report': report_name, 'outcome': 'report'}],
                }
            )
        )
        doc = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
        (d / report_name).write_text(json.dumps(doc))
        # The host's own ledger of that run, outside the directory the container
        # wrote, which is what gremlins-merge.py holds the manifest to.
        host_ledger(d, root / 'supervisor.ledger', [doc])
        return d

    _, out, argv = plan_case(tmp / 'reads' / 'plan-control')
    status, _, stderr, text = ran(argv, out)
    check(
        'host paths: the plan fixture the planted names are taken from does size its module',
        ok=status == 0
        and priced(text) == '. x.go'
        and (sizing_entry(text) or {}).get('mode') == 'per-package',
        detail=f'rc={status} {priced(text)!r:.200} {stderr[-300:]}',
    )
    for how in plants:
        for basename in ('plan.env', 'mutant-ms.tsv', 'dry-run.json'):
            d, out, argv = plan_case(tmp / 'reads' / f'plan-{how.split()[1]}-{basename}')
            plant(d / basename, how)
            got = ran(argv, out)
            boundary_held(
                f'{basename} left as {how} prices no mutant of its module', got, priced(got[3])
            )
            # Sizing nothing is two end states: the module is unsized, so it
            # runs whole in a shard of its own, or it is sized with no file and
            # no package, which packs it as setup with no work to do.
            entry = sizing_entry(got[3])
            check(
                f'host paths: {basename} left as {how} leaves its module unsized rather than '
                'sized at zero',
                ok=got[0] == 1 and entry is not None and entry['mode'] is None,
                detail=f'rc={got[0]} {entry!r:.200}',
            )

    def keyed(text: str) -> str:
        """The files an integration sizing pairs mutants by, as a flat string."""
        return ' '.join(sorted((sizing_entry(text) or {}).get('keys', {})))

    _, out, argv = plan_case(tmp / 'reads' / 'plan-integration-control', mode='integration')
    status, _, stderr, text = ran(argv, out)
    check(
        'host paths: the integration plan fixture the planted names are taken from does size its '
        "module and pair its mutants by the dry run's keys",
        ok=status == 0
        and (sizing_entry(text) or {}).get('mode') == 'integration'
        and keyed(text) == 'x.go',
        detail=f'rc={status} {sizing_entry(text)!r:.300} {stderr[-300:]}',
    )
    for how in plants:
        root = tmp / 'reads' / f'plan-integration-{how.split()[1]}'
        d, out, argv = plan_case(root, mode='integration')
        plant(d / 'dry-run.json', how)
        got = ran(argv, out)
        boundary_held(
            f'dry-run.json left as {how} in integration mode pairs no mutant of its module',
            got,
            keyed(got[3]),
        )
        entry = sizing_entry(got[3])
        check(
            f'host paths: dry-run.json left as {how} in integration mode leaves its module '
            "unsized rather than priced from plan.env's mutant count alone",
            ok=got[0] == 1 and entry is not None and entry['mode'] is None,
            detail=f'rc={got[0]} {entry!r:.200}',
        )

    d = result_case(tmp / 'reads' / 'cost-control')
    cost_out = tmp / 'reads' / 'cost-control' / 'costs.json'
    priced = [
        sys.executable,
        str(SHARD),
        'costs',
        *cost_argv([('.', d / 'gremlins-out.json.times')], launch='1'),
        '--out',
        str(cost_out),
    ]
    status, _, stderr, text = ran(priced, cost_out)
    check(
        'host paths: the cost record the planted names are taken from is priced',
        ok=status == 0 and list((json.loads(text or '{}')).get('modules', {})) == ['.'],
        detail=f'rc={status} {text!r:.200} {stderr[-300:]}',
    )
    for how in plants:
        for basename in ('gremlins-out.phase', 'gremlins-out.json.times'):
            root = tmp / 'reads' / f'cost-{how.split()[1]}-{basename}'
            d = result_case(root)
            plant(d / basename, how)
            if basename.endswith('.phase'):
                got = ran(
                    [sys.executable, str(SHARD), 'phase', '--path', str(d / basename)], root / 'nil'
                )
                recorded = got[1].strip()
                check(
                    f'host paths: a phase marker left as {how} is annotated as a read that was '
                    'refused, so it cannot pass for a module that wrote no marker',
                    ok='::warning::' in got[2]
                    and 'is no readable phase marker' in got[2]
                    and host_only not in got[2],
                    detail=f'{got[2][-300:]!r}',
                )
            else:
                out = root / 'costs.json'
                got = ran(
                    [
                        sys.executable,
                        str(SHARD),
                        'costs',
                        '--module',
                        f'.={d / basename}',
                        '--out',
                        str(out),
                    ],
                    out,
                )
                recorded = ' '.join(sorted(json.loads(got[3] or '{}').get('modules', {})))
            boundary_held(f'{basename} left as {how} records nothing of its own', got, recorded)

    absent = tmp / 'reads' / 'cost-no-phase'
    d = result_case(absent)
    got = ran(
        [sys.executable, str(SHARD), 'phase', '--path', str(d / 'gremlins-out.phase')],
        absent / 'nil',
    )
    check(
        'host paths: a module that wrote no phase marker at all records no phase and no '
        'diagnostic, so absence and a refused read leave different logs',
        ok=got[0] == 0 and got[1].strip() == '' and '::warning::' not in got[2],
        detail=f'rc={got[0]} {got[1]!r:.100} {got[2][-200:]!r}',
    )

    d = result_case(tmp / 'reads' / 'merge-control')
    merge_out = tmp / 'reads' / 'merge-control' / 'merged.json'
    merge_argv = [
        sys.executable,
        str(MERGE),
        '--out',
        str(merge_out),
        '--module',
        f'.={d / "manifest.json"}',
        '--ledger',
        f'.={d.parents[1] / "supervisor.ledger"}',
    ]
    status, _, stderr, text = ran(merge_argv, merge_out)
    check(
        'host paths: the manifest and report the planted names are taken from do merge',
        ok=status == 0 and merge_out.exists(),
        detail=f'rc={status} {stderr[-300:]}',
    )
    for how in plants:
        for basename in ('manifest.json', report_name):
            root = tmp / 'reads' / f'merge-{how.split()[1]}-{basename}'
            d = result_case(root)
            plant(d / basename, how)
            out = root / 'merged.json'
            got = ran(
                [
                    sys.executable,
                    str(MERGE),
                    '--out',
                    str(out),
                    '--module',
                    f'.={d / "manifest.json"}',
                    '--ledger',
                    f'.={root / "supervisor.ledger"}',
                ],
                out,
            )
            boundary_held(
                f'{basename} left as {how} is refused and merges nothing',
                got,
                '' if got[0] not in (0, None) and not out.exists() else f'merged rc={got[0]}',
            )

    runner = RUNNER.read_text()
    written = set(re.findall(r"^\s*mark_phase '?([a-z][a-z -]*[a-z])'?$", runner, re.MULTILINE))
    shard = load_script('gremlins_shard', SHARD)
    check(
        'host paths: the phase reader allows exactly the phases the runner writes',
        ok=len(written) == 7 and written == set(shard.PHASES),
        detail=f'{sorted(written)} vs {sorted(shard.PHASES)}',
    )


def test_shard_matrix_fuzz_plans_each_bad_input(tmp: Path) -> None:
    """Every bad plan or history the target's code could leave still plans the repo, and says so."""
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    fuzz = load_script('mutation_fuzz', HERE / 'mutation_fuzz.py')
    repo = 'r1'
    files = {f'p{n}/x.go': {'runnable': 100, 'prior_secs': 3000.0} for n in range(6)}
    plan_doc = {
        'repo': repo,
        'sha': FIXTURE_SHA,
        'modules': {
            '.': {
                'mode': 'per-package',
                'workers': 1,
                'setup_secs': 60.0,
                'packages': {'p0': {'mutant_secs': 30.0}},
                'files': files,
            }
        },
    }
    hist_doc = {
        'repo': repo,
        'modules': {
            '.': {'files': {'p0/x.go': {'secs': 3000.0, 'mutants': 100}}, 'setup_secs': 60.0}
        },
    }
    n = [0]

    def plan(p_data: bytes | None, h_data: bytes | None) -> tuple[list | None, bytes | None, str]:
        n[0] += 1
        root = tmp / str(n[0])
        root.mkdir()
        if p_data is not None:
            (root / 'sizing.json').write_bytes(p_data)
        if h_data is not None:
            (root / 'history.json').write_bytes(h_data)
        err = io.StringIO()
        try:
            with contextlib.redirect_stderr(err):
                rows = shard.matrix(
                    repo,
                    root / 'sizing.json',
                    3,
                    FIXTURE_SHA,
                    history_path=root / 'history.json',
                    out_plan=root / 'plan.json',
                )
        except Exception as exc:
            return None, None, f'{err.getvalue()} raised {exc!r:.200}'
        out = root / 'plan.json'
        return rows, out.read_bytes() if out.exists() else None, err.getvalue()

    clean = [json.dumps(plan_doc).encode(), json.dumps(hist_doc).encode()]
    clean_rows, clean_out, _ = plan(*clean)
    check(
        'fuzz: the fault-free repo shards',
        ok=bool(clean_rows) and all(r.get('shards', 1) > 1 for r in clean_rows),
        detail=str(clean_rows)[:300],
    )
    for kind, valid, i in (('plan', plan_doc, 0), ('history', hist_doc, 1)):
        failed = []
        for label, data in fuzz.bad_inputs(valid, seed=4 + i):
            inputs = list(clean)
            inputs[i] = data
            rows, out, err = plan(*inputs)
            doc = json.loads(data) if fuzz.usable(data) else None
            accepted = (data is None and kind == 'history') or (
                kind == 'plan'
                and doc is not None
                and shard.valid_sizing(doc) == ''
                and doc.get('repo') == repo
            )
            runs = bool(rows) and all(r['repo'] == repo for r in rows) and len(rows) % 3 == 0
            reported = accepted or out == clean_out or f'::warning::{repo}:' in err
            if not (runs and reported):
                failed.append(f'{label} (runs={runs} reported={reported}) {err[-120:]}')
        check(
            f'fuzz: a bad {kind} file still plans every attempt of the repo and is reported',
            ok=not failed,
            detail='; '.join(failed)[:900],
        )


def test_shard_keeps_every_shard_under_the_safe_limit_beside_a_slow_setup(tmp: Path) -> None:
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    # Three shards' worth of work at the band's top beside an 80-min setup.
    files = int((3 * 0.99 * mutation_cost.TOP_SECS - 80 * 60 - 3600) / 300)
    doc = {
        'repo': 'r',
        'sha': FIXTURE_SHA,
        'modules': {
            'slow': {
                'mode': 'per-package',
                'workers': 1,
                'setup_secs': 80 * 60.0,
                'packages': {},
                'files': {
                    's/x.go': {'runnable': 10, 'prior_secs': 3600.0 / mutation_cost.PRIOR_ERROR}
                },
            },
            'fast': {
                'mode': 'per-package',
                'workers': 1,
                'setup_secs': 0.0,
                'packages': {},
                'files': {
                    f'p{n:03d}/x.go': {
                        'runnable': 10,
                        'prior_secs': 300.0 / mutation_cost.PRIOR_ERROR,
                    }
                    for n in range(files)
                },
            },
        },
    }
    with contextlib.redirect_stderr(io.StringIO()):
        plan, _ = shard.assign(doc, None)
    slowest = []
    for n in range(1, plan['shards'] + 1):
        setups = sum(
            doc['modules'][d]['setup_secs'] for d, e in plan['modules'].items() if n in e['shards']
        )
        work = sum(
            f['work_secs']
            for e in plan['modules'].values()
            for f in e['files'].values()
            if f['shard'] == n
        )
        slowest.append(mutation_cost.SLOWDOWN * (setups + work) / 60)
    check(
        'band: beside an 80-min setup, every shard of a 0-min-setup module ends by '
        f'{mutation_cost.SAFE_JOB_MINUTES} min on a {mutation_cost.SLOWDOWN}x runner',
        ok=shard.valid_plan(plan) == ''
        and all(m <= mutation_cost.SAFE_JOB_MINUTES for m in slowest),
        detail=f'{[round(m, 1) for m in slowest]} top={plan["top_minutes"]}',
    )


def unsized_doc(unsized: int, files: int = 6) -> dict:
    """A sizing: one per-package module of FILES files priced at 66.7 min on 1 worker, beside UNSIZED unsized modules."""
    modules = {
        '.': {
            'mode': 'per-package',
            'workers': 1,
            'setup_secs': 60.0,
            'packages': {},
            'files': {
                f'p{n}/x.go': {'runnable': 100, 'prior_secs': 4000.0 / mutation_cost.PRIOR_ERROR}
                for n in range(files)
            },
        }
    }
    modules |= {
        f'u{n:02d}': {
            'mode': None,
            'workers': None,
            'setup_secs': None,
            'packages': {},
            'files': {},
        }
        for n in range(unsized)
    }
    return {'repo': 'r', 'sha': FIXTURE_SHA, 'modules': modules}


def test_shard_prices_a_probe_under_its_tick_as_unknown(tmp: Path) -> None:
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    fast = {'workers': '4', 'mode': 'integration', 'suite_secs': '0', 'mutants': '3000'}
    fast['setup_secs'] = '60'
    sub_ms = {'internal/a': (40, 0, 0), 'internal/b': (40, 0, 900)}
    hist_int = {
        'modules': {
            '.': {
                'files': {'x.go': at({key: [0.9] for key in keys(3000)})},
                'timeout_policy': under('integration', int(fast['workers'])),
            }
        }
    }
    hist_pkg = {
        'modules': {
            '.': {
                'files': {'internal/a/x.go': at({key: [2.0] for key in keys(40)})},
                'timeout_policy': under('per-package', int(SMALL_ENV['workers'])),
            }
        }
    }
    dry = {'.': (3000, 5, None)}
    rows = (
        ('zero probe, no history', fast, dry, None, '.', 'unknown'),
        ('zero probe, real history', fast, dry, hist_int, '.', 'measured'),
        ('sub-floor probe, no history', SMALL_ENV, sub_ms, None, 'internal/a/x.go', 'unknown'),
        (
            'sub-floor probe, real history',
            SMALL_ENV,
            sub_ms,
            hist_pkg,
            'internal/a/x.go',
            'measured',
        ),
    )
    for n, (label, env, packages, history, unit, want) in enumerate(rows):
        d = tmp / f'tick-{n}'
        write_plan_dir(d, 'github.com/cplieger/tick', env, packages)
        try:
            entry = shard.size_module(d)
        except Exception as exc:
            check(f'tick: {label}: sizes', ok=False, detail=repr(exc))
            continue
        prior = entry['prior_secs'] if unit == '.' else entry['files'][unit]['prior_secs']
        check(
            f'tick: {label}: the probe prices no work, so the prior is unknown, never 0',
            ok=prior is None,
            detail=f'prior_secs={prior!r}',
        )
        entry['blobs'] = {'x.go': 'a' * 40, 'internal/a/x.go': 'a' * 40}
        if unit == '.':
            check(
                f'tick: {label}: an integration module keys its mutants from its dry run',
                ok=entry.get('keys') == {'x.go': keys(3000)},
                detail=str(entry.get('keys', {}).keys()),
            )
        doc = {'repo': 'tick', 'sha': FIXTURE_SHA, 'modules': {'.': entry}}
        with contextlib.redirect_stderr(io.StringIO()):
            plan, warnings = shard.assign(doc, history)
        e = plan['modules']['.']
        cost, work = (
            (e['cost'], e['work_secs'])
            if unit == '.'
            else (
                e['files'][unit]['cost'],
                e['files'][unit]['work_secs'],
            )
        )
        texts = [workflow_commands.render(w) for w in warnings]
        if want == 'measured':
            check(
                f'tick: {label}: measured history wins over the unknown probe',
                ok=cost == 'measured'
                and work is not None
                and work > 0
                and not [w for w in texts if 'gremlins build' not in w],
                detail=f'{cost} {work} {texts}',
            )
            continue
        alone = [
            k
            for k in range(1, plan['shards'] + 1)
            if (unit == '.' and k in e['shards'])
            or (unit != '.' and e['files'][unit]['shard'] == k)
        ]
        others = [f for f, v in e['files'].items() if unit not in ('.', f) and v['shard'] in alone]
        check(
            f'tick: {label}: unknown cost is planned as a full shard of its own and named',
            ok=cost == 'unknown'
            and work is None
            and len(alone) == 1
            and not others
            and shard.valid_plan(plan) == ''
            and any(
                'full shard of its own' in w and ('.' if unit == '.' else unit) in w for w in texts
            ),
            detail=f'{cost} {work} shards={plan["shards"]} alone={alone} others={others} {texts}',
        )
    src, proc = call_shell('integration_wanted', '0', '3000', '4', '350')
    check(
        'tick: a 0 s suite is unmeasured, so the run keeps per-package mode',
        ok=bool(src) and proc.returncode == 1 and proc.stdout == '',
        detail=f'rc={proc.returncode} out={proc.stdout!r}',
    )


def test_shard_leaves_a_module_with_no_dry_report_unsized(tmp: Path) -> None:
    """gremlins v0.8.0 writes no dry report for an empty mutant list, nor for a lost one.

    internal/report/report.go:84-87 newReport gates fileReport, a dry run included.
    So an absent or zero-byte dry-run.json prices nothing: the module is unsized
    and assign runs it whole and unmeasured in a shard of its own.
    """
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    cases = (
        ('an absent per-package dry report', 'per-package', None),
        ('a zero-byte per-package dry report', 'per-package', ''),
        ('an absent integration dry report', 'integration', None),
        ('a zero-byte integration dry report', 'integration', ''),
    )
    for label, mode, body in cases:
        env = {'workers': '4', 'mode': mode, 'suite_secs': '60', 'mutants': '3'}
        env['setup_secs'] = '60'
        d = tmp / label.replace(' ', '-')
        write_plan_dir(d, 'github.com/cplieger/none', env, None)
        if body is not None:
            (d / 'dry-run.json').write_text(body)
        raised = ''
        try:
            entry = shard.size_module(d)
        except shard.UnsizedError as exc:
            raised = str(exc)
            entry = None
        check(
            f'unsized: {label} leaves the module unsized, never priced at zero',
            ok=entry is None and bool(raised),
            detail=f'{entry} {raised}',
        )
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(err):
        doc, unsized = shard.sizing(
            'none', FIXTURE_SHA, [('.', tmp / 'an-absent-per-package-dry-report')], {'.': '0'}
        )
        plan, _ = shard.assign(doc, None)
    e = plan['modules']['.']
    check(
        'unsized: assign runs that module whole and unmeasured, never at a price of zero',
        ok=unsized == ['.']
        and 'could not be sized' in err.getvalue()
        and e['mode'] is None
        and e.get('cost') != 'measured'
        and e.get('work_secs') is None,
        detail=f'{unsized} {e} {err.getvalue()[-300:]}',
    )


def test_history_measures_the_runner_slowdown_on_identical_work(tmp: Path) -> None:
    shard = load_script('gremlins_shard', SHARD)
    # Shard 3 of run 43153682226 ran 160 and 282 min on one runner pair; a cut-short attempt is not its work.
    runs = {
        '3': {'1': (160.0, 10), '2': (282.0, 10), '3': (200.0, 10)},
        '1': {'1': (50.0, 5), '2': (10.0, 1)},
        '': {'1': (5.0, 5)},
    }
    check(
        "slowdown: the widest ratio of two attempts that did one shard's whole work",
        ok=shard.slowdown(runs) == 1.76 and shard.slowdown({'': {'1': (5.0, 5)}}) is None,
        detail=str(shard.slowdown(runs)),
    )
    art = tmp / 'slowdown'
    for attempt, secs in (('1', 100.0), ('2', 200.0)):
        d = art / f'gremlins-r-{attempt}'
        d.mkdir(parents=True)
        (d / 'meta.json').write_text(
            json.dumps({'repo': 'r', 'attempt': attempt, 'sha': FIXTURE_SHA})
        )
        staged_result(d)
        (d / 'gremlins-costs.json').write_text(
            json.dumps(
                {
                    'modules': {
                        '.': {
                            'setup_secs': 10.0,
                            'files': {'a.go': {f'{n}:1 X': [secs / 10] for n in range(10)}},
                        }
                    }
                }
            )
        )
    out = tmp / 'slowdown-history.json'
    proc = run_shard(
        'history', '--repo', 'r', '--artifacts-dir', str(art), *history_record(art), '--out',
        str(out),
    )  # fmt: skip
    doc = json.loads(out.read_text()) if out.exists() else {}
    check(
        "slowdown: the record job stores the week's slowdown and warns past mutation_cost.SLOWDOWN",
        ok=proc.returncode == 0
        and doc.get('slowdown') == 2.0
        and '- r: runner slowdown this week 2.0x on identical work' in proc.stderr
        and '::warning::r: attempts ran 2.0x apart on identical work, past the 1.9x' in proc.stderr
        and shard.history_fault(doc, 'r') == '',
        detail=f'{doc.get("slowdown")} {proc.stderr[-400:]}',
    )
    check(
        'slowdown: a history whose slowdown is not a ratio is refused',
        ok='slowdown' in shard.history_fault({**doc, 'slowdown': 'x'}, 'r'),
    )


def test_shard_history_measures_prior_priced_work_per_shard(tmp: Path) -> None:
    shard = load_script('gremlins_shard', SHARD)
    files = {
        'a/x.go': {'shard': 1, 'cost': 'prior', 'prior_secs': 100.0, 'runnable': 1},
        'a/y.go': {'shard': 1, 'cost': 'prior', 'prior_secs': 10.0, 'runnable': 1},
        'b/x.go': {'shard': 2, 'cost': 'measured', 'prior_secs': 1.0, 'runnable': 1},
        'c/x.go': {'shard': 2, 'cost': 'partial', 'prior_secs': 50.0, 'runnable': 1},
        'd/x.go': {'shard': 4, 'cost': 'prior', 'prior_secs': 1.0, 'runnable': 10},
    }
    measured = {
        'a/x.go': {'1:1 X': [200.0]},
        'a/y.go': {'1:1 X': [90.0]},
        'b/x.go': {'1:1 X': [900.0]},
        'c/x.go': {'1:1 X': [25.0]},
        'd/x.go': {'1:1 X': [30.0], '2:1 X': [30.0], '3:1 X': [30.0]},
    }
    rows = shard.prior_rows({'mode': 'per-package', 'files': files}, measured)
    integ = {
        'mode': 'integration',
        'shards': [3],
        'cost': 'prior',
        'prior_secs': 40.0,
        'mutants': 9,
    }
    nine = {'x.go': {f'{n}:1 X': [100.0 / 9] for n in range(9)}}
    rows += shard.prior_rows(integ, nine)
    rows += shard.prior_rows({**integ, 'shards': [5]}, {'x.go': {'1:1 X': [900.0]}})
    rows = [(n, round(m, 6), p) for n, m, p in rows]
    check(
        "prior error: the record job takes each shard's prior-priced work against its prior, "
        'never a file a measure priced in part or whole, nor a deadline-cut sample',
        ok=sorted(rows) == [(1, 90.0, 10.0), (1, 200.0, 100.0), (3, 100.0, 40.0)]
        and mutation_cost.prior_error(rows) == 2.64,
        detail=str(rows),
    )
    check(
        'prior error: a history keeps it as a ratio or refuses it',
        ok=shard.history_fault({'repo': 'r', 'modules': {}, 'prior_error': 2.5}, 'r') == ''
        and 'prior_error'
        in shard.history_fault({'repo': 'r', 'modules': {}, 'prior_error': -1}, 'r'),
    )


def test_shard_prices_only_history_at_the_current_blob(tmp: Path) -> None:
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    a, b = 'a' * 40, 'b' * 40
    integ = {
        'mode': 'integration',
        'workers': 4,
        'setup_secs': 60.0,
        'mutants': 100,
        'prior_secs': 400.0,
        'mutant_prior': 4.0,
        'keys': {'a.go': keys(60), 'b.go': keys(40)},
        'packages': {},
        'files': {},
    }
    history = {
        'repo': 'r',
        'modules': {
            '.': {
                'files': {
                    'a.go': at({key: [50.0 / 60] for key in keys(60)}, a),
                    'b.go': at({key: [30.0 / 40] for key in keys(40)}, a),
                },
                'timeout_policy': under('integration', 4),
            }
        },
    }
    for label, blobs, want in (
        ('every file at its measured blob', {'a.go': a, 'b.go': a}, (80.0, 'measured')),
        ('every file at its measured blob, keys lost', {'a.go': a, 'b.go': a, 'k': None}, None),
        (
            'one file edited since',
            {'a.go': a, 'b.go': b},
            (50.0 + 400.0 * 40 / 100 * mutation_cost.PRIOR_ERROR, 'partial'),
        ),
        ('no blob known', {}, (400.0 * mutation_cost.PRIOR_ERROR, 'prior')),
    ):
        module = {**integ, 'blobs': blobs}
        if want is None:
            # With no keys to pair measures by, the module is one unmeasured unit of its prior.
            del module['blobs']['k'], module['keys']
            want = (400.0 * mutation_cost.PRIOR_ERROR, 'prior')
        doc = {'repo': 'r', 'sha': FIXTURE_SHA, 'modules': {'.': module}}
        with contextlib.redirect_stderr(io.StringIO()):
            plan, _ = shard.assign(doc, history)
        e = plan['modules']['.']
        check(
            f'blob: an integration module with {label} is priced {want[1]}',
            ok=(e['cost'], e['work_secs']) == (want[1], round(want[0] / 4, 1))
            and shard.valid_plan(plan) == '',
            detail=f'{e.get("cost")} {e.get("work_secs")} {shard.valid_plan(plan)}',
        )
    check(
        'blob: a module whose blobs are not all git object ids is refused',
        ok='blobs' in shard.valid_module('.', {**integ, 'blobs': {'a.go': 'nope'}}, planned=None),
    )
    check(
        'blob: a module whose keys do not number its mutants is refused',
        ok='keys' in shard.valid_module('.', {**integ, 'keys': {'a.go': keys(3)}}, planned=None),
    )


def test_shard_gives_each_unsized_module_a_shard_of_its_own(tmp: Path) -> None:
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    top = mutation_cost.TOP_SECS

    def split(plan: dict) -> tuple[int, list[list[str]], list[int]]:
        """The sized module's shard count, each shard's unsized modules, and the shards mixing both."""
        sized = plan['modules']['.']['shards']
        per = [
            sorted(d for d, e in plan['modules'].items() if d != '.' and n in e['shards'])
            for n in range(1, plan['shards'] + 1)
        ]
        return len(sized), per, [n for n in sized if per[n - 1]]

    def want(doc: dict, room: int) -> int:
        items = [
            mutation_cost.Item('.', p, f['prior_secs'] * mutation_cost.PRIOR_ERROR)
            for p, f in doc['modules']['.']['files'].items()
        ]
        return mutation_cost.choose(items, {'.': 60.0}, top, room)[0]

    for unsized, limit in ((13, 16), (15, 16), (1, 2), (1, 16), (3, 5)):
        doc = unsized_doc(unsized)
        with contextlib.redirect_stderr(io.StringIO()):
            plan, warnings = shard.assign(doc, None, limit)
        k, per, mixed = split(plan)
        holders = sum(1 for m in per if m)
        sized = [m for m in plan['projected_minutes'] if m is not None]
        check(
            f'unsized: {unsized} unsized module(s) at a limit of {limit} each take a shard of their '
            'own, beside sized shards that keep the bound',
            ok=plan['shards'] == unsized + k
            and holders == unsized
            and not mixed
            and k >= want(doc, max(1, limit - unsized))
            and all(m <= mutation_cost.BOUND_SECS / 60 for m in sized)
            and shard.valid_plan(plan) == ''
            and 'unsized_shared' not in plan,
            detail=f'k={k} per={per} {sized} {warnings}',
        )

    def note(plan: dict) -> str:
        return workflow_commands.render(mutation_cost.cap_note('r', plan) or t'')

    sized = {'capped': 'a cap of 16 shards', 'shards': 2, 'projected_minutes': [250.0, None]}
    sized['top_minutes'] = 137.3
    check(
        'cap note: a numeric projection past the top is stated with its number',
        ok='projects 250.0 min, past the' in note(sized) and 'None' not in note(sized),
        detail=note(sized),
    )
    doc = unsized_doc(1, files=1)
    with contextlib.redirect_stderr(io.StringIO()):
        plan, _ = shard.assign(doc, None, 16)
        lone, _ = shard.assign(doc, None, 1)
    check(
        'unsized: beside a module that fits one job it still gets its own, at any limit',
        ok=all(
            split(x)[0] == 1 and split(x)[2] == [] and x['shards'] == 2 and 'capped' not in x
            for x in (plan, lone)
        ),
        detail=f'{plan["shards"]} {lone}',
    )
    only = {**unsized_doc(0), 'modules': unsized_doc(20)['modules']}
    del only['modules']['.']
    with contextlib.redirect_stderr(io.StringIO()):
        plan, warnings = shard.assign(only, None, 16)
    check(
        'unsized: a repo of only unsized modules runs each in a shard of its own, past the limit',
        ok=plan['shards'] == 20
        and shard.valid_plan(plan) == ''
        and 'capped' not in plan
        and sorted(n for e in plan['modules'].values() for n in e['shards']) == list(range(1, 21)),
        detail=f'{plan["shards"]} {warnings}',
    )
    many = {**unsized_doc(0), 'modules': unsized_doc(85)['modules']}
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            shard.assign(many, None, 16, 85)
        why = ''
    except mutation_cost.UnsafePlanError as exc:
        why = str(exc)
    check(
        'unsized: more units of unknown cost than the run matrix holds fail the plan, named',
        ok='85 unit(s) of unknown cost' in why and 'so its plan fails' in why,
        detail=why,
    )


def test_shard_history_ignores_a_refused_previous_history_whole(tmp: Path) -> None:
    import contextlib
    import io

    shard = load_script('gremlins_shard', SHARD)
    (tmp / 'artifacts').mkdir()
    good = {
        'repo': 'r',
        'modules': {'.': {'files': {'a.go': at({'1:1 X': [1]})}, 'setup_secs': 1}},
    }
    bad = json.loads(json.dumps(good))
    bad['modules']['.']['files']['b.go'] = {'secs': 1, 'mutants': 1}
    other = {**good, 'repo': 'q'}
    for label, doc, want_none in (
        ('a history with one file entry of another shape', bad, True),
        ("another repo's history", other, True),
        ('a whole history', good, False),
    ):
        prev = tmp / f'{label}.json'
        prev.write_text(json.dumps(doc))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            got = shard.history('r', tmp / 'artifacts', prev, **history_args(tmp / 'artifacts'))
        check(
            f'history: {label} the shard job refused is {"ignored whole, with a warning" if want_none else "carried"}',
            ok=(
                got is None
                and '::warning::r: the history this run priced from failed to load'
                in err.getvalue()
            )
            if want_none
            else got is not None and 'a.go' in got['modules']['.']['files'],
            detail=f'{got} {err.getvalue()[-200:]}',
        )


def test_shard_history_keeps_a_fuller_measure_over_a_short_sample(tmp: Path) -> None:
    for attempt, files in (
        ('1', {'a.go': {'1:1 X': [10.0], '2:1 X': [20.0], '3:1 X': [30.0]}}),
        ('2', {'a.go': {'1:1 X': [30.0], '2:1 X': [40.0], '3:1 X': [50.0]}}),
        # A deadline cut attempt 3 after one mutant.
        ('3', {'a.go': {'1:1 X': [5.0]}}),
    ):
        art = tmp / 'artifacts' / f'gremlins-r-{attempt}-shard1'
        art.mkdir(parents=True)
        (art / 'meta.json').write_text(
            json.dumps(
                {
                    'repo': 'r',
                    'attempt': attempt,
                    'shard': '1',
                    'shards': '1',
                    'sha': FIXTURE_SHA,
                }
            )
        )
        staged_result(art, ('.', 'tools'))
        tools = {'t.go': {'1:1 X': [9.0]}} if attempt == '1' else {}
        (art / 'gremlins-costs.json').write_text(
            json.dumps(
                {
                    'modules': {
                        '.': {
                            'setup_secs': 100.0,
                            'files': files,
                            'timeout_policy': under('per-package', 1),
                        },
                        'tools': {
                            'setup_secs': 50.0,
                            'files': tools,
                            'timeout_policy': under('integration', 1),
                        },
                    }
                }
            )
        )
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'r',
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'files': {'a.go': {'runnable': 3}, 'b.go': {'runnable': 2}},
                        'blobs': dict.fromkeys(('a.go', 'b.go'), 'a' * 40),
                    },
                    'tools': {
                        'mode': 'integration',
                        'mutants': 2,
                        'files': {},
                        'blobs': {'t.go': 'a' * 40},
                    },
                },
            }
        )
    )
    previous = tmp / 'previous.json'
    previous.write_text(
        json.dumps(
            {
                'repo': 'r',
                'modules': {
                    '.': {
                        'setup_secs': 90.0,
                        'files': {'b.go': at({'1:1 X': [7.0]})},
                        'timeout_policy': under('per-package', 1),
                    },
                    'tools': {
                        'setup_secs': 40.0,
                        'files': {'t.go': at({'1:1 X': [60.0], '2:1 X': [70.0]})},
                        'timeout_policy': under('integration', 1),
                    },
                },
            }
        )
    )
    shard = load_script('gremlins_shard', SHARD)
    got = shard.history('r', tmp / 'artifacts', previous, plan, **history_args(tmp / 'artifacts'))
    check(
        'history: each mutant is its mean over the attempts that measured it, so a cut attempt '
        'beside two whole ones adds only what it reached, and an unreached file keeps its last',
        ok=got['modules']['.']['files']
        == {
            'a.go': at({'1:1 X': [15.0], '2:1 X': [30.0], '3:1 X': [40.0]}),
            'b.go': at({'1:1 X': [7.0]}),
        },
        detail=str(got),
    )
    check(
        "history: an integration module's cut sample replaces only the mutants it measured, "
        'and the new setup',
        ok=got['modules']['tools']
        == {
            'files': {'t.go': at({'1:1 X': [9.0], '2:1 X': [70.0]})},
            'setup_secs': 50.0,
            'timeout_policy': under('integration', 1),
        },
        detail=str(got['modules'].get('tools')),
    )
    # Two whole attempts and a cut one price the file at its measured mutants, whole.
    module = {
        'mode': 'per-package',
        'workers': 1,
        'setup_secs': 10.0,
        'packages': {},
        'files': {
            'a.go': {
                'runnable': 3,
                'prior_secs': 3.0,
                'mutant_prior': 1.0,
                'keys': ['1:1 X', '2:1 X', '3:1 X'],
            }
        },
        'blobs': {'a.go': 'a' * 40},
    }
    import contextlib
    import io

    with contextlib.redirect_stderr(io.StringIO()):
        priced, _ = shard.assign({'repo': 'r', 'sha': FIXTURE_SHA, 'modules': {'.': module}}, got)
    f = priced['modules']['.']['files']['a.go']
    check(
        'history: a file two whole attempts measured is priced measured beside a cut attempt',
        ok=(f['cost'], f['work_secs']) == ('measured', 85.0),
        detail=str(f),
    )


# owner.sh's account-type read and the listing are the only API calls the fanout makes.
FANOUT_GH = r"""#!/bin/bash
case "$*" in
  'api users/cplieger --jq .type') echo User ;;
  'api --paginate user/repos?affiliation=owner') cat "$TREES/repos" ;;
  *) exit 1 ;;
esac
"""
# A clone holds a root module of 12000 bytes of non-test Go (100 with
# $TREES/<repo>.small), none with $TREES/<repo>.nogo, nested ones only with
# $TREES/<repo>.nested, one nested module in `my mod` with $TREES/<repo>.space;
# it fails with $TREES/<repo>.err and stalls 30 s with $TREES/<repo>.hang.
FANOUT_GIT = r"""#!/bin/bash
dest="${@: -1}"
r=$(basename "${@: -2:1}" .git)
[ -f "$TREES/$r.err" ] && exit 128
[ -f "$TREES/$r.hang" ] && exec sleep 30
mkdir -p "$dest/.git"
size=12000
[ -f "$TREES/$r.small" ] && size=100
if [ -f "$TREES/$r.nested" ]; then
  for m in keyenc jsonx; do
    mkdir -p "$dest/$m"
    printf 'module example.com/%s\n' "$m" >"$dest/$m/go.mod"
    head -c "$size" /dev/zero | tr '\0' ' ' >"$dest/$m/m.go"
  done
elif [ -f "$TREES/$r.space" ]; then
  mkdir -p "$dest/my mod"
  printf 'module example.com/m\n' >"$dest/my mod/go.mod"
  head -c "$size" /dev/zero | tr '\0' ' ' >"$dest/my mod/m.go"
elif [ ! -f "$TREES/$r.nogo" ]; then
  printf 'module example.com/%s\n' "$r" >"$dest/go.mod"
  head -c "$size" /dev/zero | tr '\0' ' ' >"$dest/r.go"
  head -c 50000 /dev/zero | tr '\0' ' ' >"$dest/r_test.go"
  head -c 50000 /dev/zero | tr '\0' ' ' >"$dest/.git/x.go"
fi
"""
# The fanout's clone bound, logged and shortened to 1 s.
FANOUT_TIMEOUT = r"""#!/bin/bash
printf '%s\n' "$1" >>"$TREES/../timeout.log"
shift
exec REAL 1 "$@"
"""


def test_workflow_runs_a_repo_it_cannot_read_in_its_own_call(tmp: Path) -> None:
    jobs = workflow_jobs(WORKFLOW)
    body = next((s.get('run', '') for s in jobs['fanout']['steps'] if s.get('id') == 'fanout'), '')
    (tmp / 'bin').mkdir()
    real_timeout = shutil.which('timeout') or '/usr/bin/timeout'
    gh_stub.install(tmp / 'bin', FANOUT_GH)
    for name, stub in (
        ('git', FANOUT_GIT),
        ('timeout', FANOUT_TIMEOUT.replace('REAL', real_timeout)),
    ):
        (tmp / 'bin' / name).write_text(stub)
        (tmp / 'bin' / name).chmod(0o755)
    (tmp / '_ci').mkdir()
    (tmp / '_ci' / 'scripts').symlink_to(HERE)
    trees = tmp / 'trees'
    trees.mkdir()

    def fanout(repos: dict[str, str]) -> tuple[int, dict, str, str]:
        for p in trees.iterdir():
            p.unlink()
        (tmp / 'timeout.log').unlink(missing_ok=True)
        rows = [
            {
                'name': r,
                'full_name': f'cplieger/{r}',
                'owner': {'login': 'cplieger'},
                'archived': False,
                'fork': False,
                'visibility': 'public',
            }
            for r in repos
        ]
        (trees / 'repos').write_text(json.dumps(rows))
        for r, flag in repos.items():
            if flag:
                (trees / f'{r}.{flag}').write_text('')
        out, summary = tmp / 'out', tmp / 'summary'
        out.unlink(missing_ok=True)
        summary.unlink(missing_ok=True)
        proc = subprocess.run(
            ['bash', '-c', body],
            cwd=tmp,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'PATH': f'{tmp / "bin"}:{os.environ["PATH"]}',
                'OWNER': 'cplieger',
                'ONLY': '',
                'TREES': str(trees),
                'GITHUB_WORKSPACE': str(tmp),
                'GITHUB_OUTPUT': str(out),
                'GITHUB_STEP_SUMMARY': str(summary),
            },
        )
        outputs = (
            dict(line.split('=', 1) for line in out.read_text().splitlines())
            if out.exists()
            else {}
        )
        return (
            proc.returncode,
            {k: json.loads(v) for k, v in outputs.items()},
            proc.stdout,
            (summary.read_text() if summary.exists() else ''),
        )

    rc, outputs, log, summary = fanout(
        {'a': '', 'nogo': 'nogo', 'down': 'err', 'go': 'nested', 'tiny': 'small', 'z': ''}
    )
    check(
        'workflow fan-out: a repo with no Go module is left out quietly, one of nested modules '
        'only is kept, one whose reads fail runs, named, and one under 10000 bytes of non-test '
        'Go in its clone is skipped',
        ok=rc == 0
        and outputs
        == {
            'repos': ['a', 'down', 'go', 'z'],
            'matrix': [
                {'repo': 'a', 'full_name': 'cplieger/a'},
                {'repo': 'down', 'full_name': 'cplieger/down'},
                {'repo': 'go', 'full_name': 'cplieger/go'},
                {'repo': 'z', 'full_name': 'cplieger/z'},
            ],
        }
        and '::warning::down: its Go modules could not be read' in log
        and '### down: its Go modules could not be read' in summary
        and '- include: a (12000 bytes of non-test Go)' in log
        and '- include: go (24000 bytes of non-test Go)' in log
        and '- skip:    tiny (100 bytes' in log,
        detail=f'{rc} {outputs} {log[-600:]}',
    )
    t0 = time.monotonic()
    rc, outputs, log, summary = fanout({'a': '', 'stall': 'hang', 'z': ''})
    took = time.monotonic() - t0
    bounds = (tmp / 'timeout.log').read_text().split() if (tmp / 'timeout.log').exists() else []
    check(
        'workflow fan-out: a stalled clone is cut at its bound and the repo runs, named, '
        'beside the others',
        ok=rc == 0
        and outputs
        == {
            'repos': ['a', 'stall', 'z'],
            'matrix': [
                {'repo': 'a', 'full_name': 'cplieger/a'},
                {'repo': 'stall', 'full_name': 'cplieger/stall'},
                {'repo': 'z', 'full_name': 'cplieger/z'},
            ],
        }
        and '::warning::stall: its Go modules could not be read' in log
        and bounds == ['120', '120', '120']
        and took < 25,
        detail=f'{rc} {outputs} {bounds} {took:.1f}s {log[-300:]}',
    )
    rc, outputs, log, summary = fanout({'a': '', 'odd': 'space'})
    check(
        'workflow fan-out: a nested-only repo whose every module dir go-units skips runs, '
        'named, so its call refuses the dir',
        ok=rc == 0
        and outputs
        == {
            'repos': ['a', 'odd'],
            'matrix': [
                {'repo': 'a', 'full_name': 'cplieger/a'},
                {'repo': 'odd', 'full_name': 'cplieger/odd'},
            ],
        }
        and '::warning::odd: every Go module dir it holds was skipped' in log
        and '### odd: every Go module dir it holds was skipped' in summary,
        detail=f'{rc} {outputs} {log[-300:]}',
    )
    rc, outputs, log, summary = fanout({'nogo': 'nogo'})
    check(
        'workflow fan-out: a fanout with no repo to run fails, with a line in the summary',
        ok=rc != 0
        and '::error::no Go repo was found to run' in log
        and 'no Go repo was found' in summary,
        detail=f'{rc} {log[-300:]}',
    )
    repo = jobs.get('repo', {})
    check(
        'workflow fan-out: one call of mutation-gremlins-repo.yaml per repo, none cancelling another',
        ok=repo.get('uses') == './.github/workflows/mutation-gremlins-repo.yaml'
        and repo.get('strategy', {}).get('fail-fast') is False
        and repo.get('strategy', {}).get('max-parallel') == 2
        and repo.get('strategy', {}).get('matrix')
        == {'include': '${{ fromJSON(needs.fanout.outputs.matrix) }}'}
        and repo.get('with') == {'repository': '${{ matrix.full_name }}'}
        and repo.get('secrets') == {'CI_SCHEDULE': '${{ secrets.CI_SCHEDULE }}'},
        detail=str(repo),
    )
    check(
        'workflow fan-out: only fan-out, call and summary jobs, and notify needs every other one',
        ok=set(jobs) == {'fanout', 'repo', 'summary', 'notify'}
        and sorted(jobs['notify']['needs']) == ['fanout', 'repo', 'summary'],
        detail=str(list(jobs)),
    )
    summ = jobs.get('summary', {})
    down = next((s for s in summ.get('steps', []) if 'download-artifact' in s.get('uses', '')), {})
    check(
        "workflow fan-out: the summary reads every call's result, whatever any call's result",
        ok=summ.get('if') == "${{ !cancelled() && needs.fanout.result == 'success' }}"
        and down.get('with')
        == {'path': 'results', 'pattern': 'gremlinsresult-*', 'merge-multiple': True}
        and 'CI_SCHEDULE' not in json.dumps(summ),
        detail=str(summ),
    )
    called = workflow_jobs()
    holders = sorted(j for j, d in called.items() if 'CI_SCHEDULE' in json.dumps(d))
    check(
        'workflow fan-out: inside the call the publishers see CI_SCHEDULE, and the setup gate that '
        'refuses a whole-repository call without it before any module is measured',
        ok=holders == ['aggregate', 'badge', 'setup'],
        detail=str(holders),
    )


def test_workflow_shard_step_plans_the_call(tmp: Path) -> None:
    jobs = workflow_jobs()
    build = next(s for s in jobs['shard']['steps'] if s.get('name') == 'Build the run matrix')
    work = tmp / 'build'
    work.mkdir()
    (work / 'scripts').symlink_to(HERE)
    out = work / 'output'
    for label, sizing, want_rows, want_names in (
        (
            'with no sizing each attempt runs in one job',
            None,
            [{'repo': 'a', 'attempt': n, 'sha': FIXTURE_SHA} for n in (1, 2, 3)],
            '{gremlins-a~-1,gremlins-a~-2,gremlins-a~-3}',
        ),
    ):
        out.unlink(missing_ok=True)
        if sizing is not None:
            (work / 'sizing').mkdir(exist_ok=True)
            (work / 'sizing' / 'plan.json').write_text(json.dumps(sizing))
        proc = subprocess.run(
            ['bash', '-c', build.get('run', 'false')],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GITHUB_WORKSPACE': str(work),
                'REPO': 'a',
                'KEY': 'a~',
                'SHA': FIXTURE_SHA,
                'GITHUB_OUTPUT': str(out),
            },
        )
        outputs = (
            dict(line.split('=', 1) for line in out.read_text().splitlines())
            if out.exists()
            else {}
        )
        check(
            f'workflow shard step: {label}',
            ok=proc.returncode == 0
            and json.loads(outputs.get('matrix', 'null')) == want_rows
            and outputs.get('artifacts') == want_names
            and '::warning::a: no shard plan' in proc.stderr,
            detail=f'{proc.returncode} {outputs} {proc.stderr[-300:]}',
        )


def test_workflow_artifact_names_are_distinct_per_job(tmp: Path) -> None:
    import workflow_replay as wr

    jobs = workflow_jobs()
    fleet = json.loads((HERE / 'testdata' / 'mutation-cost' / 'fleet.json').read_text())['gremlins']
    adversarial = [
        'x',
        'x-1',
        'x-1-1',
        'x-1-shard2',
        'x-shard2',
        'x-1-shard',
        'a-b',
        'a',
        'b',
        '1',
        '1-1',
        'plans-x',
        'result-x',
        'plans',
        'result',
    ]
    keys = [mutation_cost.entry_key(r) for r in [*fleet, *adversarial]]
    keys += [mutation_cost.entry_key(r, d) for r in ('x', 'x-1') for d in ('.', 'a', 'a/b', '1')]

    def uploads(job: str) -> list[str]:
        return [
            s['with']['name']
            for s in jobs[job]['steps']
            if s.get('uses', '').startswith('actions/upload-artifact')
        ]

    names: dict[str, tuple] = {}
    clashes = []
    rows = []
    for key in keys:
        call_rows = []
        for attempt in (1, 2, 3):
            call_rows.append({'repo': key, 'attempt': attempt})
            call_rows += [
                {'repo': key, 'attempt': attempt, 'shard': n, 'shards': mutation_cost.MAX_SHARDS}
                for n in range(1, mutation_cost.MAX_SHARDS + 1)
            ]
        rows.append((key, call_rows))
        ctx = {'needs': {'setup': {'outputs': {'key': key}}}}
        for job in ('plan', 'shard', 'record', 'result'):
            for t in uploads(job):
                n = wr.Scope(ctx, {}, []).render(t)
                if n in names:
                    clashes.append((n, names[n], (key, job)))
                names[n] = (key, job)
        for r in call_rows:
            for t in uploads('run'):
                n = wr.Scope({**ctx, 'matrix': r}, {}, []).render(t)
                if n in names:
                    clashes.append((n, names[n], (key, r)))
                names[n] = (key, r)
    check(
        'workflow names: every artifact of every call of the fleet and of adversarial keys is its own',
        ok=not clashes,
        detail=str(clashes[:5]),
    )
    program = re.search(
        r"artifacts=\$\(jq -r --arg k \"\$KEY\" \\\n\s*'(.*?)' <<<",
        next(s['run'] for s in jobs['shard']['steps'] if s.get('name') == 'Build the run matrix'),
        re.DOTALL,
    )
    wrong = []
    for key, call_rows in rows:
        got = subprocess.run(
            ['jq', '-r', '--arg', 'k', key, program.group(1) if program else '.'],
            input=json.dumps(call_rows),
            capture_output=True,
            text=True,
            check=False,
        )
        listed = set(got.stdout.strip().strip('{}').split(','))
        mine = {n for n, owner in names.items() if owner[0] == key and isinstance(owner[1], dict)}
        if listed != mine:
            wrong.append(key)
    check(
        'workflow names: each call downloads exactly the names its own run jobs upload',
        ok=program is not None and not wrong,
        detail=str(wrong[:5]),
    )


# One module-wide `go test ./...`: an `ok` row and a covered block per package of
# PKGS, timed by the package's name. A `/elsewhere` package owns a covered block
# with no `ok` row of its own, the way a package whose tests live in another one
# comes back, and `/notests` owns neither.
STUB_GO = """#!/bin/sh
case "$1" in
  list) printf '%s\\n' ${PKGS}; exit 0 ;;
  mod) exit 0 ;;
esac
for a in "$@"; do
  case "$a" in -coverprofile=*) prof="${a#-coverprofile=}" ;; esac
done
printf '%s\\n' "$*" >>"${GO_LOG}"
printf 'mode: set\\n' >"${prof}"
rc=0
for p in ${PKGS}; do
  case "$p" in */hang) sleep 20 ;; esac
  case "$p" in
    */red) printf 'FAIL\\t%s\\t0.100s\\n' "$p"; rc=1; continue ;;
    */notests) printf '?   \\t%s\\t[no test files]\\n' "$p"; continue ;;
    */uncovered) printf '%s/x.go:1.1,2.2 1 0\\n' "$p" >>"${prof}"; continue ;;
  esac
  printf '%s/x.go:1.1,2.2 1 1\\n' "$p" >>"${prof}"
  case "$p" in */elsewhere) continue ;; esac
  case "$p" in
    */slow) secs=12.500 ;;
    */instant) secs=0.000 ;;
    */hang) secs=0.100 ;;
    *) secs=0.500 ;;
  esac
  printf 'ok  \\t%s\\t%ss\\tcoverage: 50.0%% of statements\\n' "$p" "${secs}"
done
exit "${rc}"
"""

# A `go` that logs its argv and runs the real toolchain, for a fixture that must
# compile: what the run builds is the point of the tags it resolves.
GO_WRAPPER = '#!/bin/sh\nprintf \'%s\\n\' "$*" >>"${GO_LOG}"\nexec '

COVER_FUNCS = (
    'limit_to_deadline',
    'deadline_go',
    'mark_phase',
    'ledger',
    'elapsed_since',
    'partition_passes',
    'cover_state',
    'cover_passes',
)


def tag_resolver() -> str:
    """gremlins-run.sh's own read of the build tags and coverage selection it is given.

    scripts/gremlins-scope.py resolves both on the host and gremlins-container.sh
    passes them in, so this is the block that turns them into the flags `go` and
    `gremlins` are run with.
    """
    m = re.search(
        r'^BUILD_TAGS=.*\n(?:.*\n)*?^unleash_flags=.*$',
        RUNNER.read_text(),
        re.MULTILINE,
    )
    return m.group(0) if m else ''


def cover_passes_body(cover_dir: Path, mode: str, rows: Path) -> str:
    """The shell that runs gremlins-run.sh's own cover_passes, resolving tags as the run does."""
    return (
        f'set -euo pipefail\n{GHA_LOG}{deadline_src()}'
        f'COVER_DIR={shlex.quote(str(cover_dir))}\nmode={mode}\n'
        f'{tag_resolver()}\n' + '\n'.join(shell_function(fn) for fn in COVER_FUNCS) + '\n'
        f'cover_passes {shlex.quote(str(rows))}'
    )


def run_cover_passes(
    tmp: Path, pkgs: str, mode: str, env: dict[str, str] | None = None, go: str = STUB_GO
) -> tuple[subprocess.CompletedProcess, list[str]]:
    """Run gremlins-run.sh's own cover_passes over PKGS; returns it and the pass rows.

    The stub `go` answers `list` from PKGS and times each package's test run by its
    name, so a row's elapsed can only come from that package's own run.
    """
    bin_dir = tmp / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / 'go').write_text(go)
    (bin_dir / 'go').chmod(0o755)
    rows = tmp / 'passes.tsv'
    rows.unlink(missing_ok=True)
    proc = subprocess.run(
        ['bash', '--norc', '--noprofile', '-c', cover_passes_body(tmp / 'cov', mode, rows)],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp,
        env={
            'PATH': f'{bin_dir}:/usr/bin:/bin',
            'PKGS': pkgs,
            'GO_LOG': str(tmp / 'go.log'),
            'OUT': str(tmp / 'out.json'),
            **(env or {}),
        },
    )
    return proc, rows.read_text().splitlines() if rows.exists() else []


def cover_real_module(
    tmp: Path, mod: Path, mode: str = 'per-package', env: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess, list[str], list[str]]:
    """cover_passes over the real module in mod; returns it, the pass rows and the `go` argvs."""
    bin_dir = tmp / 'bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / 'go').write_text(f'{GO_WRAPPER}{shutil.which("go")} "$@"\n')
    (bin_dir / 'go').chmod(0o755)
    rows = tmp / 'passes.tsv'
    rows.unlink(missing_ok=True)
    log = tmp / 'go.log'
    proc = subprocess.run(
        ['bash', '--norc', '--noprofile', '-c', cover_passes_body(tmp / 'cov', mode, rows)],
        capture_output=True,
        text=True,
        check=False,
        cwd=mod,
        env={
            **os.environ,
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'GO_LOG': str(log),
            'OUT': str(tmp / 'out.json'),
            'GOFLAGS': '',
            'GOTOOLCHAIN': 'local',
            'GOCACHE': str(tmp / 'gocache'),
            **(env or {}),
        },
    )
    argvs = log.read_text().splitlines() if log.exists() else []
    return proc, (rows.read_text().splitlines() if rows.exists() else []), argvs


def covered_blocks(rows: list[str]) -> set[str]:
    """Every covered position across the profiles the pass rows name."""
    out = set()
    for row in rows:
        for line in Path(row.split('\t')[0]).read_text().splitlines():
            if line != 'mode: set' and line.split()[-1] != '0':
                out.add(line.split()[0])
    return out


def test_runner_times_every_package_by_its_own_coverage(tmp: Path) -> None:
    """One pass per covered package, each carrying its own profile and test time.

    gremlins bounds every mutant of a pass at that pass's test time, so a fast
    package's mutants must not be handed the slowest package's suite.
    """
    pkgs = (
        'example.com/m example.com/m/fast example.com/m/slow '
        'example.com/m/notests example.com/m/instant'
    )
    proc, rows = run_cover_passes(tmp / 'per-package', pkgs, 'per-package')
    got = [row.split('\t') for row in rows]
    check(
        'per-package coverage: one pass per covered package, timed by its own test run',
        ok=proc.returncode == 0
        and [r[1] for r in got] == ['0.500s', '0.500s', '12.500s', '0.001s']
        and len({r[0] for r in got}) == 4
        and [Path(r[0]).read_text().splitlines()[1].split('/x.go')[0] for r in got]
        == [
            'example.com/m',
            'example.com/m/fast',
            'example.com/m/slow',
            'example.com/m/instant',
        ]
        and all(Path(r[0]).read_text().startswith('mode: set\n') for r in got)
        and all(len(Path(r[0]).read_text().splitlines()) == 2 for r in got),
        detail=f'rc={proc.returncode} {got} {proc.stdout[-300:]} {proc.stderr[-300:]}',
    )
    calls = (tmp / 'per-package' / 'go.log').read_text().splitlines()
    tests = [c for c in calls if c.startswith('test')]
    check(
        'per-package coverage: the module is covered by one uncontended run, whose profile is '
        'split per package',
        ok=len(tests) == 1
        and tests[0].split()[1:]
        == [
            '-p',
            '1',
            '-count=1',
            '-cover',
            '-coverpkg',
            './...',
            f'-coverprofile={tmp / "per-package" / "cov" / "all.profile"}',
            './...',
        ],
        detail=str(calls),
    )
    proc, rows = run_cover_passes(tmp / 'red', 'example.com/m/red', 'per-package')
    check(
        'per-package coverage: a suite that does not pass stops the run, quoting what it said',
        ok=proc.returncode != 0
        and rows == []
        and 'the test suite does not pass' in proc.stdout
        and '- FAIL\texample.com/m/red' in proc.stdout,
        detail=f'rc={proc.returncode} {rows} {proc.stdout[-300:]} {proc.stderr[-300:]}',
    )
    proc, rows = run_cover_passes(tmp / 'integration', pkgs, 'integration')
    got = [row.split('\t') for row in rows]
    calls = (tmp / 'integration' / 'go.log').read_text().splitlines()
    check(
        'per-package coverage: integration mode covers the whole module once with --coverpkg, '
        'timed end to end',
        ok=proc.returncode == 0
        and len(got) == 1
        and re.fullmatch(r'\d+\.\d{3}s', got[0][1]) is not None
        and [c for c in calls if c.startswith('test')]
        == [f'test -count=1 -cover -coverpkg ./... -coverprofile={got[0][0]} ./...'],
        detail=f'rc={proc.returncode} {got} {calls}',
    )


def test_runner_covers_a_package_whose_tests_live_elsewhere(tmp: Path) -> None:
    """A package tested only through another one has its executed blocks admitted.

    One `go test -cover` per package credits a block to the package whose own tests
    executed it, so a package with no test file of its own had no covered block in
    any pass, however well another package's tests exercise it. This checks
    covered-block admission from the profiles alone: it enumerates neither
    gremlins' mutant identities nor their final verdicts, which the pinned binary
    on this fixture in CI gives.
    """
    mod = tmp / 'mod'
    spaced_module(mod)
    check(
        'tests elsewhere: the tag resolution extracted from gremlins-run.sh',
        ok=bool(tag_resolver()),
    )
    proc, rows, argvs = cover_real_module(tmp / 'run', mod)
    tests = [a for a in argvs if a.startswith('test')]
    check(
        'tests elsewhere: the module is covered by one uncontended run over every package',
        ok=proc.returncode == 0
        and len(tests) == 1
        and '-p 1' in tests[0]
        and tests[0].endswith('./...'),
        detail=f'rc={proc.returncode} {argvs} {proc.stdout[-300:]} {proc.stderr[-300:]}',
    )
    # gremlins executes a mutant whose position one pass's own --coverage-profile
    # covers with a non-zero count (internal/coverage/coverage.go), so admits()
    # answers that containment per covered block's start; a position is a block,
    # not a mutant. Mutant identity and KILLED, LIVED or TIMED OUT need the binary
    # running the suite, so they are CI's.
    whole = [f'{tmp / "run" / "cov" / "all.profile"}\t1s']
    positions = [
        (name, start)
        for name, start, _end, count in profile_blocks(Path(whole[0].split('\t')[0]))
        if count
    ]

    def admits(profiles: list[str], where: tuple[str, tuple[int, int]]) -> str:
        name, (line, col) = where
        for row in profiles:
            for file, start, end, count in profile_blocks(Path(row.split('\t')[0])):
                if count and file == name and start <= (line, col) <= end:
                    return 'EXECUTED'
        return 'NOT COVERED'

    partitioned = {p: admits(rows, p) for p in positions}
    unpartitioned = {p: admits(whole, p) for p in positions}
    lib_spaced = [p for p in positions if p[0].endswith('lib/rate table.go')]
    check(
        'tests elsewhere: every covered block is admitted exactly as the whole profile '
        "admits it once the passes are folded, the spaced filename's two blocks included",
        ok=bool(positions)
        and partitioned == unpartitioned
        and all(v == 'EXECUTED' for v in partitioned.values())
        and len(lib_spaced) == 2,
        detail=f'{sorted(k for k, v in partitioned.items() if v != unpartitioned.get(k))} '
        f'spaced={lib_spaced} rows={rows}',
    )
    check(
        "tests elsewhere: lib's own covered blocks are admitted by the folded profiles, which "
        'one run per package could not give them',
        ok=any(
            v == 'EXECUTED' for p, v in partitioned.items() if p[0].startswith('example.com/m/lib/')
        ),
        detail=str(sorted(partitioned.items())),
    )
    owned = {}
    for row in rows:
        lines = Path(row.split('\t')[0]).read_text().splitlines()
        if len(lines) > 1:
            owned[lines[1].split('/')[2]] = row.split('\t')[1]
    log = tmp / 'run' / 'cov' / 'all.log'
    ok_secs = {
        line.split()[1].split('/')[-1]: line.split()[2]
        for line in (log.read_text().splitlines() if log.exists() else [])
        if line.startswith('ok')
    }
    check(
        'tests elsewhere: a package with an `ok` row of its own is timed by it, one without by '
        "the module's run",
        ok=owned.get('app') == ok_secs.get('app')
        and 'lib' in owned
        and owned['lib'] != ok_secs.get('app')
        and float(owned['lib'][:-1]) >= float(ok_secs.get('app', '0s')[:-1]),
        detail=f'passes={owned} ok={ok_secs}',
    )
    baseline = tmp / 'baseline'
    baseline.mkdir()
    for n, pkg in enumerate(('example.com/m/lib', 'example.com/m/app'), start=1):
        subprocess.run(
            [
                'go',
                'test',
                '-count=1',
                '-cover',
                f'-coverprofile={baseline / f"{n}.profile"}',
                pkg,
            ],
            cwd=mod,
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'GOFLAGS': '',
                'GOTOOLCHAIN': 'local',
                'GOCACHE': str(tmp / 'run' / 'gocache'),
            },
        )
    one_each = [f'{baseline / f"{n}.profile"}\t1s' for n in (1, 2)]
    check(
        'tests elsewhere: one run per package, the shape this replaces, admits no covered '
        'block of lib',
        ok=all(
            admits(one_each, p) == 'NOT COVERED'
            for p in positions
            if p[0].startswith('example.com/m/lib/')
        ),
        detail=str({p: admits(one_each, p) for p in positions}),
    )


def test_runner_covers_the_tagged_build_it_mutates(tmp: Path) -> None:
    """Coverage must build the files gremlins mutates, which unleash.tags selects.

    Covering the default build of a module whose config carries a build tag measures
    a file the mutation run never compiles, and leaves every block of the file it
    does compile NOT COVERED.
    """
    mod = tmp / 'mod'
    write_module(
        mod,
        {
            'go.mod': 'module example.com/m\n\ngo 1.21\n',
            # The config a measured suite could rewrite; the run is given the
            # selection scripts/gremlins-scope.py resolved on the host instead.
            '.gremlins.yaml': 'silent: false\n\nunleash: # weekly settings\n  tags: enterprise\n'
            '  threshold:\n    efficacy: 0\n',
            'impl_default.go': '//go:build !enterprise\n\npackage m\n\n'
            'func Limit() int { return 10 }\n',
            'impl_enterprise.go': '//go:build enterprise\n\npackage m\n\n'
            'func Limit() int { return 99 * 2 }\n',
            'm_test.go': 'package m\n\nimport "testing"\n\n'
            'func TestLimit(t *testing.T) {\n\tif Limit() <= 0 {\n\t\tt.Fatal("bad")\n\t}\n}\n',
        },
    )
    proc, rows, argvs = cover_real_module(tmp / 'run', mod, env={'GREMLINS_TAGS': 'enterprise'})
    check(
        'tagged coverage: every go call carries the tags the module is mutated under',
        ok=proc.returncode == 0
        and bool(argvs)
        and all('-tags enterprise' in a for a in argvs if a.startswith('test')),
        detail=f'rc={proc.returncode} {argvs} {proc.stdout[-300:]} {proc.stderr[-300:]}',
    )
    blocks = covered_blocks(rows)
    check(
        'tagged coverage: the tagged file is covered and the default build it replaces is absent',
        ok=any(b.startswith('example.com/m/impl_enterprise.go:') for b in blocks)
        and not any(b.startswith('example.com/m/impl_default.go:') for b in blocks),
        detail=f'{rows} {sorted(blocks)}',
    )


def test_runner_quotes_a_failing_suites_output(tmp: Path) -> None:
    """A red suite's own output, and the download's, cannot write a workflow command.

    The lines replayed here are the target repository's, so an annotation-shaped
    one would otherwise reach the runner as this job's annotation.
    """
    go = (
        '#!/bin/sh\ncase "$1" in list | mod) exit 0 ;; esac\n'
        'printf \'%s\\n\' "$*" >>"${GO_LOG}"\n'
        "printf '::error::pwned\\n##[warning]x\\n'\nexit 1\n"
    )
    for mode in ('per-package', 'integration'):
        proc, rows = run_cover_passes(tmp / mode, 'example.com/m', mode, go=go)
        out = proc.stdout + proc.stderr
        lines = out.splitlines()
        check(
            f'quoted suite output ({mode}): the suite says nothing the runner reads as a command',
            ok=proc.returncode == 1
            and rows == []
            and '- ::error::pwned' in lines
            and '- #%23[warning]x' in lines
            and not any(line.startswith('##[') or line == '::error::pwned' for line in lines)
            and any(line.startswith('::error::the test suite does not pass') for line in lines),
            detail=f'rc={proc.returncode} {rows} {lines}',
        )
    # The download prints the target's module paths and the proxy's wording into the
    # same step log, so its own lines are the measured repository's too.
    proc, rows = run_cover_passes(
        tmp / 'download',
        'example.com/m/fast',
        'per-package',
        go=STUB_GO.replace(
            '  mod) exit 0 ;;',
            "  mod) printf '::error::pwned\\n##[warning]x\\n'; exit 0 ;;",
        ),
    )
    lines = (proc.stdout + proc.stderr).splitlines()
    check(
        'quoted download output: go mod download says nothing the runner reads as a command',
        ok=proc.returncode == 0
        and len(rows) == 1
        and '- ::error::pwned' in lines
        and '- #%23[warning]x' in lines
        and not any(line.startswith('##[') or line == '::error::pwned' for line in lines),
        detail=f'rc={proc.returncode} {rows} {lines}',
    )


def test_runner_quotes_the_probes_download_output(tmp: Path) -> None:
    """The concurrency probe's own `go mod download` is the measured repository's output too.

    The probe runs in the plan job, whose step log is the same log, so a module
    whose download prints a command-shaped line would annotate that job.
    """
    src = probe_src()
    check('probe download: choose_workers extracted', ok=bool(src))
    if not src:
        return
    log, state = tmp / 'go.log', tmp / 'solo-passed'
    path = stub_tools(
        tmp / 'bin',
        {
            'go': f'echo "$*" >>"{log}"\n'
            'case "$1" in mod) printf \'::error::pwned\\n##[warning]x\\n\'; exit 1 ;; '
            f'test) [ -e "{state}" ] && exit 1; touch "{state}" ;; esac\nexit 0',
            'gremlins': 'exit 1',
        },
    )
    (tmp / 'mod').mkdir()
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n',
        ],
        cwd=tmp / 'mod',
        env={
            'PATH': path,
            'HOME': str(tmp),
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '60',
            'SEED_ROOT': '.',
            'MODULE_REL': '.',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    lines = (proc.stdout + proc.stderr).splitlines()
    check(
        'probe download: the download says nothing the runner reads as a command, and a failed '
        'one still warns',
        ok=proc.returncode == 0
        and '- ::error::pwned' in lines
        and '- #%23[warning]x' in lines
        and not any(line.startswith('##[') or line == '::error::pwned' for line in lines)
        and any(
            line.startswith('::warning::go mod download failed before the concurrency probe')
            for line in lines
        ),
        detail=f'rc={proc.returncode} {lines}',
    )


def test_runner_quotes_the_tree_copys_diagnostics(tmp: Path) -> None:
    """A tree copy's diagnostics name files of the measured repository, which names them.

    The runner parses `##[` anywhere in a plain line, not only at its start
    (actions/runner ActionCommand.TryParse), so one raw diagnostic quoting such a
    name annotates the plan or run job it was copying for.
    """
    tree, dest = tmp / 'tree', tmp / 'dest'
    (tree / 'pkg').mkdir(parents=True)
    (tree / 'pkg' / 'p.go').write_text('package p\n')
    sock = socket.socket(socket.AF_UNIX)
    sock.bind(str(tree / 's##[error]x'))
    dest.mkdir()
    src, proc = call_shell('copy_tree', str(dest), env={**os.environ, 'SEED_ROOT': str(tree)})
    sock.close()
    check('tree copy: copy_tree extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    lines = (proc.stdout + proc.stderr).splitlines()
    check(
        "tree copy: tar's own diagnostics say nothing the runner reads as a command, and the "
        'copy still lands',
        ok=proc.returncode == 0
        and (dest / 'pkg' / 'p.go').read_text() == 'package p\n'
        and any(line.startswith('- ') and '#%23[' in line for line in lines)
        and not any('##[' in line for line in lines),
        detail=f'rc={proc.returncode} {lines}',
    )
    # Capturing the copy's status turns errexit off for its pipeline, so the function's
    # own return is all that still ends a run on a half-copied tree. A mode-0500
    # directory would not show it: this suite and the container both run as uid 0, which
    # writes through the mode bits, while a destination that is not a directory refuses
    # any uid.
    bad = tmp / 'not-a-directory'
    bad.write_text('')
    _, fail = call_shell('copy_tree', str(bad), env={**os.environ, 'SEED_ROOT': str(tree)})
    fail_lines = (fail.stdout + fail.stderr).splitlines()
    check(
        'tree copy: a destination tar cannot write ends the run, with its reason escaped',
        ok=fail.returncode != 0
        and any(line.startswith('- ') and 'Not a directory' in line for line in fail_lines),
        detail=f'rc={fail.returncode} {fail_lines}',
    )


def test_runner_probe_stops_at_the_run_deadline(tmp: Path) -> None:
    """The concurrency probe is bounded by RUN_DEADLINE, as the coverage and mutation phases are.

    A shard whose plan is missing or refused runs with GREMLINS_WORKERS empty
    (.github/workflows/mutation-gremlins-repo.yaml, the run step's no-shard arm), so
    the probe runs there too: one that outlived the deadline would let the job's own
    cap kill the step before fail()'s error marker and before the `costs` call that
    carries the finished modules' prices into next week's plan.
    """
    src = probe_src()
    check('probe deadline: choose_workers and the deadline helpers extracted', ok=bool(src))
    if not src:
        return
    log, tlog = tmp / 'go.log', tmp / 'timeout.log'
    path = stub_tools(
        tmp / 'bin',
        {
            'go': f'echo "$*" >>"{log}"\ncase "$1" in test) sleep "${{GO_TEST_SLEEP}}" ;; esac\nexit 0',
            'gremlins': 'exit 1',
            # Every phase's bound as the script passed it, which is the whole claim:
            # a `go` stub cannot see the prefix that bounds it.
            'timeout': f'printf "%s\\n" "$*" >>"{tlog}"\nexec /usr/bin/timeout "$@"',
        },
    )
    (tmp / 'mod').mkdir()
    out = tmp / 'out.json'
    phase = out.with_name('out.phase')

    def run(
        deadline: str, sleep: str = '0', role: dict[str, str] | None = None
    ) -> tuple[subprocess.CompletedProcess, float]:
        for stale in (log, tlog, phase):
            stale.unlink(missing_ok=True)
        started = time.monotonic()
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n',
            ],
            cwd=tmp / 'mod',
            env={
                'PATH': path,
                'HOME': str(tmp),
                'WORKERS_MAX': '4',
                'GOMEM_MAX_MB': '3000',
                'GOMEM_SOLO_MB': '12000',
                'PROBE_TIMEOUT': '600',
                'SEED_ROOT': '.',
                'MODULE_REL': '.',
                'OUT': str(out),
                'COVER_PKG': './...',
                'GO_TEST_SLEEP': sleep,
                # What the run step exports when it has no shard plan to read.
                'GREMLINS_WORKERS': '',
                **({'RUN_DEADLINE': deadline} if deadline else {}),
                **(role or {}),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return proc, time.monotonic() - started

    def bounds(cmd: str) -> list[int]:
        """Each bound the script gave CMD, read off the rows the timeout stub logged.

        Every phase runs through the recorder that writes its own exit status, so the
        row is `-k <grace> <bound> <recorder> <record> <cmd>`.
        """
        rows = tlog.read_text().splitlines() if tlog.exists() else []
        row_re = rf'(?:-k 60 )?(\d+) (?:\S*gremlins-phase-record \S+ )?{cmd}'
        return [int(m[1]) for r in rows if (m := re.match(row_re, r))]

    proc, _ = run(str(int(time.time()) - 1))
    check(
        'probe deadline: a deadline already passed probes nothing, exits 124, names the phase it '
        'would have run in its error and records no phase at all, because none started',
        ok=proc.returncode == 124
        and not log.exists()
        and 'run deadline passed at the concurrency probe, phase download' in proc.stdout
        and not phase.exists(),
        detail=f'rc={proc.returncode} out={proc.stdout[-300:]!r} '
        f'phase={phase.read_text() if phase.exists() else "missing"!r}',
    )
    # 65 s is the kill grace the bound leaves inside the deadline plus the 5 s
    # the phases then share.
    proc, took = run(str(int(time.time()) + 65), sleep='60')
    check(
        'probe deadline: a suite still running at the deadline is stopped there, not at '
        'PROBE_TIMEOUT, and the shard exits 124 inside the probe rather than calling the suite red',
        ok=proc.returncode == 124
        and took < 60
        and len(bounds('go test')) == 1
        and 2 <= bounds('go test')[0] <= 5
        and phase.read_text() == 'probe suite\n'
        and 'run deadline passed during the probe suite' in proc.stdout
        and 'suite does not pass on its own' not in proc.stdout,
        detail=f'rc={proc.returncode} {took:.1f}s bounds={bounds("go test")} '
        f'phase={phase.read_text() if phase.exists() else "missing"!r} {proc.stdout[-300:]!r}',
    )
    proc, _ = run(str(int(time.time()) + 120))
    check(
        'probe deadline: every phase, the download included, is bounded by the time left less '
        'the kill grace when that is under PROBE_TIMEOUT',
        ok=proc.returncode == 0
        and len(bounds('go test')) == 3
        and len(bounds('go mod')) == 1
        and all(50 <= b <= 60 for b in bounds('go test') + bounds('go mod') + bounds('gremlins')),
        detail=f'rc={proc.returncode} test={bounds("go test")} mod={bounds("go mod")} '
        f'gremlins={bounds("gremlins")} rows={tlog.read_text() if tlog.exists() else ""!r}',
    )
    solo, pair_a, pair_b = bounds('go test')
    check(
        "probe deadline: the pair's second half takes its own bound, computed after the one-second "
        'stagger, so it cannot outlive the deadline by that second',
        ok=pair_b <= pair_a <= solo and pair_b < solo,
        detail=f'solo={solo} pair={pair_a},{pair_b}',
    )
    proc, _ = run('')
    check(
        'probe deadline: with no deadline every phase, the download included, keeps PROBE_TIMEOUT, '
        'and the mutation run runs no dry run, whose count only the sizing role reads',
        ok=proc.returncode == 0
        and bounds('go test') == [600, 600, 600]
        and bounds('gremlins') == []
        and bounds('go mod') == [600],
        detail=f'rc={proc.returncode} rows={tlog.read_text() if tlog.exists() else ""!r}',
    )
    proc, _ = run('', role={'PLAN_DIR': str(tmp / 'plan'), 'PLAN_DEADLINE': ''})
    check(
        "probe deadline: with no deadline the sizing role's dry run keeps PROBE_TIMEOUT too",
        ok=proc.returncode == 0 and bounds('gremlins') == [600],
        detail=f'rc={proc.returncode} rows={tlog.read_text() if tlog.exists() else ""!r}',
    )


def test_runner_stops_covering_at_the_run_deadline(tmp: Path) -> None:
    """The coverage phase is bounded by RUN_DEADLINE, as the mutation passes are.

    A phase the job's own cap kills takes the step down before the error marker,
    the annotation and the cost record are written, losing the modules queued
    behind it with no trace. Each deadline below is 64 s out, which is the kill
    grace the bound leaves inside the deadline plus the 4 s the phase then gets.
    """
    started = time.monotonic()
    proc, rows = run_cover_passes(
        tmp / 'late',
        'example.com/m/hang example.com/m/fast',
        'per-package',
        env={'RUN_DEADLINE': str(int(time.time()) + 64)},
    )
    took = time.monotonic() - started
    check(
        'coverage deadline: a module still being covered at the deadline stops the phase at 124',
        ok=proc.returncode == 124
        and took < 30
        and 'run deadline passed during the coverage run' in proc.stdout
        and rows == [],
        detail=f'rc={proc.returncode} {took:.1f}s {rows} {proc.stdout[-300:]}',
    )
    proc, rows = run_cover_passes(
        tmp / 'passed',
        'example.com/m/fast',
        'per-package',
        env={'RUN_DEADLINE': str(int(time.time()) - 1)},
    )
    check(
        'coverage deadline: a deadline already passed covers nothing and exits 124',
        ok=proc.returncode == 124
        and rows == []
        and 'does not pass' not in proc.stdout + proc.stderr,
        detail=f'rc={proc.returncode} {rows} {proc.stdout[-300:]} {proc.stderr[-300:]}',
    )
    started = time.monotonic()
    proc, rows = run_cover_passes(
        tmp / 'integration-late',
        'example.com/m/hang',
        'integration',
        env={'RUN_DEADLINE': str(int(time.time()) + 64)},
    )
    took = time.monotonic() - started
    check(
        'coverage deadline: integration mode is bounded by the same deadline',
        ok=proc.returncode == 124
        and took < 30
        and rows == []
        and 'run deadline passed during the coverage run' in proc.stdout,
        detail=f'rc={proc.returncode} {took:.1f}s {rows} {proc.stdout[-300:]}',
    )
    proc, rows = run_cover_passes(tmp / 'unbounded', 'example.com/m/fast', 'per-package')
    check(
        'coverage deadline: with no deadline every package is covered to its end',
        ok=proc.returncode == 0 and [r.split('\t')[1] for r in rows] == ['0.500s'],
        detail=f'rc={proc.returncode} {rows} {proc.stderr[-300:]}',
    )
    started = time.monotonic()
    proc, rows = run_cover_passes(
        tmp / 'download',
        'example.com/m/fast',
        'per-package',
        env={'RUN_DEADLINE': str(int(time.time()) + 64)},
        go=STUB_GO.replace('  mod) exit 0 ;;', '  mod) sleep 20; exit 0 ;;'),
    )
    took = time.monotonic() - started
    check(
        'coverage deadline: a download still running at the deadline stops the module at 124, '
        'not with a warning and an unbounded run behind it',
        ok=proc.returncode == 124
        and took < 30
        and '::error::the run deadline passed during go mod download' in proc.stdout
        and '::warning::go mod download failed' not in proc.stdout
        and rows == [],
        detail=f'rc={proc.returncode} {took:.1f}s {rows} {proc.stdout[-300:]}',
    )
    started = time.monotonic()
    listing = tmp / 'listing'
    proc, rows = run_cover_passes(
        listing,
        'example.com/m/fast',
        'per-package',
        env={'RUN_DEADLINE': str(int(time.time()) + 64)},
        go=STUB_GO.replace(
            '  list) printf', '  list) printf \'%s\\n\' "$*" >>"${GO_LOG}"; sleep 20; printf'
        ),
    )
    took = time.monotonic() - started
    argv = (listing / 'go.log').read_text().splitlines() if (listing / 'go.log').exists() else []
    check(
        'coverage deadline: the coverage phase lists no package of its own, so no listing can '
        'spend the deadline before the bounded run',
        ok=proc.returncode == 0
        and took < 15
        and [r.split('\t')[1] for r in rows] == ['0.500s']
        and not any(a.startswith('list') for a in argv),
        detail=f'rc={proc.returncode} {took:.1f}s {rows} {argv} {proc.stdout[-300:]}',
    )
    phase = tmp / 'late' / 'out.phase'
    check(
        'coverage deadline: a module stopped while covering leaves the phase beside its output, '
        'which the run step records for the shard',
        ok=phase.exists() and phase.read_text() == 'coverage\n',
        detail=phase.read_text() if phase.exists() else f'{phase} missing',
    )
    text = RUNNER.read_text()
    check(
        'coverage deadline: the run carries the phase status out, which the run step reads as '
        'the deadline',
        ok=re.search(r'^set -euo pipefail$', text, re.MULTILINE) is not None
        and re.search(r'^cover_passes "\$\{COVER_DIR\}/passes\.tsv"$', text, re.MULTILINE)
        is not None
        and 'if [ "$rc" -eq 124 ]; then' in REPO_WORKFLOW.read_text(),
    )


def mode_flag_block() -> str:
    """gremlins-run.sh's own mode and timeout flag assembly, which the mode decides."""
    m = re.search(r'^mode_flags=\(\)\n(?:.*\n)*?^fi$', RUNNER.read_text(), re.MULTILINE)
    return m.group(0) if m else ''


# What gremlins-run.sh's top level gives the mutation phase: its private scratch
# (the witness `go` and the dry-run log) and the inventory beside OUT.
RUN_PATHS = (
    'SCRATCH="$(dirname "${OUT}")/scratch"\nmkdir -p "${SCRATCH}"\n'
    'INVENTORY="${OUT%/*}/gremlins-inventory.json"\n'
)

UNLEASH_FUNCS = (
    'stamp_lines',
    'limit_to_deadline',
    'mark_phase',
    'pass_report',
    'pass_outcome',
    'write_manifest',
    'ledger',
    'sha256_of',
    'register_inventory',
    'witness_shim',
    'test_witness',
    'capacity_error',
    'unleash_mutants',
)


def unleash_argv(
    tmp: Path, mode: str, passes: str, floor: str, env: dict[str, str] | None = None
) -> tuple[list[str], str, Path]:
    """Run unleash_mutants over PASSES in MODE; returns the argv per pass, the run and OUT."""
    srcs = [shell_function(fn) for fn in UNLEASH_FUNCS]
    bin_dir = tmp / 'bin'
    bin_dir.mkdir(parents=True)
    log = tmp / 'gremlins.log'
    # Every pass leaves a report, so each one's flags reach gremlins.
    (bin_dir / 'gremlins').write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >>"{log}"\n'
        'out=; prev=\nfor a in "$@"; do\n'
        '  [ "$prev" = --output ] && out="$a"\n  prev="$a"\ndone\n'
        'printf \'{"files":[]}\\n\' >"${out}"\n'
    )
    (bin_dir / 'gremlins').chmod(0o755)
    out = tmp / 'out.json'
    body = (
        f'set -euo pipefail\n{GHA_LOG}{deadline_src()}{"".join(srcs)}\n{RUN_PATHS}'
        f'workers=3 coefficient=9 mode={mode} MUTANT_TIMEOUT_MIN={floor} MODULE_REL=tools\n'
        f'{tag_resolver()}\n'
        f'{mode_flag_block()}\n'
        'POLICY="${timeout_policy_base}-coef${coefficient}"\n'
        f'passes=({passes})\n'
        'unleash_mutants'
    )
    proc = subprocess.run(
        ['bash', '--norc', '--noprofile', '-c', body],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, 'PATH': f'{bin_dir}:/usr/bin:/bin', 'OUT': str(out), **(env or {})},
    )
    calls = log.read_text().splitlines() if log.exists() else []
    return calls, f'rc={proc.returncode} {proc.stdout[-200:]} {proc.stderr[-300:]}', out


def test_runner_hands_each_pass_its_own_profile_and_elapsed(tmp: Path) -> None:
    """What reaches gremlins: the pass's own profile, its own elapsed time and the floor."""
    srcs = [shell_function(fn) for fn in UNLEASH_FUNCS]
    check(
        'pass flags: unleash_mutants, write_manifest, the deadline block, the selection read '
        'and the mode flags extracted from gremlins-run.sh',
        ok=all(srcs) and bool(mode_flag_block()) and bool(deadline_src()) and bool(tag_resolver()),
    )
    if not all(srcs) or not mode_flag_block() or not deadline_src() or not tag_resolver():
        return
    floor = re.search(r'^MUTANT_TIMEOUT_MIN=(\S+)$', RUNNER.read_text(), re.MULTILINE)
    check(
        'pass flags: the floor under a mutant is the time it needs to build and link',
        ok=floor is not None and floor.group(1) == '60s',
        detail=str(floor and floor.group(1)),
    )
    two = "$'/cov/1.profile\\t0.500s' $'/cov/2.profile\\t12.500s'"
    calls, ran, out = unleash_argv(tmp / 'per-package', 'per-package', two, floor.group(1))
    want = [
        (
            'unleash --workers 3 --timeout-coefficient 9 --timeout-min 60s --coverpkg ./... --tags  '
            f'--coverage-profile /cov/{n}.profile --coverage-elapsed {secs} '
            f'--output {out.with_name(f"out-pass-{n}.json")} .'
        )
        for n, secs in ((1, '0.500s'), (2, '12.500s'))
    ]
    check(
        "pass flags: each pass carries its own package's profile and measured time, under the "
        'same coefficient and floor',
        ok=calls == want,
        detail=f'{ran} {calls}',
    )
    rows = (out.with_name('out.json.times')).read_text().splitlines()
    check(
        'pass flags: a start and an end row bound every pass of the record, after the pool, the '
        'launch, the timeout policy its mutants ran under and the pass count undertaken',
        ok=[r.split('\t')[0] for r in rows if r.startswith('#')]
        == ['#passes', '#start', '#end', '#start', '#end']
        and rows[0].split('\t')[1] == '2',
        detail=str(rows[:6]),
    )
    recorded = json.loads(out.with_name('manifest.json').read_text())
    check(
        'pass flags: the manifest names the module, its mode, its timeout policy and every pass '
        'this run produced with its own report',
        ok=recorded
        == {
            'module': 'tools',
            'mode': 'per-package',
            'timeout_policy': 'min60-coef9',
            'passes': [
                {'id': 'pass 1', 'report': 'out-pass-1.json', 'outcome': 'report'},
                {'id': 'pass 2', 'report': 'out-pass-2.json', 'outcome': 'report'},
            ],
        },
        detail=str(recorded),
    )
    # A whole-suite pass measured under the floor is the case the floor would
    # distort: gremlins' own product of 2s x the coefficient is the budget a
    # mutant of it needs, and 60s is 30 times that.
    calls, ran, out = unleash_argv(
        tmp / 'integration', 'integration', "$'/cov/1.profile\\t2s'", floor.group(1)
    )
    check(
        'pass flags: an integration mutant keeps the whole suite own product, with no floor '
        'over it',
        ok=calls
        == [
            (
                'unleash --workers 3 --timeout-coefficient 9 --coverpkg ./... --tags  '
                '--coverage-profile /cov/1.profile --coverage-elapsed 2s --integration '
                f'--output {out.with_name("out-pass-1.json")} .'
            )
        ],
        detail=f'{ran} {calls}',
    )


def merge_passes(tmp: Path, args: list[str], out_name: str = 'folded.json'):
    out = tmp / out_name
    proc = subprocess.run(
        [sys.executable, str(MERGE), '--out', str(out), *args],
        capture_output=True,
        text=True,
        check=False,
    )
    merged = json.loads(out.read_text()) if proc.returncode == 0 and out.exists() else None
    return proc, merged


def test_merge_folds_a_modules_passes(tmp: Path) -> None:
    """A module's passes hold one verdict each; the fold must keep exactly that one.

    Every pass analyses the whole module, so a mutant another pass executed comes
    back NOT COVERED from this one. Keeping the NOT COVERED answer would publish a
    module as uncovered that was measured package by package.
    """
    first = result(
        'example.com/m',
        [
            ('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')]),
            ('b.go', [('NOT COVERED', 'INVERT_LOGICAL')]),
        ],
    )
    second = result(
        'example.com/m',
        [
            (
                'a.go',
                [('NOT COVERED', 'ARITHMETIC_BASE'), ('NOT COVERED', 'CONDITIONALS_BOUNDARY')],
            ),
            ('b.go', [('KILLED', 'INVERT_LOGICAL')]),
        ],
    )
    proc, merged = merge_passes(tmp, manifest(tmp, '.', [first, second]))
    counters = (
        (merged['mutants_killed'], merged['mutants_lived'], merged['mutants_not_covered'])
        if merged
        else ()
    )
    check(
        'fold passes: each mutant keeps the verdict of the pass that executed it',
        ok=proc.returncode == 0
        and merged is not None
        and counters == (2, 1, 0)
        and abs(merged['mutations_coverage'] - 100.0) < 0.001
        and abs(merged['test_efficacy'] - 2 / 3 * 100) < 0.001,
        detail=f'rc={proc.returncode} {counters} {proc.stderr[-300:]}',
    )
    check(
        'fold passes: the module keeps one entry over its whole file list',
        ok=merged is not None
        and [m['dir'] for m in merged['modules']] == ['.']
        and merged['modules'][0]['mutants_killed'] == 2
        and merged['modules'][0]['mode'] == 'per-package'
        and sorted(f['file_name'] for f in merged['files']) == ['a.go', 'b.go'],
        detail=str(merged and merged['modules']),
    )
    skipped = result(
        'example.com/m',
        [
            ('a.go', [('SKIPPED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')]),
            ('b.go', [('NOT COVERED', 'INVERT_LOGICAL')]),
        ],
    )
    proc, merged = merge_passes(tmp, manifest(tmp, '.', [skipped, second]), out_name='skipped.json')
    check(
        'fold passes: a mutant no pass executed keeps SKIPPED over NOT COVERED, counting in '
        'neither',
        ok=proc.returncode == 0
        and merged is not None
        and (merged['mutants_killed'], merged['mutants_not_covered']) == (1, 0)
        and merged['mutants_total'] == 2,
        detail=f'rc={proc.returncode} {merged and merged["mutants_not_covered"]} {proc.stderr[-300:]}',
    )
    both = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    proc, _ = merge_passes(tmp, manifest(tmp, '.', [both, both]), out_name='overlap.json')
    check(
        'fold passes: a mutant two passes executed is refused, since one of the two timed it '
        "by another package's suite",
        ok=proc.returncode != 0
        and 'coverage profiles overlap' in proc.stderr
        and 'a.go 10:3 ARITHMETIC_BASE' in proc.stderr,
        detail=proc.stderr[-400:],
    )
    proc, merged = merge_passes(
        tmp,
        [*manifest(tmp, '.', [first, second]), '--skip-module', 'tools'],
        out_name='skip.json',
    )
    check(
        'fold passes: a skipped module stays named beside a folded one',
        ok=proc.returncode == 0
        and merged is not None
        and [m['dir'] for m in merged['modules']] == ['.'],
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    proc, _ = merge_passes(
        tmp, [*manifest(tmp, '.', [first]), '--skip-module', '.'], out_name='clash.json'
    )
    check(
        'fold passes: a module both run and skipped is refused',
        ok=proc.returncode != 0 and 'either run or skipped' in proc.stderr,
        detail=proc.stderr[-300:],
    )


def test_merge_takes_only_the_reports_the_run_recorded(tmp: Path) -> None:
    """Only the passes the run recorded are merged, and each must have produced its report.

    A glob of the directory merges whatever is lying in it, a report of another
    attempt or of another shard included, and reads a pass whose report never
    arrived as a pass with no mutants. The manifest is the run's own record of
    what it produced, so each of those is an error naming the pass instead of a
    number nobody measured.
    """
    one = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    two = result('example.com/m', [('b.go', [('LIVED', 'INVERT_LOGICAL')])])
    stale = result('example.com/m', [('c.go', [('KILLED', 'INVERT_LOGICAL')] * 5)])
    where = tmp / 'stale'
    args = manifest(where, '.', [one, two])
    (where / 'results' / 'root' / 'gremlins-out-pass-99.json').write_text(json.dumps(stale))
    proc, merged = merge_passes(where, args, out_name='stale.json')
    check(
        'recorded passes: a report no manifest names is merged by nothing, whichever attempt '
        'left it in the directory',
        ok=proc.returncode == 0
        and merged is not None
        and (merged['mutants_killed'], merged['mutants_lived']) == (1, 1)
        and sorted(f['file_name'] for f in merged['files']) == ['a.go', 'b.go'],
        detail=f'rc={proc.returncode} {merged and merged["mutants_killed"]} {proc.stderr[-300:]}',
    )
    where = tmp / 'gone'
    args = manifest(where, '.', [one, two])
    (where / 'results' / 'root' / 'gremlins-out-pass-2.json').unlink()
    proc, _ = merge_passes(where, args, out_name='gone.json')
    check(
        'recorded passes: a recorded pass whose report is gone fails the attempt, naming it',
        ok=proc.returncode != 0 and 'pass 2' in proc.stderr and 'not a regular file' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'empty'
    args = manifest(where, '.', [one, two])
    (where / 'results' / 'root' / 'gremlins-out-pass-2.json').write_text('')
    proc, _ = merge_passes(where, args, out_name='empty.json')
    check(
        'recorded passes: a report truncated to nothing fails the attempt, naming the pass',
        ok=proc.returncode != 0 and 'pass 2' in proc.stderr and 'empty' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'linked'
    args = manifest(where, '.', [one, two])
    report = where / 'results' / 'root' / 'gremlins-out-pass-2.json'
    elsewhere = where / 'elsewhere.json'
    elsewhere.write_text(json.dumps(stale))
    report.unlink()
    report.symlink_to(elsewhere)
    proc, _ = merge_passes(where, args, out_name='linked.json')
    check(
        'recorded passes: a report replaced by a link to another file fails the attempt',
        ok=proc.returncode != 0 and 'pass 2' in proc.stderr and 'not a regular file' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'claimed'
    proc, _ = merge_passes(where, manifest(where, '.', [one, None]), out_name='claimed.json')
    check(
        'recorded passes: a pass that exited without a report beside a pass that reported some '
        'fails the attempt as unmeasured',
        ok=proc.returncode != 0 and 'pass 2' in proc.stderr and 'unmeasured' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'zeros'
    proc, merged = merge_passes(where, manifest(where, '.', [None, None]), out_name='zeros.json')
    check(
        'recorded passes: a module whose every pass exited without a report fails the attempt '
        'instead of merging as zeros',
        ok=proc.returncode != 0 and merged is None and 'unmeasured, not zero' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    both = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    where = tmp / 'renumbered'
    proc, _ = merge_passes(
        where,
        manifest(
            where,
            '.',
            [both, both, two],
            ids=['pass 1', 'pass 10', 'pass 2'],
        ),
        out_name='renumbered.json',
    )
    check(
        'recorded passes: a pass list that is not the `pass 1` .. `pass N` the run undertook to '
        'produce is refused, naming the entry that is out of place',
        ok=proc.returncode != 0 and 'is recorded as' in proc.stderr and 'pass 10' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    where = tmp / 'ten'
    docs = [
        both,
        *(result('example.com/m', [(f'f{n}.go', [('LIVED', 'INVERT_LOGICAL')])]) for n in range(8)),
        both,
    ]
    proc, _ = merge_passes(where, manifest(where, '.', docs), out_name='ten.json')
    check(
        'recorded passes: with ten or more passes the overlap names the pass that produced the '
        'document, by the id its manifest gave it',
        ok=proc.returncode != 0 and 'executed by pass 1 and pass 10' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    (tmp / 'container' / 'docker-runs.log').unlink(missing_ok=True)
    kept = tmp / 'container' / 'results' / '3' / 'gremlins-out-pass-7.json'
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text(json.dumps(stale))
    proc, args = run_container(tmp, {}, slot='3')
    mounts = [a for a in args if a.endswith(':/out') or a.startswith('OUT=')]
    check(
        'recorded passes: the container gives the run a results directory of its own, outside '
        'the checkout it measures, and empties it first',
        ok=proc.returncode == 0
        and mounts == [f'{tmp / "container" / "results" / "3"}:/out', 'OUT=/out/gremlins-out.json']
        and not kept.exists(),
        detail=f'rc={proc.returncode} {mounts} {kept.exists()} {proc.stderr[-300:]}',
    )


# ---------------------------------------------------------------------------
# The structured readers: a Go filename may hold spaces, and its coverage
# profile keeps them (cmd/cover), so every field is read from the right.
# ---------------------------------------------------------------------------


def profile_blocks(path: Path) -> list[tuple[str, tuple[int, int], tuple[int, int], int]]:
    """Every block of a Go coverage profile: its file, its start, its end and its count.

    Read from the right: the count and the statement count are the last two
    fields and the coordinates follow the last ':' of what is left, so a filename
    holding spaces keeps its blocks here too.
    """
    out = []
    for line in path.read_text().splitlines():
        if not line.strip() or line.startswith('mode:'):
            continue
        rest, _, count = line.rpartition(' ')
        rest, _, _statements = rest.rpartition(' ')
        name, _, span = rest.rpartition(':')
        start, _, end = span.partition(',')
        sl, _, sc = start.partition('.')
        el, _, ec = end.partition('.')
        out.append((name, (int(sl), int(sc)), (int(el), int(ec)), int(count)))
    return out


def spaced_module(mod: Path) -> None:
    """A module whose library holds a file with a space in its name, exercised only from app.

    `lib/rate table.go` has two covered blocks whose text up to the first space is
    the same, which is the pair a partition keyed on the first whitespace field
    collapses into one.
    """
    write_module(
        mod,
        {
            'go.mod': 'module example.com/m\n\ngo 1.21\n',
            'lib/lib.go': 'package lib\n\nfunc Add(a, b int) int { return a + b }\n',
            'lib/rate table.go': 'package lib\n\nfunc Rate(n int) int {\n\tif n > 3 {\n'
            '\t\treturn n * 2\n\t}\n\treturn n\n}\n',
            'app/app.go': 'package app\n\nimport "example.com/m/lib"\n\n'
            'func Sum(n int) int { return lib.Add(n, 1) + lib.Rate(n) }\n',
            'app/app_test.go': 'package app\n\nimport "testing"\n\n'
            'func TestSum(t *testing.T) {\n\tif Sum(1) != 3 {\n\t\tt.Fatal("bad")\n\t}\n}\n',
        },
    )


def test_runner_partitions_a_filename_that_holds_a_space(tmp: Path) -> None:
    """Every covered block reaches a pass, whatever the filename holds.

    A partition keyed on the first whitespace-separated field gives two blocks of
    `lib/rate table.go` the same key, drops the second as a duplicate, and a
    mutant in it then comes back NOT COVERED from every pass while its code is
    covered. The owner is the full filename's package for the same reason: keyed
    on the short field it has no `ok` row and every mutant takes the fallback time.
    """
    cov = tmp / 'cov'
    cov.mkdir()
    profile = tmp / 'all.profile'
    profile.write_text(
        'mode: set\n'
        'example.com/m/app/app.go:5.23,5.59 1 1\n'
        'example.com/m/lib/rate table.go:4.2,4.11 1 1\n'
        'example.com/m/lib/rate table.go:5.3,6.1 1 0\n'
        'example.com/m/lib/rate table.go:7.2,7.10 1 1\n'
        'example.com/m/lib/lib.go:3.26,3.40 1 1\n'
    )
    log = tmp / 'all.log'
    log.write_text(
        'ok  \texample.com/m/app\t0.300s\tcoverage: 80.0% of statements\n'
        'ok  \texample.com/m/lib\t2.500s\tcoverage: 90.0% of statements\n'
    )
    src, proc = call_shell(
        'partition_passes',
        str(profile),
        str(log),
        '9.5',
        prelude=f'COVER_DIR={shlex.quote(str(cov))}\n',
    )
    check('spaced partition: partition_passes extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    rows = proc.stdout.splitlines()
    union = {
        f'{name}:{s[0]}.{s[1]},{e[0]}.{e[1]}'
        for row in rows
        for name, s, e, count in profile_blocks(Path(row.split('\t')[0]))
        if count
    }
    want = {
        f'{name}:{s[0]}.{s[1]},{e[0]}.{e[1]}'
        for name, s, e, count in profile_blocks(profile)
        if count
    }
    check(
        'spaced partition: the passes hold every covered block of the module, the second block of '
        'the spaced filename included',
        ok=proc.returncode == 0 and union == want and len(union) == 4,
        detail=f'rc={proc.returncode} missing={sorted(want - union)} extra={sorted(union - want)}',
    )
    owners = {}
    for row in rows:
        path, _, secs = row.partition('\t')
        names = {name for name, *_ in profile_blocks(Path(path))}
        owners[frozenset(names)] = secs
    check(
        'spaced partition: the owning package comes off the whole filename, so the spaced file '
        "is timed by its own package's `ok` row and not by the fallback",
        ok=owners.get(frozenset({'example.com/m/lib/rate table.go', 'example.com/m/lib/lib.go'}))
        == '2.500s'
        and owners.get(frozenset({'example.com/m/app/app.go'})) == '0.300s',
        detail=str(sorted((sorted(k), v) for k, v in owners.items())),
    )


def test_shard_costs_price_a_mutant_of_a_spaced_filename(tmp: Path) -> None:
    """The cost record's own reader keeps a completion whose file holds a space.

    `(?P<file>\\S+?)` loses every completion of such a file, so the file is
    priced from its prior every week however often it is measured.
    """
    rec = tmp / 'spaced.times'
    rec.write_text(
        '#workers\t2\n#launch\t1000.0\n#policy\tmin60-coef6\n#start\t1010.0\n'
        '1010.0\tReusing coverage profile /tmp/gremlins-cov/1.profile (test run took 1s)\n'
        f'1011.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "lib/rate table.go", "1:1")}\n'
        f'1013.0\t{mutant_line("KILLED", "CONDITIONALS_BOUNDARY", "lib/rate table.go", "4:9")}\n'
        f'1016.0\t{mutant_line("LIVED", "ARITHMETIC_BASE", "lib/rate table.go", "5:12")}\n'
        '#end\t1017.0\n'
    )
    out = tmp / 'costs.json'
    proc = run_shard('costs', *cost_argv([('.', rec)]), '--out', str(out))
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        'spaced costs: each completion of a file whose name holds a space is priced under that '
        'whole name',
        ok=doc.get('modules', {}).get('.', {}).get('files')
        == {
            'lib/rate table.go': {
                '4:9 CONDITIONALS_BOUNDARY': [4.0],
                '5:12 ARITHMETIC_BASE': [6.0],
            }
        },
        detail=f'{doc} {proc.stderr[-200:]}',
    )


def test_scope_resolves_the_build_selection_with_a_yaml_parser(tmp: Path) -> None:
    """The build and coverage selection is resolved on the host, by a YAML parser.

    `unleash: # weekly settings` is a valid header whose nested keys an anchored
    text match drops, so the run built the default files and covered the whole
    module while gremlins mutated the tagged build. The config also lives in
    /work inside the container, where the measured suite can rewrite it, so the
    resolved values are passed in rather than parsed there.
    """
    config = tmp / 'central.yaml'
    config.write_text(
        'silent: false\n\n'
        'unleash: # weekly settings\n'
        "  tags: 'enterprise,integration'\n"
        '  coverpkg: ./internal/...\n'
        '  exclude-files:\n'
        "    - '(^|/)main\\.go$'\n"
    )
    out = tmp / 'resolved'
    (tmp / 'config' / '0').mkdir(parents=True)
    proc = subprocess.run(
        [
            sys.executable,
            str(SCOPE),
            '--config',
            str(config),
            '--out-dir',
            str(tmp / 'config'),
            '--slot=.=0',
            '--resolved-output',
            str(out),
            '--',
            '.',
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    resolved = dict(
        line.split('=', 1) for line in (out.read_text().splitlines() if out.exists() else [])
    )
    check(
        'resolved selection: a commented header, a quoted tag list and a restricted coverpkg all '
        'resolve, and reach the job output',
        ok=proc.returncode == 0
        and resolved == {'tags': 'enterprise,integration', 'coverpkg': './internal/...'},
        detail=f'rc={proc.returncode} {resolved} {proc.stderr[-300:]}',
    )
    scope = load_script('gremlins_scope', SCOPE)
    check(
        'resolved selection: a config that sets neither scalar resolves to neither, and a value '
        'of other bytes is refused rather than passed into an argv',
        ok=scope.selection('unleash:\n  threshold:\n    efficacy: 0\n')
        == {'tags': '', 'coverpkg': ''}
        and scope.selection(CENTRAL.read_text()) == {'tags': '', 'coverpkg': ''},
        detail=str(scope.selection(CENTRAL.read_text())),
    )
    for bad in ('x;rm -rf /', 'a\nb', '$(id)'):
        try:
            scope.selection(f'unleash:\n  tags: {bad!r}\n')
            refused = False
        except SystemExit as exc:
            refused = 'outside' in str(exc)
        check(
            f'resolved selection: a tag value of {bad!r} is refused',
            ok=refused,
            detail=f'{bad!r}',
        )
    proc, args = run_container(
        tmp / 'passed', {'GREMLINS_TAGS': 'enterprise', 'GREMLINS_COVERPKG': './internal/...'}
    )
    check(
        'resolved selection: the container hands the measured run the resolved pair, so no parse '
        'of a file in /work decides what gremlins builds',
        ok=proc.returncode == 0
        and 'GREMLINS_TAGS=enterprise' in args
        and 'GREMLINS_COVERPKG=./internal/...' in args,
        detail=f'rc={proc.returncode} {[a for a in args if a.startswith("GREMLINS_")]}',
    )
    calls, ran, _ = unleash_argv(
        tmp / 'argv',
        'per-package',
        "$'/cov/1.profile\\t1s'",
        '60s',
        env={'GREMLINS_TAGS': 'enterprise', 'GREMLINS_COVERPKG': './internal/...'},
    )
    check(
        'resolved selection: every unleash call carries the resolved tags and coverage selection',
        ok=len(calls) == 1
        and '--tags enterprise' in calls[0]
        and '--coverpkg ./internal/...' in calls[0],
        detail=f'{ran} {calls}',
    )
    plan = plan_block()
    check(
        'resolved selection: the sizing dry run and the mutation pass are given one selection, so '
        'the plan prices the mutant set the run executes',
        ok=bool(plan) and '"${unleash_flags[@]}"' in plan,
        detail=plan[:300],
    )


def plan_block() -> str:
    """gremlins-run.sh's own sizing role: what it writes and what it runs to size a module."""
    m = re.search(
        r"^if \[ -n \"\$\{PLAN_DIR:-\}\" \]; then\n  printf 'workers=.*?^fi$",
        RUNNER.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    return m.group(0) if m else ''


def test_runner_records_each_pass_by_the_report_it_left(tmp: Path) -> None:
    """A pass is measured by the document it wrote, not by its stream or its status.

    gremlins v0.8.0's only sign of a pass with no mutant is a log line on the
    stream the measured suite shares (internal/report/report.go:377 "No mutants in
    scope: nothing was tested." and :384-386 "No mutant was tested."), so a child
    printing that line must not certify a zero for a report that went missing; and
    a pass that wrote its report and then exited 19 reported all the same.
    """
    srcs = [shell_function(fn) for fn in UNLEASH_FUNCS]
    check('zero evidence: unleash_mutants and its manifest writers extracted', ok=all(srcs))
    if not all(srcs) or not deadline_src():
        return

    def run(where: Path, body: str) -> tuple[subprocess.CompletedProcess, dict | None]:
        bin_dir = where / 'bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'gremlins').write_text(f'#!/bin/sh\n{body}\n')
        (bin_dir / 'gremlins').chmod(0o755)
        out = where / 'out.json'
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{deadline_src()}{"".join(srcs)}\n{RUN_PATHS}'
                    'workers=1 coefficient=3 mode=per-package MODULE_REL=.\n'
                    'timeout_policy_base=min60\nPOLICY=min60-coef3\n'
                    'unleash_flags=(--coverpkg ./...)\ntimeout_flags=()\nmode_flags=()\n'
                    "passes=($'/cov/1.profile\\t1s')\nunleash_mutants"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, 'PATH': f'{bin_dir}:/usr/bin:/bin', 'OUT': str(out)},
        )
        doc = out.with_name('manifest.json')
        return proc, json.loads(doc.read_text()) if doc.exists() else None

    proc, recorded = run(tmp / 'lost', 'exit 0')
    check(
        'zero evidence: a pass that exits 0 with no report fails the module, naming the pass and '
        'the module, and is on record as unknown in the manifest',
        ok=proc.returncode == 1
        and '::error::mutation pass 1 of module . exited 0 with no report' in proc.stdout
        and recorded is not None
        and [e['outcome'] for e in recorded['passes']] == ['unknown'],
        detail=f'rc={proc.returncode} {recorded} {proc.stdout[-300:]}',
    )
    # A test binary the measured suite runs shares gremlins' stream, so this is
    # the line any child can print.
    proc, recorded = run(
        tmp / 'child',
        "printf '%s\\n' '--- FAIL: TestX' '    x_test.go:9: No results to report.' >&2",
    )
    check(
        "zero evidence: a child diagnostic carrying gremlins' zero phrase cannot certify a "
        'missing report, so the module fails and the pass is unknown',
        ok=proc.returncode == 1
        and 'exited 0 with no report' in proc.stdout
        and recorded is not None
        and [e['outcome'] for e in recorded['passes']] == ['unknown'],
        detail=f'rc={proc.returncode} {recorded} {proc.stdout[-300:]}',
    )
    # v0.8.0's assess returns NoVerdict, exit 19, when nothing was killed or lived
    # and a mutant timed out, errored or was not viable (report.go:308-310), after
    # reportFindings wrote --output: a module whose one package holds only such a
    # mutant reported, so reading 19 as a failure costs it its weekly score.
    nvrc = re.search(r'^NO_VERDICT_RC=(\d+)$', RUNNER.read_text(), re.MULTILINE)
    check(
        "no verdict: the runner carries gremlins' own NoVerdict status, 19 "
        '(internal/execution/execution.go errorMapping)',
        ok=nvrc is not None and nvrc.group(1) == '19',
        detail=str(nvrc and nvrc.group(1)),
    )
    if nvrc is not None:
        nv = tmp / 'no-verdict.json'
        nv.write_text(
            json.dumps(result('example.com/m', [('a.go', [('ERRORED', 'ARITHMETIC_BASE')])]))
        )
        proc, recorded = run(
            tmp / 'no-verdict',
            'for a in "$@"; do case "${last:-}" in --output) o="$a" ;; esac; last="$a"; done\n'
            f'cp \'{nv}\' "$o"\n'
            f'printf \'%s\\n\' "{mutant_line("ERRORED", "ARITHMETIC_BASE", "a.go", "1:2")}"\n'
            f'exit {nvrc.group(1)}',
        )
        check(
            'no verdict: a pass gremlins exits 19 on, having written its report, is on record as '
            'reported and keeps the module measured',
            ok=proc.returncode == 0
            and recorded is not None
            and [e['outcome'] for e in recorded['passes']] == ['report'],
            detail=f'rc={proc.returncode} {recorded} {proc.stdout[-300:]}',
        )

    where = tmp / 'merged'
    args = manifest(where, '.', [None])
    proc, merged = merge_passes(where, args, out_name='zero.json')
    check(
        'zero evidence: the merge refuses an unknown pass as unmeasured, never a zero',
        ok=proc.returncode != 0 and merged is None and 'unmeasured, not zero' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-200:]}',
    )
    where = tmp / 'pending'
    args = manifest(where, '.', [None], outcomes=['pending'])
    proc, merged = merge_passes(where, args, out_name='pending.json')
    check(
        'zero evidence: a pass the ledger recorded no terminal outcome for is unmeasured work, so '
        'the attempt fails instead of publishing it as zero',
        ok=proc.returncode != 0 and 'records no terminal outcome for pass 1' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    repass_ledger(where / 'supervisor' / '..ledger', '#pass\t1\tpending\n')
    proc, _ = merge_passes(where, args, out_name='pending-row.json')
    check(
        'zero evidence: a pass whose one recorded outcome is pending never ran, so the attempt '
        'fails instead of publishing it as zero',
        ok=proc.returncode != 0 and 'has no outcome on record' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )


def test_merge_refuses_a_report_with_no_mutation(tmp: Path) -> None:
    """gremlins writes no report for an empty mutant list (internal/report.newReport).

    So `{"files":[]}` is never a document it wrote, whether or not a sibling pass
    reported mutants.
    """
    some = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    other = result('example.com/m', [('b.go', [('LIVED', 'INVERT_LOGICAL')])])
    empty = result('example.com/m', [])
    where = tmp / 'hollow'
    proc, _ = merge_passes(
        where, manifest(where, '.', [some, empty, other]), out_name='hollow.json'
    )
    check(
        'empty report: a middle report that parses with no mutation at all fails the attempt, '
        'naming the pass',
        ok=proc.returncode != 0 and 'pass 2 reported no mutation at all' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'all-empty'
    proc, merged = merge_passes(
        where, manifest(where, '.', [empty, empty]), out_name='all-empty.json'
    )
    check(
        'empty report: a module whose every pass reported nothing fails the attempt instead of '
        'publishing zero',
        ok=proc.returncode != 0 and merged is None and 'reported no mutation at all' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'sole-empty'
    proc, merged = merge_passes(where, manifest(where, '.', [empty]), out_name='sole-empty.json')
    check(
        'empty report: a sole report of {"files":[]} is refused',
        ok=proc.returncode != 0 and merged is None and 'pass 1 reported no mutation' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )


def test_merge_holds_the_pass_list_to_ordinals_and_the_launch_count(tmp: Path) -> None:
    """The manifest is written inside the measured container, so neither its report
    names nor its length decide what the run undertook."""
    one = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    two = result('example.com/m', [('b.go', [('LIVED', 'INVERT_LOGICAL')])])
    where = tmp / 'swapped'
    args = manifest(
        where,
        '.',
        [one, two],
        names=['gremlins-out-pass-2.json', 'gremlins-out-pass-1.json'],
    )
    proc, merged = merge_passes(where, args, out_name='swapped.json')
    check(
        "ordinals: pass 1 may not name pass 2's document",
        ok=proc.returncode != 0
        and merged is None
        and "pass 1 names 'gremlins-out-pass-2.json', not its own gremlins-out-pass-1.json"
        in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'truncated'
    args = manifest(where, '.', [one, two], launch=3)
    proc, merged = merge_passes(where, args, out_name='truncated.json')
    check(
        'ordinals: a truncated pass list is refused against the launch count',
        ok=proc.returncode != 0
        and merged is None
        and 'lists 2 passes, not the 3 the run undertook at launch' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    where = tmp / 'counted'
    args = manifest(where, '.', [one, two])
    proc, merged = merge_passes(where, args, out_name='counted.json')
    check(
        'ordinals: the same pass list merges when it matches the launch count',
        ok=proc.returncode == 0 and merged is not None and merged['mutants_total'] == 2,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    times = where / 'results' / 'root' / 'gremlins-out.json.times'
    for label, body in (
        ('no #passes row', '#workers\t2\n#launch\t1\n'),
        ('a #passes row only after the first #start', '#start\t1\n#passes\t2\n'),
        ('two #passes rows', '#passes\t2\n#passes\t2\n'),
        ('a #passes row that is not a count', '#passes\t2.0\n'),
    ):
        times.write_text(body)
        proc, merged = merge_passes(where, args, out_name='counted.json')
        check(
            f'ordinals: a times file with {label} gives no launch count, so the merge fails',
            ok=proc.returncode != 0
            and merged is None
            and 'records no single launch pass count' in proc.stderr,
            detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
        )


def test_shard_prices_only_a_measure_under_the_same_timeout_policy(tmp: Path) -> None:
    """A mutant's seconds belong to the budget it ran under.

    An unchanged blob carried samples taken under another floor or coefficient
    into a run that bounds its mutants differently, so a file that timed out under
    one policy was priced as if it had not.
    """
    shard = load_script('gremlins_shard', SHARD)
    for mode, workers in (('per-package', 1), ('per-package', 4), ('integration', 2)):
        floor = re.search(r'^MUTANT_TIMEOUT_MIN=(\S+)$', RUNNER.read_text(), re.MULTILINE)
        _, coef = call_shell('timeout_coefficient', str(workers))
        base = 'suite' if mode == 'integration' else f'min{floor.group(1).rstrip("s")}'
        check(
            f'policy history: policy_of({mode}, {workers}) is the word the runner composes',
            ok=shard.policy_of(mode, workers) == f'{base}-coef{coef.stdout.strip()}',
            detail=f'{shard.policy_of(mode, workers)} vs {base}-coef{coef.stdout.strip()}',
        )
    module = {
        'mode': 'per-package',
        'workers': 1,
        'setup_secs': 10.0,
        'packages': {},
        'files': {
            'a.go': {
                'runnable': 2,
                'prior_secs': 20.0,
                'mutant_prior': 10.0,
                'keys': ['1:1 X', '2:1 X'],
            }
        },
        'blobs': {'a.go': 'a' * 40},
    }
    doc = {'repo': 'r', 'sha': FIXTURE_SHA, 'modules': {'.': module}}
    measures = {'a.go': at({'1:1 X': [3.0], '2:1 X': [4.0]})}
    for label, policy, want_cost in (
        ('the policy it runs under', shard.policy_of('per-package', 1), 'measured'),
        ('another coefficient', shard.policy_of('per-package', 4), 'prior'),
        ('no policy at all (a legacy record)', None, 'prior'),
    ):
        record = {'files': measures, 'setup_secs': 10.0}
        if policy is not None:
            record['timeout_policy'] = policy
        history = {'repo': 'r', 'modules': {'.': record}}
        import contextlib
        import io

        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            plan, warnings = shard.assign(doc, history)
        texts = [workflow_commands.render(w) for w in warnings]
        f = plan['modules']['.']['files']['a.go']
        check(
            f'policy history: a history measured under {label} prices {want_cost}',
            ok=f['cost'] == want_cost
            and (
                want_cost == 'measured'
                or any(
                    'timeout policy' in text and 'priced from their priors' in text
                    for text in texts
                )
            ),
            detail=f'{f} {texts}',
        )


def test_merge_shards_reads_an_older_shard_document(tmp: Path) -> None:
    """A replay of a recorded attempt must aggregate, not raise.

    Shard documents written before the timeout-policy row existed hold no key for
    it, and `acc[key] += m[key]` on a module present in two of them raised
    KeyError, as did a module in one shard reaching result_doc.
    """
    merge = load_script('gremlins_merge_shards', MERGE)

    def legacy(dir_: str, killed: int, lived: int) -> dict:
        """One module's row as a shard wrote it before the policy existed."""
        return {
            'dir': dir_,
            'go_module': 'example.com/m',
            'mutants_total': killed + lived,
            'mutants_killed': killed,
            'mutants_lived': lived,
            'mutants_not_covered': 0,
            'mutants_not_viable': 0,
            'mutants_timed_out': 0,
            'dropped_nested_mutations': 0,
            'mode': 'per-package',
        }

    first = {
        **result(
            'example.com/m',
            [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'INVERT_LOGICAL')])],
        ),
        'modules': [legacy('.', 1, 1)],
    }
    second = {
        **result('example.com/m', [('b.go', [('KILLED', 'ARITHMETIC_BASE')])]),
        'modules': [legacy('.', 1, 0), legacy('tools', 1, 0)],
    }
    try:
        merged = merge.merge_shards([first, second])
        why = ''
    except Exception as exc:
        merged, why = None, repr(exc)
    rows = {m['dir']: m for m in (merged or {}).get('modules', [])}
    check(
        'legacy shards: an attempt recorded before the timeout-policy row aggregates, every '
        'module reading as the policy those runs had',
        ok=merged is not None
        and rows.get('.', {}).get('mutants_killed') == 2
        and rows.get('.', {}).get('mutants_lived') == 1
        and rows.get('tools', {}).get('mutants_killed') == 1
        and rows.get('.', {}).get('timeout_policy') == merge.ABSENT_POLICY
        and rows.get('tools', {}).get('timeout_policy') == merge.ABSENT_POLICY
        and merged['timeout_policy'] == merge.ABSENT_POLICY
        and merged['mutants_killed'] == 2,
        detail=f'{why} {rows}',
    )
    thin = {
        **result('example.com/m', [('c.go', [('KILLED', 'ARITHMETIC_BASE')])]),
        'modules': [{'dir': 'thin', 'go_module': 'example.com/m/thin'}],
    }
    try:
        merged = merge.merge_shards([thin])
        why = ''
    except Exception as exc:
        merged, why = None, repr(exc)
    check(
        'legacy shards: a module row missing every counter counts nothing rather than raising, '
        'so one unreadable row cannot lose a whole attempt',
        ok=merged is not None
        and merged['modules'][0]['mutants_killed'] == 0
        and merged['modules'][0]['timeout_policy'] == merge.ABSENT_POLICY
        and merged['modules'][0]['mode'] == 'per-package',
        detail=f'{why} {merged and merged["modules"]}',
    )


def test_merge_names_a_policy_mixture_by_its_mapping(tmp: Path) -> None:
    """Two weeks that exchange budgets between modules must not share a baseline.

    Both weeks read as `mixed`, so the tracker's trend and its
    `mutation-regression` label compared across the change.
    """
    merge = load_script('gremlins_merge_shards', MERGE)
    aggregate = gremlins_aggregate
    one = [
        {'dir': '.', 'timeout_policy': 'min60-coef3', 'mode': 'per-package'},
        {'dir': 'tools', 'timeout_policy': 'min60-coef12', 'mode': 'per-package'},
    ]
    two = [
        {'dir': '.', 'timeout_policy': 'min60-coef12', 'mode': 'per-package'},
        {'dir': 'tools', 'timeout_policy': 'min60-coef3', 'mode': 'per-package'},
    ]
    first, second = merge.policy_identifier(one), merge.policy_identifier(two)
    check(
        'policy identifier: two weeks whose modules swapped coefficients carry different '
        'identifiers, each naming its own mapping',
        ok=first != second
        and first == 'mixed[.=min60-coef3;tools=min60-coef12]'
        and second == 'mixed[.=min60-coef12;tools=min60-coef3]',
        detail=f'{first!r} {second!r}',
    )
    check(
        'policy identifier: one policy over every module is still that one word',
        ok=merge.policy_identifier([{'dir': '.', 'timeout_policy': 'min60-coef3'}])
        == 'min60-coef3',
    )
    weeks = []
    for rows in (one, two):
        doc = {
            'test_efficacy': 50.0,
            'mutations_coverage': 100.0,
            'mutants_killed': 1,
            'mutants_lived': 1,
            'mutants_total': 2,
            'timeout_policy': merge.policy_identifier(rows),
            'files': [],
        }
        weeks.append(aggregate.aggregate([doc])['timeout_policy'])
    check(
        'policy identifier: the attempt-level identifier is the one its merged result carries, so '
        'the trend and the regression label compare only weeks of the same mapping',
        ok=weeks == [first, second],
        detail=str(weeks),
    )


def test_shard_records_a_build_only_cost_record(tmp: Path) -> None:
    """A job that built the tool and measured nothing still knows what the build cost.

    Every shard of the next run pays that build, so a run whose modules all
    stopped before their `.times` must not drop it, and a run that measured no
    build keeps the last estimate.
    """
    out = tmp / 'costs.json'
    proc = run_shard('costs', '--build-secs', '930', '--out', str(out))
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        'build-only costs: a job with no module measured records the build it paid for',
        ok=proc.returncode == 0 and doc == {'job': {'build_secs': 930.0}, 'modules': {}},
        detail=f'rc={proc.returncode} {doc} {proc.stderr[-200:]}',
    )
    art = tmp / 'artifacts' / 'gremlins-r-1-shard1'
    art.mkdir(parents=True)
    (art / 'meta.json').write_text(
        json.dumps({'repo': 'r', 'attempt': '1', 'shard': '1', 'shards': '1'})
    )
    (art / 'gremlins-costs.json').write_text(json.dumps(doc))
    shard = load_script('gremlins_shard', SHARD)
    built = shard.history('r', tmp / 'artifacts', None, None, **history_args(tmp / 'artifacts'))
    check(
        'build-only costs: the history a build-only run leaves is still a history, carrying that '
        'measure for the next plan',
        ok=built is not None and built['build_secs'] == 930.0,
        detail=str(built),
    )
    previous = tmp / 'previous.json'
    previous.write_text(
        json.dumps({'repo': 'r', 'modules': {}, 'build_secs': 840.0, 'slowdown': None})
    )
    (art / 'gremlins-costs.json').write_text(json.dumps({'modules': {}}))
    kept = shard.history('r', tmp / 'artifacts', previous, None, **history_args(tmp / 'artifacts'))
    check(
        'build-only costs: a run that measured no build keeps the last estimate rather than '
        'planning as if the build were free',
        ok=kept is not None and kept['build_secs'] == 840.0,
        detail=str(kept),
    )
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'r',
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'files': {'a.go': {'runnable': 1}},
                        'blobs': {'a.go': 'a' * 40},
                    }
                },
            }
        )
    )
    (art / 'gremlins-costs.json').write_text(
        json.dumps(
            {
                'modules': {
                    '.': {
                        'setup_secs': 100.0,
                        'files': {'a.go': {'1:1 X': [10.0]}},
                        'timeout_policy': under('per-package', 1),
                    }
                }
            }
        )
    )
    priced = shard.history(
        'r', tmp / 'artifacts', previous, plan, **history_args(tmp / 'artifacts')
    )
    check(
        'build-only costs: a run whose plan names a module with blobs keeps that estimate too, '
        'which is the week the next run has a build to charge each shard',
        ok=priced is not None and priced['build_secs'] == 840.0,
        detail=str(priced),
    )


def test_smoke_asserts_a_killed_mutation_in_its_fixture(tmp: Path) -> None:
    """The smoke run's verdict comes from the result document, not from a log line.

    A log holding `KILLED: 0` satisfies a grep for KILLED and any byte satisfies a
    size test, so the job could pass having killed nothing.
    """
    src = re.search(
        r'^assert_killed\(\) \{\n.*?^\}$',
        (HERE / 'gremlins-smoke.sh').read_text(),
        re.MULTILINE | re.DOTALL,
    )
    check('smoke assert: assert_killed extracted from gremlins-smoke.sh', ok=src is not None)
    if src is None:
        return

    def mutation(status: str, file: str) -> dict:
        return {'file_name': file, 'mutations': [{'status': status, 'type': 'ARITHMETIC_BASE'}]}

    cases = (
        ('a document with no killed mutant', {'mutants_killed': 0, 'files': []}, False),
        (
            'a count that disagrees with the mutations it lists',
            {'mutants_killed': 2, 'files': [mutation('KILLED', 'calc.go')]},
            False,
        ),
        (
            'a killed mutant in another file only',
            {'mutants_killed': 1, 'files': [mutation('KILLED', 'other.go')]},
            False,
        ),
        (
            'a kill in recalc.go does not satisfy the calc.go fixture, so a kill there',
            {'mutants_killed': 1, 'files': [mutation('KILLED', 'recalc.go')]},
            False,
        ),
        (
            'a fractional killed count is refused, so 1.9 beside two listed kills',
            {
                'mutants_killed': 1.9,
                'files': [mutation('KILLED', 'calc.go'), mutation('KILLED', 'calc.go')],
            },
            False,
        ),
        (
            'a fractional killed count is refused, so 1.9 beside one listed kill',
            {'mutants_killed': 1.9, 'files': [mutation('KILLED', 'calc.go')]},
            False,
        ),
        (
            "the fixture's own mutant, killed",
            {'mutants_killed': 1, 'files': [mutation('KILLED', 'calc.go')]},
            True,
        ),
        (
            "the fixture's own mutant, killed under a ./ prefix",
            {'mutants_killed': 1, 'files': [mutation('KILLED', './calc.go')]},
            True,
        ),
    )
    for n, (label, doc, want) in enumerate(cases):
        path = tmp / f'out-{n}.json'
        path.write_text(json.dumps(doc))
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                    f'CONSUMER_IMAGE=golang:1.26\n{src.group(0)}\nassert_killed "$1"'
                ),
                'bash',
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            f'smoke assert: {label} is {"accepted" if want else "refused"}',
            ok=(proc.returncode == 0) == want and (want or '::error::' in proc.stdout),
            detail=f'rc={proc.returncode} {proc.stdout[-200:]}',
        )
    forged_jq = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                f'CONSUMER_IMAGE=golang:1.26\n{src.group(0)}\nassert_killed "$1"'
            ),
            'bash',
            str(tmp / f'out-{len(cases) - 1}.json'),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': stub_tools(
                tmp / 'jq-forged-bin', {'jq': "printf '##[error]FORGED jq err\\n' >&2\nexit 5"}
            )
        },
    )
    forged, raw = forged_lines(forged_jq.stdout + forged_jq.stderr)
    check(
        "smoke assert: jq's own diagnostic is escaped and the document is refused",
        ok=forged_jq.returncode == 1 and len(forged) == 1 and not raw,
        detail=f'rc={forged_jq.returncode} {forged_jq.stdout[-200:]} {forged_jq.stderr[-200:]}',
    )
    empty = tmp / 'empty.json'
    empty.write_text('')
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                f'CONSUMER_IMAGE=golang:1.26\n{src.group(0)}\nassert_killed "$1"'
            ),
            'bash',
            str(empty),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'smoke assert: an empty document is refused, naming the image it ran under',
        ok=proc.returncode == 1 and 'no result document under golang:1.26' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-200:]}',
    )


def test_smoke_pins_the_releases_per_mutant_line_against_the_shard_pattern(tmp: Path) -> None:
    """The pinned release's own console line is read with gremlins-shard.py COMPLETION.

    Every per-mutant time the cost model prices is read through that pattern, and every
    other assertion about it in this repository is made against a fixture this suite
    composes, so a release that renames a status or moves the position past the pattern
    zeroes the model with nothing turning red. The smoke job runs the pinned binary with a
    daemon, which makes its log the one place a real line can be matched.
    """
    text = (HERE / 'gremlins-smoke.sh').read_text()
    srcs = [
        re.search(rf'^{fn}\(\) \{{\n.*?^\}}$', text, re.MULTILINE | re.DOTALL)
        for fn in ('emit_completion_probe', 'assert_completion_line')
    ]
    check(
        'smoke format: emit_completion_probe and assert_completion_line extracted from '
        'gremlins-smoke.sh',
        ok=all(srcs),
    )
    check(
        'smoke format: the in-package pass of the smoke run is what the pattern is read against',
        ok='assert_completion_line "${work}/unleash.log" || exit 1' in text,
        detail=str([line for line in text.splitlines() if 'assert_completion_line' in line]),
    )
    if not all(srcs):
        return
    body = '\n'.join(m.group(0) for m in srcs)
    killed = 'calc.go:Over:CONDITIONALS_BOUNDARY#1'
    cases = (
        (
            "v0.8.0's own line, the mutant id appended",
            f'{mutant_line("KILLED", "CONDITIONALS_BOUNDARY", "calc.go", "3:31", decl="Over")}\n',
            True,
        ),
        (
            "v0.7.0's line, the same without an id tail",
            mutant_line(
                'KILLED', 'CONDITIONALS_BOUNDARY', 'calc.go', '3:31', decl='Over', with_id=False
            )
            + '\n',
            True,
        ),
        (
            'a status the release renamed',
            f'{mutant_line("DESTROYED", "CONDITIONALS_BOUNDARY", "calc.go", "3:31", decl="Over")}\n',
            False,
        ),
        (
            'a line whose position moved behind the id',
            mutant_line(
                'KILLED', 'CONDITIONALS_BOUNDARY', 'calc.go', '3:31', decl='Over', with_id=False
            ).replace(':3:31', f' [{killed}] 3:31')
            + '\n',
            False,
        ),
        (
            'a per-mutant line for another file only',
            f'{mutant_line("KILLED", "ARITHMETIC_BASE", "lib/add.go", "5:11", decl="Add")}\n',
            False,
        ),
        ('a pass that printed no per-mutant line at all', 'Gathering coverage... done\n', False),
    )
    for n, (label, log, want) in enumerate(cases):
        path = tmp / f'unleash-{n}.log'
        path.write_text(log)
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                    f'SCRIPTS_DIR={shlex.quote(str(HERE))}\n{body}\nassert_completion_line "$1"'
                ),
                'bash',
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            f'smoke format: {label} is {"accepted" if want else "refused"}',
            ok=(proc.returncode == 0) == want
            and (want or 'do not match scripts/gremlins-shard.py COMPLETION' in proc.stdout),
            detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
        )
    job = (workflow_jobs(HERE.parent / '.github' / 'workflows' / 'self-ci.yaml') or {}).get(
        'gremlins-smoke'
    ) or {}
    pythons = [
        (st.get('with') or {}).get('python-version')
        for st in (job.get('steps') or [])
        if str(st.get('uses') or '').startswith('actions/setup-python@')
    ]
    check(
        'smoke format: the smoke job sets up the interpreter the pattern owner runs under',
        ok=pythons == ['3.15'],
        detail=str(pythons),
    )


def test_runner_classifies_an_expiry_by_the_clock(tmp: Path) -> None:
    """Which bound a phase is given is the clock's to choose; whether its timer fired is not.

    A phase is bounded by the lesser of its own cap and what is left of the
    deadline, and an expiry under the deadline's bound ends the module while one
    under the phase's own cap only warns. The clock decides that selection and
    nothing else: test_runner_classifies_a_phase_from_the_timer_that_fired owns
    what a status means once a bound is in place.
    """
    src = deadline_src()
    check('expiry: the deadline block extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    # seconds_left reads `date +%s`, so a stub pins the clock: a real second
    # boundary between `now` and that read would move the bound by one.
    now = int(time.time())
    clock = tmp / 'clock-bin'
    clock.mkdir()
    (clock / 'date').write_text(
        f'#!/bin/sh\nif [ "$*" = +%s ]; then echo {now}; exit 0; fi\nexec {shutil.which("date")} "$@"\n'
    )
    (clock / 'date').chmod(0o755)
    for label, deadline, want in (
        ('the deadline less the kill grace, when that is the shorter bound', str(now + 600), 540),
        ('no bound at all with no deadline to read', '', 0),
        ('refused under 3 s left, where `timeout 0` is no bound', str(now + 61), -1),
    ):
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -uo pipefail\n{GHA_LOG}{src}{shell_function("limit_to_deadline")}\n'
                    'limit_to_deadline || { printf "refused\\n"; exit 0; }\n'
                    'printf "%s\\n" "${limit[*]}"'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={
                'PATH': f'{clock}:{os.environ["PATH"]}',
                **({'RUN_DEADLINE': deadline} if deadline else {}),
            },
        )
        got = proc.stdout.strip()
        if want < 0:
            ok = got == 'refused'
        elif want == 0:
            ok = got.startswith('/tmp/gremlins-phase-record ') and 'timeout' not in got
        else:
            ok = (
                re.match(rf'^timeout -k 60 {want} /tmp/gremlins-phase-record \S+$', got) is not None
            )
        check(
            f'expiry: a phase is bounded by {label}', ok=ok, detail=f'{got!r} {proc.stderr[-200:]}'
        )
    # The sizing role bounds its phases by PLAN_DEADLINE, the probe download included.
    probe = probe_src()
    tlog = tmp / 'timeout.log'
    path = stub_tools(
        tmp / 'plan-bin',
        {
            'go': 'exit 0',
            'gremlins': 'exit 1',
            'timeout': f'printf "%s\n" "$*" >>"{tlog}"\nexec /usr/bin/timeout "$@"',
        },
    )
    (tmp / 'plan-mod').mkdir()
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            f'set -euo pipefail\n{GHA_LOG}{probe}\nchoose_workers',
        ],
        cwd=tmp / 'plan-mod',
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': path,
            'HOME': str(tmp),
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '600',
            'SEED_ROOT': '.',
            'MODULE_REL': '.',
            'COVER_PKG': './...',
            'PLAN_DIR': str(tmp),
            'PLAN_DEADLINE': str(now + 180),
        },
    )
    rows = tlog.read_text().splitlines() if tlog.exists() else []
    bounded = [
        int(m[1])
        for r in rows
        if (m := re.match(r'-k 60 (\d+) \S*gremlins-phase-record \S+ go mod', r))
    ]
    check(
        'expiry: the sizing role bounds its probe download by PLAN_DEADLINE, as the mutation '
        'role bounds it by RUN_DEADLINE',
        ok=proc.returncode == 0 and len(bounded) == 1 and 100 <= bounded[0] <= 120,
        detail=f'rc={proc.returncode} {rows} {proc.stdout[-200:]}',
    )


def test_container_bounds_its_whole_invocation_and_kills_what_it_launched(tmp: Path) -> None:
    """Every docker operation of the host script ends inside the deadline.

    A module admitted with seconds left could start an unbounded image pull, and a
    cold install could spend five 900-second attempts plus backoff: the job's own
    cap then killed the host before it recorded the module's stop and the costs of
    the modules before it. `docker run` without a terminal also leaves its
    container to the daemon when the client is killed, so the container it
    launched is recorded and killed by id.
    """
    work = tmp / 'bound'
    sha = container_layout(work, '.', '0')
    (work / 'scripts').mkdir(parents=True, exist_ok=True)
    calls = work / 'docker.log'
    stub = (
        f'printf "%s\n" "$*" >>"{calls}"\n'
        'case "$1" in\n'
        '  kill) exit "${KILL_EXIT:-0}" ;;\n'
        '  ps)\n'
        '    [ -z "${PS_OUT:-}" ] || printf "%s\n" "${PS_OUT}"\n'
        '    exit 0\n'
        '    ;;\n'
        '  pull)\n'
        '    sleep "${PULL_SLEEP:-0}"\n'
        # A pull client the host OOM-killer or another process KILLs, budget left.
        '    [ -z "${PULL_SELF_KILL:-}" ] || kill -9 $$\n'
        # The patch tag is this module's own go.mod line, the minor tag the fallback.
        '    case "$2" in\n'
        '      *.*.*) exit "${PULL_PATCH_EXIT:-0}" ;;\n'
        '      *) exit "${PULL_MINOR_EXIT:-0}" ;;\n'
        '    esac\n'
        '    ;;\n'
        '  run)\n'
        '    cid=; prev=\n'
        '    for a in "$@"; do [ "$prev" = --cidfile ] && cid="$a"; prev="$a"; done\n'
        # docker refuses a cidfile that already exists, as the real client does.
        '    if [ -n "$cid" ] && [ -e "$cid" ]; then echo "Container ID file found" >&2; exit 125; fi\n'
        '    case " $* " in *" go install "*)\n'
        '      [ -z "$cid" ] || printf "b0b0b0b0b0b0\n" >"$cid"\n'
        '      n=$(cat build.count 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" >build.count\n'
        '      for a in "$@"; do case "$a" in *:/out) d="${a%:/out}" ;; esac; done\n'
        '      [ -z "${BUILD_PARTIAL:-}" ] || { printf partial >"$d/gremlins"; chmod 0755 "$d/gremlins"; }\n'
        '      [ "$n" -gt "${BUILD_KILLED_ATTEMPTS:-0}" ] || kill -9 $$\n'
        '      sleep "${BUILD_SLEEP:-0}" </dev/null >/dev/null 2>&1\n'
        '      [ "${BUILD_EXIT:-0}" = 0 ] || exit "${BUILD_EXIT}"\n'
        '      : >"$d/gremlins"; chmod 0755 "$d/gremlins"\n'
        '      exit 0 ;;\n'
        '    esac\n'
        '    [ -z "$cid" ] || printf "deadbeefcafe\n" >"$cid"\n'
        # A container that ignores the TERM sleeps on in one-second steps, so
        # only the step the signal lands in ends and the status is the exit
        # below: that is the shape timeout has to escalate its -k KILL against.
        '    if [ -n "${RUN_IGNORE_TERM:-}" ]; then\n'
        '      trap "" TERM\n'
        '      i=0\n'
        '      while [ "$i" -lt "${RUN_SLEEP:-0}" ]; do sleep 1; i=$((i + 1)); done\n'
        '    else\n'
        '      sleep "${RUN_SLEEP:-0}"\n'
        '    fi\n'
        '    exit "${RUN_EXIT:-0}"\n'
        '    ;;\n'
        'esac\n'
        'exit 0\n'
    )
    path = stub_tools(
        tmp / 'bound-bin',
        {
            'docker': stub,
            'nproc': 'echo 4',
            # A host directory or a tree extraction slow enough to outlive the deadline.
            'rm': '[ "$1" != -rf ] || sleep "${RM_SLEEP:-0}"\nexec /usr/bin/rm "$@"',
            'tar': 'sleep "${TAR_SLEEP:-0}"\nexec /usr/bin/tar "$@"',
        },
    )
    env = {
        'PATH': path,
        'GREMLINS_VERSION': 'v1.2.3',
        'GREMLINS_BUILD_GO_VERSION': '1.27.4',
        'PROBE_TIMEOUT': '600',
        'JOB_TIMEOUT_MINUTES': '350',
        'PLANNED_SHA': sha,
    }

    def run(extra: dict[str, str]) -> tuple[subprocess.CompletedProcess, float]:
        calls.unlink(missing_ok=True)
        (work / 'build.count').unlink(missing_ok=True)
        started = time.monotonic()
        proc = subprocess.run(
            ['bash', str(CONTAINER), '.', '0', 'run'],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env={**env, **extra},
        )
        return proc, time.monotonic() - started

    proc, took = run({'RUN_DEADLINE': str(int(time.time()) + 65), 'PULL_SLEEP': '30'})
    rows = calls.read_text().splitlines() if calls.exists() else []
    check(
        'host bound: a pull that would outlive the deadline is cut at it, and the module reports '
        'the deadline to the run loop rather than a pull failure',
        ok=proc.returncode == 124 and took < 30 and any(r.startswith('pull') for r in rows),
        detail=f'rc={proc.returncode} {took:.1f}s {rows} {proc.stdout[-300:]}',
    )
    proc, took = run({'RUN_DEADLINE': str(int(time.time()) + 65), 'RUN_SLEEP': '30'})
    rows = calls.read_text().splitlines() if calls.exists() else []
    killed = [r for r in rows if r.startswith('kill ')]
    check(
        'host bound: a module run the deadline cuts short returns 124 and the container it '
        'launched is killed by the id it recorded',
        ok=proc.returncode == 124
        and took < 30
        and killed == ['kill deadbeefcafe']
        and not (work / 'gremlins-run-0.cid').exists(),
        detail=f'rc={proc.returncode} {took:.1f}s killed={killed} rows={rows[-3:]}',
    )
    proc, _ = run({'RUN_DEADLINE': str(int(time.time()) - 1)})
    check(
        'host bound: a module admitted with nothing left runs no container at all',
        ok=proc.returncode == 124
        and not any(
            r.startswith('run ') for r in (calls.read_text().splitlines() if calls.exists() else [])
        ),
        detail=f'rc={proc.returncode} {calls.read_text() if calls.exists() else ""!r}',
    )
    proc, took = run({})
    check(
        'host bound: with no deadline the module runs under its own cap, as the plan job has no '
        'RUN_DEADLINE to read',
        ok=proc.returncode == 0,
        detail=f'rc={proc.returncode} {proc.stdout[-200:]} {proc.stderr[-200:]}',
    )
    proc, _ = run({'RUN_DEADLINE': str(int(time.time()) + 3600), 'RUN_EXIT': '137'})
    rows = calls.read_text().splitlines() if calls.exists() else []
    check(
        'host bound: a mutant the cgroup OOM-killer reaps with the deadline hours away keeps the '
        "module's own 137, instead of the run loop charging it to a clock it never ran out, and "
        'the container that client left is reaped by its id',
        ok=proc.returncode == 137
        and 'the deadline stopped module' not in proc.stdout
        and [r for r in rows if r.startswith('kill ')] == ['kill deadbeefcafe']
        and not (work / 'gremlins-run-0.cid').exists(),
        detail=f'rc={proc.returncode} rows={rows[-3:]} {proc.stdout[-300:]}',
    )
    proc, _ = run({'RUN_DEADLINE': str(int(time.time()) + 3600), 'PULL_SELF_KILL': '1'})
    check(
        'host bound: pull clients KILLed from outside with an hour left keep their own 137 and '
        'are reported as a failed pull, not as the deadline expiring',
        ok=proc.returncode == 137
        and 'expired' not in proc.stdout
        and 'failed (exit 137)' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    # The same classifier, twice under a deadline 6 s out with a 2 s grace: the real -k
    # escalation kills the recorder with the operation, leaving no status recorded, and an
    # outside KILL of the operation alone leaves the recorder to write its 137.
    escalation = (
        'role=run\nHOST_KILL_GRACE=2\nRUN_DEADLINE=$(($(date +%s) + 6))\n'
        f'BOUND_REC={str(tmp / "bound.rec")!r}\n'
        f'BOUND_RECORDER={str(tmp / "bound-record")!r}\n'
        + ''.join(
            shell_function_of(CONTAINER, fn)
            for fn in (
                'host_left',
                'bound_cap',
                'emit_bound_recorder',
                'bounded',
                'bound_fired',
                'bound_expired',
            )
        )
        + 'emit_bound_recorder >"${BOUND_RECORDER}"\nchmod 0755 "${BOUND_RECORDER}"\n'
        + 'classify() {\n  rc=0\n  bounded 600 sh -c "$1" || rc=$?\n'
        '  if bound_expired "${rc}"; then printf "deadline %s\\n" "${rc}"; '
        'else printf "own %s\\n" "${rc}"; fi\n}\n'
        "classify 'kill -9 $$'\n"
        't0=$(date +%s)\n'
        'classify \'trap "" TERM; i=0; while [ "$i" -lt 20 ]; do sleep 1; i=$((i + 1)); done\'\n'
        'printf "escalation %s\\n" "$(($(date +%s) - t0))"\n'
    )
    # The shell times the escalation itself, and its output goes to files: timeout's
    # KILL reaches the loop's own children on some hosts and not others, and reading
    # through a pipe measures how long a surviving one holds it open, not the bound.
    out_path, err_path = tmp / 'escalation.out', tmp / 'escalation.err'
    started = time.monotonic()
    with out_path.open('w') as out, err_path.open('w') as err:
        esc = subprocess.run(['bash', '-c', escalation], stdout=out, stderr=err, check=False)
    took = time.monotonic() - started
    rows = out_path.read_text().splitlines()
    tail = rows[2].removeprefix('escalation ') if len(rows) == 3 else ''
    seconds = int(tail) if tail.isdigit() else -1
    check(
        "host bound: the 137 of timeout's own -k KILL, landing inside the grace a deadline-derived "
        'bound left unused, is the deadline, and an outside KILL before that grace is the '
        "operation's own (a 2 s grace, the real escalation)",
        ok=rows[:2] == ['own 137', 'deadline 137'] and 2 <= seconds <= 10 and took < 60,
        detail=f'rc={esc.returncode} {rows} {err_path.read_text()[-200:]!r} {took:.1f}s',
    )
    shutil.rmtree(work / 'gremlins-bin', ignore_errors=True)
    proc, _ = run({'BUILD_KILLED_ATTEMPTS': '5', 'BUILD_PARTIAL': '1', 'READBACK_SLEEP': '0'})
    check(
        'host bound: an install whose every attempt is KILLed from outside exits with that 137 '
        'after its retries are exhausted, rather than a flat 1',
        ok=proc.returncode == 137 and '(exhausted, last exit 137)' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    check(
        'host lifecycle: a build attempt killed after writing part of the binary leaves nothing at '
        'the published path, and no staging directory behind',
        ok=not (work / 'gremlins-bin' / 'gremlins').exists()
        and not list(work.glob('gremlins-bin.tmp-*')),
        detail=f'{sorted(p.name for p in work.iterdir())}',
    )
    shutil.rmtree(work / 'gremlins-bin', ignore_errors=True)
    (work / 'gremlins-build-run-0.cid').unlink(missing_ok=True)
    proc, took = run({'RUN_DEADLINE': str(int(time.time()) + 64), 'BUILD_SLEEP': '30'})
    check(
        'host bound: an install the deadline stops exits 124, the status its bound ended it with, '
        'rather than a flat 1',
        ok=proc.returncode == 124 and '(no-time-left, last exit 124)' in proc.stdout and took < 30,
        detail=f'rc={proc.returncode} {took:.1f}s {proc.stdout[-300:]}',
    )
    shutil.rmtree(work / 'gremlins-bin', ignore_errors=True)
    (work / 'gremlins-build-run-0.cid').unlink(missing_ok=True)
    proc, _ = run({'BUILD_KILLED_ATTEMPTS': '1', 'READBACK_SLEEP': '0'})
    rows = calls.read_text().splitlines() if calls.exists() else []
    order = [r.split(' ')[0] for r in rows if r.startswith(('kill', 'run'))]
    check(
        'host lifecycle: a killed install is retried only after its build container is killed by '
        'the id its cidfile holds, and the retry publishes the binary',
        ok=proc.returncode == 0
        and order[:3] == ['run', 'kill', 'run']
        and 'kill b0b0b0b0b0b0' in rows
        and (work / 'gremlins-bin' / 'gremlins').is_file()
        and not (work / 'gremlins-build-run-0.cid').exists(),
        detail=f'rc={proc.returncode} {rows} {proc.stdout[-300:]}',
    )
    proc, _ = run(
        {
            'RUN_DEADLINE': str(int(time.time()) + 65),
            'RUN_SLEEP': '30',
            'KILL_EXIT': '1',
            'PS_OUT': 'deadbeefcafe',
        }
    )
    cid = work / 'gremlins-run-0.cid'
    check(
        'host lifecycle: a docker kill that fails on a container still listed keeps its cidfile, '
        'the one handle to that container, and stops the dispatch ahead of the deadline it '
        'happened at',
        ok=proc.returncode == 123
        and 'container deadbeefcafe did not stop on docker kill' in proc.stdout
        and 'is not established as stopped, so no later module is dispatched' in proc.stdout
        and cid.exists()
        and cid.read_text() == 'deadbeefcafe\n',
        detail=f'rc={proc.returncode} {cid.exists()} {proc.stdout[-300:]}',
    )
    cid.unlink(missing_ok=True)
    for label, slow, said in (
        ('emptying the host directory', 'RM_SLEEP', 'emptying the host directory'),
        ('extracting the module tree', 'TAR_SLEEP', 'building the tree'),
    ):
        proc, took = run({'RUN_DEADLINE': str(int(time.time()) + 65), slow: '30'})
        check(
            f'host lifecycle: {label} is charged to the deadline and cut at it, the module '
            'reporting 124 rather than running past the deadline outside the timer',
            ok=proc.returncode == 124
            and took < 25
            and f'the deadline passed {said}' in proc.stdout,
            detail=f'rc={proc.returncode} {took:.1f}s {proc.stdout[-300:]}',
        )
    shutil.rmtree(work / 'gremlins-bin', ignore_errors=True)
    proc, _ = run({'BUILD_EXIT': '1'})
    check(
        'host bound: an install failure in a run with no deadline is its own failure, there being '
        'no deadline to attribute it to',
        ok=proc.returncode == 1 and 'did not install' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    retry_src = (HERE / 'retry.sh').read_text()
    check(
        'host bound: retry stops once no bounded attempt could run, instead of spending five '
        'attempts and its backoff past the deadline',
        ok='RETRY_WHILE' in retry_src
        and 'RETRY_WHILE=host_can_retry' in CONTAINER.read_text()
        and 'no time left to retry it' in retry_src,
        detail=retry_src[:200],
    )


def test_runner_escapes_and_stops_on_a_sizing_io_failure(tmp: Path) -> None:
    """A filename-bearing diagnostic never reaches the log raw, and a failed backup stops the loop.

    A valid Go basename can hold the legacy `##[` delimiter, and a basename near
    the filesystem limit makes the `.orig` operation fail and puts its bytes in
    the log. The copy and the restore were also on the left of `||`, so a failed
    one left the package edited and the loop running over the rest of the module.
    """
    src = shell_function('time_package_mutants')
    say = shell_function('say_stderr')
    check('sizing io: time_package_mutants and say_stderr extracted', ok=bool(src) and bool(say))
    if not src or not say:
        return
    body = 'package pkg\n\nfunc A() int { return 1 }\n'

    def size(where: Path, blocked: str, name: str = 'a.go') -> subprocess.CompletedProcess:
        """Run the sizing over a one-package module in WHERE, with BLOCKED in the way.

        The run is root inside its container, where a mode bit stops nothing, so
        the operation is blocked by a path of the wrong type: a directory standing
        at the backup name, with the name cp would write inside it taken by
        another directory, is what a basename near the filesystem limit leaves.
        The `edit` arm takes the same shape one step later, through a cp that
        leaves a directory behind: the append cannot open it and the restore
        cannot overwrite it.
        """
        mod = where / 'mod'
        write_module(mod, {'go.mod': 'module example.com/m\n\ngo 1.21\n', f'pkg/{name}': body})
        bin_dir = where / 'bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'go').write_text(
            '#!/bin/sh\ncase "$1" in\n'
            f'  list) printf "%s\\t%s\\t%s\\n" "{mod / "pkg"}" example.com/m/pkg "{name}" ;;\n'
            '  test) exit 0 ;;\n'
            'esac\n'
        )
        (bin_dir / 'go').chmod(0o755)
        if blocked == 'backup':
            (mod / 'pkg' / f'{name}.orig' / name).mkdir(parents=True)
        elif blocked == 'edit':
            (bin_dir / 'cp').write_text(
                f'#!/bin/sh\n{shutil.which("cp")} "$@" || exit $?\n'
                'rm -f -- "$2" || exit 1\n'
                'mkdir -p -- "$2/${2##*/}.orig" || exit 1\n'
            )
            (bin_dir / 'cp').chmod(0o755)
        else:
            (mod / 'pkg' / f'{name}.orig').mkdir()
        return subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{say}{src}\ntag_flags=()\n'
                    'time_package_mutants "$1"'
                ),
                'bash',
                str(int(time.time()) + 600),
            ],
            cwd=mod,
            capture_output=True,
            text=True,
            check=False,
            env={**os.environ, 'PATH': f'{bin_dir}:/usr/bin:/bin'},
        )

    proc = size(tmp / 'backup', 'backup')
    check(
        'sizing io: a backup that fails stops the sizing with an error, leaves the package as it '
        'was, and routes the diagnostic naming the file through the escaping helper',
        ok=proc.returncode != 0
        and '::error::' in proc.stderr
        and 'could not back up' in proc.stderr
        and '- cp:' in proc.stderr
        and (tmp / 'backup' / 'mod' / 'pkg' / 'a.go').read_text() == body
        and proc.stdout == '',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr[-400:]!r}',
    )
    proc = size(tmp / 'restore', 'restore')
    check(
        'sizing io: a restore that fails stops the sizing too, rather than mutating a tree the '
        'sizing left edited',
        ok=proc.returncode != 0
        and '::error::' in proc.stderr
        and 'could not restore' in proc.stderr
        and '- mv:' in proc.stderr
        and proc.stdout == '',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr[-400:]!r}',
    )
    proc = size(tmp / 'edit', 'edit', name='a##[warning]b.go')
    check(
        'sizing io: an append that fails stops the sizing, and the restore it attempts on the '
        'way out names the file through the escaping helper too',
        ok=proc.returncode != 0
        and '::error::' in proc.stderr
        and 'could not edit' in proc.stderr
        and '- mv:' in proc.stderr
        and '#%23[' in proc.stderr
        and '##[' not in proc.stderr
        and proc.stdout == '',
        detail=f'rc={proc.returncode} out={proc.stdout!r} err={proc.stderr[-400:]!r}',
    )
    runner = RUNNER.read_text()
    check(
        "sizing io: the run's own summary goes through gha_say, because preparation writes every "
        "module's config before any suite runs and /work is writable",
        ok="gha_say 'workers=%s timeout-coefficient=%s" in runner
        and "printf 'workers=%s timeout-coefficient=%s" not in runner,
        detail=runner[-600:],
    )
    harness = re.search(
        r'^def check\(name: str, \*, ok: bool, detail: str = .{2}\) -> None:\n(?:.*\n)*?'
        r'^        FAILURES\.append\(name\)$',
        Path(__file__).read_text(),
        re.MULTILINE,
    )
    check('sizing io: the harness check extracted from this file', ok=harness is not None)
    if harness is None:
        return
    proc = subprocess.run(
        [
            sys.executable,
            '-c',
            (
                f'import sys\nsys.path.insert(0, {str(HERE)!r})\nimport workflow_commands\n'
                f'FAILURES = []\n{harness.group(0)}\n'
                "check('hostile', ok=False, detail='##[warning]x\\n::error::pwned')\n"
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        "sizing io: a failing assertion's detail cannot issue a workflow command from the "
        'harness itself',
        ok=proc.returncode == 0
        and '##[' not in proc.stdout
        and '#%23[warning]x' in proc.stdout
        and '- ::error::pwned' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout!r} {proc.stderr[-200:]}',
    )


def shell_function_of(script: Path, name: str) -> str:
    """SCRIPT's own `name` function source, or '' when it has none."""
    m = re.search(rf'^{name}\(\) {{\n.*?^}}\n', script.read_text(), re.MULTILINE | re.DOTALL)
    return m.group(0) if m else ''


def unprivileged(fn) -> list[str]:
    """FN's repr and its stderr, run in a child that drops root to uid 65534 first, so the
    kernel's own permission checks apply to it as they do to the runner's UID."""
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        try:
            if os.geteuid() == 0:
                os.setgroups([])
                os.setgid(65534)
                os.setuid(65534)
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                result = fn()
            os.write(w, json.dumps([repr(result), buf.getvalue()]).encode())
        # This is the forked child: every exception it raises is reported through
        # the pipe before os._exit(0) in finally. Narrowing to Exception lets a
        # SystemExit escape the fork, and the parent harness then runs its
        # remaining tests a second time.
        except BaseException as exc:
            os.write(w, json.dumps([f'raised {exc!r}', '']).encode())
        finally:
            os._exit(0)
    os.close(w)
    data = b''
    while chunk := os.read(r, 65536):
        data += chunk
    os.close(r)
    os.waitpid(pid, 0)
    return json.loads(data or '["no result", ""]')


def git_logger(d: Path, log: Path) -> str:
    """A PATH whose git logs `cwd|args` to LOG before running the real git."""
    d.mkdir(parents=True, exist_ok=True)
    (d / 'git').write_text(
        '#!/bin/sh\n'
        f'printf "%s|%s\\n" "$PWD" "$*" >>{str(log)!r}\n'
        f'exec {shutil.which("git")!r} "$@"\n'
    )
    (d / 'git').chmod(0o755)
    return f'{d}:{os.environ["PATH"]}'


def alternates_fixture(ci: Path) -> tuple[str, str]:
    """CI's source/ pinned at a commit of go.mod and a.go, and work/0 and target, the trees a
    container receives, each a .git whose objects/info/alternates names outside/, a repository
    holding secret.go that source/ lacks. Returns the pinned and the outside commit."""
    pinned = commit_fixture(
        ci / 'source', {'go.mod': 'module x\n\ngo 1.26\n', 'a.go': 'package x\n'}
    )
    secret = commit_fixture(ci / 'outside', {'secret.go': 'package x\n'})
    for tree in (ci / 'work' / '0', ci / 'target'):
        git = tree / '.git'
        (git / 'objects' / 'info').mkdir(parents=True)
        (git / 'refs').mkdir()
        (git / 'objects' / 'info' / 'alternates').write_text(
            f'{ci / "outside" / ".git" / "objects"}\n'
        )
        (git / 'HEAD').write_text(f'{secret}\n')
    return pinned, secret


def replay_sizing(ci: Path, sha: str, path: str) -> subprocess.CompletedProcess:
    """The prepare phase's blobmap call and the plan step's planner call, as their own lines
    read, for module . at slot 0 sized per package with a dry run listing a.go alone."""
    for name in ('scripts', 'configs'):
        if not (ci / name).exists():
            (ci / name).symlink_to(HERE if name == 'scripts' else CENTRAL.parent)
    plan_dir = ci / 'plan' / 'modules' / '0'
    plan_dir.mkdir(parents=True, exist_ok=True)
    (plan_dir / 'plan.env').write_text('sized=1\nmode=per-package\nworkers=1\nsetup_secs=1\n')
    (plan_dir / 'dry-run.json').write_text(
        json.dumps(
            {'go_module': 'example.com/x', 'files': [{**dry_file('.', 1, 0), 'file_name': 'a.go'}]}
        )
    )
    (plan_dir / 'mutant-ms.tsv').write_text('example.com/x\t900\n')
    (ci / 'prep' / 'blobs').mkdir(parents=True, exist_ok=True)
    call = r'^ *python3 scripts/gremlins-shard\.py {}(?:.*\\\n)*.*$'
    blobmap = re.search(call.format('blobmap'), PREPARE.read_text(), re.MULTILINE)
    planner = re.search(call.format('plan'), REPO_WORKFLOW.read_text(), re.MULTILINE)
    body = (
        f'set -e\nsha={sha} d=. i=0 REPO=x SHA={sha}\n'
        'plan_args=(--module .=plan/modules/0 --sizing-exit=.=0)\n'
        f'{blobmap.group(0) if blobmap else ""}\n{planner.group(0) if planner else "exit 3"}\n'
    )
    return subprocess.run(
        ['bash', '-c', body],
        cwd=ci,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, 'PATH': path},
    )


def test_prepare_reads_module_inputs_only_out_of_git(tmp: Path) -> None:
    """The Go version comes from the go.mod blob at the pinned commit, not a file of the clone."""
    work = tmp / 'work'
    commit_fixture(work, {'go.mod': 'module example.com/p\n\ngo 1.25.3\n', 'p.go': 'package p\n'})
    publish_fixture(tmp, 'pinned', work)
    bindir = tmp / 'bin'
    bindir.mkdir()
    # A working tree that drifts from the commit after the clone: only a read out of
    # git at the pinned commit still sees 1.25.3.
    (bindir / 'git').write_text(
        '#!/bin/sh\n'
        f'{shutil.which("git")!r} "$@"; rc=$?\n'
        'case " $* " in *" clone "*) printf "module example.com/p\\n\\ngo 1.99\\n" >source/go.mod ;; esac\n'
        'exit $rc\n'
    )
    (bindir / 'git').chmod(0o755)
    proc, outputs = prepare(tmp, 'pinned', extra_env={'PATH': f'{bindir}:{os.environ["PATH"]}'})
    rows = (
        (tmp / 'prep' / 'images.tsv').read_text() if (tmp / 'prep' / 'images.tsv').exists() else ''
    )
    check(
        'prepare reads module inputs only out of git at the pinned sha',
        ok=proc.returncode == 0 and outputs.get('modules') == '.' and rows == '0\t1.25.3\n',
        detail=f'rc={proc.returncode} {rows!r} {proc.stderr[-300:]}',
    )
    named = [
        p.name
        for p in (CONTAINER, PREPARE, RUNNER, HERE / 'gremlins-smoke.sh', REPO_WORKFLOW)
        if re.search(r'(?<![\w-])target/|/target"|"target"|-C target\b', p.read_text())
    ]
    check(
        'prepare: no host script or the repo workflow names the retired target/ tree',
        ok=not named,
        detail=str(named),
    )


def test_container_mounts_its_private_tree_and_a_read_only_config(tmp: Path) -> None:
    """The module container writes only work/<slot>, and its config is the host's, read-only.

    Deferred to CI: that the daemon resolves only these bind sources, that the
    read-only bind holds against root inside the container, and that gremlins
    finds the config at findModuleRoot().
    """
    proc, _ = run_container(tmp, {}, slot='3', module='m')
    work = tmp / 'container'
    module_run = [r for r in docker_runs(tmp) if 'go' not in r or 'install' not in r]
    binds = [r[i + 1] for r in module_run for i, a in enumerate(r[:-1]) if a == '-v']
    check(
        'container: work/<slot> is the only /work bind source and the config bind is read-only',
        ok=proc.returncode == 0
        and len(module_run) == 1
        and [b for b in binds if b.endswith(':/work')] == [f'{work}/work/3:/work']
        and f'{work}/prep/config/3/.gremlins.yaml:/work/m/.gremlins.yaml:ro' in binds
        and not any(b.startswith((f'{work}/source', f'{work}/target')) for b in binds),
        detail=f'rc={proc.returncode} {binds} {proc.stdout[-300:]}',
    )
    check(
        'container: the private tree is removed once its container exits',
        ok=not (work / 'work' / '3').exists(),
    )


def test_scope_writes_no_path_inside_a_tree_a_container_receives(tmp: Path) -> None:
    (tmp / 'work').mkdir()
    animap_fixture(tmp / 'work')
    publish_fixture(tmp, 'animap', tmp / 'work')
    proc, _ = prepare(tmp, 'animap')
    # The clone has no working tree at all, so a config written into the measured tree
    # would be the one entry beside the host's own .git.
    inside = sorted(p.name for p in (tmp / 'source').iterdir())
    configs = sorted(str(p.relative_to(tmp)) for p in (tmp / 'prep').rglob('.gremlins.yaml'))
    check(
        'scope writes no path inside a tree a container receives',
        ok=proc.returncode == 0
        and inside == ['.git']
        and configs == ['prep/config/0/.gremlins.yaml', 'prep/config/1/.gremlins.yaml'],
        detail=f'rc={proc.returncode} {inside} {configs} {proc.stderr[-300:]}',
    )


def test_sizing_invokes_git_only_against_the_authoritative_clone(tmp: Path) -> None:
    ci = tmp / 'ci'
    pinned, _ = alternates_fixture(ci)
    log = tmp / 'git.log'
    proc = replay_sizing(ci, pinned, git_logger(tmp / 'bin', log))
    calls = log.read_text().splitlines() if log.exists() else []
    plan = json.loads((ci / 'plan' / 'plan.json').read_text()) if proc.returncode == 0 else {}
    check(
        'sizing invokes git only against the authoritative clone at the pinned sha',
        ok=proc.returncode == 0
        and bool(calls)
        and all(f' -C source ls-tree -r -z {pinned} ' in f' {c.split("|", 1)[1]} ' for c in calls)
        and set(plan['modules']['.'].get('blobs', {})) == {'a.go'},
        detail=f'rc={proc.returncode} {calls} {plan} {proc.stderr[-300:]}',
    )


def test_an_unsearchable_slot_is_reported_not_read_as_absence(tmp: Path) -> None:
    shard = load_script('gremlins_shard_slot', SHARD)
    tmp.chmod(0o755)
    slot = tmp / 'results' / '0'
    slot.mkdir(parents=True)
    (tmp / 'results').chmod(0o755)
    (slot / 'gremlins-out.phase').write_text('coverage\n')
    try:
        slot.chmod(0o000)
        result, said = unprivileged(lambda: shard.phase(slot / 'gremlins-out.phase'))
        slot.chmod(0o600)
        opened, _ = unprivileged(lambda: mutation_cost.open_in_slot(slot, 'gremlins-out.phase'))
    finally:
        slot.chmod(0o755)
    check(
        'an unsearchable slot is reported, not read as absence',
        ok=result == "''" and '::warning' in said and str(slot) in said,
        detail=f'{result} {said[-300:]}',
    )
    check(
        'an unsearchable slot: a slot with no search permission raises a slot error, never '
        'FileNotFoundError',
        ok=opened.startswith('raised SlotError('),
        detail=opened,
    )


def test_an_invalid_plan_scalar_reports_its_key_and_length(tmp: Path) -> None:
    shard = load_script('gremlins_shard_scalar', SHARD)
    said = {}
    for key, env in (
        ('setup_secs', 'sized=1\nmode=per-package\nworkers=1\nsetup_secs=SECRET-BYTES-1\n'),
        ('mode', 'sized=1\nmode=SECRET-BYTES-2\nworkers=1\nsetup_secs=1\n'),
    ):
        d = tmp / key
        d.mkdir()
        (d / 'plan.env').write_text(env)
        try:
            shard.size_module(d)
            said[key] = 'sized'
        except shard.UnsizedError as exc:
            said[key] = str(exc)
    check(
        'an invalid plan.env scalar reports its key and length, never its bytes',
        ok=all(
            msg.startswith(f'{key}, 14 characters,') and 'SECRET' not in msg
            for key, msg in said.items()
        ),
        detail=str(said),
    )


def test_boundary_intervening_directory_symlink(tmp: Path) -> None:
    """A link on a module input's path selects no other file for the host.

    Deferred to CI: that the daemon resolves only the bind sources asserted here,
    and that work/<slot> without .git builds every measured module.
    """
    src = tmp / 'src-repo'
    commit_fixture(src, {'real/go.mod': 'module example.com/r\n\ngo 1.99\n', 'r.go': 'package r\n'})
    (src / 'm').symlink_to('real')
    (src / 'go.mod').symlink_to('real/go.mod')
    subprocess.run(['git', '-C', str(src), 'add', 'm', 'go.mod'], check=True)
    subprocess.run(
        [
            'git',
            '-C',
            str(src),
            '-c',
            'user.name=t',
            '-c',
            'user.email=t@t',
            'commit',
            '-qm',
            'links',
        ],
        check=True,
    )
    sha = subprocess.run(
        ['git', '-C', str(src), 'rev-parse', 'HEAD'], capture_output=True, text=True, check=True
    ).stdout.strip()
    shutil.copytree(src, tmp / 'source', symlinks=True)
    probe = subprocess.run(
        [
            'bash',
            '-c',
            (
                f'{GHA_LOG}sha={sha}\n'
                f'{shell_function_of(PREPARE, "index_tree")}\n'
                f'{shell_function_of(PREPARE, "blob_mode")}\n'
                'mapfile -d "" rows < <(git -C source ls-tree -r -z "${sha}")\n'
                'index_tree\nblob_mode m/go.mod'
            ),
        ],
        cwd=tmp,
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'boundary symlink: a module input reached through a mode-120000 directory link is in no '
        'row of the pinned listing, so it is refused as absent',
        ok=probe.returncode == 1 and 'm/go.mod is not read: it is mode absent' in probe.stderr,
        detail=f'rc={probe.returncode} {probe.stderr[-300:]}',
    )
    shutil.rmtree(tmp / 'source')
    publish_fixture(tmp, 'linked', src)
    proc, outputs = prepare(tmp, 'linked')
    rows = (
        (tmp / 'prep' / 'images.tsv').read_text()
        if (tmp / 'prep' / 'images.tsv').exists()
        else None
    )
    check(
        'boundary symlink: a go.mod the commit holds as a link is refused with its mode named, and '
        'no slot is prepared for it',
        ok=proc.returncode == 1
        and rows is None
        and json.loads(outputs.get('refused') or 'null')
        == [{'dir': '.', 'reason': 'its go.mod is no regular file at the pinned commit'}]
        and 'go.mod is not read: it is mode 120000' in proc.stderr,
        detail=f'rc={proc.returncode} {rows!r} {outputs!r} {proc.stderr[-300:]}',
    )
    # The container half: the tree a container wrote links the module at a go.mod
    # naming golang:1.99, and the host's own record has no row for the slot.
    work = tmp / 'container'
    planned = container_layout(work, 'm', '0')
    (work / 'prep' / 'images.tsv').write_text('')
    for tree in (work / 'work' / '0', work / 'target'):
        (tree / 'real').mkdir(parents=True)
        (tree / 'real' / 'go.mod').write_text('module example.com/r\n\ngo 1.99\n')
        (tree / 'm').symlink_to('real')
    calls = work / 'docker.log'
    ran = subprocess.run(
        ['bash', str(CONTAINER), 'm', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': stub_tools(tmp / 'link-bin', {'docker': f'printf "%s\\n" "$*" >>"{calls}"'}),
            'GREMLINS_VERSION': 'v1.2.3',
            'GREMLINS_BUILD_GO_VERSION': '1.27.4',
            'PROBE_TIMEOUT': '600',
            'JOB_TIMEOUT_MINUTES': '350',
            'PLANNED_SHA': planned,
        },
    )
    seen = calls.read_text() if calls.exists() else ''
    check(
        'boundary symlink: a slot with no recorded Go version is refused and no golang:1.99 reaches '
        'any docker pull',
        ok=ran.returncode != 0
        and 'golang:1.99' not in seen
        and 'prep/images.tsv has no Go version for slot 0' in ran.stdout,
        detail=f'rc={ran.returncode} {seen!r} {ran.stdout[-300:]}',
    )


def test_boundary_fifo_go_mod(tmp: Path) -> None:
    """A FIFO a container left at a module input cannot stall the host.

    Deferred to CI: the multi-module sequence on a real runner, a second module's
    private tree, pull and probe inside the job deadline.
    """
    work = tmp / 'container'
    planned = container_layout(work, 'm', '0')
    for tree in (work / 'work' / '0', work / 'target'):
        (tree / 'm').mkdir(parents=True)
        os.mkfifo(tree / 'm' / 'go.mod')
    # A docker stub builds nothing, so the job's binary is already in place.
    (work / 'gremlins-bin').mkdir(exist_ok=True)
    (work / 'gremlins-bin' / 'gremlins').write_text('')
    (work / 'gremlins-bin' / 'gremlins').chmod(0o755)
    child = subprocess.Popen(
        ['bash', str(CONTAINER), 'm', '0', 'run'],
        cwd=work,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
        env={
            'PATH': stub_tools(tmp / 'fifo-bin', {'docker': 'exit 0'}),
            'GREMLINS_VERSION': 'v1.2.3',
            'GREMLINS_BUILD_GO_VERSION': '1.27.4',
            'PROBE_TIMEOUT': '600',
            'JOB_TIMEOUT_MINUTES': '350',
            'PLANNED_SHA': planned,
        },
    )
    try:
        out, _ = child.communicate(timeout=10)
        stalled = False
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, 9)
        out, _ = child.communicate()
        stalled = True
    check(
        'boundary fifo: a FIFO at work/<slot>/<module>/go.mod does not stall the host preparation',
        ok=not stalled and child.returncode == 0,
        detail=f'stalled={stalled} rc={child.returncode} {out[-300:]}',
    )


def test_boundary_alternates(tmp: Path) -> None:
    """Git metadata a container could write never chooses what the host lists.

    Deferred to CI: that the measured container cannot reach source/, and that
    work/<slot> without .git still builds every measured module.
    """
    ci = tmp / 'ci'
    pinned, _ = alternates_fixture(ci)
    reachable = subprocess.run(
        ['git', '-C', str(ci / 'work' / '0'), 'ls-tree', '-r', '-z', 'HEAD', '--', '.'],
        capture_output=True,
        check=False,
    ).stdout
    check(
        'boundary alternates: the fixture is potent, the listing the planner once ran in the '
        'mounted tree reaches secret.go through objects/info/alternates',
        ok=b'\tsecret.go' in reachable,
        detail=repr(reachable[:200]),
    )
    proc = replay_sizing(ci, pinned, os.environ['PATH'])
    plan = (ci / 'plan' / 'plan.json').read_text() if (ci / 'plan' / 'plan.json').exists() else ''
    recorded = (
        (ci / 'prep' / 'blobs' / '0.json').read_text()
        if (ci / 'prep' / 'blobs' / '0.json').exists()
        else ''
    )
    check(
        'boundary alternates: neither the recorded blob map nor the plan names a file reachable '
        'only through the mounted tree',
        ok=proc.returncode == 0 and 'a.go' in plan and 'secret.go' not in plan + recorded,
        detail=f'rc={proc.returncode} {plan[:300]} {proc.stderr[-300:]}',
    )
    for tree in (tmp / 'container' / 'work' / '0', tmp / 'container' / 'target'):
        (tree / '.git').mkdir(parents=True)
    run, _ = run_container(tmp, {})
    listing = tmp / 'container' / 'work-listing.txt'
    seen = listing.read_text().split() if listing.exists() else None
    check(
        'boundary alternates: the tree the module container receives holds no .git',
        ok=run.returncode == 0 and seen is not None and '.git' not in seen and 'go.mod' in seen,
        detail=f'rc={run.returncode} {seen} {run.stdout[-200:]}',
    )


def test_boundary_archive_copies_the_pinned_commit_whole(tmp: Path) -> None:
    """The tree a container receives is the pinned commit's own bytes, whatever its attributes.

    Deferred to CI: that the measured container builds and mutates that tree.
    """
    src = tmp / 'src-tree'
    attributes = (
        'x_test.go export-ignore\n'
        'v.go export-subst\n'
        'i.go ident\n'
        'w.go text eol=crlf\n'
        'g.txt working-tree-encoding=UTF-16\n'
        'f.txt filter=redact\n'
    )
    files = {
        'go.mod': 'module example.com/p\n\ngo 1.26\n',
        'p.go': 'package p\n',
        'x_test.go': 'package p\n',
        'v.go': 'package p\n\nconst Rev = "$Format:%H$"\n',
        'i.go': 'package p\n\nconst Id = "$Id$"\n',
        'w.go': 'package p\n\nconst Eol = "lf"\n',
        'g.txt': 'hello\n',
        'f.txt': 'token SECRET\n',
    }
    # Two commits, and the order is the premise of the encoding case: working-tree-encoding
    # applies inbound too, so `git add` of a UTF-8 g.txt under this attributes file is refused
    # for a missing BOM. The payload is committed first and the attributes second, which is how
    # the blobs stay UTF-8 for the export to re-encode.
    commit_fixture(src, files)
    # The working copy of g.txt is materialised as UTF-16 because git's index refresh reads it
    # under the attributes it is about to commit; the committed blob stays the UTF-8 bytes above.
    (src / 'g.txt').write_bytes(files['g.txt'].encode('utf-16'))
    sha = commit_fixture(src, {'.gitattributes': attributes}, 'attributes')
    files['.gitattributes'] = attributes
    publish_fixture(tmp, 'exported', src)
    # A smudge driver the filter attribute can name: with none in git config the attribute
    # converts nothing and the case would pass vacuously. The host job writes no such driver,
    # which is why the negative line unsets `filter` rather than resting on that.
    gitconfig = tmp / 'gitconfig-filter'
    gitconfig.write_text(
        f'[url "file://{tmp}/src/"]\n\tinsteadOf = https://github.com/cplieger/\n'
        '[filter "redact"]\n\tsmudge = sed s/SECRET/REDACTED/\n'
    )
    proc, outputs = prepare(tmp, 'exported', extra_env={'GIT_CONFIG_GLOBAL': str(gitconfig)})
    blobmap = tmp / 'prep' / 'blobs' / '0.json'
    priced = json.loads(blobmap.read_text())['blobs'] if blobmap.exists() else {}
    # The container's own view of its tree: the stub records what the bind source
    # holds, because gremlins-container.sh drops the tree once the run returns.
    listing = tmp / 'tree-files.txt'
    copied = tmp / 'tree-copy'
    copied.mkdir()
    binary = tmp / 'gremlins-bin' / 'gremlins'
    binary.parent.mkdir(exist_ok=True)
    binary.write_text('')
    binary.chmod(0o755)
    path = stub_tools(
        tmp / 'archive-bin',
        {
            'docker': (
                '[ "$1" = run ] || exit 0\n'
                't=\nfor a in "$@"; do case "$a" in *:/work) t="${a%:/work}" ;; esac; done\n'
                '[ -n "$t" ] || exit 0\n'
                f'(cd "$t" && find . -type f) | sed "s|^\\./||" | sort >"{listing}"\n'
                f'cp -a "$t/." "{copied}/"\n'
            )
        },
    )
    ran = subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=tmp,
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': path,
            'GREMLINS_VERSION': 'v1.2.3',
            'GREMLINS_BUILD_GO_VERSION': '1.27.4',
            'PROBE_TIMEOUT': '600',
            'JOB_TIMEOUT_MINUTES': '350',
            'PLANNED_SHA': outputs.get('sha', ''),
            'GIT_CONFIG_GLOBAL': str(gitconfig),
        },
    )
    seen = listing.read_text().split() if listing.exists() else []
    check(
        'boundary archive: no attribute of the measured commit drops a file of the tree the '
        'container receives',
        ok=proc.returncode == 0
        and ran.returncode == 0
        and outputs.get('sha') == sha
        and seen == sorted(files),
        detail=f'rc={proc.returncode}/{ran.returncode} {seen} {ran.stdout[-300:]}',
    )
    # Whole-tree comparison, not one file per attribute: any attribute git archive
    # applies, named in the fixture or not, shows up as a byte difference here.
    rewritten = []
    for name in sorted(files):
        blob = subprocess.run(
            ['git', '-C', str(src), 'cat-file', 'blob', f'{sha}:{name}'],
            capture_output=True,
            check=False,
        )
        got = (copied / name).read_bytes() if (copied / name).exists() else None
        if blob.returncode != 0 or got != blob.stdout:
            rewritten.append(name)
    check(
        'boundary archive: every file the container receives is byte-identical to its blob at '
        'the measured commit',
        ok=rewritten == [],
        detail=f'rewritten={rewritten}',
    )
    check(
        'boundary archive: the blob map prices the module files the container received',
        ok=sorted(priced) == ['i.go', 'p.go', 'v.go', 'w.go'],
        detail=f'{priced}',
    )


def test_prepare_refuses_a_module_whose_go_mod_is_no_blob_and_measures_the_rest(tmp: Path) -> None:
    """A go.mod the mode walk refuses costs its own module its slot, never the modules after it."""
    src = tmp / 'src-tree'
    commit_fixture(
        src,
        {
            **{f'{d}/go.mod': f'module example.com/{d}\n\ngo 1.26\n' for d in ('a', 'real', 'c')},
            **{f'{d}/{d}.go': f'package {d}\n' for d in ('a', 'real', 'c')},
        },
    )
    (src / 'b').mkdir()
    (src / 'b' / 'go.mod').symlink_to('../real/go.mod')
    subprocess.run(['git', '-C', str(src), 'add', '--', 'b/go.mod'], check=True)
    sha = commit_fixture(src, {'b/b.go': 'package b\n'}, 'linked go.mod')
    publish_fixture(tmp, 'linked', src)
    proc, outputs = prepare(tmp, 'linked')
    rows = (
        (tmp / 'prep' / 'images.tsv').read_text() if (tmp / 'prep' / 'images.tsv').exists() else ''
    )
    check(
        'prepare refused go.mod: the module is refused with its reason and the modules after it '
        'keep their slots',
        ok=proc.returncode == 0
        and outputs.get('sha') == sha
        and outputs.get('modules') == 'a c real'
        and json.loads(outputs.get('refused') or 'null')
        == [{'dir': 'b', 'reason': 'its go.mod is no regular file at the pinned commit'}]
        and rows == '0\t1.26\n1\t1.26\n2\t1.26\n',
        detail=f'rc={proc.returncode} {outputs!r} {rows!r} {proc.stderr[-300:]}',
    )
    check(
        'prepare refused go.mod: the refusal names the link mode and the refused module is '
        'excluded from no measured module',
        ok='b/go.mod is not read: it is mode 120000' in proc.stdout + proc.stderr
        and prepared_scope(tmp, 0, 'a') == ['a.go'],
        detail=f'{(proc.stdout + proc.stderr)[-400:]}',
    )


def test_shard_pins_a_fallback_row_to_the_prepared_commit(tmp: Path) -> None:
    """A row the plan did not shard carries the prepared commit too, or it follows a moving branch.

    The pin came from the sizing artifact, so a refused, unreadable or absent plan
    produced rows with no commit of their own and the attempt's prepare step
    resolved whatever the default branch then pointed at. The plan job exports the
    commit itself, which is a host write made before any measured code ran.
    """
    plan_dir = tmp / 'sizing' / '.'
    write_plan_dir(plan_dir, 'github.com/cplieger/small', SMALL_ENV, SMALL_PACKAGES)
    planned = run_shard(
        'plan', '--repo', 'small', '--sha', FIXTURE_SHA, f'--module=.={plan_dir}',
        '--sizing-exit=.=0', '--out', str(tmp / 'sizing' / 'plan.json'),
    )  # fmt: skip
    check(
        'fallback pin: the fixture sized its module, so each case below is the matrix step alone',
        ok=planned.returncode == 0 and (tmp / 'sizing' / 'plan.json').exists(),
        detail=f'rc={planned.returncode} {planned.stderr[-200:]}',
    )
    sized = json.loads((tmp / 'sizing' / 'plan.json').read_text())
    for n, (label, doc) in enumerate(
        (
            ('no plan at all', None),
            ('a plan naming another repo', sized),
            ('an unreadable plan', '{"repo": "small", "sha"'),
        ),
        start=1,
    ):
        repo = 'small' if doc is None else 'other'
        where = tmp / f'case-{n}'
        where.mkdir()
        if doc is not None:
            (where / 'sizing.json').write_text(doc if isinstance(doc, str) else json.dumps(doc))
        proc = run_shard(
            'matrix', '--repo', repo, '--plan', str(where / 'sizing.json'), '--sha', FIXTURE_SHA,
            '--attempts', '3', '--out-plan', str(where / 'plan.json'),
        )  # fmt: skip
        rows = json.loads(proc.stdout) if proc.returncode == 0 else None
        check(
            f'fallback pin: {label} still yields one row per attempt, each carrying the commit '
            'the plan job prepared',
            ok=rows == [{'repo': repo, 'attempt': a, 'sha': FIXTURE_SHA} for a in (1, 2, 3)]
            and not (where / 'plan.json').exists(),
            detail=f'rc={proc.returncode} {rows} {proc.stderr[-300:]}',
        )
    moved = tmp / 'moved'
    moved.mkdir()
    (moved / 'sizing.json').write_text(json.dumps({**sized, 'repo': 'small', 'sha': 'a' * 40}))
    proc = run_shard(
        'matrix', '--repo', 'small', '--plan', str(moved / 'sizing.json'), '--sha', FIXTURE_SHA,
        '--attempts', '3', '--out-plan', str(moved / 'plan.json'),
    )  # fmt: skip
    rows = json.loads(proc.stdout) if proc.returncode == 0 else None
    check(
        'fallback pin: a plan sized against another commit runs each attempt whole, pinned to '
        'the prepared commit and naming both',
        ok=rows == [{'repo': 'small', 'attempt': n, 'sha': FIXTURE_SHA} for n in (1, 2, 3)]
        and not (moved / 'plan.json').exists()
        and f'sized {"a" * 40}, not the prepared {FIXTURE_SHA}' in proc.stderr,
        detail=f'rc={proc.returncode} {rows} {proc.stderr[-300:]}',
    )
    for label, sha in (('no commit', ''), ('an injection attempt', 'HEAD; rm -rf /')):
        d = tmp / f'unpinned-{len(label)}'
        d.mkdir()
        (d / 'sizing.json').write_text(json.dumps(sized))
        proc = run_shard(
            'matrix', '--repo', 'small', '--plan', str(d / 'sizing.json'), '--sha', sha,
            '--attempts', '3',
        )  # fmt: skip
        check(
            f'fallback pin: {label} prepared for the repo refuses the matrix rather than running '
            'an attempt against an unknown commit',
            ok=proc.returncode != 0 and 'prepared no commit of small' in proc.stderr,
            detail=f'rc={proc.returncode} {proc.stdout[:200]} {proc.stderr[-200:]}',
        )
    jobs = workflow_jobs()
    build = next(s for s in jobs['shard']['steps'] if s.get('name') == 'Build the run matrix')
    check(
        'fallback pin: the plan job exports the prepared commit and the shard job passes that '
        'output, not the sizing artifact, to the matrix',
        ok=jobs['plan']['outputs'].get('sha') == '${{ steps.prepare.outputs.sha }}'
        and build.get('env', {}).get('SHA') == '${{ needs.plan.outputs.sha }}'
        and '--sha "${SHA}"' in build.get('run', ''),
        detail=f'{jobs["plan"].get("outputs")} {build.get("env")}',
    )


def test_shard_pins_a_one_shard_attempt_to_the_planned_commit(tmp: Path) -> None:
    """A one-shard attempt prepares with no plan, so its matrix row is what pins its commit."""
    plans = tmp / 'plans'
    plan_repo(tmp, 'small', {'.': ('github.com/cplieger/small', SMALL_ENV, SMALL_PACKAGES)})
    small = sizing_of(tmp, 'small')
    plans.mkdir()
    (plans / 'plan.json').write_text(json.dumps(small))
    proc = run_shard(
        'matrix', '--repo', 'small', '--plan', str(plans / 'plan.json'), '--sha', small['sha'],
        '--attempts', '2',
    )  # fmt: skip
    rows = json.loads(proc.stdout) if proc.returncode == 0 else []
    check(
        'a one-shard attempt pins the planned commit: every row carries the sha the plan sized '
        'and no shard count',
        ok=len(rows) == 2 and all(r.get('sha') == small['sha'] and 'shards' not in r for r in rows),
        detail=f'rc={proc.returncode} {rows} {proc.stderr[-200:]}',
    )
    moved = tmp / 'moved.json'
    moved.write_text(json.dumps({**small, 'sha': 'c' * 40}))
    proc = run_shard(
        'matrix', '--repo', 'small', '--plan', str(moved), '--sha', small['sha'], '--attempts', '2'
    )
    rows = json.loads(proc.stdout) if proc.returncode == 0 else []
    check(
        'a one-shard attempt pins the planned commit: its row carries the commit the plan job '
        'prepared, not the one the sizing artifact claims',
        ok=len(rows) == 2 and all(r.get('sha') == small['sha'] for r in rows),
        detail=f'rc={proc.returncode} {rows} {proc.stderr[-200:]}',
    )
    jobs = workflow_jobs()
    prep = next((s for s in jobs['run']['steps'] if s.get('id') == 'prepare'), {})
    check(
        'a one-shard attempt pins the planned commit: the prepare step takes the row sha as '
        'PLANNED_SHA, which gremlins-prepare.sh checks out with no plan artifact',
        ok=prep.get('env', {}).get('PLANNED_SHA') == '${{ matrix.sha }}',
        detail=str(prep.get('env')),
    )
    meta = next(
        s
        for s in jobs['run']['steps']
        if s.get('name') == 'Record which repo and attempt this artifact is'
    )
    out = tmp / 'meta'
    out.mkdir()
    env = {'REPO': 'x', 'ATTEMPT': '1', 'SHARD': '', 'SHARDS': '', 'PREPARED_SHA': FIXTURE_SHA}
    ran = subprocess.run(
        ['bash', '-c', meta['run'].replace('/tmp/meta.json', str(out / 'meta.json'))],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        check=False,
    )
    got = json.loads((out / 'meta.json').read_text()) if ran.returncode == 0 else None
    check(
        'a one-shard attempt pins the planned commit: meta.json records the sha the prepare '
        'step reported, read from its output',
        ok=got == {'repo': 'x', 'attempt': '1', 'sha': FIXTURE_SHA}
        and meta.get('env', {}).get('PREPARED_SHA') == '${{ steps.prepare.outputs.sha }}',
        detail=f'{got} {meta.get("env")} {ran.stderr[-200:]}',
    )


def test_shard_history_refuses_an_attempt_that_measured_another_commit(tmp: Path) -> None:
    other = 'b' * 40
    policy = under('per-package', 1)
    for attempt, sha, secs in (('1', FIXTURE_SHA, 10.0), ('2', other, 500.0), ('3', None, 900.0)):
        art = tmp / 'artifacts' / f'gremlins-r-{attempt}'
        art.mkdir(parents=True)
        meta = {'repo': 'r', 'attempt': attempt, **({'sha': sha} if sha else {})}
        (art / 'meta.json').write_text(json.dumps(meta))
        staged_result(art)
        (art / 'gremlins-costs.json').write_text(
            json.dumps(
                {
                    'job': {'build_secs': secs},
                    'modules': {
                        '.': {
                            'setup_secs': secs,
                            'files': {'a.go': {'1:1 X': [secs]}},
                            'timeout_policy': policy,
                        }
                    },
                }
            )
        )
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'r',
                'sha': FIXTURE_SHA,
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'files': {'a.go': {'runnable': 1}},
                        'blobs': {'a.go': 'a' * 40},
                    }
                },
            }
        )
    )
    shard = load_script('gremlins_shard', SHARD)
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        got = shard.history('r', tmp / 'artifacts', None, plan, **history_args(tmp / 'artifacts'))
    log = err.getvalue()
    # A week one attempt measured at another commit is no measurement of the
    # repository at the commit the plan prepared, so none of its measures is kept:
    # the attempt at the right commit measured a third of the week, not a week.
    check(
        'history refuses a week whose attempt measured another commit: no module is priced from '
        'it, each leg is named with both commits, and the build it paid for stays',
        ok=got is not None
        and got['modules'] == {}
        and got['build_secs'] == 470.0
        and f'attempt 2 shard 1 of 1 records commit {other}' in log
        and f'not the {FIXTURE_SHA} the plan job prepared' in log
        and 'attempt 3 shard 1 of 1 records commit None' in log,
        detail=f'{got} {log[-400:]}',
    )


def test_shard_partial_policy_switch_keeps_no_old_sample(tmp: Path) -> None:
    """A week under a new policy that measures part of a file prices only what it measured."""
    old, new = under('per-package', 1), under('per-package', 2)
    art = tmp / 'artifacts' / 'gremlins-r-1'
    art.mkdir(parents=True)
    (art / 'meta.json').write_text(json.dumps({'repo': 'r', 'attempt': '1', 'sha': FIXTURE_SHA}))
    staged_result(art, ('.', 'tools'))
    (art / 'gremlins-costs.json').write_text(
        json.dumps(
            {
                'modules': {
                    '.': {
                        'setup_secs': 10.0,
                        'files': {'a.go': {'1:1 X': [5.0]}},
                        'timeout_policy': new,
                    },
                    'tools': {'setup_secs': 20.0, 'files': {}, 'timeout_policy': new},
                }
            }
        )
    )
    blobs = {'a.go': 'a' * 40, 'b.go': 'a' * 40}
    plan = tmp / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'r',
                'sha': FIXTURE_SHA,
                'modules': {
                    '.': {'mode': 'per-package', 'files': {'a.go': {}, 'b.go': {}}, 'blobs': blobs},
                    'tools': {
                        'mode': 'per-package',
                        'files': {'t.go': {}},
                        'blobs': {'t.go': 'a' * 40},
                    },
                },
            }
        )
    )
    previous = tmp / 'previous.json'
    previous.write_text(
        json.dumps(
            {
                'repo': 'r',
                'modules': {
                    '.': {
                        'setup_secs': 10.0,
                        'files': {
                            'a.go': at({'1:1 X': [50.0], '2:1 X': [60.0]}),
                            'b.go': at({'1:1 X': [70.0]}),
                        },
                        'timeout_policy': old,
                    },
                    'tools': {
                        'setup_secs': 20.0,
                        'files': {'t.go': at({'1:1 X': [80.0]})},
                        'timeout_policy': old,
                    },
                },
            }
        )
    )
    shard = load_script('gremlins_shard', SHARD)
    got = shard.history('r', tmp / 'artifacts', previous, plan, **history_args(tmp / 'artifacts'))
    check(
        'a partial policy-switch week keeps no sample from the old policy: the file it measured '
        'holds only its new measure, the one it did not reach holds none, under the new policy',
        ok=got['modules']['.']
        == {
            'files': {'a.go': at({'1:1 X': [5.0]})},
            'setup_secs': 10.0,
            'timeout_policy': new,
        },
        detail=str(got['modules'].get('.')),
    )
    check(
        'a partial policy-switch week keeps no sample from the old policy: a module it measured '
        'nothing of keeps its old record under its old policy, not relabelled',
        ok=got['modules']['tools']['files'] == {'t.go': at({'1:1 X': [80.0]})}
        and got['modules']['tools']['timeout_policy'] == old,
        detail=str(got['modules'].get('tools')),
    )
    module = {
        'mode': 'per-package',
        'workers': 2,
        'setup_secs': 10.0,
        'packages': {},
        'files': {
            p: {'runnable': n, 'prior_secs': 2.0 * n, 'mutant_prior': 2.0, 'keys': keys}
            for p, n, keys in (('a.go', 2, ['1:1 X', '2:1 X']), ('b.go', 1, ['1:1 X']))
        },
        'blobs': blobs,
    }
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        priced, _ = shard.assign({'repo': 'r', 'sha': FIXTURE_SHA, 'modules': {'.': module}}, got)
    files = priced['modules']['.']['files']
    check(
        'a partial policy-switch week keeps no sample from the old policy: the next plan under '
        "the new policy prices a.go's unreached mutant and all of b.go from their priors",
        ok=files['a.go']['cost'] == 'partial'
        and files['a.go']['work_secs']
        == round(mutation_cost.price([(2.0, 5.0), (2.0, None)]).secs / 2, 1)
        and files['b.go']['cost'] == 'prior'
        and files['b.go']['work_secs'] == round(mutation_cost.price([(2.0, None)]).secs / 2, 1),
        detail=str(files),
    )


def test_shard_failed_pulls_keep_the_build_estimate(tmp: Path) -> None:
    """A week of jobs that measured no build leaves the last estimate where it was."""
    shard = load_script('gremlins_shard', SHARD)
    art = tmp / 'artifacts'
    rec = tmp / 'm.times'
    rec.write_text('#start\t1100.0\n')
    for attempt, job in (('1', True), ('2', True), ('3', False)):
        a = art / f'gremlins-r-{attempt}'
        a.mkdir(parents=True)
        (a / 'meta.json').write_text(json.dumps({'repo': 'r', 'attempt': attempt}))
        out = a / 'gremlins-costs.json'
        if job:
            # The document the workflow produces when gremlins-build-secs is absent.
            proc = run_shard('costs', '--out', str(out))
            check(
                f'failed pulls: attempt {attempt} with no build figure records its build as unknown',
                ok=proc.returncode == 0
                and json.loads(out.read_text()) == {'job': {'build_secs': None}, 'modules': {}},
                detail=f'rc={proc.returncode} {proc.stderr[-200:]}',
            )
        else:
            out.write_text(json.dumps({'modules': {}}))
    previous = tmp / 'previous.json'
    previous.write_text(json.dumps({'repo': 'r', 'modules': {}, 'build_secs': 840.0}))
    kept = shard.history('r', art, previous, None, **history_args(art))
    check(
        'a week of failed pulls does not replace 840 s with zero, with `job` present and absent',
        ok=kept is not None and kept['build_secs'] == 840.0,
        detail=str(kept),
    )
    one = art / 'gremlins-r-4'
    one.mkdir()
    (one / 'meta.json').write_text(json.dumps({'repo': 'r', 'attempt': '4'}))
    run_shard('costs', '--build-secs=600', '--out', str(one / 'gremlins-costs.json'))
    mixed = shard.history('r', art, previous, None, **history_args(art))
    check(
        'failed pulls: one measured build among unknown ones is the estimate, undiluted',
        ok=mixed is not None and mixed['build_secs'] == 600.0,
        detail=str(mixed),
    )
    entry = {
        'mode': 'per-package',
        'workers': 1,
        'setup_secs': 1.0,
        'packages': {},
        'files': {'a.go': {'runnable': 1, 'prior_secs': 5.0}},
        'blobs': {},
    }
    _, warnings = shard.assign(
        {'repo': 'r', 'sha': FIXTURE_SHA, 'modules': {'.': entry}},
        {'repo': 'r', 'modules': {}, 'build_secs': None},
    )
    check(
        'failed pulls: a plan with no build estimate says its projection leaves the build out '
        'instead of pricing it as free',
        ok=any('no measured gremlins build' in workflow_commands.render(w) for w in warnings),
        detail=str([workflow_commands.render(w) for w in warnings]),
    )


def test_aggregate_policy_mixture_round_trips_the_tracker(tmp: Path) -> None:
    a, b = 'min60-coef3', 'min60-coef12'

    def attempt(policies: dict[str, str], efficacy: float) -> dict:
        rows = [{'dir': d, 'timeout_policy': p} for d, p in policies.items()]
        merge = load_script('gremlins_merge_shards', MERGE)
        return {
            'test_efficacy': efficacy,
            'mutations_coverage': 100.0,
            'mutants_killed': 1,
            'mutants_lived': 1,
            'mutants_total': 2,
            'timeout_policy': merge.policy_identifier(rows),
            'modules': rows,
            'files': [],
        }

    week = [attempt({'.': a, 'tools': b}, 50.0)] * 2
    agg = gremlins_aggregate.aggregate(week)
    token = agg['timeout_policy']
    body1, _ = gremlins_aggregate.build_body(
        'r', '2026-11-23', agg, 'https://x/runs/1', '', 'default', 'cplieger/ci'
    )
    cells = gremlins_aggregate.trackerlib.history_rows(body1, gremlins_aggregate.HISTORY_SENTINEL)
    check(
        'policy token: a mixture renders as one whitespace-free token that row_policy reads back',
        ok=token == f'mixed[.={a};tools={b}]'
        and not re.search(r'\s', token)
        and bool(cells)
        and gremlins_aggregate.row_policy(cells[0]) == token,
        detail=f'{token!r} {cells[:1]}',
    )
    body2, flag2 = gremlins_aggregate.build_body(
        'r', '2026-11-30', agg, 'https://x/runs/2', body1, 'default', 'cplieger/ci'
    )
    check(
        'policy token: the same mixture a week later, reread from the rendered tracker, raises '
        'no mutation-regression flag and no switch marker',
        ok=not flag2 and 'switched from' not in body2 and 'Timeout policy switched' not in body2,
        detail=body2[:600],
    )
    low = gremlins_aggregate.aggregate([attempt({'.': a, 'tools': b}, 10.0)] * 2)
    _, flag3 = gremlins_aggregate.build_body(
        'r', '2026-12-07', low, 'https://x/runs/3', body2, 'default', 'cplieger/ci'
    )
    check(
        "policy token: the reread weeks stay the mixture's baseline, so a drop under it is flagged",
        ok=flag3,
    )
    one, two = attempt({'.': a}, 50.0), attempt({'.': b}, 50.0)
    aab = gremlins_aggregate.aggregate([one, one, two])['timeout_policy']
    abb = gremlins_aggregate.aggregate([one, two, two])['timeout_policy']
    check(
        'policy token: attempt sets [A,A,B] and [A,B,B] render differently, each counting the '
        'attempts per module policy',
        ok=aab == f'mixed[.={b};.={a}x2]' and abb == f'mixed[.={b}x2;.={a}]',
        detail=f'{aab!r} {abb!r}',
    )


def test_module_names_keep_their_identity_across_the_boundary(tmp: Path) -> None:
    proc, plan = plan_repo(
        tmp, 'dash', {'-h': ('github.com/cplieger/dash/h', SMALL_ENV, SMALL_PACKAGES)}
    )
    check(
        'module identity: a module named -h is sized and planned under its own name',
        ok=proc.returncode == 0 and plan is not None and list(plan['modules']) == ['-h'],
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    rec = tmp / 'h.times'
    rec.write_text(
        '#start\t1100.0\n'
        f'1101.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "a.go", "1:2")}\n'
        f'1110.0\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4")}\n'
    )
    out = tmp / 'costs.json'
    proc = run_shard(
        'costs', *cost_argv([('-h', rec)], workers=1, launch='1000.0'), '--out', str(out)
    )
    doc = json.loads(out.read_text()) if proc.returncode == 0 else {}
    check(
        'module identity: costs records the -h module under its own name',
        ok=list(doc.get('modules', {})) == ['-h'],
        detail=f'rc={proc.returncode} {doc} {proc.stderr[-300:]}',
    )
    report = result('example.com/r/h', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    args = manifest(tmp, '-h', [report])
    attached = [f'{args[i]}={args[i + 1]}' for i in range(0, len(args), 2)]
    merged_out = tmp / 'merged.json'
    proc = subprocess.run(
        [
            sys.executable,
            str(MERGE),
            '--out',
            str(merged_out),
            '--skip-module=-x',
            *attached,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    merged = json.loads(merged_out.read_text()) if proc.returncode == 0 else {}
    check(
        'module identity: merge folds the -h module and skips a -x one, both passed attached',
        ok=[m.get('dir') for m in merged.get('modules', [])] == ['-h'],
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    work = tmp / 'work-nl'
    nested_only_fixture(work, [], root=True)
    commit_fixture(
        work, {'x\n/go.mod': 'module example.com/r/x\n\ngo 1.26\n', 'x\n/x.go': 'package x\n'}
    )
    publish_fixture(tmp, 'nl', work)
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    prep, outputs = prepare(tmp, 'nl')
    refused = json.loads(outputs.get('refused') or 'null')
    check(
        'module identity: a go.mod whose directory ends in a newline is refused under that '
        'name, never measured as the directory with the newline stripped',
        ok=isinstance(refused, list)
        and [r.get('dir') for r in refused] == ['x\n']
        and outputs.get('modules') == '.'
        and 'skip: x ' not in prep.stdout,
        detail=f'rc={prep.returncode} {outputs!r} {prep.stdout[-400:]}',
    )


def forged_lines(out: str) -> tuple[list[str], list[str]]:
    """The lines of OUT carrying a FORGED marker, and those of them that reach the
    log as anything but one gha_say line: a leading `::` or any `##[` is a command."""
    forged = [line for line in out.splitlines() if 'FORGED' in line]
    raw = [line for line in forged if not line.startswith('- ') or '##[' in line]
    return forged, raw


def test_a_git_diagnostic_is_escaped_and_its_status_kept(tmp: Path) -> None:
    """git fetch and rev-parse diagnostics reach the log through gha_say.

    A planned commit supplies the refs and pathnames git quotes, so the wrapper below
    plants a command in each stream git writes, on success and failure.
    """
    work = tmp / 'work'
    sized = commit_fixture(work, {'go.mod': 'module example.com/esc\n', 'esc.go': 'package esc\n'})
    commit_fixture(work, {'later.go': 'package esc\n'}, message='after the plan')
    publish_fixture(tmp, 'esc', work)
    bindir = tmp / 'bin'
    bindir.mkdir()
    real = shlex.quote(shutil.which('git') or 'git')
    (bindir / 'git').write_text(
        '#!/usr/bin/env bash\n'
        'case "$*" in\n'
        '  "-C source fetch "*)\n'
        "    printf '##[error]FORGED fetch out\\n'; printf '::error::FORGED fetch err\\n' >&2\n"
        f'    {real} "$@" || exit\n'
        '    exit "${FETCH_RC:-0}" ;;\n'
        '  "-C source rev-parse "*)\n'
        "    printf '##[warning]FORGED rev-parse err\\n' >&2 ;;\n"
        'esac\n'
        f'exec {real} "$@"\n'
    )
    (bindir / 'git').chmod(0o755)
    path = f'{bindir}:{os.environ["PATH"]}'
    for rc in ('0', '7'):
        shutil.rmtree(tmp / 'source', ignore_errors=True)
        shutil.rmtree(tmp / 'prep', ignore_errors=True)
        proc, outputs = prepare(
            tmp, 'esc', extra_env={'PATH': path, 'PLANNED_SHA': sized, 'FETCH_RC': rc}
        )
        forged, raw = forged_lines(proc.stdout + proc.stderr)
        # Both of the fetch's streams, and the rev-parse's only where the fetch let it run.
        want = 3 if rc == '0' else 2
        status = (
            proc.returncode == 0 and outputs.get('sha') == sized
            if rc == '0'
            else proc.returncode == 7 and 'sha' not in outputs
        )
        check(
            f'a git diagnostic carrying ##[ is escaped and the git status is preserved '
            f'(fetch exit {rc})',
            ok=status and len(forged) == want and not raw,
            detail=f'rc={proc.returncode} {outputs!r} forged={forged} raw={raw}',
        )
    # jq quotes the start of a value it cannot match, and a plan carries target file names.
    plan = tmp / 'forged-plan.json'
    plan.write_text(json.dumps({'sha': ['##[error]FORGED']}))
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    proc, outputs = prepare(tmp, 'esc', str(plan), '1')
    out = proc.stdout + proc.stderr
    check(
        "a plan jq cannot read reaches the log escaped and jq's status is preserved",
        ok=proc.returncode == 5
        and 'sha' not in outputs
        and '##[' not in out
        and '#%23[error]' in out,
        detail=f'rc={proc.returncode} {out[-300:]}',
    )


def container_streams(tmp: Path, run_rc: int, install_rc: int = 0) -> subprocess.CompletedProcess:
    """gremlins-container.sh under a docker stub that plants a command in both streams
    of the primary pull (which fails), the fallback pull, the gremlins build and the
    measured container, which exits RUN_RC; INSTALL_RC fails every build attempt."""
    work = tmp / 'container'
    shutil.rmtree(work, ignore_errors=True)
    sha = container_layout(work, '.', '0')
    path = stub_tools(
        tmp / 'streams-bin',
        {
            'tar': (
                f'{shutil.which("tar")} "$@"; rc=$?\n'
                "printf '##[error]FORGED tree err\\n' >&2\n"
                'exit "$rc"'
            ),
            'docker': (
                'case "$1" in\n'
                '  pull)\n'
                '    printf \'##[error]FORGED pull out %s\\n\' "$2"\n'
                '    printf \'::error::FORGED pull err %s\\n\' "$2" >&2\n'
                '    case "$2" in *.*.*) exit 1 ;; esac\n'
                '    exit 0 ;;\n'
                '  run) ;;\n'
                '  *) exit 0 ;;\n'
                'esac\n'
                'case " $* " in\n'
                '  *" go install "*)\n'
                "    printf '::warning::FORGED build out\\n'\n"
                "    printf '##[error]FORGED build err\\n' >&2\n"
                f'    [ {install_rc} -eq 0 ] || exit {install_rc}\n'
                '    for a in "$@"; do case "$a" in *:/out) d="${a%:/out}"; mkdir -p "$d"; '
                ': >"$d/gremlins"; chmod 0755 "$d/gremlins" ;; esac; done\n'
                '    exit 0 ;;\n'
                'esac\n'
                "printf '::error file=go.mod::FORGED run out\\n'\n"
                "printf '##[endgroup]FORGED run err\\n' >&2\n"
                f'exit {run_rc}'
            ),
        },
    )
    return subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': path,
            'GREMLINS_VERSION': 'v1.2.3',
            'GREMLINS_BUILD_GO_VERSION': '1.27.4',
            'PROBE_TIMEOUT': '600',
            'JOB_TIMEOUT_MINUTES': '350',
            'PLANNED_SHA': sha,
            'READBACK_SLEEP': '0',
        },
    )


def test_container_streams_are_escaped_at_the_host_boundary(tmp: Path) -> None:
    """Every stream a docker client relays reaches the log as gha_say lines.

    Deferred to CI: what a real daemon, registry and gremlins build print; the
    stub stands in for each and plants a workflow command in both of its streams.
    """
    proc = container_streams(tmp, 3)
    forged, raw = forged_lines(proc.stdout + proc.stderr)
    seen = {' '.join(line.split()[1:4]) for line in forged}
    check(
        'both measured-container streams are escaped at the host boundary',
        ok=proc.returncode == 3
        and not raw
        and {'::error file=go.mod::FORGED run', '#%23[endgroup]FORGED run err'} <= seen,
        detail=f'rc={proc.returncode} raw={raw} seen={sorted(seen)}',
    )
    check(
        "container: the failed module's annotation is the host's, from its slot and status",
        ok='::error::module . (slot 0) exited 3 in its container' in proc.stdout.splitlines(),
        detail=proc.stdout[-400:],
    )
    check(
        'container: the pull, build and tree streams are escaped, the primary pull keeping stdout '
        'alone',
        ok=not raw
        and {
            '#%23[error]FORGED pull out golang:1.26.1',
            '#%23[error]FORGED pull out golang:1.26',
            '::error::FORGED pull err golang:1.26',
            '::warning::FORGED build out',
            '#%23[error]FORGED build err',
            '#%23[error]FORGED tree err',
        }
        <= {line[2:] for line in forged}
        and '::error::FORGED pull err golang:1.26.1' not in {line[2:] for line in forged},
        detail=f'forged={forged}',
    )
    proc = container_streams(tmp, 0, install_rc=6)
    forged, raw = forged_lines(proc.stdout + proc.stderr)
    check(
        'container: an escaped build keeps its own exit through the retries',
        ok=proc.returncode == 6 and not raw and '(exhausted, last exit 6)' in proc.stdout,
        detail=f'rc={proc.returncode} raw={raw} {proc.stdout[-300:]}',
    )
    proc = container_streams(tmp, 0)
    check(
        'container: a module that exits 0 gets no host annotation and keeps its status',
        ok=proc.returncode == 0 and 'exited 0 in its container' not in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    smoke = subprocess.run(
        ['bash', '--norc', '--noprofile', str(HERE / 'gremlins-smoke.sh')],
        capture_output=True,
        text=True,
        check=False,
        env={
            'PATH': stub_tools(
                tmp / 'smoke-streams-bin',
                {
                    'docker': "printf '::error::FORGED smoke out\\n'\n"
                    "printf '##[error]FORGED smoke err\\n' >&2\nexit 5"
                },
            ),
            'TMPDIR': str(tmp),
            'GREMLINS_VERSION': 'v0.0.0',
            'GREMLINS_BUILD_GO_VERSION': '1.99',
        },
    )
    forged, raw = forged_lines(smoke.stdout + smoke.stderr)
    check(
        'smoke: both build streams are escaped and the build exit is reported',
        ok=smoke.returncode == 1
        and len(forged) == 2
        and not raw
        and '::error::gremlins v0.0.0 did not install in golang:1.99 (exit 5)' in smoke.stdout,
        detail=f'rc={smoke.returncode} raw={raw} {smoke.stdout[-300:]}',
    )


def test_a_replayed_stream_keeps_its_unterminated_last_line(tmp: Path) -> None:
    """A command killed mid-write leaves its last diagnostic with no newline, and a
    `while read` replay drops exactly that line, so every script replays through
    gha-log.sh's one gha_say_lines and none carries a loop of its own."""
    bindir = tmp / 'bin'
    bindir.mkdir()
    (bindir / 'tar').write_text(
        '#!/usr/bin/env bash\ncase "$1" in -cf) printf \'tar: ##[error]FORGED cut\' >&2; exit 2 ;; esac\ncat >/dev/null\n'
    )
    (bindir / 'tar').chmod(0o755)
    (tmp / 'dest').mkdir()
    src, proc = call_shell(
        'copy_tree',
        str(tmp / 'dest'),
        env={'PATH': f'{bindir}:{os.environ["PATH"]}', 'SEED_ROOT': str(tmp)},
    )
    forged, raw = forged_lines(proc.stdout + proc.stderr)
    check(
        "replay: copy_tree keeps tar's unterminated diagnostic as one escaped line and its status",
        ok=bool(src) and proc.returncode == 2 and len(forged) == 1 and not raw,
        detail=f'rc={proc.returncode} forged={forged} raw={raw}',
    )
    loops = [
        f'{path.name}:{n}'
        for path in (RUNNER, CONTAINER, PREPARE, HERE / 'gremlins-smoke.sh')
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if re.search(r'while IFS= read -r \w+.*gha_say\b|^say_lines\(\)', line)
    ]
    check(
        'replay: no gremlins shell script open-codes a gha_say replay loop',
        ok=not loops,
        detail=f'{loops}',
    )


def test_prepare_carries_an_option_shaped_refusal_into_its_record(tmp: Path) -> None:
    """A module dir named like an option is a refusal the record carries, not an option jq eats.

    With healthy `a` beside mode-refused `-r` and `-x`, jq read `-r` as its own raw-output
    flag and aborted on the unknown `-x`, so the refusal went out of the record empty or the
    preparation died before any healthy module got a slot
    (https://github.com/jqlang/jq/blob/jq-1.8.1/src/main.c#L347-L365).
    """
    src = tmp / 'src-tree'
    commit_fixture(
        src,
        {
            'a/go.mod': 'module example.com/a\n\ngo 1.26\n',
            'a/a.go': 'package a\n',
            'real/go.mod': 'module example.com/real\n\ngo 1.26\n',
            'real/real.go': 'package real\n',
        },
    )
    for d in ('-r', '-x'):
        (src / d).mkdir()
        (src / d / 'go.mod').symlink_to('../real/go.mod')
        subprocess.run(['git', '-C', str(src), 'add', '--', f'{d}/go.mod'], check=True)
    sha = commit_fixture(src, {'-r/r.go': 'package r\n', '-x/x.go': 'package x\n'}, 'option dirs')
    publish_fixture(tmp, 'opt', src)
    proc, outputs = prepare(tmp, 'opt')
    refused = json.loads(outputs.get('refused') or 'null')
    check(
        'prepare option-shaped refusal: each option-shaped dir is in the record with its reason '
        'and the healthy modules keep their slots',
        ok=proc.returncode == 0
        and outputs.get('sha') == sha
        and outputs.get('modules') == 'a real'
        and refused
        == [
            {'dir': d, 'reason': 'its go.mod is no regular file at the pinned commit'}
            for d in ('-r', '-x')
        ],
        detail=f'rc={proc.returncode} {outputs!r} {proc.stdout[-400:]}',
    )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    # A jq that refuses the refusal list: no output line may be written from a value
    # it did not produce, so the step fails instead of publishing an empty refusal set.
    refusing = stub_tools(tmp / 'refusing-jq', {'jq': 'exit 5'}).replace(
        ':/usr/bin:/bin', f':{os.environ["PATH"]}'
    )
    lost, outputs = prepare(tmp, 'opt', extra_env={'PATH': refusing})
    check(
        'prepare option-shaped refusal: a serialization jq refused writes no module list at all',
        ok=lost.returncode != 0
        and 'did not serialize' in lost.stdout
        and 'modules' not in outputs
        and 'refused' not in outputs,
        detail=f'rc={lost.returncode} {outputs!r} {lost.stdout[-300:]}',
    )


def test_prepare_names_the_selected_module_it_refused(tmp: Path) -> None:
    """A call aimed at one module that was refused records that module's own refusal.

    The record is the call's one entry, so a module input naming a refused dir says why
    that module was not measured rather than reading as a repository with none to measure.
    """
    src = tmp / 'src-tree'
    commit_fixture(
        src,
        {
            'a/go.mod': 'module example.com/a\n\ngo 1.26\n',
            'a/a.go': 'package a\n',
            'real/go.mod': 'module example.com/real\n\ngo 1.26\n',
            'real/real.go': 'package real\n',
        },
    )
    (src / 'b').mkdir()
    (src / 'b' / 'go.mod').symlink_to('../real/go.mod')
    subprocess.run(['git', '-C', str(src), 'add', '--', 'b/go.mod'], check=True)
    commit_fixture(src, {'b/b.go': 'package b\n'}, 'linked go.mod')
    publish_fixture(tmp, 'sel', src)
    proc, outputs = prepare(tmp, 'sel', extra_env={'GREMLINS_MODULE': 'b'})
    refused = json.loads(outputs.get('refused') or 'null')
    check(
        'prepare selected refusal: the record holds the selected dir with its reason, no module '
        'is measured, and the error names the dir',
        ok=proc.returncode != 0
        and outputs.get('modules') == ''
        and outputs.get('untested') == ''
        and refused
        == [{'dir': 'b', 'reason': 'its go.mod is no regular file at the pinned commit'}]
        and 'the module input names b of sel, which this call refused: its go.mod is no regular '
        'file at the pinned commit'
        in proc.stdout,
        detail=f'rc={proc.returncode} {outputs!r} {proc.stdout[-400:]}',
    )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    none, outputs = prepare(tmp, 'sel', extra_env={'GREMLINS_MODULE': 'nope'})
    refused = json.loads(outputs.get('refused') or 'null')
    check(
        'prepare selected refusal: a module input naming no dir of the repo is still the generic '
        'refusal, with an empty record',
        ok=none.returncode != 0
        and refused == []
        and 'the module input names no measurable Go module of sel' in none.stdout,
        detail=f'rc={none.returncode} {outputs!r} {none.stdout[-300:]}',
    )


def test_prepare_materialises_no_working_tree_of_the_measured_repo(tmp: Path) -> None:
    """The clone writes no file of the measured repository and reads every module out of the tree.

    A checkout runs the default branch's own attributes, smudge filters and LFS drivers before
    the negative attributes are in place, and can fail or stall on a commit the plan never
    named. A --no-checkout clone's index is empty too, so `git ls-files` lists nothing here and
    the pinned tree is the only listing of the commit's paths.
    """
    work = tmp / 'work'
    commit_fixture(
        work,
        {
            'go.mod': 'module example.com/p\n\ngo 1.26\n',
            'p.go': 'package p\n',
            'nested/go.mod': 'module example.com/p/nested\n\ngo 1.26\n',
            'nested/n.go': 'package nested\n',
        },
    )
    publish_fixture(tmp, 'notree', work)
    log = tmp / 'git.log'
    path = git_logger(tmp / 'bin', log)
    proc, outputs = prepare(tmp, 'notree', extra_env={'PATH': path})
    rows = log.read_text() if log.exists() else ''
    indexed = subprocess.run(
        ['git', '-C', str(tmp / 'source'), 'ls-files'],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    check(
        'prepare no checkout: source/ holds nothing but the host-owned .git, the index is empty '
        'and no read of the measured repo goes through it',
        ok=proc.returncode == 0
        and outputs.get('modules') == '. nested'
        and sorted(p.name for p in (tmp / 'source').iterdir()) == ['.git']
        and indexed == ''
        and '--no-checkout' in rows
        and ' checkout ' not in rows
        and 'ls-files' not in rows,
        detail=f'rc={proc.returncode} {outputs!r} indexed={indexed!r} {rows!r:.400}',
    )
    attributes = tmp / 'source' / '.git' / 'info' / 'attributes'
    check(
        'prepare no checkout: the negative attributes are in place before any object of the '
        'measured repository could be materialised',
        ok=attributes.exists()
        and attributes.read_text().startswith('* -export-ignore -export-subst'),
        detail=attributes.read_text() if attributes.exists() else 'missing',
    )


def test_prepare_stops_at_the_deadline_it_was_stamped(tmp: Path) -> None:
    """Every git call of the preparation is bounded by the deadline its own job stamped.

    A clone or a tree listing that outlived the job's cap took the step down before any
    refusal was recorded, and spent the sizing runs' time and the upload reserve with it.
    """
    work = tmp / 'work'
    commit_fixture(work, {'go.mod': 'module example.com/p\n\ngo 1.26\n', 'p.go': 'package p\n'})
    publish_fixture(tmp, 'bounded', work)
    tlog = tmp / 'timeout.log'
    path = stub_tools(
        tmp / 'bin', {'timeout': f'printf "%s\\n" "$*" >>"{tlog}"\nexec /usr/bin/timeout "$@"'}
    ).replace(':/usr/bin:/bin', f':{os.environ["PATH"]}')
    proc, outputs = prepare(
        tmp,
        'bounded',
        extra_env={'PATH': path, 'PREPARE_DEADLINE': str(int(time.time()) + 65)},
    )
    rows = tlog.read_text().splitlines() if tlog.exists() else []
    bounds = [int(m[1]) for r in rows if (m := re.match(r'-k 60 (\d+) git ', r))]
    calls = [m[1] for r in rows if (m := re.match(r'-k 60 \d+ git (?:-C source )?(\S+)', r))]
    check(
        'prepare deadline: the clone, the pin and the tree listing each run inside what is left '
        'of the deadline, less the kill grace',
        ok=proc.returncode == 0
        and outputs.get('modules') == '.'
        and 'clone' in calls
        and 'ls-tree' in calls
        and bool(bounds)
        and all(2 <= b <= 5 for b in bounds),
        detail=f'rc={proc.returncode} {calls} {bounds} {rows!r:.300}',
    )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    spent, outputs = prepare(
        tmp, 'bounded', extra_env={'PREPARE_DEADLINE': str(int(time.time()) - 1)}
    )
    check(
        'prepare deadline: a deadline already spent clones nothing, exits 124 and writes no '
        'module list',
        ok=spent.returncode == 124
        and not (tmp / 'source').exists()
        and outputs == {}
        and 'the deadline passed before the preparation of bounded began' in spent.stdout,
        detail=f'rc={spent.returncode} {outputs!r} {spent.stdout[-300:]}',
    )


def test_shard_blobmap_prices_no_symlink_and_refuses_a_failed_listing(tmp: Path) -> None:
    """A .go symlink is a blob whose id is its LINK TEXT, so the map names it unpriced.

    gremlins analyses the file the link names
    (https://github.com/go-gremlins/gremlins/blob/v0.8.0/internal/engine/engine.go#L157-L176),
    while the link's own id stays the same when that file changes, so a cost keyed to it
    would be charged to bytes nobody measured. v0.8.0's walk also skips testdata and
    vendor directories (isSkippedDir), neither of which covers this root-level symlink.
    """
    shard = load_script('gremlins_shard', SHARD)
    src = tmp / 'src'
    commit_fixture(
        src,
        {
            'go.mod': 'module example.com/m\n\ngo 1.26\n',
            'a.go': 'package m\n',
            'a_test.go': 'package m\n',
            'real/b.go': 'package real\n',
        },
    )
    (src / 'link.go').symlink_to('real/b.go')
    subprocess.run(['git', '-C', str(src), 'add', '--', 'link.go'], check=True)
    sha = commit_fixture(src, {'c.go': 'package m\n'}, 'linked go file')
    got = shard.blobs(src, sha, '.')
    want = {}
    for name in ('a.go', 'c.go', 'real/b.go'):
        want[name] = subprocess.run(
            ['git', '-C', str(src), 'rev-parse', f'{sha}:{name}'],
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    check(
        'blobmap: every regular .go file is priced at its own blob, the test file and the .go '
        'symlink at none',
        ok=got == want,
        detail=f'{got} != {want}',
    )
    failed = ''
    try:
        shard.blobs(src, 'b' * 40, '.')
    except shard.UnsizedError as exc:
        failed = str(exc)
    check(
        'blobmap: a listing git refused is a refusal naming it, not an empty map',
        ok='ls-tree of . at' in failed,
        detail=failed,
    )
    out = tmp / 'blobs.json'
    proc = run_shard(
        'blobmap', '--source', str(src), '--sha', 'b' * 40, '--module', '.', '--out', str(out)
    )
    check(
        'blobmap: the prepare step fails for a map it cannot build instead of writing a partial '
        'one',
        ok=proc.returncode != 0 and 'no blob map of module' in proc.stderr and not out.exists(),
        detail=f'rc={proc.returncode} {proc.stderr[-200:]}',
    )
    raw = tmp / 'raw'
    commit_fixture(raw, {'go.mod': 'module example.com/r\n\ngo 1.26\n'})
    (raw / os.fsdecode(b'bad\xff.go')).write_text('package r\n')
    subprocess.run(['git', '-C', str(raw), 'add', '--', os.fsdecode(b'bad\xff.go')], check=True)
    raw_sha = commit_fixture(raw, {'ok.go': 'package r\n'}, 'a name that is not UTF-8')
    raw_out = tmp / 'raw-blobs.json'
    proc = run_shard(
        'blobmap', '--source', str(raw), '--sha', raw_sha, '--module', '.', '--out', str(raw_out)
    )
    doc = json.loads(raw_out.read_text()) if raw_out.exists() else {}
    check(
        'blobmap: a .go name that does not decode as UTF-8 is left unpriced and named, instead '
        'of two raw names replacing to one key',
        ok=proc.returncode == 0
        and sorted(doc.get('blobs', {})) == ['ok.go']
        and 'not UTF-8' in proc.stderr,
        detail=f'rc={proc.returncode} {doc} {proc.stderr[-200:]}',
    )


def host_slot_fixture(
    tmp: Path, name: str, tools: dict[str, str] | None = None, module: str = '.', slot: str = '0'
) -> tuple[Path, Path, dict[str, str]]:
    """WORK as gremlins-prepare.sh leaves it for MODULE at SLOT, plus a stub docker and the env.

    The stub logs every call to WORK/docker.log, writes the cidfile the measured run asks for
    and exits RUN_EXIT, answers `kill` with KILL_EXIT and `ps` with PS_OUT, and removes for
    real what a reclaim run is given. The gremlins binary is already published, so no build
    runs. Returns WORK, the log and the environment gremlins-container.sh needs.
    """
    work = tmp / name
    sha = container_layout(work, module, slot)
    (work / 'scripts').mkdir(parents=True, exist_ok=True)
    (work / 'gremlins-bin').mkdir(parents=True, exist_ok=True)
    (work / 'gremlins-bin' / 'gremlins').write_text('')
    (work / 'gremlins-bin' / 'gremlins').chmod(0o755)
    calls = work / 'docker.log'
    stub = (
        f'printf "%s\\n" "$*" >>"{calls}"\n'
        'case "$1" in\n'
        '  kill) exit "${KILL_EXIT:-0}" ;;\n'
        '  ps)\n'
        '    [ -z "${PS_OUT:-}" ] || printf "%s\\n" "${PS_OUT}"\n'
        '    exit 0\n'
        '    ;;\n'
        '  pull) exit 0 ;;\n'
        '  run)\n'
        '    cid=; prev=; last=\n'
        '    for a in "$@"; do\n'
        '      [ "$prev" = --cidfile ] && cid="$a"\n'
        '      prev="$a"; last="$a"\n'
        '    done\n'
        '    case " $* " in\n'
        '      *" rm -rf "*)\n'
        '        for a in "$@"; do case "$a" in *:/reclaim) p="${a%:/reclaim}" ;; esac; done\n'
        f'        : >"{work / "reclaimed"}"\n'
        '        /usr/bin/rm -rf "$p/${last##*/}"\n'
        '        exit 0\n'
        '        ;;\n'
        '    esac\n'
        '    [ -z "$cid" ] || printf "deadbeefcafe\\n" >"$cid"\n'
        '    exit "${RUN_EXIT:-0}"\n'
        '    ;;\n'
        'esac\n'
        'exit 0\n'
    )
    path = stub_tools(tmp / f'{name}-bin', {'docker': stub, 'nproc': 'echo 4', **(tools or {})})
    env = {
        'PATH': f'{path.split(":")[0]}:{os.environ["PATH"]}',
        'GREMLINS_VERSION': 'v1.2.3',
        'GREMLINS_BUILD_GO_VERSION': '1.27.4',
        'PROBE_TIMEOUT': '600',
        'JOB_TIMEOUT_MINUTES': '350',
        'PLANNED_SHA': sha,
    }
    return work, calls, env


def test_container_reaps_an_abnormally_dead_client_and_refuses_to_release_its_slot(
    tmp: Path,
) -> None:
    """A client that died with its container still running stops the dispatch.

    `docker run` without a terminal leaves its container to the daemon when the client is
    killed, so deleting the cidfile on an ordinary failure left the next module sharing the
    host with a measurement that was still running, still holding memory and still writing
    its own planning files.
    """
    work, calls, env = host_slot_fixture(tmp, 'reap')

    def run(extra: dict[str, str]) -> tuple[subprocess.CompletedProcess, list[str]]:
        calls.unlink(missing_ok=True)
        proc = subprocess.run(
            ['bash', str(CONTAINER), '.', '0', 'run'],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env={**env, **extra},
        )
        return proc, calls.read_text().splitlines() if calls.exists() else []

    cid = work / 'gremlins-run-0.cid'
    proc, rows = run({'RUN_EXIT': '137', 'KILL_EXIT': '1', 'PS_OUT': 'deadbeefcafe'})
    check(
        'host lifecycle: a client that died 137 with its container still listed keeps the '
        'cidfile, names the listing and exits the status that stops the dispatch',
        ok=proc.returncode == 123
        and cid.exists()
        and cid.read_text().strip() == 'deadbeefcafe'
        and 'did not stop on docker kill and its listing is deadbeefcafe' in proc.stdout
        and 'not established as stopped, so no later module is dispatched' in proc.stdout
        and (work / 'work' / '0').is_dir(),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-400:]}',
    )
    cid.unlink(missing_ok=True)
    proc, rows = run({'RUN_EXIT': '137'})
    check(
        'host lifecycle: a client that died 137 whose container the kill stopped keeps its own '
        'status and gives the slot up',
        ok=proc.returncode == 137
        and [r for r in rows if r.startswith('kill ')] == ['kill deadbeefcafe']
        and not cid.exists()
        and not (work / 'work' / '0').exists(),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-300:]}',
    )
    cid.unlink(missing_ok=True)
    proc, rows = run({'RUN_EXIT': '0', 'KILL_EXIT': '1', 'PS_OUT': 'deadbeefcafe'})
    check(
        'host lifecycle: a client that exited 0 behind a container the daemon still lists is '
        'reaped too, and stops the dispatch when it cannot be stopped',
        ok=proc.returncode == 123 and cid.exists() and any(r.startswith('ps ') for r in rows),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-300:]}',
    )


def test_container_refuses_a_module_whose_config_destination_is_a_directory(tmp: Path) -> None:
    """A tracked `.gremlins.yaml` DIRECTORY defeats the `rm -f` that clears the mount point.

    `rm -f` unlinks a regular file or a link, so the module is refused with the mode its own
    commit carries at that path instead of failing its tree build with no reason given.
    """
    (tmp / 'cfgdir' / 'source').mkdir(parents=True)
    commit_fixture(tmp / 'cfgdir' / 'source', {'.gremlins.yaml/keep': 'not a file\n'}, 'cfg dir')
    work, calls, env = host_slot_fixture(tmp, 'cfgdir')
    proc = subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )
    rows = calls.read_text().splitlines() if calls.exists() else []
    check(
        'host config destination: a module whose .gremlins.yaml is a tracked directory is '
        'refused with that mode, and no measured container is started for it',
        ok=proc.returncode == 1
        and 'its .gremlins.yaml is mode 040000' in proc.stdout
        and not any(':/work ' in r for r in rows),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-300:]}',
    )


def test_container_refuses_a_module_when_the_host_reserve_is_spent(tmp: Path) -> None:
    """Private slots share one filesystem with the host's own record and upload.

    A result the module before it left can leave the next module without the space its
    extraction, its report or the shard's upload needs, which loses every finished module's
    result as well as its own. The module is refused with the measurement instead.
    """
    df = (
        'printf "Filesystem blocks Used Available Capacity Mounted\\n"\n'
        'case "$1" in\n'
        '  -Pm) printf "f 1 1 %s 99%% /\\n" "${FREE_MB:-100000}" ;;\n'
        '  -Pi) printf "f 1 1 %s 99%% /\\n" "${FREE_INODES:-100000}" ;;\n'
        'esac\n'
    )
    work, calls, env = host_slot_fixture(tmp, 'reserve', tools={'df': df})

    def run(extra: dict[str, str]) -> tuple[subprocess.CompletedProcess, list[str]]:
        calls.unlink(missing_ok=True)
        proc = subprocess.run(
            ['bash', str(CONTAINER), '.', '0', 'run'],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env={**env, **extra},
        )
        return proc, calls.read_text().splitlines() if calls.exists() else []

    proc, rows = run({'FREE_MB': '100'})
    check(
        'host reserve: a module whose filesystem has less free than the host reserves is refused '
        'with the bytes it measured, and no container measures it',
        ok=proc.returncode == 1
        and '100 MiB free where the host reserves 512 MiB' in proc.stdout
        and not any(':/work ' in r for r in rows),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-300:]}',
    )
    proc, rows = run({'FREE_INODES': '10'})
    check(
        'host reserve: free inodes are measured beside free bytes, since a report needs an inode '
        'whatever the bytes say',
        ok=proc.returncode == 1
        and '10 inodes free where the host reserves 2048' in proc.stdout
        and not any(':/work ' in r for r in rows),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-300:]}',
    )
    proc, rows = run({})
    check(
        'host reserve: a module whose filesystem has the reserve free is measured',
        ok=proc.returncode == 0 and any(':/work ' in r for r in rows),
        detail=f'rc={proc.returncode} rows={rows} {proc.stdout[-300:]}',
    )


def test_container_reclaims_a_root_owned_slot_before_the_next_module(tmp: Path) -> None:
    """The container runs as root and can leave a slot the runner uid cannot empty.

    A mode-0700 directory root wrote refuses the runner's own `rm -rf`, so the slot is
    reclaimed through one short run of the module image as root and the removal is verified.
    A slot still there after that is this module's refusal, not a warning carried into its
    measurement.
    """
    work, calls, env = host_slot_fixture(tmp, 'reclaim')
    marker = work / 'reclaimed'
    # An `rm -rf` of a slot that fails until the reclaim container has run, as a root-owned
    # mode-0700 directory does for the runner uid.
    rm = (
        'case " $* " in\n'
        f'  *"{work}/results/0"* | *"{work}/work/0"*)\n'
        f'    [ -e "{marker}" ] || exit 1\n'
        '    ;;\n'
        'esac\n'
        'exec /usr/bin/rm "$@"\n'
    )
    path = stub_tools(tmp / 'reclaim-bin', {'rm': rm})
    marker.unlink(missing_ok=True)
    (work / 'results' / '0').mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={**env, 'PATH': f'{path.split(":")[0]}:{env["PATH"]}'},
    )
    rows = calls.read_text().splitlines() if calls.exists() else []
    reclaims = [r for r in rows if ' rm -rf ' in r]
    check(
        'host reclaim: a slot the runner uid cannot empty is reclaimed through the module image '
        'as root, and the module is then measured',
        ok=proc.returncode == 0
        and len(reclaims) == 1
        and '--user 0:0' in reclaims[0]
        and 'golang:1.26.1 rm -rf -- /reclaim/0' in reclaims[0]
        and any(':/work ' in r for r in rows),
        detail=f'rc={proc.returncode} reclaims={reclaims} {proc.stdout[-400:]}',
    )
    # The same slot with a reclaim that does not empty it either: the next dispatch is
    # refused for it rather than measured on a directory the host does not own.
    kept = stub_tools(tmp / 'kept-bin', {'rm': 'exit 1', 'docker': 'exit 0'})
    (work / 'results' / '0').mkdir(parents=True, exist_ok=True)
    refused = subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={**env, 'PATH': f'{kept.split(":")[0]}:{env["PATH"]}'},
    )
    check(
        'host reclaim: a slot that survives the reclaim refuses the module instead of leaving it '
        'a warning',
        ok=refused.returncode == 1
        and 'the host directory for module . is not usable' in refused.stdout,
        detail=f'rc={refused.returncode} {refused.stdout[-300:]}',
    )


def replay_module_loop(
    where: Path, modules: str, container: str, minutes: str = '350'
) -> tuple[subprocess.CompletedProcess, dict, list[str]]:
    """The run step's own module loop over MODULES, with CONTAINER as gremlins-container.sh.

    Returns the process, the state record the loop wrote and the `module|role` lines the
    container stub logged, in dispatch order.
    """
    import workflow_replay as wr

    step = next(
        s for s in workflow_jobs()['run']['steps'] if s.get('name', '').startswith('Run gremlins')
    )
    template = wr.Scope(
        {
            'matrix': {'repo': 'x', 'attempt': 1},
            'needs': {'setup': {'outputs': {'key': 'x'}}},
            'inputs': {'repository': 'x', 'module': ''},
        },
        {},
        [],
    ).render(step['run'])
    stub_tools(where / 'scripts', {})
    (where / 'scripts' / 'gremlins-shard.py').write_text(shard_stub())
    (where / 'scripts' / 'gremlins-merge.py').write_text(
        'import sys\nopen("merge.args", "w").write(" ".join(sys.argv[1:]))\n'
    )
    (where / 'scripts' / 'gremlins-container.sh').write_text(container)
    body = (
        template.replace('/tmp/gremlins-out.json', str(where / 'out.json'))
        .replace('/tmp/gremlins-modules.json', str(where / 'modules.json'))
        .replace('/tmp/gremlins-costs.json', str(where / 'costs.json'))
    )
    proc = subprocess.run(
        ['bash', '-c', body],
        cwd=where,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            'GITHUB_WORKSPACE': str(where),
            'REPO': 'x',
            'ATTEMPT': '1',
            'MODULES': modules,
            'JOB_TIMEOUT_MINUTES': minutes,
            **stamped_deadline('run', minutes),
            'SHARDS': '',
            'SHARD': '',
            'RUN_PLAN': '',
        },
    )
    states = where / 'modules.json'
    log = where / 'container.log'
    return (
        proc,
        json.loads(states.read_text()) if states.exists() else {},
        log.read_text().split() if log.exists() else [],
    )


def test_workflow_continues_past_an_ordinary_module_refusal_and_still_fails(tmp: Path) -> None:
    """A module-local refusal costs that module its measurement, never its siblings theirs.

    A tracked `.gremlins.yaml` directory defeating `rm -f` is one such refusal: the loop broke
    on any non-zero status, so every module queued behind it lost its run too and the shard's
    record said nothing about them.
    """
    container = (
        'printf \'%s|%s\\n\' "$1" "${3-}" >>container.log\nmkdir -p "results/$2"\ncase "$1" in\n'
        '  b) printf \'mutating\\n\' >"results/$2/gremlins-out.phase"; exit 1 ;;\n'
        '  *) printf \'#workers\\t2\\n\' >"results/$2/gremlins-out.json.times"; exit 0 ;;\n'
        'esac\n'
    )
    where = tmp / 'refused'
    proc, states, launched = replay_module_loop(where, '. b c', container)
    asked = (where / 'shard.args').read_text() if (where / 'shard.args').exists() else ''
    check(
        'workflow refusal: an ordinary module failure is recorded with its phase and exit, every '
        'module after it still runs, and the step fails for it',
        ok=proc.returncode == 1
        and launched == ['.|run', 'b|run', 'c|run']
        and states
        == {
            'modules': [
                {'module': '.', 'state': 'completed'},
                {'module': 'b', 'state': 'stopped', 'phase': 'mutating', 'exit': 1},
                {'module': 'c', 'state': 'completed'},
            ]
        }
        and 'module b is refused (phase mutating, exit 1)' in proc.stdout
        and 'gremlins failed for x' in proc.stdout,
        detail=f'rc={proc.returncode} {states} {launched} {proc.stdout[-400:]}',
    )
    check(
        'workflow refusal: a run with a refused module prices nothing at all, so no measure of '
        'the modules that did finish reaches next week',
        ok='costs' not in asked,
        detail=f'{asked!r:.400}',
    )


def test_workflow_stops_dispatching_when_a_container_cannot_be_confirmed_dead(tmp: Path) -> None:
    """Termination that cannot be established ends the dispatch.

    No later module can be measured beside a measurement that may still be running: it would
    take the memory and the CPUs the next module's workers were sized for.
    """
    container = (
        'printf \'%s|%s\\n\' "$1" "${3-}" >>container.log\nmkdir -p "results/$2"\ncase "$1" in\n'
        '  b) exit 123 ;;\n'
        '  *) printf \'#workers\\t2\\n\' >"results/$2/gremlins-out.json.times"; exit 0 ;;\n'
        'esac\n'
    )
    proc, states, launched = replay_module_loop(tmp / 'unreaped', '. b c', container)
    check(
        'workflow dispatch: a module whose container cannot be confirmed stopped ends the '
        'dispatch, leaves the module after it unstarted and fails the step with that status',
        ok=proc.returncode == 123
        and launched == ['.|run', 'b|run']
        and states
        == {
            'modules': [
                {'module': '.', 'state': 'completed'},
                {'module': 'b', 'state': 'stopped', 'exit': 123},
                {'module': 'c', 'state': 'unstarted'},
            ]
        }
        and 'module b cannot be confirmed stopped' in proc.stdout,
        detail=f'rc={proc.returncode} {states} {launched} {proc.stdout[-400:]}',
    )
    check(
        'workflow dispatch: the status the loop stops on is the one gremlins-container.sh exits '
        'with, so the two cannot drift apart',
        ok='UNREAPED_RC=123' in CONTAINER.read_text(),
        detail='UNREAPED_RC not found in scripts/gremlins-container.sh',
    )


def test_workflow_sizes_no_later_module_after_one_cannot_be_confirmed_dead(tmp: Path) -> None:
    """The plan job's sizing loop stops at the same status the run loop stops at.

    A later module's concurrency probe, worker count and per-pass timings would otherwise be
    measured beside a container the host could not kill, and that module's own exit of 0 would
    have the planner accept them as its price for next week's budget.
    """
    size = next(
        (
            s
            for s in workflow_jobs()['plan']['steps']
            if s.get('name') == "Size each module's mutation work"
        ),
        {},
    )
    where = tmp / 'unreaped-sizing'
    stub_tools(where / 'scripts', {})
    (where / 'scripts' / 'gremlins-container.sh').write_text(
        'printf \'%s\\n\' "$1" >>container.log\n[ "$1" != b ] || exit 123\n'
    )
    (where / 'scripts' / 'gremlins-shard.py').write_text(
        'import sys\nopen("shard.args", "w").write(" ".join(sys.argv[1:]))\n'
    )
    proc = subprocess.run(
        ['bash', '-c', size.get('run', 'false')],
        cwd=where,
        capture_output=True,
        text=True,
        check=False,
        env={
            **os.environ,
            'GITHUB_WORKSPACE': str(where),
            'REPO': 'x',
            'SHA': FIXTURE_SHA,
            'MODULES': '. b c',
            'JOB_TIMEOUT_MINUTES': '350',
            **stamped_deadline('plan', '90'),
        },
    )
    log = where / 'container.log'
    sized = log.read_text().split() if log.exists() else []
    args = (where / 'shard.args').read_text() if (where / 'shard.args').exists() else ''
    check(
        'workflow sizing: a module whose sizing container cannot be confirmed stopped sizes no '
        'later module, and every module after it is planned with no status of its own',
        ok=sized == ['.', 'b']
        and '--module=.=plan/modules/0 --sizing-exit=.=0' in args
        and '--sizing-exit=b=123' in args
        and '--module=c=plan/modules/2 --sizing-exit=c=none' in args,
        detail=f'rc={proc.returncode} {sized} {args!r:.300} {proc.stdout[-300:]}',
    )
    check(
        'workflow sizing: the stop names the module whose end the host could not establish, and '
        'the planner refuses a module it was given no status for',
        ok='module b cannot be confirmed stopped' in proc.stdout
        and load_script('gremlins_shard', SHARD).NO_SIZING_RUN == 'none'
        and 'UNREAPED_RC=123' in CONTAINER.read_text(),
        detail=f'{proc.stdout[-300:]}',
    )


def test_runner_classifies_a_phase_from_the_timer_that_fired(tmp: Path) -> None:
    """A bounded phase is a deadline stop only when its own bound killed it.

    deadline_rc read the clock, so a `go` the cgroup OOM-killer reaped inside the kill grace
    reached the host as the deadline, and a phase that chose 124 itself did too. Each phase
    now runs through a recorder that writes the status it chose and, from its TERM handler,
    the timer's own expiry record: that record is the firing, and NEITHER record being there
    is this run failing to record a phase that ran, which is no deadline at all.
    """
    src = deadline_src()
    check('timer: the deadline block extracted from gremlins-run.sh', ok=bool(src))
    if not src:
        return
    now = int(time.time())
    for label, recorded, expired, deadline, status, want in (
        (
            "no status of its own and the timer's expiry record",
            None,
            True,
            str(now + 600),
            '124',
            124,
        ),
        (
            'no status of its own and no expiry record either',
            None,
            False,
            str(now + 600),
            '124',
            122,
        ),
        (
            "no record at all after timeout's own -k KILL",
            None,
            False,
            str(now + 600),
            '137',
            124,
        ),
        ('its own success and no record of it', '', False, str(now + 600), '0', 122),
        (
            'a 137 of its own, the deadline inside the kill grace',
            '137',
            False,
            str(now + 10),
            '137',
            137,
        ),
        ('a 137 of its own, the whole deadline left', '137', False, str(now + 600), '137', 137),
        ('a 124 it chose itself', '124', False, str(now + 600), '124', 1),
        ('a failure of its own', '2', False, str(now + 600), '2', 2),
        ('its own success', '0', False, str(now + 600), '0', 0),
    ):
        rec = tmp / f'rec-{want}-{recorded}-{expired}'
        exp = rec.with_name(rec.name + '.expired')
        if recorded:
            rec.write_text(f'{recorded}\n')
        else:
            rec.unlink(missing_ok=True)
        if expired:
            exp.write_text('expired\n')
        else:
            exp.unlink(missing_ok=True)
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                f'set -uo pipefail\n{GHA_LOG}{src}\ndeadline_rc "$1" "$2"',
                'bash',
                status,
                str(rec),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={'PATH': os.environ['PATH'], 'RUN_DEADLINE': deadline},
        )
        check(
            f'timer: a phase that recorded {label} is reported as {want}',
            ok=proc.returncode == want,
            detail=f'rc={proc.returncode} recorded={recorded} deadline={deadline}',
        )
    srcs = [shell_function(fn) for fn in UNLEASH_FUNCS]
    check('timer: unleash_mutants extracted', ok=all(srcs))
    if not all(srcs):
        return
    for label, gremlins, deadline, want in (
        (
            'a pass its deadline bound had to kill',
            'trap "" TERM\ni=0\nwhile [ "$i" -lt 20 ]; do sleep 1; i=$((i + 1)); done',
            str(now + 64),
            124,
        ),
        (
            'a pass that exited 124 itself with the deadline hours away',
            'exit 124',
            str(now + 3600),
            1,
        ),
    ):
        where = tmp / f'pass-{want}'
        bin_dir = where / 'bin'
        bin_dir.mkdir(parents=True)
        (bin_dir / 'gremlins').write_text(f'#!/bin/sh\n{gremlins}\n')
        (bin_dir / 'gremlins').chmod(0o755)
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -euo pipefail\n{GHA_LOG}{src}{"".join(srcs)}\n{RUN_PATHS}'
                    'workers=1 coefficient=3 mode=per-package MODULE_REL=.\n'
                    'timeout_policy_base=min60\nPOLICY=min60-coef3\n'
                    'unleash_flags=(--coverpkg ./...)\ntimeout_flags=()\nmode_flags=()\n'
                    "passes=($'/cov/1.profile\\t1s')\nunleash_mutants"
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={
                **os.environ,
                'PATH': f'{bin_dir}:/usr/bin:/bin',
                'OUT': str(where / 'out.json'),
                'RUN_DEADLINE': deadline,
            },
        )
        stopped = 'the run deadline stopped mutation pass 1' in proc.stdout
        check(
            f'timer: {label} reaches the host as {want}',
            ok=proc.returncode == want and stopped == (want == 124),
            detail=f'rc={proc.returncode} stopped={stopped} {proc.stdout[-300:]}',
        )


def test_runner_probe_keeps_a_demonstrated_pair_failure_over_an_inconclusive_half(
    tmp: Path,
) -> None:
    """A half that failed beside its sibling is what the probe measured.

    A half its own bound killed measured nothing, and used to suppress the other half's
    observed failure, leaving the run at full concurrency on a suite that had just failed
    beside a second run of itself. KILL_GRACE is shortened to 1 s so the real escalation
    lands inside the test.
    """
    src = ''.join([deadline_src(), *(shell_function(fn) for fn in PROBE_FUNCS)])
    src = src.replace('KILL_GRACE=60\n', 'KILL_GRACE=1\n', 1)
    check(
        'runner probe precedence: KILL_GRACE found in the deadline helpers',
        ok='KILL_GRACE=1\n' in src,
    )
    # Both halves run in the one pair copy, so they are told apart by the order the
    # stagger gives them: the first fails on its own, the second outlives its bound.
    count = tmp / 'pair-calls'
    path = stub_tools(
        tmp / 'bin',
        {
            'go': (
                '[ "$1" = test ] || exit 0\n'
                'case "$PWD" in\n'
                '  *probe-tree-pair*) ;;\n'
                '  *) exit 0 ;;\n'
                'esac\n'
                f'n=$(cat "{count}" 2>/dev/null || echo 0)\n'
                f'echo $((n + 1)) >"{count}"\n'
                '[ "$n" -ge 1 ] || exit 3\n'
                'trap "" TERM\n'
                'i=0\n'
                'while [ "$i" -lt 20 ]; do sleep 1; i=$((i + 1)); done\n'
                'exit 0'
            ),
            'gremlins': 'exit 1',
        },
    )
    (tmp / 'mod').mkdir()
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n'
                'printf "workers=%s\\n" "${workers}"'
            ),
        ],
        cwd=tmp / 'mod',
        env={
            'PATH': path,
            'HOME': str(tmp),
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '4',
            'SEED_ROOT': '.',
            'MODULE_REL': '.',
            'GREMLINS_WORKERS': '',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'runner probe precedence: a demonstrated pair failure beside a half the bound killed '
        'runs one worker, instead of the timeout keeping every worker unverified',
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=1\n')
        and 'forcing --workers 1' in proc.stdout
        and 'concurrency probe timed out' not in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-400:]!r} {proc.stderr[-200:]!r}',
    )


def test_runner_probe_gives_every_phase_a_pristine_copy(tmp: Path) -> None:
    """Every probe phase starts from the tree the commit holds, not from an earlier phase's leftovers.

    The solo run and the pair shared one copy, so a test that creates a package-local marker
    and expects it absent passed alone and failed in the pair, and the probe called that
    interference and halved the run's workers.
    """
    src = probe_src()
    check('runner pristine copies: choose_workers extracted', ok=bool(src))
    if not src:
        return
    # A suite that asserts its own marker is absent, as the fixture M7 names does. It
    # leaves the marker behind in the solo copy, which only a fresh pair copy survives.
    path = stub_tools(
        tmp / 'bin',
        {
            'go': (
                '[ "$1" = test ] || exit 0\n'
                '[ ! -e marker ] || exit 7\n'
                'case "$PWD" in\n'
                '  *probe-tree-solo*) : >marker ;;\n'
                'esac\n'
                'exit 0'
            ),
            'gremlins': 'exit 1',
        },
    )
    (tmp / 'mod').mkdir()
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n'
                'printf "workers=%s\\n" "${workers}"'
            ),
        ],
        cwd=tmp / 'mod',
        env={
            'PATH': path,
            'HOME': str(tmp),
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '60',
            'SEED_ROOT': '.',
            'MODULE_REL': '.',
            'GREMLINS_WORKERS': '',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'runner pristine copies: the pair starts from a copy the solo run never wrote in, so '
        'the probe keeps every worker',
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=4\n')
        and 'forcing --workers 1' not in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-400:]!r} {proc.stderr[-200:]!r}',
    )
    check(
        'runner pristine copies: no copy is left behind, and the module tree itself is untouched',
        ok=not list(Path('/tmp').glob('probe-tree-*')) and not (tmp / 'mod' / 'marker').exists(),
        detail=str(sorted(p.name for p in Path('/tmp').glob('probe-tree-*'))),
    )


def test_runner_probe_runs_both_pair_halves_in_one_copy(tmp: Path) -> None:
    """The pair runs where v0.8.0 runs its workers: both halves inside ONE module copy.

    Every worker's `go test` gets a cmd.Dir inside the module root
    (internal/engine/executor.go:264-293), and gremlins' own guardWorkers cannot fire on a
    reused coverage profile, so a suite writing a file of its own beside its source collides
    between workers. Halves in two copies sharing only /tmp read that suite as healthy. The
    module the pair fails for is serialised, never refused: a refused module is unmeasured.
    """
    src = probe_src()
    check('runner one copy: choose_workers extracted', ok=bool(src))
    if not src:
        return
    seen = tmp / 'cwd.log'
    # A suite writing a file named for its own process and asserting it is alone, which
    # is the in-tree shape two workers in one module root collide on. The sleep spans
    # the pair's 1-second stagger, so both halves are inside it at once.
    path = stub_tools(
        tmp / 'bin',
        {
            'go': (
                '[ "$1" = test ] || exit 0\n'
                f'printf "%s\\n" "$(pwd)" >>"{seen}"\n'
                ': >"out.$$"\n'
                'sleep 3\n'
                'set -- out.*\n'
                '[ "$#" -eq 1 ] || exit 7\n'
                'exit 0'
            ),
            'gremlins': 'exit 1',
        },
    )
    (tmp / 'mod').mkdir()
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{src}\nchoose_workers\n'
                'printf "workers=%s\\n" "${workers}"'
            ),
        ],
        cwd=tmp / 'mod',
        env={
            'PATH': path,
            'HOME': str(tmp),
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '60',
            'SEED_ROOT': '.',
            'MODULE_REL': '.',
            'GREMLINS_WORKERS': '',
        },
        capture_output=True,
        text=True,
        check=False,
    )
    ran = seen.read_text().splitlines() if seen.exists() else []
    check(
        "runner one copy: the two pair halves run in the same copy, which is not the solo run's",
        ok=ran.count('/tmp/probe-tree-pair') == 2 and ran.count('/tmp/probe-tree-solo') == 1,
        detail=f'ran={ran}',
    )
    check(
        'runner one copy: a suite that collides with itself in one module root is measured at '
        'one worker rather than refused',
        ok=proc.returncode == 0
        and proc.stdout.endswith('workers=1\n')
        and 'forcing --workers 1' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-400:]!r} {proc.stderr[-200:]!r}',
    )
    runner = RUNNER.read_text()
    pair_dirs = re.findall(r'probe_phase /tmp/probe-[ab]\.rec (\S+)', runner)
    check(
        'runner one copy: the runner gives both halves the one pair copy, so a second tree is '
        'a red test',
        ok=pair_dirs == ['"${tree_pair}/${MODULE_REL}"'] * 2,
        detail=str(pair_dirs),
    )


# A `go` whose coverage run exits 0 and writes PROFILE_TEXT, writing no profile at
# all when PROFILE_TEXT is empty: what the coverage pass has to read before it can
# call a module uncovered.
PROFILE_GO = """#!/bin/sh
case "$1" in
  list) printf '%s\\n' ${PKGS}; exit 0 ;;
  mod) exit 0 ;;
esac
for a in "$@"; do
  case "$a" in -coverprofile=*) prof="${a#-coverprofile=}" ;; esac
done
printf '%s\\n' "$*" >>"${GO_LOG}"
[ -z "${PROFILE_TEXT}" ] || printf '%s' "${PROFILE_TEXT}" >"${prof}"
printf 'ok  \\t%s\\t0.500s\\tcoverage: 0.0%% of statements\\n' "${PKGS}"
exit 0
"""


def test_runner_refuses_a_missing_coverage_profile(tmp: Path) -> None:
    """A coverage pass that left no readable profile is a refusal, not a zero.

    `go test -coverprofile` can exit 0 and leave no profile, or leave one no parser
    admits. Fabricating `mode: set` there turns a lost measurement into a module
    whose every mutant comes back NOT COVERED and whose published score is 0%.
    """
    cases = (
        ('missing', 'per-package', '', 'wrote no profile'),
        ('header', 'per-package', 'coverage: 0.0% of statements\n', 'cannot be read as one'),
        (
            'row',
            'per-package',
            'mode: set\nexample.com/m/x.go:1.1,2.2 1\n',
            'cannot be read as one',
        ),
        ('integration', 'integration', '', 'wrote no profile'),
    )
    for name, mode, text, said in cases:
        proc, rows = run_cover_passes(
            tmp / name, 'example.com/m', mode, env={'PROFILE_TEXT': text}, go=PROFILE_GO
        )
        check(
            f'coverage refusal: the {name} case refuses the module instead of scoring it zero',
            ok=proc.returncode == 1 and rows == [] and said in proc.stdout,
            detail=f'rc={proc.returncode} {rows} {proc.stdout[-300:]}',
        )
    src = RUNNER.read_text()
    check(
        'coverage refusal: the runner invents no profile and refuses a profile it could not '
        'partition into a pass',
        ok='none.profile' not in src
        and "|| printf 'mode: set\\n'" not in src
        and 'no mutation pass could be partitioned from' in src,
        detail=str([line for line in src.splitlines() if 'none.profile' in line]),
    )


def test_runner_copies_every_phase_from_the_immutable_seed(tmp: Path) -> None:
    """Every phase copies from the pinned seed, and the inventory the run executes is the one written.

    A coverage test that regenerates tracked source changes the live tree, so a
    phase copying that tree baselines, probes and prices bytes the pinned commit
    never carried. The seed is mounted read-only, each copy is taken from it, and
    the pass inventory is read before any later phase can write the file again.
    """
    seed = tmp / 'pin'
    (seed / 'pkg').mkdir(parents=True)
    (seed / 'go.mod').write_text('module example.com/m\n')
    (seed / 'pkg' / 'gen.go').write_text('package pkg // the pinned bytes\n')
    live = tmp / 'live'
    shutil.copytree(seed, live)
    (live / 'pkg' / 'gen.go').write_text('package pkg // regenerated by a coverage test\n')
    (live / 'pkg' / 'stray.go').write_text('package pkg\n')
    env = {**os.environ, 'SEED_ROOT': str(seed), 'TREE_ROOT': str(live)}
    src, first = call_shell('fresh_tree', str(tmp / 'copy-a'), deps=('copy_tree',), env=env)
    check('immutable seed: fresh_tree and copy_tree extracted from gremlins-run.sh', ok=bool(src))
    (tmp / 'copy-a' / 'pkg' / 'phase.out').write_text('what the phase wrote\n')
    _, second = call_shell('fresh_tree', str(tmp / 'copy-b'), deps=('copy_tree',), env=env)
    listing = sorted(
        str(f.relative_to(tmp / 'copy-b')) for f in (tmp / 'copy-b').rglob('*') if f.is_file()
    )
    check(
        'immutable seed: a phase writing in its own copy leaves the next copy byte-identical to '
        'the pinned commit, whatever the live tree now holds',
        ok=first.returncode == 0
        and second.returncode == 0
        and listing == ['go.mod', 'pkg/gen.go']
        and (tmp / 'copy-b' / 'pkg' / 'gen.go').read_text()
        == (seed / 'pkg' / 'gen.go').read_text(),
        detail=f'rc={first.returncode}/{second.returncode} {listing}',
    )
    cover = tmp / 'cover'
    cover.mkdir()
    runner = RUNNER.read_text()
    start = runner.index('cover_passes "${COVER_DIR}/passes.tsv"')
    sequence = runner[start : runner.index('\nunleash_mutants', start)]
    body = (
        f'set -euo pipefail\n{GHA_LOG}'
        f'COVER_DIR={shlex.quote(str(cover))}\nmode=per-package\n'
        'cover_passes() { printf "%s\\t%s\\n" cover.profile 1s >"$1"; }\n'
        'register_inventory() { printf "registered=%s\\n" "${passes[0]}"; }\n'
        f'test_witness() {{ printf "%s\\t%s\\n" helper.profile 9s >{shlex.quote(str(cover / "passes.tsv"))}; }}\n'
        'unleash_mutants() { printf "ran=%s\\n" "${passes[*]}"; }\n'
        f'{sequence}\nunleash_mutants\n'
    )
    proc = subprocess.run(
        ['bash', '--norc', '--noprofile', '-c', body],
        capture_output=True,
        text=True,
        check=False,
        cwd=tmp,
    )
    check(
        'immutable seed: the mutation run executes the inventory cover_passes wrote, not what a '
        'later phase left in its place',
        ok=proc.returncode == 0
        and 'ran=cover.profile\t1s' in proc.stdout
        and 'helper.profile' not in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]!r} {proc.stderr[-200:]!r}',
    )
    check(
        "immutable seed: the coverage inventory lives in this run's own scratch, not under the "
        '/tmp its workers and tests share',
        ok='COVER_DIR="${SCRATCH}/cover"' in runner
        and 'SEED_ROOT:?' in runner
        and 'SCRATCH:?' in runner
        and 'TREE_ROOT' not in runner,
        detail=str([line for line in runner.splitlines() if 'COVER_DIR=' in line]),
    )
    work, calls, cenv = host_slot_fixture(
        tmp,
        'seed-mount',
        tools={
            'docker': (
                f'printf "%s\\n" "$*" >>"{tmp / "seed-mount" / "docker.log"}"\n'
                'case "$1" in\n'
                '  run)\n'
                '    cid=; prev=\n'
                '    for a in "$@"; do\n'
                '      [ "$prev" = --cidfile ] && cid="$a"\n'
                '      prev="$a"\n'
                '      case "$a" in\n'
                f'        *:/seed:ro) s="${{a%:/seed:ro}}"; (cd "$s" && find . -type f | sort) >"{tmp / "seed.list"}"; cp "$s/.gremlins.yaml" "{tmp / "seed.config"}" ;;\n'
                f'        *:/scratch) printf "%s\\n" "${{a%:/scratch}}" >"{tmp / "scratch.path"}" ;;\n'
                '      esac\n'
                '    done\n'
                '    [ -z "$cid" ] || printf "deadbeefcafe\\n" >"$cid"\n'
                '    ;;\n'
                'esac\n'
                'exit 0\n'
            )
        },
    )
    proc = subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env=cenv,
    )
    run_call = next((c for c in calls.read_text().splitlines() if c.startswith('run ')), '').split()
    seeded = (tmp / 'seed.list').read_text().splitlines() if (tmp / 'seed.list').exists() else []
    config = (tmp / 'seed.config').read_text() if (tmp / 'seed.config').exists() else ''
    check(
        'immutable seed: the container mounts a read-only seed of the pinned commit carrying the '
        "host's own config, and a private scratch beside it",
        ok=proc.returncode == 0
        and f'{work / "seed" / "0"}:/seed:ro' in run_call
        and f'{work / "scratch" / "0"}:/scratch' in run_call
        and 'SEED_ROOT=/seed' in run_call
        and 'SCRATCH=/scratch' in run_call
        and 'TREE_ROOT=/work' not in run_call
        and './.gremlins.yaml' in seeded
        and config == (work / 'prep' / 'config' / '0' / '.gremlins.yaml').read_text(),
        detail=f'rc={proc.returncode} {seeded} {run_call[:14]} {proc.stdout[-200:]}',
    )
    check(
        'immutable seed: the seed and the scratch are dropped with the tree, so the next module '
        'starts from neither',
        ok=not (work / 'seed' / '0').exists()
        and not (work / 'scratch' / '0').exists()
        and not (work / 'work' / '0').exists(),
        detail=str(sorted(p.name for p in work.iterdir())),
    )


def test_runner_refuses_a_malformed_coverage_profile(tmp: Path) -> None:
    """One row Go's own grammar rejects fails the WHOLE profile, so no score follows from it.

    golang.org/x/tools/cover's ParseProfiles stops at the first line parseLine
    rejects and at a NumStmt that changed over a repeated block, so a profile
    gremlins reads is whole or nothing. Counting the last two fields instead
    admits astra's row, drops it and scores the rest against a header the runner
    wrote itself.
    """
    block = 'example.com/m/pkg/x.go:1.1,2.2'
    cases = (
        ('astra', f'mode: set\n{block} 1 1\ntotal: 0 0\n'),
        ('negative', f'mode: count\n{block} 1 -1\n'),
        ('numstmt', f'mode: count\n{block} 1 1\n{block} 2 1\n'),
        ('bare-mode', f'mode: \n{block} 1 1\n'),
    )
    for name, text in cases:
        proc, rows = run_cover_passes(
            tmp / name,
            'example.com/m/pkg',
            'per-package',
            env={'PROFILE_TEXT': text},
            go=PROFILE_GO,
        )
        partitioned = sorted(
            f.name for f in (tmp / name / 'cov').glob('*.profile') if f.name != 'all.profile'
        )
        check(
            f'coverage grammar: the {name} profile refuses the module rather than scoring what '
            'parsed of it',
            ok=proc.returncode == 1
            and rows == []
            and 'cannot be read as one' in proc.stdout
            and partitioned == [],
            detail=f'rc={proc.returncode} {rows} {partitioned} {proc.stdout[-300:]}',
        )
    proc, rows = run_cover_passes(
        tmp / 'merged',
        'example.com/m/pkg',
        'per-package',
        env={'PROFILE_TEXT': f'mode: count\n{block} 1 0\n{block} 1 3\n'},
        go=PROFILE_GO,
    )
    profile = Path(rows[0].split('\t')[0]) if rows else None
    check(
        'coverage grammar: a repeated block whose NumStmt agrees merges its counts, and the pass '
        "profile keeps the run's own coverage mode",
        ok=proc.returncode == 0
        and len(rows) == 1
        and profile.read_text() == f'mode: count\n{block} 1 3\n',
        detail=f'rc={proc.returncode} {rows} {profile and profile.read_text()!r}',
    )
    src = RUNNER.read_text()
    check(
        'coverage grammar: the partition reads the parsed blocks, and no per-package profile '
        'carries a header the runner invented',
        ok='partition_passes "${blocks}"' in src and 'printf "mode: set\\n%s"' not in src,
        detail=str([line for line in src.splitlines() if 'partition_passes ' in line]),
    )


def test_runner_measures_a_genuinely_uncovered_module(tmp: Path) -> None:
    """A profile go wrote whose every count is 0 is a measured zero, and says so.

    Both shapes of it - a package whose blocks all came back uncovered, and a module
    no package of which has a test - own one pass over go's own profile, so the
    record tells a measured zero from a lost measurement.
    """
    for name, pkgs in (
        ('uncovered', 'example.com/m/uncovered'),
        ('untested', 'example.com/m/notests'),
    ):
        proc, rows = run_cover_passes(tmp / name, pkgs, 'per-package')
        got = [row.split('\t') for row in rows]
        profile = tmp / name / 'cov' / 'all.profile'
        check(
            f'uncovered module: {name} owns one pass over the profile go wrote, timed by its '
            'own run and named NOT COVERED',
            ok=proc.returncode == 0
            and len(got) == 1
            and got[0][0] == str(profile)
            and re.fullmatch(r'\d+\.\d{3}s', got[0][1]) is not None
            and profile.read_text().startswith('mode: set\n')
            and 'counts no covered block' in proc.stdout
            and 'NOT COVERED' in proc.stdout,
            detail=f'rc={proc.returncode} {got} {proc.stdout[-300:]}',
        )


def probe_module(tmp: Path, name: str, seed: Path, rel: str = '.') -> subprocess.CompletedProcess:
    """choose_workers over the real module at REL inside SEED, with the real toolchain.

    Every phase copies the whole seed and runs at REL inside its copy, so what the
    probe decides is the suite's doing. `gremlins --dry-run` is stubbed to fail,
    which the probe reports and keeps its workers over.
    """
    bin_dir = tmp / f'{name}-bin'
    bin_dir.mkdir(parents=True, exist_ok=True)
    (bin_dir / 'gremlins').write_text('#!/bin/sh\nexit 1\n')
    (bin_dir / 'gremlins').chmod(0o755)
    return subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -euo pipefail\n{GHA_LOG}{probe_src()}\nchoose_workers\n'
                'printf "workers=%s\\n" "${workers}"'
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
        cwd=seed / rel,
        env={
            **os.environ,
            'PATH': f'{bin_dir}:{os.environ["PATH"]}',
            'WORKERS_MAX': '4',
            'GOMEM_MAX_MB': '3000',
            'GOMEM_SOLO_MB': '12000',
            'PROBE_TIMEOUT': '120',
            'SEED_ROOT': str(seed),
            'MODULE_REL': rel,
            'GREMLINS_WORKERS': '',
            'GOFLAGS': '',
            'GOTOOLCHAIN': 'local',
            'GOCACHE': str(tmp / 'gocache'),
        },
    )


def passes_in_place(mod: Path, tmp: Path) -> subprocess.CompletedProcess:
    """`go test` over mod where it stands, the premise every probe case rests on."""
    return subprocess.run(
        [shutil.which('go') or 'go', 'test', '-count=1', './...'],
        capture_output=True,
        text=True,
        check=False,
        cwd=mod,
        env={
            **os.environ,
            'GOFLAGS': '',
            'GOTOOLCHAIN': 'local',
            'GOCACHE': str(tmp / 'gocache'),
        },
    )


def symlinked_fixture_module(mod: Path) -> None:
    """A module whose only test reads its testdata through an in-tree symlink."""
    (mod / 'fixtures').mkdir(parents=True)
    (mod / 'go.mod').write_text('module example.com/m\n\ngo 1.26\n')
    (mod / 'scale.go').write_text('package m\n\nfunc Scale(n int) int { return n * 2 }\n')
    (mod / 'fixtures' / 'value.txt').write_text('3\n')
    (mod / 'testdata').symlink_to('fixtures')
    (mod / 'scale_test.go').write_text(
        'package m\n\n'
        'import (\n\t"os"\n\t"strconv"\n\t"strings"\n\t"testing"\n)\n\n'
        'func TestScale(t *testing.T) {\n'
        '\tb, err := os.ReadFile("testdata/value.txt")\n'
        '\tif err != nil {\n\t\tt.Fatalf("fixture unreadable: %v", err)\n\t}\n'
        '\tn, err := strconv.Atoi(strings.TrimSpace(string(b)))\n'
        '\tif err != nil {\n\t\tt.Fatalf("fixture unparsable: %v", err)\n\t}\n'
        '\tif Scale(n) < 0 {\n\t\tt.Fatalf("Scale(%d) < 0", n)\n\t}\n}\n'
    )


def replace_sibling_tree(root: Path) -> Path:
    """A nested module under root/app reaching root/lib through `replace ../lib`."""
    (root / 'lib').mkdir(parents=True)
    (root / 'app').mkdir()
    (root / 'lib' / 'go.mod').write_text('module example.com/lib\n\ngo 1.26\n')
    (root / 'lib' / 'add.go').write_text('package lib\n\nfunc Add(a, b int) int { return a + b }\n')
    (root / 'app' / 'go.mod').write_text(
        'module example.com/app\n\ngo 1.26\n\n'
        'require example.com/lib v0.0.0\n\nreplace example.com/lib => ../lib\n'
    )
    (root / 'app' / 'sum.go').write_text(
        'package app\n\nimport "example.com/lib"\n\n'
        'func Twice(n int) int { return lib.Add(n, 0) + n }\n'
    )
    (root / 'app' / 'sum_test.go').write_text(
        'package app\n\nimport "testing"\n\n'
        'func TestTwice(t *testing.T) {\n\tif Twice(3) < 0 {\n\t\tt.Fatal("negative")\n\t}\n}\n'
    )
    return root / 'app'


def test_runner_decides_a_module_from_its_in_place_controls(tmp: Path) -> None:
    """The unmutated suite is judged where the mutation run runs it, and nowhere else.

    v0.8.0 copies no module: a worker is handed an empty directory, the mutant's
    files are written there and `go test -overlay` lays them over the module, whose
    root is the cmd.Dir of every worker (internal/engine/workdir/workdir.go
    CachedDealer, internal/engine/executor.go:264-293). A layout of our own would
    refuse modules the release measures correctly, so the controls that decide are
    choose_workers' solo and paired suite probes and cover_passes' own `go test`.
    """
    runner = RUNNER.read_text()
    shard = load_script('gremlins_shard', SHARD)
    check(
        'in-place controls: no copy-layout phase is left, in the runner or in the phase reader',
        ok=shell_function('worker_layout') == ''
        and shell_function('worker_baseline') == ''
        and 'worker baseline' not in runner
        and '--hard-dereference' not in runner
        and 'worker baseline' not in shard.PHASES,
        detail=str([line for line in runner.splitlines() if 'worker baseline' in line]),
    )
    check(
        'in-place controls: the probes and the coverage pass run the unmutated suite, both '
        'before the mutation run reads its inventory',
        ok=bool(probe_src())
        and 'deadline_go test' in shell_function('cover_passes')
        and runner.index('\nchoose_workers\n')
        < runner.index('cover_passes "${COVER_DIR}/passes.tsv"')
        < runner.index('mapfile -t passes')
        < runner.index('\nunleash_mutants\n'),
        detail=str([line for line in runner.splitlines() if line == 'choose_workers']),
    )
    mod = tmp / 'symlinked'
    symlinked_fixture_module(mod)
    in_place = passes_in_place(mod, tmp)
    proc = probe_module(tmp, 'symlinked', mod)
    check(
        'in-place controls: a module whose fixture is reached through an in-tree symlink is '
        'measured at every worker, where the copy layout refused it',
        ok=in_place.returncode == 0
        and proc.returncode == 0
        and proc.stdout.endswith('workers=4\n')
        and 'forcing --workers 1' not in proc.stdout,
        detail=f'in-place={in_place.returncode} rc={proc.returncode} {proc.stdout[-400:]} '
        f'{proc.stderr[-200:]}',
    )
    app = replace_sibling_tree(tmp / 'tree')
    in_place = passes_in_place(app, tmp)
    proc = probe_module(tmp, 'nested', tmp / 'tree', rel='app')
    check(
        'in-place controls: a nested module reaching its sibling through `replace ../lib` is '
        'measured too, because every phase copies the whole seed and runs at MODULE_REL in it',
        ok=in_place.returncode == 0
        and proc.returncode == 0
        and proc.stdout.endswith('workers=4\n')
        and 'forcing --workers 1' not in proc.stdout,
        detail=f'in-place={in_place.returncode} rc={proc.returncode} {proc.stdout[-400:]} '
        f'{proc.stderr[-200:]}',
    )


def cross_fixture(tmp: Path, smoke: str) -> tuple[Path, str]:
    """Write the smoke script's own lib/add.go under tmp; returns it and "<line>:<column>".

    The position is the + of the Add body, counted here the way go/token counts a
    byte column, which is what the pinned release reports its ARITHMETIC_BASE
    mutant at (upstream/h3's observed run: lib/add.go:5:11 for a tab-indented
    `return a + b`). A test that read the position out of the script's own helper
    would assert nothing about where the mutant really is.
    """
    body = re.search(r'cat >"\$\{cross\}/lib/add\.go" <<\'EOF\'\n(.*?)\nEOF\n', smoke, re.DOTALL)
    check(
        'smoke cross-package: the lib/add.go fixture extracted from the script', ok=body is not None
    )
    path = tmp / 'add.go'
    if body is None:
        return path, ''
    lines = body.group(1).split('\n')
    path.write_text(body.group(1) + '\n')
    at = next(
        (f'{n}:{line.index("+") + 1}' for n, line in enumerate(lines, 1) if 'return a + b' in line),
        '',
    )
    check(
        'smoke cross-package: the fixture carries one Add body, so the mutant has one position',
        ok=at != '' and sum('return a + b' in line for line in lines) == 1,
        detail=f'at={at} {lines}',
    )
    return path, at


def test_smoke_asserts_the_cross_package_verdict_of_the_pinned_binary(tmp: Path) -> None:
    """CI pins the verdict the release gives a mutant only another package's test covers.

    Whole-module coverage admits it and the executor runs its own package alone:
    v0.8.0 returns a mutant's dependents only when a DependentFinder was given
    (internal/engine/executor.go:359-367 packages), cmd/unleash.go:515 defaults
    unleash.cross-package to false and scripts/gremlins-run.sh passes no such flag,
    so the pinned release reports LIVED where the module's suite kills it; the
    reproducer is upstream/h3-package-selection-false-lived. Every weekly score of a
    repository shaped that way rests on the verdict, so the smoke asserts it and a
    release that fixes the defect turns red at the Renovate bump. The pairing itself
    needs a Docker daemon and stays on verification.md's deferred-to-CI list: this is
    shape.
    """
    smoke = (HERE / 'gremlins-smoke.sh').read_text()
    check(
        "smoke cross-package: the fixture is lib.Add with no test of its own beside app's test, "
        'and the upstream coordinate is named at the assertion',
        ok='func Add(a, b int) int' in smoke
        and 'lib/add.go' in smoke
        and 'app/sum_test.go' in smoke
        and 'func TestSum' in smoke
        and 'executor.go#L359-L367' in smoke,
        detail=str([line for line in smoke.splitlines() if 'executor.go' in line]),
    )
    runs = re.findall(r'^consumer_pass "\$\{(\w+)\}"', smoke, re.MULTILINE)
    check(
        'smoke cross-package: both fixtures run through the one mounted binary, each verdict '
        "asserted against its own document and the cross-package profile's own admission",
        ok=runs == ['src', 'cross']
        and 'assert_killed "${src}/out.json"' in smoke
        and 'assert_cross_package_admitted "${cross}/cover.profile"' in smoke
        and 'assert_cross_package_lived "${cross}/out.json" "${cross}/lib/add.go"' in smoke
        and 'go test -count=1 -cover -coverpkg ./...' in smoke,
        detail=f'{runs}',
    )
    src = re.search(
        r'^add_position\(\) \{\n.*?^assert_cross_package_lived\(\) \{\n.*?^\}$',
        smoke,
        re.MULTILINE | re.DOTALL,
    )
    check(
        'smoke cross-package: assert_cross_package_lived extracted from gremlins-smoke.sh',
        ok=src is not None,
    )
    if src is None:
        return
    fixture, at = cross_fixture(tmp, smoke)
    if not at:
        return
    line, column = (int(n) for n in at.split(':'))

    def doc(
        status: str, file: str, lived: float = 1, killed: int = 0, column: int = column
    ) -> dict:
        return {
            'mutants_lived': lived,
            'mutants_killed': killed,
            'files': [
                {
                    'file_name': file,
                    'mutations': [
                        {
                            'status': status,
                            'type': 'ARITHMETIC_BASE',
                            'line': line,
                            'column': column,
                        }
                    ],
                }
            ],
        }

    cases = (
        ('a document with no lived mutant', {'mutants_lived': 0, 'mutants_killed': 0}, False),
        (
            'a lived count disagreeing with the mutations it lists',
            doc('LIVED', 'lib/add.go', 2),
            False,
        ),
        ('a lived mutant in the covering package only', doc('LIVED', 'app/sum.go'), False),
        ('a fractional lived count', doc('LIVED', 'lib/add.go', 1.9), False),
        (
            'a lived mutant one column off the fixture position',
            doc('LIVED', 'lib/add.go', column=column + 1),
            False,
        ),
        (
            'a lived mutant of another mutator at the same position',
            {
                'mutants_lived': 1,
                'mutants_killed': 0,
                'files': [
                    {
                        'file_name': 'lib/add.go',
                        'mutations': [
                            {
                                'status': 'LIVED',
                                'type': 'INVERT_NEGATIVES',
                                'line': line,
                                'column': column,
                            }
                        ],
                    }
                ],
            },
            False,
        ),
        (
            'the verdict a fixed release gives, a killed cross-package mutant',
            doc('KILLED', 'lib/add.go', 0, 1),
            False,
        ),
        ('a killed mutant beside the lived one', doc('LIVED', 'lib/add.go', 1, 1), False),
        ("the pinned release's own verdict", doc('LIVED', 'lib/add.go'), True),
        ("the pinned release's own verdict under a ./ prefix", doc('LIVED', './lib/add.go'), True),
    )
    for n, (label, body, want) in enumerate(cases):
        path = tmp / f'cross-{n}.json'
        path.write_text(json.dumps(body))
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                    f'CONSUMER_IMAGE=golang:1.26\n{src.group(0)}\n'
                    'assert_cross_package_lived "$1" "$2"'
                ),
                'bash',
                str(path),
                str(fixture),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            f'smoke cross-package: {label} is {"accepted" if want else "refused"}',
            ok=(proc.returncode == 0) == want and (want or '::error::' in proc.stdout),
            detail=f'rc={proc.returncode} {proc.stdout[-200:]}',
        )
    moved = tmp / 'moved.go'
    moved.write_text('package lib\n\nfunc Add(a, b int) int { return b + a }\n')
    good = tmp / 'good.json'
    good.write_text(json.dumps(doc('LIVED', 'lib/add.go')))
    proc = subprocess.run(
        [
            'bash',
            '--norc',
            '--noprofile',
            '-c',
            (
                f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                f'CONSUMER_IMAGE=golang:1.26\n{src.group(0)}\n'
                'assert_cross_package_lived "$1" "$2"'
            ),
            'bash',
            str(good),
            str(moved),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'smoke cross-package: a fixture whose Add body the script cannot locate stops the run '
        'instead of asserting a position of its own',
        ok=proc.returncode == 1 and 'carries no Add body of the shape a + b' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-200:]}',
    )


def test_smoke_tells_an_unadmitted_mutant_from_a_moved_verdict(tmp: Path) -> None:
    """The smoke's subject is a verdict, so it refuses a pass that never admitted the mutant.

    Both assertions are driven through a `docker` stub that writes the profile and
    the result document the real pass would leave behind, because the pairing itself
    needs a daemon and stays on the deferred-to-CI list. Three legs discriminate:
    a cross-package profile with a KILLED lib/add.go mutant must FAIL the verdict
    assertion (which is what proves the assertion can see its subject), the same
    profile with v0.8.0's LIVED must pass, and a profile without cross-package
    coverage - what the script produced before -coverpkg ./... - must fail the input
    assertion naming the missing block rather than report a moved verdict.
    """
    smoke = HERE / 'gremlins-smoke.sh'
    text = smoke.read_text()
    _fixture, at = cross_fixture(tmp, text)
    if not at:
        return
    line, column = (int(n) for n in at.split(':'))
    in_package = json.dumps(
        {
            'mutants_killed': 1,
            'files': [
                {
                    'file_name': 'calc.go',
                    'mutations': [{'status': 'KILLED', 'type': 'CONDITIONALS_BOUNDARY'}],
                }
            ],
        }
    )

    def cross(status: str, killed: int) -> str:
        return json.dumps(
            {
                'mutants_lived': 1 - killed,
                'mutants_killed': killed,
                'files': [
                    {
                        'file_name': 'lib/add.go',
                        'mutations': [
                            {
                                'status': status,
                                'type': 'ARITHMETIC_BASE',
                                'line': line,
                                'column': column,
                            }
                        ],
                    }
                ],
            }
        )

    app_row = 'example.com/m/app/sum.go:5.31,5.49 1 1\n'
    lib_row = f'example.com/m/lib/add.go:{line}.24,{line}.39 1 1\n'
    # The stub answers the build pass (no /src mount) and both consumer passes; the
    # in-package fixture is the one that carries calc.go, so assert_killed stays on
    # its own document and only the cross-package leg varies.
    stub = (
        "src=''\n"
        'for a in "$@"; do\n'
        '  case "$a" in\n'
        '  *:/src) src=${a%:/src} ;;\n'
        '  esac\n'
        'done\n'
        '[ -n "${src}" ] || exit 0\n'
        'if [ -f "${src}/calc.go" ]; then\n'
        '  printf \'%s\' "${SMOKE_IN_PACKAGE}" >"${src}/out.json"\n'
        '  printf \'%s\\n\' "${SMOKE_COMPLETION}"\n'
        '  exit 0\n'
        'fi\n'
        '[ -z "${SMOKE_PROFILE}" ] || printf \'%s\' "${SMOKE_PROFILE}" >"${src}/cover.profile"\n'
        'printf \'%s\' "${SMOKE_CROSS}" >"${src}/out.json"\n'
    )
    legs = (
        (
            (
                'a cross-package profile and a KILLED lib/add.go mutant: the verdict assertion '
                'fails, so a fixed release turns this red'
            ),
            f'mode: set\n{lib_row}{app_row}',
            cross('KILLED', 1),
            1,
            (
                'the cross-package verdict of the pinned release moved',
                f'ARITHMETIC_BASE at lib/add.go:{at}',
            ),
            'admits no mutant of lib/add.go',
        ),
        (
            "the same profile and v0.8.0's own LIVED at the fixture position: both assertions pass",
            f'mode: set\n{lib_row}{app_row}',
            cross('LIVED', 0),
            0,
            ('left the cross-package one LIVED',),
            '::error::',
        ),
        (
            (
                'a profile without cross-package coverage: the input assertion fails naming the '
                'missing block, and the verdict is never read'
            ),
            f'mode: set\n{app_row}',
            cross('LIVED', 0),
            1,
            ('is absent: it admits no mutant of lib/add.go',),
            'verdict of the pinned release moved',
        ),
    )
    for n, (label, profile, document, rc, wanted, unwanted) in enumerate(legs):
        bin_dir = tmp / f'leg-{n}-bin'
        stub_tools(bin_dir, {'docker': stub})
        proc = subprocess.run(
            ['bash', '--norc', '--noprofile', str(smoke)],
            capture_output=True,
            text=True,
            check=False,
            env={
                # The format assertion runs the pattern owner, which needs the
                # interpreter this suite runs under rather than whatever /usr/bin holds.
                'PATH': f'{bin_dir}:{Path(sys.executable).parent}:/usr/bin:/bin',
                'TMPDIR': str(tmp),
                'GREMLINS_VERSION': 'v0.8.0',
                'GREMLINS_BUILD_GO_VERSION': '1.99',
                'SMOKE_IN_PACKAGE': in_package,
                # The in-package pass's own console line, which the format assertion
                # reads before either cross-package assertion runs.
                'SMOKE_COMPLETION': mutant_line(
                    'KILLED', 'CONDITIONALS_BOUNDARY', 'calc.go', '3:31', decl='Over'
                ),
                'SMOKE_PROFILE': profile,
                'SMOKE_CROSS': document,
            },
        )
        check(
            f'smoke potency: {label}',
            ok=proc.returncode == rc
            and all(phrase in proc.stdout for phrase in wanted)
            and unwanted not in proc.stdout,
            detail=f'rc={proc.returncode} {proc.stdout[-300:]} {proc.stderr[-200:]}',
        )
    admitted = re.search(
        r'^assert_cross_package_admitted\(\) \{\n.*?^\}$', text, re.MULTILINE | re.DOTALL
    )
    check(
        'smoke potency: assert_cross_package_admitted extracted from gremlins-smoke.sh',
        ok=admitted is not None,
    )
    if admitted is None:
        return
    for n, (label, profile, reason) in enumerate(
        (
            ('a pass that wrote no profile at all', '', 'wrote no coverage profile'),
            (
                'a profile with no mode header',
                f'{lib_row}{app_row}',
                'is unparsable',
            ),
            (
                'a row that is not a coverage block',
                f'mode: set\n{lib_row}example.com/m/app/sum.go 1 1\n',
                'is unparsable',
            ),
            (
                'a lib/add.go block the tests never executed, which gremlins drops',
                f'mode: set\nexample.com/m/lib/add.go:{line}.24,{line}.39 1 0\n{app_row}',
                'is absent',
            ),
        )
    ):
        path = tmp / f'profile-{n}'
        path.write_text(profile)
        proc = subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -uo pipefail\n{GHA_LOG}GREMLINS_VERSION=v0.8.0\n'
                    f'CONSUMER_IMAGE=golang:1.26\n{admitted.group(0)}\n'
                    'assert_cross_package_admitted "$1"'
                ),
                'bash',
                str(path),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        check(
            f'smoke potency: {label} is refused before any verdict is read',
            ok=proc.returncode == 1 and reason in proc.stdout,
            detail=f'rc={proc.returncode} {proc.stdout[-200:]}',
        )


def test_merge_takes_only_the_passes_the_supervisor_ledger_records(tmp: Path) -> None:
    """What the run undertook comes from the host's ledger, not from the slot's manifest.

    The manifest and the times file both live in the results directory the measured
    container writes, so a shortened pair of them passed the ordinal check and published
    a module as having done less work than it ran.
    """
    one = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    two = result('example.com/m', [('a.go', [('LIVED', 'INVERT_LOGICAL')])])
    proc, merged = merge_passes(tmp / 'agree', manifest(tmp / 'agree', '.', [one, two]))
    check(
        'supervisor ledger: a manifest the ledger agrees with merges every pass it lists',
        ok=proc.returncode == 0
        and merged is not None
        and (merged['mutants_killed'], merged['mutants_lived']) == (1, 1),
        detail=f'rc={proc.returncode} {merged} {proc.stderr[-300:]}',
    )
    for label, kwargs, reason in (
        (
            'a manifest and times file shortened together',
            {'ledger': 2},
            'not the 2 the supervisor ledger recorded',
        ),
        (
            'a pass the manifest calls a report and the ledger calls unmeasured',
            {'ledger_outcomes': ['report', 'unknown']},
            "not the 'unknown' the supervisor ledger recorded",
        ),
        (
            'a pass the ledger never saw reach an outcome',
            {'ledger_outcomes': ['report', 'pending']},
            'records no terminal outcome for pass 2',
        ),
    ):
        where = tmp / label.split()[1]
        docs = [one] if 'ledger' in kwargs else [one, two]
        proc, merged = merge_passes(where, manifest(where, '.', docs, **kwargs))
        check(
            f'supervisor ledger: {label} is refused, not merged',
            ok=proc.returncode != 0 and merged is None and reason in proc.stderr,
            detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
        )
    proc, _ = merge_passes(
        tmp / 'none', manifest(tmp / 'none', '.', [one], no_ledger=True), out_name='none.json'
    )
    check(
        'supervisor ledger: a module merged with no ledger of its own is refused',
        ok=proc.returncode != 0 and '--ledger' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )
    args = manifest(tmp / 'other', '.', [one], no_ledger=True)
    other = tmp / 'other' / 'other.ledger'
    other.write_text('#passes\t1\n#pass\t1\treport\n')
    proc, _ = merge_passes(
        tmp / 'other', [*args, '--ledger', f'tools={other}'], out_name='other.json'
    )
    check(
        'supervisor ledger: a ledger naming another module is refused before any report is read',
        ok=proc.returncode != 0 and 'carries one supervisor ledger' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )


def test_merge_refuses_two_terminal_outcomes_for_one_pass(tmp: Path) -> None:
    """One pass ordinal reaches one terminal outcome, and the ledger is held to exactly that.

    Taking the last row of several made the ledger's own record of a pass depend
    on how many rows reached it, so a run that recorded `unknown` and then
    `report` for one ordinal published the report. Two rows leave which outcome
    the pass reached unknown, agreeing or not, and an ordinal with no row at all
    leaves it unrecorded.
    """
    one = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    two = result('example.com/m', [('a.go', [('LIVED', 'INVERT_LOGICAL')])])
    for label, passes, rows, reason in (
        (
            'a transition from unknown to report',
            1,
            '#pass\t1\tunknown\n#pass\t1\treport\n',
            "records outcomes ['unknown', 'report'] for pass 1",
        ),
        (
            'two rows that agree',
            1,
            '#pass\t1\treport\n#pass\t1\treport\n',
            "records outcomes ['report', 'report'] for pass 1",
        ),
        (
            'a second pass with no row of its own',
            2,
            '#pass\t1\treport\n',
            'records no terminal outcome for pass 2',
        ),
    ):
        where = tmp / label.split()[1]
        docs = [one] if passes == 1 else [one, two]
        args = manifest(where, '.', docs)
        repass_ledger(where / 'supervisor' / '..ledger', rows)
        proc, merged = merge_passes(where, args, out_name=f'{label.split()[1]}.json')
        check(
            f'one terminal outcome: {label} is refused, naming the pass it is unknown for',
            ok=proc.returncode != 0 and merged is None and reason in proc.stderr,
            detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
        )
    src = shell_function('ledger')
    check('one terminal outcome: ledger extracted from gremlins-run.sh', ok=bool(src))
    rows = 'ledger passes 2\nledger pass 1 report\nledger pass 2 report\nledger pass 1 unknown\n'
    proc = subprocess.run(
        ['bash', '--norc', '--noprofile', '-c', f'set -uo pipefail\n{GHA_LOG}{src}\n{rows}'],
        capture_output=True,
        text=True,
        check=False,
    )
    check(
        'one terminal outcome: the runner writes each pass ordinal once and refuses a second row '
        'for it',
        ok=proc.returncode == 1
        and proc.stderr == '#passes\t2\n#pass\t1\treport\n#pass\t2\treport\n'
        and 'already records pass 1' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stderr!r} {proc.stdout[-200:]!r}',
    )


def test_merge_refuses_a_times_header_with_no_start_row_per_pass(tmp: Path) -> None:
    """A header claiming passes it opened none of is not the header of that run.

    scripts/gremlins-run.sh writes one `#start` row as each pass launches, so a header
    shortened to claim fewer passes than the run undertook carries more start rows than
    it admits to, and one planted beside a shortened manifest carries fewer.
    """
    one = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    two = result('example.com/m', [('a.go', [('LIVED', 'INVERT_LOGICAL')])])
    for label, starts in (('one start row for two passes', 1), ('no start row at all', 0)):
        where = tmp / f'starts-{starts}'
        proc, merged = merge_passes(where, manifest(where, '.', [one, two], starts=starts))
        check(
            f'times header: {label} is refused',
            ok=proc.returncode != 0
            and merged is None
            and f'opens {starts} passes, not the 2' in proc.stderr,
            detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
        )
    where = tmp / 'extra'
    proc, merged = merge_passes(where, manifest(where, '.', [one], launch=1, starts=2))
    check(
        'times header: a header admitting one pass while opening two is refused',
        ok=proc.returncode != 0 and merged is None and 'opens 2 passes, not the 1' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
    )


def test_container_keeps_the_supervisor_ledger_outside_every_mount(tmp: Path) -> None:
    """The measured container's stderr lands in a host file no container can reach.

    The ledger is the one record of a module's passes the measured run cannot rewrite, so
    it is named from the checked slot, is inside none of the mounts the run receives, and
    the log still carries every line of it.
    """
    for slot in ('0', '1'):
        work, calls, env = host_slot_fixture(
            tmp,
            f'ledger-{slot}',
            tools={
                'docker': (
                    f'printf "%s\\n" "$*" >>"{tmp / f"ledger-{slot}" / "docker.log"}"\n'
                    'case "$1" in\n'
                    '  run)\n'
                    '    cid=; prev=\n'
                    '    for a in "$@"; do\n'
                    '      [ "$prev" = --cidfile ] && cid="$a"\n'
                    '      prev="$a"\n'
                    '    done\n'
                    '    [ -z "$cid" ] || printf "deadbeefcafe\\n" >"$cid"\n'
                    '    printf "mode=per-package passes=2\\n"\n'
                    '    printf "#passes\\t2\\n#pass\\t1\\treport\\n#pass\\t2\\treport\\n" >&2\n'
                    '    ;;\n'
                    'esac\n'
                    'exit 0\n'
                )
            },
            slot=slot,
        )
        proc = subprocess.run(
            ['bash', str(CONTAINER), '.', slot, 'run'],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
            env=env,
        )
        ledger = work / 'supervisor' / f'{slot}.ledger'
        run_call = next(
            (c for c in calls.read_text().splitlines() if c.startswith('run ')), ''
        ).split()
        mounts = [run_call[i + 1].split(':')[0] for i, a in enumerate(run_call) if a == '-v']
        inside = [
            src for src in mounts if ledger.resolve().is_relative_to(Path(src).resolve().parent)
        ]
        check(
            f'supervisor ledger: slot {slot} keeps its ledger out of every mount, with the '
            "container's stderr in it and its stdout in the log",
            ok=proc.returncode == 0
            and ledger.is_file()
            and ledger.read_text() == '#passes\t2\n#pass\t1\treport\n#pass\t2\treport\n'
            and not inside
            and '- mode=per-package passes=2' in proc.stdout
            and '- #passes' in proc.stdout,
            detail=(
                f'rc={proc.returncode} ledger={"absent" if not ledger.is_file() else "present"} '
                f'{mounts} {inside} {proc.stdout[-300:]}'
            ),
        )
    src = RUNNER.read_text()
    rows = re.findall(r'^\s*ledger (\w+)', src, re.MULTILINE)
    check(
        'supervisor ledger: every row the record reads is written to fd 2 and nowhere else',
        ok=sorted(set(rows))
        == ['cover', 'inventory', 'launch', 'pass', 'passes', 'policy', 'workers']
        and 'printf \'#%s\\n\' "$*" >&2' in src
        and 'write_manifest' in src,
        detail=str(rows),
    )


def aggregate_cli(
    tmp: Path,
    art: Path,
    expected: str,
    refused: str,
    existing: str | None = None,
    sha: str | None = None,
    grid: str | None = None,
    ci: str = 'cplieger/ci',
) -> tuple[subprocess.CompletedProcess, Path, Path]:
    """Run gremlins-aggregate.py over ART with the plan's expected set, as a job of the ci
    CI; returns it, badge, marker.

    sha and grid are the plan job's prepared commit and the shard job's matrix,
    which the record is minted against; by default the commit every artifact
    under ART records and one unsharded leg per attempt found there.
    """
    badge = tmp / f'badge-{art.name}.json'
    marker = tmp / f'regression-{art.name}.txt'
    badge.unlink(missing_ok=True)
    args = [
        sys.executable,
        str(AGGREGATE),
        '--ci-repository',
        ci,
        '--repo',
        'gate',
        '--artifacts-dir',
        str(art),
        '--week',
        '2026-12-05 22:00',
        '--run-url',
        'https://github.com/cplieger/ci/actions/runs/77',
        f'--expected-modules={expected}',
        '--refused',
        refused,
        '--sha',
        FIXTURE_SHA if sha is None else sha,
        '--grid',
        grid_of(art) if grid is None else grid,
        '--badge-file',
        str(badge),
        '--regression-marker-file',
        str(marker),
    ]
    if existing is not None:
        body = tmp / f'existing-{art.name}.md'
        body.write_text(existing)
        args += ['--existing-body-file', str(body)]
    return subprocess.run(args, capture_output=True, text=True, check=False), badge, marker


def test_aggregate_links_the_weekly_workflow_of_the_ci_it_runs_in(tmp: Path) -> None:
    art = tmp / 'linked'
    gate_attempts(art, ('.',))
    for ci in ('cplieger/ci', 'escarcelle/ci'):
        link = (
            f'[`{ci}/.github/workflows/weekly-gremlins.yaml`]'
            f'(https://github.com/{ci}/blob/main/.github/workflows/weekly-gremlins.yaml)'
        )
        for expected, measured in (('.', True), ('. lost', False)):
            proc, badge, _ = aggregate_cli(tmp, art, expected, '[]', ci=ci)
            check(
                f'ci link: {"a measured" if measured else "an unmeasured"} week run in {ci} links '
                "that ci's weekly workflow",
                ok=proc.returncode == 0
                and proc.stdout.count(link) == 1
                and badge.exists() == measured
                and ('is not a measurement of the whole repository' in proc.stdout) != measured,
                detail=f'rc={proc.returncode} {proc.stdout[:400]} {proc.stderr[-300:]}',
            )
    for ci, words in (
        ('evil/ci', "--ci-repository names 'evil'"),
        ('ci', "--ci-repository is 'ci', not <owner>/<name>"),
        ('', "--ci-repository is '', not <owner>/<name>"),
    ):
        (tmp / f'regression-{art.name}.txt').unlink(missing_ok=True)
        proc, badge, marker = aggregate_cli(tmp, art, '.', '[]', ci=ci)
        check(
            f'ci link: a ci of {ci!r} is refused before any body, badge or marker',
            ok=proc.returncode == 1
            and f'::error::{words}' in proc.stderr
            and not proc.stdout
            and not badge.exists()
            and not marker.exists(),
            detail=f'rc={proc.returncode} {proc.stderr[-300:]}',
        )


GATE_HISTORY = (
    '# Gremlins mutation testing tracker\n\n'
    '## Rolling 12-week history\n'
    '<!-- gremlins-data -->\n'
    '| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy | Mode '
    '| Mutators | Timeout policy | Timed out |\n'
    '|---|---|---|---|---|---|---|---|---|---|\n'
    '| 2026-11-28 22:00 | 80.0% | ±0.0% | 100.0% | 1 | -0.0% | per-package | default '
    '| min60-coef3 | 0 |\n'
    '<!-- /gremlins-data -->\n'
)


def gate_attempts(art: Path, dirs: tuple[str, ...], attempts: int = 3) -> None:
    """ATTEMPTS attempts of a two-module repo, each naming DIRS as the modules it covered."""
    for attempt in range(1, attempts + 1):
        d = attempt_dir(art, 'gate', attempt)
        doc = result(
            'github.com/cplieger/gate/v2',
            [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('KILLED', 'CONDITIONALS_BOUNDARY')])],
        )
        (d / 'gremlins-out.json').write_text(json.dumps(doc))
    name_modules(art, dirs)


def test_aggregate_publishes_no_score_while_a_module_is_refused(tmp: Path) -> None:
    """A refused module leaves the week with no whole-repository score to publish.

    The refusal is the plan job's own output, written on the host before any module
    ran, so the modules that did report cannot make the call look complete: the badge
    is left untouched, the body names the refusal and the history keeps last week's
    rows.
    """
    art = tmp / 'refused'
    gate_attempts(art, ('.',))
    # The refusal fed to the publishers is the producer's own output, objects and
    # all: a module directory shaped like an option rides inside it, and the
    # reason the body promises for that module is the one its own refusal carried.
    src = tmp / 'refusing-tree'
    commit_fixture(
        src,
        {
            'real/go.mod': 'module example.com/real\n\ngo 1.26\n',
            'real/real.go': 'package real\n',
        },
    )
    (src / '-r').mkdir()
    (src / '-r' / 'go.mod').symlink_to('../real/go.mod')
    subprocess.run(['git', '-C', str(src), 'add', '--', '-r/go.mod'], check=True)
    commit_fixture(src, {'-r/r.go': 'package r\n'}, 'an option-shaped module dir')
    publish_fixture(tmp, 'gate', src)
    produced, outputs = prepare(tmp, 'gate')
    refused = outputs.get('refused') or ''
    gomod = 'its go.mod is no regular file at the pinned commit'
    check(
        'completeness gate: the plan job writes its refusals as {dir, reason} objects, which is '
        'what both publishers are given',
        ok=produced.returncode == 0
        and json.loads(refused) == [{'dir': '-r', 'reason': gomod}]
        and outputs.get('modules') == 'real',
        detail=f'rc={produced.returncode} {outputs!r} {produced.stdout[-300:]}',
    )
    proc, badge, marker = aggregate_cli(tmp, art, '.', refused, GATE_HISTORY)
    check(
        'completeness gate: a refused module publishes no badge and no scored row, and the body '
        'names it with its own reason',
        ok=proc.returncode == 0
        and not badge.exists()
        and 'is not a measurement of the whole repository' in proc.stdout
        and f'module `-r` was refused before it ran, so this week measures less than the '
        f'repository: {gomod}'
        in proc.stdout
        and '| 2026-12-05 22:00 |' not in proc.stdout
        and '| 2026-11-28 22:00 | 80.0% |' in proc.stdout
        and marker.read_text() == 'false',
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:600]}',
    )
    check(
        'completeness gate: the live section claims no verdict over the mutants the week never '
        'ran, under a header that says it measured less than the repository',
        ok='every mutant killed by the test suite this week' not in proc.stdout
        and 'None lived in the part of the repository this week did measure' in proc.stdout,
        detail=proc.stdout[:600],
    )
    proc, badge, _ = aggregate_cli(tmp, art, '-r', '[]', GATE_HISTORY)
    check(
        'completeness gate: an expected module directory of -r is read as a module directory, '
        'not as an option of the publisher',
        ok=proc.returncode == 0
        and not badge.exists()
        and 'module `-r` was expected and reported no result' in proc.stdout,
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:400]}',
    )
    proc, badge, _ = aggregate_cli(tmp, art, '.', '[]', GATE_HISTORY)
    check(
        'completeness gate: the same week with nothing refused does publish its score',
        ok=proc.returncode == 0
        and badge.exists()
        and '| 2026-12-05 22:00 | 100.0% |' in proc.stdout
        and 'every mutant killed by the test suite this week' in proc.stdout,
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:400]}',
    )
    # A refusal list the publisher cannot read is one reason among the record's,
    # so it reaches the body like the others instead of ending the step: the
    # call's own result job is what turns the week red (mutation-summary.py).
    for label, text in (
        ('a refusal list it cannot read', 'tools'),
        ('a refusal list of bare directories', '["tools"]'),
    ):
        proc, badge, _ = aggregate_cli(tmp, art, '.', text, GATE_HISTORY)
        check(
            f'completeness gate: {label} publishes no score and names what it read',
            ok=proc.returncode == 0
            and not badge.exists()
            and 'not the {dir, reason} objects the plan job writes' in proc.stdout
            and 'is not a measurement of the whole repository' in proc.stdout
            and '| 2026-11-28 22:00 | 80.0% |' in proc.stdout,
            detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:400]}',
        )


def test_aggregate_publishes_no_score_when_an_expected_module_never_reported(tmp: Path) -> None:
    """Every expected module reports in every attempt, or the week publishes no score.

    The expected set comes from the plan job's outputs, so an attempt that merged
    fewer modules than the plan assigned is a partial measurement, and a result that
    names no module of its own cannot be shown to cover the repository at all.
    """
    art = tmp / 'partial'
    gate_attempts(art, ('.',))
    proc, badge, _ = aggregate_cli(tmp, art, '. tools', '[]', GATE_HISTORY)
    check(
        'completeness gate: a module the attempts never reported publishes no badge and no '
        'scored row, and is named',
        ok=proc.returncode == 0
        and not badge.exists()
        and 'module `tools` was expected and reported no result' in proc.stdout
        and '| 2026-12-05 22:00 |' not in proc.stdout,
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:600]}',
    )
    both = tmp / 'both'
    gate_attempts(both, ('.', 'tools'))
    proc, badge, _ = aggregate_cli(tmp, both, '. tools', '[]', GATE_HISTORY)
    check(
        'completeness gate: with both modules reported in every attempt the score is published',
        ok=proc.returncode == 0
        and badge.exists()
        and '| 2026-12-05 22:00 | 100.0% |' in proc.stdout,
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:400]}',
    )
    nameless = tmp / 'nameless'
    gate_attempts(nameless, ('.',))
    for out in nameless.rglob('gremlins-out.json'):
        doc = json.loads(out.read_text())
        del doc['modules']
        out.write_text(json.dumps(doc))
    proc, badge, _ = aggregate_cli(tmp, nameless, '.', '[]', GATE_HISTORY)
    check(
        'completeness gate: an attempt naming no module of its own publishes no score',
        ok=proc.returncode == 0
        and not badge.exists()
        and 'names no module of its own' in proc.stdout,
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:400]}',
    )
    empty = tmp / 'nothing-expected'
    gate_attempts(empty, ('.',))
    proc, badge, _ = aggregate_cli(tmp, empty, '', '[]', GATE_HISTORY)
    check(
        'completeness gate: no expected module set at all publishes no score',
        ok=proc.returncode == 0
        and not badge.exists()
        and 'as the expected module set' in proc.stdout
        and 'nothing shows what this week covers' in proc.stdout,
        detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:400]}',
    )


def test_workflow_passes_the_expected_module_set_to_both_publishers(tmp: Path) -> None:
    """Both publishers read the expected module set from the plan job, not from a result."""
    del tmp
    jobs = workflow_jobs()
    missing = []
    for name in ('badge', 'aggregate'):
        job = jobs[name]
        step = next(
            s
            for s in job['steps']
            if 'gremlins-aggregate.py' in (s.get('run') or '')
            or 'publish-badge' in (s.get('run') or '')
        )
        env = step.get('env') or {}
        if 'plan' not in job['needs']:
            missing.append(f'{name}: the plan job is not a dependency')
        if env.get('EXPECTED') != '${{ needs.plan.outputs.modules }}':
            missing.append(f'{name}: EXPECTED is {env.get("EXPECTED")!r}')
        if env.get('REFUSED') != '${{ needs.plan.outputs.refused }}':
            missing.append(f'{name}: REFUSED is {env.get("REFUSED")!r}')
        # Attached, so a sole eligible module directory named -r or -x reaches the
        # publisher as the module it is instead of as an option of its own.
        if '--expected-modules="$EXPECTED" --refused "$REFUSED"' not in step['run']:
            missing.append(f'{name}: the aggregate call passes neither')
    check(
        "completeness gate: the badge and aggregate jobs both pass the plan job's module set "
        'and refusal list',
        ok=not missing,
        detail=str(missing),
    )


def test_shard_marks_a_slot_its_container_failed_unsized(tmp: Path) -> None:
    """The host's own view of a sizing container's exit decides, not the file it wrote.

    A container can write `sized=1` and then exit non-zero: the planner consumed its
    slot as a measurement, so a module whose run died mid-write priced next week's
    shards from whatever was on disk.
    """
    env = {'workers': '4', 'mode': 'per-package', 'setup_secs': '10', 'suite_secs': '5'}
    fixture = {'.': ('example.com/m', env, {'.': (4, 0, 900)})}
    for label, exits, sized, reason in (
        ('its container exited 1', {'.': '1'}, False, 'its sizing run exited 1 on the host'),
        ('no container ran for it', {'.': 'none'}, False, 'no sizing run started for it'),
        ('the host said nothing', {'.': ''}, False, 'no exit status for its sizing run'),
        ('its container exited 0', {}, True, ''),
    ):
        where = tmp / f'exit-{len(exits)}-{label.split()[-1]}'
        where.mkdir(parents=True)
        args = {'.': fixture['.']}
        if label == 'the host said nothing':
            # The option itself is dropped: a module the host said nothing about is
            # not a module the host said passed.
            d = where / 'plan-m'
            write_plan_dir(d, *fixture['.'])
            out = where / 'plan.json'
            proc = run_shard(
                'plan',
                *('--repo', 'm', '--sha', FIXTURE_SHA, f'--module=.={d}'),
                *('--sizing-exit=tools=0', '--out', str(out)),
            )
            doc = json.loads(out.read_text()) if out.exists() else {}
        else:
            proc, _ = plan_repo(where, 'm', args, exits=exits)
            doc = planned_sizing(where, 'm')
        entry = doc.get('modules', {}).get('.', {})
        check(
            f'host sizing: {label}, so the module is {"sized" if sized else "unsized"}',
            ok=(entry.get('mode') == 'per-package') == sized
            and (proc.returncode == 0) == sized
            and (reason in proc.stdout + proc.stderr if reason else True),
            detail=f'rc={proc.returncode} {entry} {(proc.stdout + proc.stderr)[-300:]}',
        )
    bad = run_shard(
        'plan',
        *('--repo', 'm', '--sha', FIXTURE_SHA, '--module=.=nowhere'),
        *('--sizing-exit=.=exit 1', '--out', str(tmp / 'nope.json')),
    )
    check(
        'host sizing: a status that is no exit status is refused before anything is sized',
        ok=bad.returncode != 0
        and '--sizing-exit expects DIR=STATUS' in bad.stdout + bad.stderr
        and not (tmp / 'nope.json').exists(),
        detail=f'rc={bad.returncode} {(bad.stdout + bad.stderr)[-300:]}',
    )


def test_shard_requires_a_mutant_inventory_not_a_file_list(tmp: Path) -> None:
    """A file list is no inventory: the mutants a report names decide, in both modes.

    An exit-zero dry report naming p.go with an empty mutation list priced its
    module at zero work, and in integration mode a priced zero beside a keyed zero
    agreed with itself. A module whose every mutant is NOT COVERED is a real
    repository state and stays sized, which is what tells it from the empty report
    v0.8.0 never writes.
    """
    integration = {'workers': '4', 'mode': 'integration', 'setup_secs': '10', 'suite_secs': '5'}
    per_package = {'workers': '4', 'mode': 'per-package', 'setup_secs': '10', 'suite_secs': '5'}
    for label, env, packages, reason in (
        ('a per-package report naming a file with no mutant', per_package, {'.': (0, 0, 900)}, ''),
        (
            'an integration report pricing zero mutants and keying zero',
            {**integration, 'mutants': '0'},
            {'.': (0, 0, None)},
            '',
        ),
        (
            'a per-package inventory of only uncovered mutants',
            per_package,
            {'.': (0, 3, 900)},
            'ok',
        ),
        (
            'an integration inventory of only uncovered mutants',
            {**integration, 'mutants': '0'},
            {'.': (0, 3, None)},
            'ok',
        ),
    ):
        where = tmp / label.replace(' ', '-')
        where.mkdir(parents=True)
        proc, _ = plan_repo(where, 'm', {'.': ('example.com/m', env, packages)})
        entry = planned_sizing(where, 'm').get('modules', {}).get('.', {})
        if reason == 'ok':
            # An integration module is sized whole, so its uncovered inventory shows
            # in the mutants it priced; a per-package one shows in its file's own row.
            priced = (
                entry.get('mutants') == 0 and entry.get('keys') == {}
                if env['mode'] == 'integration'
                else entry.get('files', {}).get('x.go', {}).get('runnable') == 0
                and entry.get('files', {}).get('x.go', {}).get('keys') == []
            )
            check(
                f'mutant inventory: {label} is sized, its mutants priced at the work they are',
                ok=proc.returncode == 0 and entry.get('mode') == env['mode'] and priced,
                detail=f'rc={proc.returncode} {entry} {(proc.stdout + proc.stderr)[-300:]}',
            )
            continue
        check(
            f'mutant inventory: {label} leaves the module unsized, never priced at zero work',
            ok=proc.returncode != 0
            and entry.get('mode') is None
            and entry.get('files', {}) == {}
            and "names no mutant of 'x.go'" in proc.stdout + proc.stderr,
            detail=f'rc={proc.returncode} {entry} {(proc.stdout + proc.stderr)[-400:]}',
        )
    where = tmp / 'listed-twice'
    where.mkdir()
    proc, _ = plan_repo(where, 'm', {'.': ('example.com/m', per_package, {'.': (1, 0, 900)})})
    doc = json.loads((where / 'plan-m' / '.' / 'dry-run.json').read_text())
    doc['files'][0]['mutations'] *= 2
    (where / 'plan-m' / '.' / 'dry-run.json').write_text(json.dumps(doc))
    again = run_shard(
        'plan',
        *('--repo', 'm', '--sha', FIXTURE_SHA, f'--module=.={where / "plan-m" / "."}'),
        *('--sizing-exit=.=0', '--out', str(where / 'again.json')),
    )
    entry = json.loads((where / 'again.json').read_text())['modules']['.']
    check(
        'mutant inventory: one mutant identity listed twice leaves the module unsized, so no '
        'measure is paired with a mutant that ran once',
        ok=proc.returncode == 0
        and again.returncode != 0
        and entry.get('mode') is None
        and "lists '1:1 ARITHMETIC_BASE' of 'x.go' twice" in again.stdout + again.stderr,
        detail=f'rc={again.returncode} {entry} {(again.stdout + again.stderr)[-300:]}',
    )


def test_shard_refuses_a_dry_report_with_no_mutant_in_either_mode(tmp: Path) -> None:
    """A dry report that numbers no mutant leaves its module unsized in both modes.

    gremlins v0.8.0 writes no report at all for an empty mutant list, so a report
    with no file, or one keying fewer mutants than the module priced, is a lost
    measurement and not a module with no work to do.
    """
    per_package = {'workers': '4', 'mode': 'per-package', 'setup_secs': '10', 'suite_secs': '5'}
    integration = {
        'workers': '4',
        'mode': 'integration',
        'setup_secs': '10',
        'suite_secs': '5',
        'mutants': '2',
    }
    for label, env, packages, reason in (
        ('an integration report with no file', integration, {}, 'lists no file'),
        (
            'an integration report keying fewer mutants than it priced',
            integration,
            {'.': (1, 0, None)},
            'keys 1 mutants, not the 2 priced',
        ),
        (
            'a per-package report with no runnable mutant and no mutant time',
            per_package,
            {'.': (0, 3, None)},
            'runs no mutant and mutant-ms.tsv times none',
        ),
        (
            'a per-package report holding a mutant with no identity of its own',
            per_package,
            {'.': (2, 0, 900)},
            "with no identity of its own: {'type': 7,",
        ),
    ):
        where = tmp / label.replace(' ', '-')
        where.mkdir(parents=True)
        proc, _ = plan_repo(where, 'm', {'.': ('example.com/m', env, packages)})
        if 'no identity of its own' in label:
            # One mutant's type replaced in the same report: a mutant the keys
            # cannot name is no mutant of the file that prices it.
            doc = json.loads((where / 'plan-m' / '.' / 'dry-run.json').read_text())
            doc['files'][0]['mutations'][0]['type'] = 7
            (where / 'plan-m' / '.' / 'dry-run.json').write_text(json.dumps(doc))
            proc = run_shard(
                'plan',
                *('--repo', 'm', '--sha', FIXTURE_SHA, f'--module=.={where / "plan-m" / "."}'),
                *('--sizing-exit=.=0', '--out', str(where / 'again.json')),
            )
            doc = json.loads((where / 'again.json').read_text())
        else:
            doc = planned_sizing(where, 'm')
        entry = doc.get('modules', {}).get('.', {})
        check(
            f'dry report: {label} leaves the module unsized, never priced at zero',
            ok=proc.returncode != 0
            and entry.get('mode') is None
            and entry.get('files', {}) == {}
            and reason in proc.stdout + proc.stderr,
            detail=f'rc={proc.returncode} {entry} {(proc.stdout + proc.stderr)[-400:]}',
        )


def policy_attempt(policies: dict[str, str], efficacy: float = 50.0) -> dict:
    """One attempt's merged result, naming each module's own timeout policy."""
    rows = [{'dir': d, 'timeout_policy': p} for d, p in policies.items()]
    merge = load_script('gremlins_merge_shards', MERGE)
    return {
        'test_efficacy': efficacy,
        'mutations_coverage': 100.0,
        'mutants_killed': 1,
        'mutants_lived': 1,
        'mutants_total': 2,
        'timeout_policy': merge.policy_identifier(rows),
        'modules': rows,
        'files': [],
    }


def test_aggregate_distinguishes_two_policy_mixtures_with_equal_marginals(tmp: Path) -> None:
    """Two weeks whose per-module policy counts match but whose attempts differ read apart.

    Counting each module's policy on its own gave the attempt sets [AA, BB, AA] and
    [AB, BA, AA] one token, so the second week's rows fed the first week's trend and
    a drop between them read as a regression rather than a mixture change.
    """
    del tmp
    a, b = 'min60-coef3', 'min60-coef12'
    aa, bb = policy_attempt({'.': a, 'tools': a}), policy_attempt({'.': b, 'tools': b})
    ab, ba = policy_attempt({'.': a, 'tools': b}), policy_attempt({'.': b, 'tools': a})
    first = gremlins_aggregate.aggregate([aa, bb, aa])['timeout_policy']
    second = gremlins_aggregate.aggregate([ab, ba, aa])['timeout_policy']
    check(
        'policy mixture: two attempt sets with equal per-module counts carry different tokens, '
        'each naming the whole mapping it counted',
        ok=first != second
        and first == f'mixed[.={b},tools={b};.={a},tools={a}x2]'
        and second == f'mixed[.={b},tools={a};.={a},tools={b};.={a},tools={a}]'
        and not re.search(r'\s', first + second),
        detail=f'{first!r} {second!r}',
    )
    merge = load_script('gremlins_merge_shards', MERGE)
    shards = [
        {
            'go_module': 'example.com/m',
            'test_efficacy': 0.0,
            'mutations_coverage': 0.0,
            'mutants_total': 0,
            'mutants_killed': 0,
            'mutants_lived': 0,
            'mutants_not_covered': 0,
            'mutants_not_viable': 0,
            'mutants_timed_out': 0,
            'mutator_statistics': {},
            'files': [],
            'modules': [
                {'dir': '.', 'timeout_policy': p, **dict.fromkeys(merge.MODULE_COUNTERS, 0)}
            ],
        }
        for p in (a, b)
    ]
    folded = merge.merge_shards(shards)['modules'][0]['timeout_policy']
    check(
        'policy mixture: a module whose shards ran under two budgets names both, so the '
        "aggregate's histogram is not lossy at the shard level",
        ok=folded == f'mixed[{b};{a}]'.replace(f'{b};{a}', ';'.join(sorted((a, b)))),
        detail=folded,
    )
    unmapped = gremlins_aggregate.aggregate(
        [
            {**policy_attempt({'.': a}), 'modules': [], 'timeout_policy': a},
            {**policy_attempt({'.': b}), 'modules': [], 'timeout_policy': b},
        ]
    )['timeout_policy']
    check(
        'policy mixture: attempts that map no module print no token that compares equal to a '
        'mixture of mappings',
        ok=unmapped == 'mixed[unmapped]',
        detail=unmapped,
    )


def test_aggregate_claims_a_killed_verdict_only_when_it_saw_one(tmp: Path) -> None:
    """The disagreement warning names KILLED only for a mutant some attempt killed.

    A mutant LIVED in one attempt and TIMED OUT or absent in the others was judged by
    none of them, so claiming it came back KILLED in another run states a verdict
    nothing recorded.
    """
    del tmp

    def week(*runs: list[tuple[str, str]]) -> dict:
        """One week of attempts, each naming a file's single mutant and its status."""
        docs = []
        for muts in runs:
            docs.append(
                result(
                    'example.com/m',
                    [(f, [(status, 'ARITHMETIC_BASE')]) for f, status in muts],
                )
            )
        return gremlins_aggregate.aggregate(docs)

    def cautions(agg: dict) -> str:
        return '\n'.join(
            gremlins_aggregate.measurement_cautions(
                agg,
                None,
                switched_from=None,
                mutators='default',
                mutators_from=None,
                policy_from=None,
            )
        )

    killed = week(
        [('a.go', 'LIVED')],
        [('a.go', 'KILLED')],
        [('a.go', 'KILLED')],
    )
    said = cautions(killed)
    check(
        'disagreement claim: a mutant one attempt killed and another left alive is the warning '
        'that names KILLED',
        ok=killed.get('killed_and_lived') == 1
        and killed.get('lived_unjudged') == 0
        and 'Verdicts disagree across attempts' in said
        and 'KILLED in others' in said,
        detail=f'{killed.get("killed_and_lived")} {killed.get("lived_unjudged")} {said[:400]}',
    )
    timed = week(
        [('a.go', 'LIVED')],
        [('a.go', 'TIMED OUT')],
        [('a.go', 'TIMED OUT')],
    )
    said = cautions(timed)
    check(
        'disagreement claim: a mutant that lived once and timed out otherwise claims no KILLED, '
        'and gets its own sentence',
        ok=timed.get('killed_and_lived') == 0
        and timed.get('lived_unjudged') == 1
        and 'KILLED' not in said
        and 'judged in none of the others' in said
        and 'unmeasured, not survived' in said,
        detail=f'{timed.get("killed_and_lived")} {timed.get("lived_unjudged")} {said[:400]}',
    )
    absent = week([('a.go', 'LIVED')], [('b.go', 'KILLED')], [('b.go', 'KILLED')])
    said = cautions(absent)
    check(
        'disagreement claim: a mutant the other attempts never reported is unjudged, not killed '
        'elsewhere',
        ok=absent.get('killed_and_lived') == 0
        and absent.get('lived_unjudged') == 1
        and 'Verdicts disagree across attempts' not in said
        and 'judged in none of the others' in said,
        detail=f'{absent.get("killed_and_lived")} {absent.get("lived_unjudged")} {said[:400]}',
    )
    stable = week([('a.go', 'LIVED')], [('a.go', 'LIVED')], [('a.go', 'LIVED')])
    said = cautions(stable)
    check(
        'disagreement claim: a mutant every attempt left alive is a confirmed survivor, with no '
        'disagreement claimed either way',
        ok=stable.get('killed_and_lived') == 0
        and stable.get('lived_unjudged') == 0
        and 'disagree' not in said
        and 'judged in none' not in said,
        detail=f'{stable.get("killed_and_lived")} {stable.get("lived_unjudged")} {said[:300]}',
    )
    runner = RUNNER.read_text()
    forcing = next(
        (line for line in runner.splitlines() if 'forcing --workers 1' in line),
        '',
    )
    check(
        'disagreement claim: the probe warning names the interference it measured, claiming no '
        'verdict it never read',
        ok='KILL' not in forcing and 'interfere' in forcing and 'forcing --workers 1' in forcing,
        detail=forcing,
    )


def gate_week(
    art: Path,
    *,
    attempts: int = 3,
    shards: int = 1,
    sha: str = FIXTURE_SHA,
    judged: dict[str, dict] | None = None,
    missing: tuple[tuple[int, int], ...] = (),
) -> str:
    """One week of artifacts under ART, and the grid the shard job planned for it.

    JUDGED is each module's counters, defaulting to one killed mutant per module.
    MISSING names the (attempt, shard) legs whose artifact never arrived, which the
    grid still holds: a lost leg is a member of the denominator.
    """
    rows = judged or {'.': {'mutants_total': 1, 'mutants_killed': 1}}
    grid = []
    for attempt in range(1, attempts + 1):
        for shard in range(1, shards + 1):
            leg = {'repo': 'gate', 'attempt': str(attempt)}
            if shards > 1:
                leg |= {'shard': shard, 'shards': shards}
            grid.append(leg)
            if (attempt, shard) in missing:
                continue
            name = f'gremlins-gate-{attempt}' + (f'-shard{shard}' if shards > 1 else '')
            d = art / name
            d.mkdir(parents=True)
            meta = {'repo': 'gate', 'attempt': str(attempt), 'sha': sha}
            if shards > 1:
                meta |= {'shard': str(shard), 'shards': str(shards)}
            (d / 'meta.json').write_text(json.dumps(meta))
            modules = [
                row
                for dir_, counters in rows.items()
                for row in merged_rows((dir_,), counters, 'min60-coef3')
            ]
            doc = result(
                'github.com/cplieger/gate/v2',
                [('a.go', [('KILLED', 'ARITHMETIC_BASE')])],
            )
            (d / 'gremlins-out.json').write_text(json.dumps({**doc, 'modules': modules}))
            staged_states(d, tuple(rows))
            (d / 'gremlins-costs.json').write_text(
                json.dumps(
                    {
                        'job': {'build_secs': 300.0},
                        'modules': {
                            dir_: {
                                'setup_secs': 50.0,
                                'files': {'a.go': {'1:1 ARITHMETIC_BASE': [9.0]}},
                                'timeout_policy': 'min60-coef3',
                            }
                            for dir_ in rows
                        },
                    }
                )
            )
    return json.dumps(grid)


def gate_call_record(tmp: Path, where: Path, art: Path, grid: str, sha: str, expected: str) -> str:
    """The call record mutation-summary.py writes for this week, and its fleet row."""
    needs = {
        'setup': {'result': 'success', 'outputs': {'key': 'gate'}},
        'plan': {
            'result': 'success',
            'outputs': {'modules': expected, 'refused': '[]', 'sha': sha},
        },
        'shard': {'result': 'success', 'outputs': {'matrix': grid}},
        'run': {'result': 'success', 'outputs': {}},
        'record': {'result': 'success', 'outputs': {}},
        'badge': {'result': 'success', 'outputs': {}},
        'aggregate': {'result': 'success', 'outputs': {}},
    }
    out = where / 'result'
    subprocess.run(
        [
            sys.executable,
            str(SUMMARY),
            'record',
            *('--tool', 'gremlins', '--repo', 'gate', '--target', ''),
            *('--key', 'gate', '--needs', json.dumps(needs)),
            *('--out', str(out / 'gate.json'), '--reports', str(art)),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    fleet = subprocess.run(
        [
            sys.executable,
            str(SUMMARY),
            'fleet',
            *('--tool', 'gremlins', '--keys', '["gate"]', '--results', str(out)),
        ],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, 'GITHUB_STEP_SUMMARY': str(where / 'summary.md')},
    )
    return fleet.stdout + fleet.stderr


def gate_cost_history(where: Path, art: Path, grid: str, sha: str, expected: str) -> dict:
    """The cost history this week leaves over a previous one that priced a.go at 4 s."""
    where.mkdir(parents=True, exist_ok=True)
    previous = where / 'previous.json'
    previous.write_text(
        json.dumps(
            {
                'repo': 'gate',
                'build_secs': 100.0,
                'modules': {
                    '.': {
                        'files': {
                            'a.go': {'blob': 'a' * 40, 'secs': {'1:1 ARITHMETIC_BASE': [4.0]}}
                        },
                        'setup_secs': 11.0,
                        'timeout_policy': 'min60-coef3',
                    }
                },
            }
        )
    )
    plan = where / 'plan.json'
    plan.write_text(
        json.dumps(
            {
                'repo': 'gate',
                'sha': sha,
                'modules': {
                    '.': {
                        'mode': 'per-package',
                        'files': {'a.go': {'runnable': 1}},
                        'blobs': {'a.go': 'a' * 40},
                    }
                },
            }
        )
    )
    out = where / 'history.json'
    run_shard(
        'history',
        *('--repo', 'gate', '--artifacts-dir', str(art)),
        *('--previous', str(previous), '--plan', str(plan)),
        *('--expected-modules', expected, '--refused', '[]'),
        *('--sha', sha, '--grid', grid),
        *('--out', str(out)),
    )
    return json.loads(out.read_text()) if out.exists() else {}


def test_every_publisher_refuses_an_unmeasured_week(tmp: Path) -> None:
    """The four publishers of the lane answer to one record, and refuse without it.

    The badge, the tracker body, the fleet row and the cost history each publish a
    number about the measured repository, so each is held to a Measurement: an
    unmeasured module, a lost shard and an artifact recording another commit must
    each leave all four with nothing to publish, every one naming its own refusal.
    """
    cases = {
        'an unmeasured module': {
            'judged': {
                '.': {'mutants_total': 1, 'mutants_killed': 1},
                'tools': {'mutants_total': 0, 'mutants_not_covered': 7},
            },
            'expected': '. tools',
        },
        'a lost shard': {'shards': 2, 'missing': ((3, 2),), 'expected': '.'},
        'a mismatched commit': {'sha': 'b' * 40, 'expected': '.'},
    }
    for label, case in cases.items():
        where = tmp / label.replace(' ', '-')
        art = where / 'artifacts'
        expected = case.pop('expected')
        plan_sha = FIXTURE_SHA
        grid = gate_week(art, **case)

        proc, badge, marker = aggregate_cli(
            tmp, art, expected, '[]', GATE_HISTORY, sha=plan_sha, grid=grid
        )
        check(
            f'publisher gate ({label}): the badge endpoint is not written at all',
            ok=proc.returncode == 0 and not badge.exists(),
            detail=f'rc={proc.returncode} badge={badge.exists()} {proc.stdout[:300]}',
        )
        check(
            f'publisher gate ({label}): the tracker body names the reason and leaves the '
            'history table as it was',
            ok='**This week is not a measurement of the whole repository**' in proc.stdout
            and '| 2026-11-28 22:00 | 80.0% |' in proc.stdout
            and '| 2026-12-05 22:00 |' not in proc.stdout
            and marker.read_text() == 'false',
            detail=proc.stdout[:600],
        )
        row = gate_call_record(tmp, where, art, grid, plan_sha, expected)
        check(
            f'publisher gate ({label}): the fleet row is not passed',
            ok='- gate: passed' not in row and 'gate: not run' in row + '',
            detail=row[-400:],
        )
        history = gate_cost_history(where, art, grid, plan_sha, expected)
        kept = (history.get('modules') or {}).get('.') or {}
        check(
            f'publisher gate ({label}): the cost history keeps the previous measure and records '
            'no new one',
            ok=kept.get('files', {}).get('a.go', {}).get('secs') == {'1:1 ARITHMETIC_BASE': [4.0]}
            and kept.get('setup_secs') == 11.0,
            detail=str(history),
        )


def test_merge_reconciles_every_pass_against_the_registered_inventory(tmp: Path) -> None:
    """A pass answers to the inventory the run registered and to the processes it launched.

    gremlins v0.8.0 reports a mutant whose Apply failed as ERRORED
    (internal/engine/executor.go:272-278) and a test command that reached no
    verdict as ERRORED too (:321, :353 and getTestFailedStatus :527-538), so
    neither event is silent any more and neither is a verdict. The inventory's
    digest and the test-process count are the host's, so the merge refuses
    rather than folding a document whose mutants answer to nothing.
    """
    killed = result('example.com/m', [('a.go', [('KILLED', 'ARITHMETIC_BASE')])])
    lived = result('example.com/m', [('a.go', [('LIVED', 'ARITHMETIC_BASE')])])
    where = tmp / 'subset'
    args = manifest(where, '.', [killed], extra_inventory=(('a.go', 42, 7, 'INVERT_LOGICAL'),))
    proc, merged = merge_passes(where, args, out_name='subset.json')
    check(
        'inventory: a report whose identities are a strict subset of the registered inventory '
        'is refused, naming what reached no verdict',
        ok=proc.returncode != 0
        and merged is None
        and 'registered before its first test' in proc.stderr
        and 'a.go:42:7 INVERT_LOGICAL' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    where = tmp / 'no-process'
    args = manifest(where, '.', [lived], tests=0)
    proc, merged = merge_passes(where, args, out_name='no-process.json')
    check(
        'inventory: a LIVED the ledger counted no test process for is refused, not published '
        'as a survivor',
        ok=proc.returncode != 0 and merged is None and 'rest on no test run at all' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    where = tmp / 'resealed'
    args = manifest(where, '.', [killed])
    report = where / 'results' / 'root' / 'gremlins-out-pass-1.json'
    report.write_text(json.dumps(lived))
    proc, merged = merge_passes(where, args, out_name='resealed.json')
    check(
        'inventory: a report whose bytes changed after its ledger row sealed them is refused',
        ok=proc.returncode != 0
        and merged is None
        and 'bytes changed after the pass recorded them' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    where = tmp / 'reinventoried'
    args = manifest(where, '.', [killed], seal=False)
    proc, merged = merge_passes(where, args, out_name='reinventoried.json')
    check(
        'inventory: an inventory whose digest the ledger never sealed is refused before any '
        'report is read',
        ok=proc.returncode != 0
        and merged is None
        and 'changed after the inventory was registered' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )


def test_merge_takes_an_errored_mutant_as_no_verdict(tmp: Path) -> None:
    """gremlins v0.8.0's ERRORED is a mutant it tried to judge and could not.

    It gives that status to an Apply failure (internal/engine/executor.go:272-278)
    and to a test command that reached no verdict (:321, :353 and
    getTestFailedStatus :527-538), and counts it in no counter of its own output
    schema (report.go:110 and :257). So the merge publishes the number beside the
    score, keeps it out of every verdict it reconciles, and still names one that
    came back from inside a nested module.
    """
    mixed = result(
        'example.com/m',
        [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('ERRORED', 'CONDITIONALS_BOUNDARY')])],
    )
    where = tmp / 'errored'
    proc, merged = merge_passes(
        where, manifest(where, '.', [mixed], tests=1), out_name='errored.json'
    )
    check(
        'errored: a pass carrying an ERRORED mutant merges, and the count is published beside '
        "the score and in the module's own row",
        ok=proc.returncode == 0
        and merged is not None
        and merged['mutants_errored'] == 1
        and merged['modules'][0]['mutants_errored'] == 1,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    statuses = sorted(
        m['status'] for fe in (merged or {}).get('files') or [] for m in fe['mutations']
    )
    check(
        'errored: the mutant counts in neither side of the efficacy fraction and not in '
        'mutants_total, and keeps its place in files[] so a reader can name it',
        ok=merged is not None
        and (merged['mutants_total'], merged['mutants_killed'], merged['mutants_lived'])
        == (1, 1, 0)
        and abs(merged['test_efficacy'] - 100.0) < 0.001
        and statuses == ['ERRORED', 'KILLED'],
        detail=str(
            merged and ({k: merged[k] for k in ('mutants_total', 'test_efficacy')}, statuses)
        ),
    )
    where = tmp / 'errored-alone'
    alone = result('example.com/m', [('a.go', [('ERRORED', 'ARITHMETIC_BASE')])])
    proc, merged = merge_passes(
        where, manifest(where, '.', [alone], tests=0), out_name='alone.json'
    )
    check(
        'errored: a mutant that reached no verdict is not an executed one, so a pass of nothing '
        'but ERRORED answers to the ledger that counted no test process',
        ok=proc.returncode == 0 and merged is not None and merged['mutants_errored'] == 1,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    where = tmp / 'errored-unwitnessed'
    proc, merged = merge_passes(
        where, manifest(where, '.', [mixed], tests=0), out_name='unwitnessed.json'
    )
    check(
        'errored: the test-process reconciliation still refuses the one verdict beside it, and '
        'counts that verdict alone',
        ok=proc.returncode != 0
        and merged is None
        and 'judge 1 executed mutant(s)' in proc.stderr
        and 'rest on no test run at all' in proc.stderr,
        detail=f'rc={proc.returncode} {proc.stderr[-400:]}',
    )
    root = result(
        'github.com/cplieger/envx/v2',
        [
            ('envx.go', [('KILLED', 'ARITHMETIC_BASE')]),
            ('yamlenv/yamlenv.go', [('ERRORED', 'ARITHMETIC_BASE')]),
        ],
    )
    nested = result(
        'github.com/cplieger/envx/yamlenv/v2',
        [('yamlenv.go', [('KILLED', 'ARITHMETIC_BASE')])],
    )
    proc, _ = run_merge(tmp, [('.', root), ('yamlenv', nested)], out_name='nested-errored.json')
    check(
        'errored: a mutant that errored inside a nested module is a lost verdict the merge '
        'names, not an uncovered copy it drops',
        ok=proc.returncode != 0
        and 'yamlenv/yamlenv.go' in proc.stderr
        and 'ERRORED' in proc.stderr
        and 'gremlins-scope.py' in proc.stderr,
        detail=proc.stderr[-400:],
    )


def test_costs_price_only_the_completions_the_host_observed(tmp: Path) -> None:
    """A measure is kept for a mutant the merged result holds a verdict for, and for no other.

    The times file lives in the results directory the measured phases write, so a
    completion it records that no verdict covers is a measure of nothing; and a
    week the record refuses prices nothing at all, slowdown note included.
    """
    rec = tmp / 'm.times'
    rec.write_text(
        '#start\t1000.0\n'
        f'1001.0\t{mutant_line("NOT COVERED", "ARITHMETIC_BASE", "a.go", "1:2")}\n'
        f'1011.0\t{mutant_line("KILLED", "ARITHMETIC_BASE", "a.go", "3:4")}\n'
        f'1021.0\t{mutant_line("LIVED", "INVERT_LOGICAL", "a.go", "5:6")}\n'
        '#end\t1022.0\n'
    )
    out = tmp / 'kept.json'
    proc = run_shard('costs', *cost_argv([('.', rec)], launch='1000.0'), '--out', str(out))
    priced = (json.loads(out.read_text())['modules'].get('.') or {}).get('files', {})
    check(
        'host completions: a mutant the merged result judged keeps its measure',
        ok=proc.returncode == 0
        and priced.get('a.go', {}).keys() == {'3:4 ARITHMETIC_BASE', '5:6 INVERT_LOGICAL'},
        detail=f'rc={proc.returncode} {priced} {proc.stderr[-200:]}',
    )
    dropped = tmp / 'dropped.json'
    proc = run_shard(
        'costs', *cost_argv([('.', rec)], launch='1000.0', keep=False), '--out', str(dropped)
    )
    doc = json.loads(dropped.read_text()) if proc.returncode == 0 else {}
    check(
        'host completions: a completion the merged result holds no verdict for is discarded, '
        'whatever the slot recorded for it',
        ok=proc.returncode == 0 and (doc['modules'].get('.') or {}).get('files') == {},
        detail=f'rc={proc.returncode} {doc} {proc.stderr[-200:]}',
    )
    art = tmp / 'slow-week'
    grid = gate_week(art, attempts=2)
    for attempt, secs in (('1', 100.0), ('2', 300.0)):
        d = art / f'gremlins-gate-{attempt}'
        (d / 'gremlins-costs.json').write_text(
            json.dumps(
                {
                    'job': {'build_secs': 300.0},
                    'modules': {
                        '.': {
                            'setup_secs': 10.0,
                            'files': {'a.go': {f'{n}:1 X': [secs / 10] for n in range(10)}},
                            'timeout_policy': 'min60-coef3',
                        }
                    },
                }
            )
        )
    whole = gate_cost_history(tmp / 'whole', art, grid, FIXTURE_SHA, '.')
    check(
        'host completions: a reconciled week records its own slowdown',
        ok=whole.get('slowdown') == 3.0,
        detail=str(whole),
    )
    # One leg of the same week never arrived, so none of it is a measurement.
    (art / 'gremlins-gate-2' / 'meta.json').write_text(
        json.dumps({'repo': 'gate', 'attempt': '2', 'sha': 'c' * 40})
    )
    unreconciled = gate_cost_history(tmp / 'cut', art, grid, FIXTURE_SHA, '.')
    check(
        'host completions: an unreconciled week records no slowdown and no new measure, and '
        'keeps the previous one',
        ok=unreconciled.get('slowdown') is None
        and (unreconciled.get('modules') or {})
        .get('.', {})
        .get('files', {})
        .get('a.go', {})
        .get('secs')
        == {'1:1 ARITHMETIC_BASE': [4.0]},
        detail=str(unreconciled),
    )


# --- FEAT-004: the five site findings that publish no number ------------------

CID_STUB = (
    'printf "%s\\n" "$*" >>"${DOCKER_LOG}"\n'
    'case "$1" in\n'
    # Both answer about the id they were asked about, so one launch's container
    # can be the one the host cannot stop while the others reap cleanly.
    '  kill)\n'
    '    case "$2" in ${KILL_FAIL:-__none__}) exit 1 ;; esac\n'
    '    exit 0\n'
    '    ;;\n'
    '  ps)\n'
    '    want=\n'
    '    for a in "$@"; do case "$a" in id=*) want="${a#id=}" ;; esac; done\n'
    '    case "${want}" in ${PS_OUT:-__none__}) printf "%s\\n" "${want}" ;; esac\n'
    '    exit 0\n'
    '    ;;\n'
    '  pull) exit 0 ;;\n'
    '  run)\n'
    '    cid=; prev=\n'
    '    for a in "$@"; do [ "$prev" = --cidfile ] && cid="$a"; prev="$a"; done\n'
    '    if [ -n "$cid" ] && [ -e "$cid" ]; then echo "Container ID file found" >&2; exit 125; fi\n'
    '    case " $* " in\n'
    '      *" go install "*)\n'
    '        [ -z "$cid" ] || printf "b0b0b0b0b0b0\\n" >"$cid"\n'
    '        for a in "$@"; do case "$a" in *:/out) d="${a%:/out}" ;; esac; done\n'
    '        [ "${BUILD_EXIT:-0}" = 0 ] || exit "${BUILD_EXIT}"\n'
    '        : >"$d/gremlins"; chmod 0755 "$d/gremlins"\n'
    '        exit 0\n'
    '        ;;\n'
    '      *" rm -rf "*)\n'
    '        [ -z "$cid" ] || printf "cafecafecafe\\n" >"$cid"\n'
    '        exit "${RECLAIM_EXIT:-0}"\n'
    '        ;;\n'
    '    esac\n'
    '    [ -z "$cid" ] || printf "deadbeefcafe\\n" >"$cid"\n'
    '    : >ran.marker\n'
    '    exit "${RUN_EXIT:-0}"\n'
    '    ;;\n'
    'esac\n'
    'exit 0\n'
)


def cid_host(tmp: Path, name: str) -> tuple[Path, dict[str, str], Path]:
    """A container work tree with CID_STUB's docker, its call log and a `df` of its own.

    The `rm` stub refuses the path RM_FAIL names once the measured run has started,
    which is the only way a reclaim container is reached from here; `df` reports
    MF MiB and IT/IF inodes, and both drop to the LATE_* values after that run.
    """
    work = tmp / name
    sha = container_layout(work, '.', '0')
    log = work / 'docker.log'
    path = stub_tools(
        tmp / f'{name}-bin',
        {
            'docker': CID_STUB,
            'nproc': 'echo 4',
            'rm': (
                '[ -z "${RM_FAIL:-}" ] || [ ! -e ran.marker ] || for a in "$@"; do\n'
                '  case "$a" in *"${RM_FAIL}") exit 1 ;; esac\n'
                'done\n'
                'exec /usr/bin/rm "$@"'
            ),
            'df': (
                'late=\n[ ! -e ran.marker ] || late=1\n'
                'if [ "$1" = -Pi ]; then\n'
                '  printf "F I U FREE P M\\n"\n'
                '  printf "d %s 0 %s 0%% /\\n" "${IT:-900000}" '
                '"$([ -n "$late" ] && printf "%s" "${LATE_IF:-${IF:-500000}}" || printf "%s" "${IF:-500000}")"\n'
                'else\n'
                '  printf "F B U AVAIL P M\\n"\n'
                '  printf "d 1 1 %s 0%% /\\n" '
                '"$([ -n "$late" ] && printf "%s" "${LATE_MF:-${MF:-90000}}" || printf "%s" "${MF:-90000}")"\n'
                'fi'
            ),
        },
    )
    env = {
        'PATH': path,
        'DOCKER_LOG': str(log),
        'GREMLINS_VERSION': 'v1.2.3',
        'GREMLINS_BUILD_GO_VERSION': '1.27.4',
        'PROBE_TIMEOUT': '600',
        'JOB_TIMEOUT_MINUTES': '350',
        'PLANNED_SHA': sha,
        'READBACK_SLEEP': '0',
    }
    return work, env, log


def cid_run(
    work: Path, env: dict[str, str], log: Path, extra: dict[str, str], prebuilt: bool = True
) -> tuple[subprocess.CompletedProcess, list[str]]:
    """One gremlins-container.sh run over that tree, with the docker calls it made."""
    log.unlink(missing_ok=True)
    (work / 'ran.marker').unlink(missing_ok=True)
    binary = work / 'gremlins-bin' / 'gremlins'
    if prebuilt:
        binary.parent.mkdir(parents=True, exist_ok=True)
        binary.write_text('')
        binary.chmod(0o755)
    else:
        shutil.rmtree(work / 'gremlins-bin', ignore_errors=True)
    for stale in work.glob('gremlins-*.cid'):
        stale.unlink()
    proc = subprocess.run(
        ['bash', str(CONTAINER), '.', '0', 'run'],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
        env={**env, **extra},
    )
    return proc, (log.read_text().splitlines() if log.exists() else [])


def test_container_keeps_the_last_reap_of_every_launch(tmp: Path) -> None:
    """Every launch owns a cidfile, and an unestablished end outranks what else happened.

    The build's LAST failed reap was discarded, so the next module could start beside
    the builder the host could not stop; reclaim launched with no cidfile at all and
    threw its client's status away; and the deadline arm reported 124 even where the
    reap had failed, which the run loop reads as the job's clock rather than as the
    stop that 123 is. Nothing here publishes a number: it is container lifecycle, so
    it is fixed at the site and not at the measurement gate.
    """
    work, env, log = cid_host(tmp, 'cid')
    proc, rows = cid_run(
        work,
        env,
        log,
        {'BUILD_EXIT': '3', 'KILL_FAIL': 'b0b0b0b0b0b0', 'PS_OUT': 'b0b0b0b0b0b0'},
        prebuilt=False,
    )
    check(
        'cid ownership: a build whose LAST reap fails after its retries stops the dispatch with '
        '123, instead of handing on the ordinary exit its attempts returned',
        ok=proc.returncode == 123
        and 'container b0b0b0b0b0b0 did not stop on docker kill' in proc.stdout
        and 'the gremlins build container of slot 0 is not established as stopped' in proc.stdout
        and (work / 'gremlins-build-run-0.cid').read_text() == 'b0b0b0b0b0b0\n',
        detail=f'rc={proc.returncode} {proc.stdout[-400:]}',
    )
    proc, rows = cid_run(work, env, log, {'BUILD_EXIT': '3'}, prebuilt=False)
    check(
        'cid ownership: the control - a build whose reap succeeds keeps its own exit 3, so 123 '
        'is the unestablished end and nothing else',
        ok=proc.returncode == 3
        and '(exhausted, last exit 3)' in proc.stdout
        and not (work / 'gremlins-build-run-0.cid').exists(),
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    proc, rows = cid_run(work, env, log, {'PS_OUT': 'deadbeefcafe', 'KILL_FAIL': 'deadbeefcafe'})
    check(
        'cid ownership: a measured run whose client exited 0 but whose container the daemon still '
        'lists, and whose kill fails, is 123 and keeps the handle',
        ok=proc.returncode == 123
        and 'exited 0 and its container is not established as stopped' in proc.stdout
        and (work / 'gremlins-run-0.cid').read_text() == 'deadbeefcafe\n',
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    (work / 'gremlins-run-0.cid').unlink(missing_ok=True)
    proc, rows = cid_run(work, env, log, {'RM_FAIL': '/work/0', 'RECLAIM_EXIT': '7'})
    reclaims = [r for r in rows if r.startswith('run ') and ' rm -rf ' in r]
    check(
        "cid ownership: reclaim's own container carries a cidfile of its own, and the status its "
        'client returned reaches the record rather than being thrown away',
        ok=proc.returncode == 123
        and reclaims
        and '--cidfile' in reclaims[0]
        and 'gremlins-reclaim-run-0.cid' in reclaims[0]
        and '--user 0:0' in reclaims[0]
        and 'is still on the host at' in proc.stdout
        and 'reclaim 7), so no later module is dispatched' in proc.stdout,
        detail=f'rc={proc.returncode} {reclaims} {proc.stdout[-400:]}',
    )
    proc, rows = cid_run(
        work,
        env,
        log,
        {'RM_FAIL': '/work/0', 'KILL_FAIL': 'cafecafecafe', 'PS_OUT': 'cafecafecafe'},
    )
    check(
        'cid ownership: a reclaiming container the host cannot establish as stopped is 123 for its '
        'own reason, so no module is dispatched beside that one either',
        ok=proc.returncode == 123
        and 'container cafecafecafe did not stop on docker kill' in proc.stdout
        and 'a container reclaiming the trees of module . (slot 0) is not established as stopped'
        in proc.stdout
        and (work / 'gremlins-reclaim-run-0.cid').read_text() == 'cafecafecafe\n',
        detail=f'rc={proc.returncode} {proc.stdout[-400:]}',
    )


def test_runner_leaves_the_worker_layout_to_the_release(tmp: Path) -> None:
    """The release builds its own worker layout, and the readers take its document as it comes.

    v0.8.0 hands a worker an empty directory, writes the mutant's files into it and
    lays them over the module with `go test -overlay`
    (internal/engine/executor.go:264-293, getTestArgs :436-465), so exit 1 is a kill
    only where a test binary ran and failed (getTestFailedStatus :520-538). H2, a
    worker's own copy of the module failing and being read as a mutant killed, is
    fixed there by that rewrite; the reproducer under
    upstream/h2-worker-copy-false-killed records what was fixed. The overlay brought
    report fields with it, and the readers reconstruct the document rather than
    validating its key set, so none of them needs to know them.
    """
    runner = RUNNER.read_text()
    check(
        'worker layout: the runner builds no worker directory and judges nothing inside one',
        ok='GOTMPDIR' not in runner and 'mktemp' not in runner and 'hard-dereference' not in runner,
        detail=str(
            [line for line in runner.splitlines() if 'GOTMPDIR' in line or 'mktemp' in line]
        ),
    )
    doc = result(
        'example.com/m',
        [('a.go', [('KILLED', 'ARITHMETIC_BASE'), ('LIVED', 'CONDITIONALS_BOUNDARY')])],
    )
    doc['baseline_verified'] = False
    for n, mutation in enumerate(doc['files'][0]['mutations']):
        mutation['id'] = f'mutant-{n}'
        mutation['end_line'] = mutation['line']
        mutation['end_column'] = mutation['column'] + 3
    proc, merged = merge_passes(tmp, manifest(tmp, '.', [doc]))
    counters = (merged['mutants_killed'], merged['mutants_lived']) if merged else ()
    check(
        'worker layout: a document carrying the fields the overlay added merges as it stands, '
        'baseline_verified among them, which is why no reader asserts one of them',
        ok=proc.returncode == 0 and counters == (1, 1),
        detail=f'rc={proc.returncode} {counters} {proc.stderr[-300:]}',
    )


def test_container_enforces_its_slot_limits_and_stops_on_failed_reclamation(tmp: Path) -> None:
    """Storage is admitted per stage, counted in inodes as well as bytes, and never annotated away.

    The reserve was read once, before the work tree, the pinned seed, the scratch and
    the stderr capture were written, so a module could exhaust the filesystem AFTER
    admission and the host's own record and upload were what failed for it - losing
    every finished module's result with them. A filesystem reporting zero free inodes
    also took the success arm, which is the worst case passing. And a reclamation
    that failed only annotated, leaving the next slot to dispatch onto a tree the
    host can neither read nor empty.
    """
    work, env, log = cid_host(tmp, 'slot')
    proc, _ = cid_run(work, env, log, {'IT': '900000', 'IF': '0'})
    check(
        'slot limits: zero free inodes where inodes ARE counted refuses the module, instead of '
        'taking the arm a filesystem with no inode accounting takes',
        ok=proc.returncode == 1
        and 'module . is refused after admission: 0 inodes free where the host reserves 2048'
        in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    proc, _ = cid_run(work, env, log, {'IT': '0', 'IF': '0'})
    check(
        'slot limits: the control - a filesystem with no inode accounting at all (a zero TOTAL, '
        'as btrfs and overlayfs report) is measured on bytes and runs',
        ok=proc.returncode == 0 and 'inodes free where the host reserves' not in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    proc, _ = cid_run(work, env, log, {'LATE_MF': '11'})
    check(
        'slot limits: a capture that eats into the reserve the host keeps for its own record and '
        'upload refuses the module at the stage it happened, rather than failing that upload',
        ok=proc.returncode == 1
        and 'module . is refused after the measured run: 11 MiB free where the host reserves 512'
        in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )
    proc, _ = cid_run(work, env, log, {'RM_FAIL': '/work/0'})
    check(
        'slot limits: a tree neither the runner uid nor the image could remove stops the dispatch '
        'with 123, instead of annotating it and letting the next slot run onto it',
        ok=proc.returncode == 123
        and 'the tree of module . is still on the host at' in proc.stdout
        and 'so no later module is dispatched' in proc.stdout,
        detail=f'rc={proc.returncode} {proc.stdout[-300:]}',
    )


def test_prepare_bounds_its_whole_process_group_and_reads_the_tree_once(tmp: Path) -> None:
    """The preparation is one bounded process group, and it walks the pinned tree once.

    Only the git calls were bounded, so the per-component `ls-tree` of every module's
    go.mod, the `git show` of each one and the blob maps could all run past the
    deadline - and a listing walked again per module and per go.mod made that worse
    the larger the repository. The steps before it are the ones the deadline stamp set
    its reserve aside for, so each of those carries a bound of its own.
    """
    repo = tmp / 'repo'
    commit_fixture(
        repo,
        {
            'go.mod': 'module example.com/r\n\ngo 1.26\n',
            'r.go': 'package r\n',
            'a/go.mod': 'module example.com/r/a\n\ngo 1.26\n',
            'a/deep/x.go': 'package deep\n',
            'b/go.mod': 'module example.com/r/b\n\ngo 1.26\n',
            'b/y.go': 'package b\n',
        },
    )
    publish_fixture(tmp, 'walked', repo)
    gitlog = tmp / 'git.log'
    tlog = tmp / 'timeout.log'
    path = stub_tools(
        tmp / 'walk-bin',
        {
            'git': f'printf "%s\\n" "$*" >>"{gitlog}"\nexec /usr/bin/git "$@"',
            'timeout': f'printf "%s\\n" "$*" >>"{tlog}"\nexec /usr/bin/timeout "$@"',
        },
    ).replace(':/usr/bin:/bin', f':{os.environ["PATH"]}')
    proc, outputs = prepare(
        tmp,
        'walked',
        extra_env={'PATH': path, 'PREPARE_DEADLINE': str(int(time.time()) + 300)},
    )
    gits = gitlog.read_text().splitlines() if gitlog.exists() else []
    listings = [r for r in gits if ' ls-tree ' in r]
    whole = [r for r in listings if ' -- ' not in r]
    # The form the per-component walk used: one non-recursive listing per prefix.
    per_component = [r for r in listings if ' ls-tree -z ' in r]
    group = [
        r for r in (tlog.read_text().splitlines() if tlog.exists() else []) if 'prepare.sh' in r
    ]
    check(
        'prepare bound: the whole preparation re-execs inside one bounded process group, so every '
        'read of the measured tree is under the deadline and not only the git calls',
        ok=proc.returncode == 0
        and outputs.get('modules') == '. a b'
        and len(group) == 1
        and re.match(r'-k 60 \d+ bash \S*gremlins-prepare\.sh cplieger/walked$', group[0]),
        detail=f'rc={proc.returncode} {outputs.get("modules")!r} {group}',
    )
    check(
        'prepare bound: the pinned tree is listed ONCE and indexed, so no module and no go.mod '
        'costs a walk or a per-component listing of its own',
        ok=len(whole) == 1
        and re.search(r'ls-tree -r -z [0-9a-f]{40}$', whole[0]) is not None
        and per_component == []
        # One blob map per module is a pricing of that module, not a re-scan.
        and len(listings) == 1 + len((outputs.get('modules') or '').split()),
        detail=f'{listings}',
    )
    shutil.rmtree(tmp / 'source', ignore_errors=True)
    slow = stub_tools(
        tmp / 'slow-bin',
        {
            'git': (
                'case " $* " in *" show "*) sleep 30 ;; esac\n'
                f'printf "%s\\n" "$*" >>"{gitlog}"\nexec /usr/bin/git "$@"'
            ),
        },
    ).replace(':/usr/bin:/bin', f':{os.environ["PATH"]}')
    started = time.monotonic()
    spent, outputs = prepare(
        tmp, 'walked', extra_env={'PATH': slow, 'PREPARE_DEADLINE': str(int(time.time()) + 66)}
    )
    took = time.monotonic() - started
    check(
        'prepare bound: a per-component read that would outlive the deadline is cut at it and '
        'reported as the deadline, where no bound of its own ever covered it',
        ok=spent.returncode == 124
        and took < 25
        and 'the deadline passed preparing the modules of walked' in spent.stdout,
        detail=f'rc={spent.returncode} {took:.1f}s {spent.stdout[-300:]}',
    )
    text = REPO_WORKFLOW.read_text()
    stamped = re.search(r'_TIMEOUT_MINUTES - (\d+)\) \* 60', text)
    reserve = int(stamped[1]) if stamped else 0
    bounds = []
    for job in re.findall(r'\n  (?:plan|run):\n(?:.*\n)*?(?=\n  \w+:\n)', text):
        before = job.split('- name: Clone the target repo')[0]
        steps = re.findall(r'- name: (.+)\n((?:        .*\n)*)', before)
        bounds.append(
            [
                (name, re.search(r'timeout-minutes: (\d+)', body))
                for name, body in steps
                if 'Stamp the ' not in name
            ]
        )
    check(
        'prepare bound: every step before the preparation carries a bound of its own, and they fit '
        'inside the 20-minute reserve the deadline stamp held back for them',
        ok=len(bounds) == 2
        and all(bounds)
        and all(m for job in bounds for _, m in job)
        and all(sum(int(m[1]) for _, m in job) <= reserve for job in bounds),
        detail=f'reserve={reserve} {[[(n, m and m[1]) for n, m in job] for job in bounds]}',
    )


def test_runner_tells_timer_expiry_from_an_unrecorded_phase(tmp: Path) -> None:
    """A lost record is the host failing, which is not the deadline and not a success.

    An ABSENT phase record was the only evidence the timer had fired, so a recorder
    that could not write its file - a full filesystem, a recorder that is not there -
    turned a phase that SUCCEEDED into a 124 the run loop reads as the job's clock
    running out, with no timer armed at all. The recorder now writes an expiry record
    of its own from its TERM handler, and a phase neither record accounts for is the
    `infrastructure` status measurement.py's R6 refuses as a non-success.
    """
    src = deadline_src()
    check('timer vs infrastructure: the deadline block extracted', ok=bool(src))
    if not src:
        return
    infra = re.search(r'^INFRA_RC=(\d+)$', src, re.MULTILINE)
    check('timer vs infrastructure: the runner names its own infrastructure status', ok=bool(infra))
    if not infra:
        return
    # A record the recorder cannot create, which is what a full filesystem gives it:
    # every agent and runner here runs as root, where a mode-0555 directory is not one.
    closed = tmp / 'no-such-directory'

    def drive(prelude: str, phase: str, deadline: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [
                'bash',
                '--norc',
                '--noprofile',
                '-c',
                (
                    f'set -uo pipefail\n{GHA_LOG}{src}\n'
                    f'{shell_function("limit_to_deadline")}\n{prelude}\n'
                    'limit_to_deadline || exit 125\nrc=0\n'
                    f'"${{limit[@]}}" {phase} || rc=$?\n'
                    'prc=0\ndeadline_rc "${rc}" || prc=$?\n'
                    'printf "class=%s raw=%s\\n" "${prc}" "${rc}"'
                ),
            ],
            capture_output=True,
            text=True,
            check=False,
            env={'PATH': os.environ['PATH'], 'RUN_DEADLINE': deadline},
        )

    now = int(time.time())
    lost = drive(f'PHASE_REC={closed}/phase.rec', 'true', str(now + 600))
    check(
        'timer vs infrastructure: a phase that SUCCEEDED where its recorder could not write its '
        f'record is {infra[1]}, not the 124 the run loop reads as the job deadline',
        ok=f'class={infra[1]} raw=0' in lost.stdout,
        detail=f'{lost.stdout!r} {lost.stderr[-200:]!r}',
    )
    gone = drive(f'PHASE_RECORDER={tmp}/no-such-recorder', 'true', str(now + 600))
    check(
        'timer vs infrastructure: a phase whose recorder is not there at all is '
        f'{infra[1]} as well, since nothing recorded how it ended',
        ok=f'class={infra[1]} ' in gone.stdout,
        detail=f'{gone.stdout!r} {gone.stderr[-200:]!r}',
    )
    expired = drive('KILL_GRACE=1', 'sleep 30', str(now + 5))
    check(
        'timer vs infrastructure: the control - a phase the timer really kills leaves the expiry '
        'record its TERM handler writes, and that one IS the deadline',
        ok='class=124 ' in expired.stdout,
        detail=f'{expired.stdout!r} {expired.stderr[-200:]!r}',
    )
    host = re.search(r'^INFRA_RC=(\d+)$', CONTAINER.read_text(), re.MULTILINE)
    loop = re.search(
        r'\[ "\$\{mrc\}" -ne (\d+) \] \|\| states\[i\]=(\w+)', REPO_WORKFLOW.read_text()
    )
    check(
        'timer vs infrastructure: the host hands that status on under the same number, and the run '
        "loop writes it into the state record as the module's host-observed status",
        ok=bool(host)
        and host[1] == infra[1]
        and bool(loop)
        and loop[1] == infra[1]
        and loop[2] == 'infrastructure',
        detail=f'runner={infra[1]} host={host and host[1]} loop={loop and loop.groups()}',
    )
    measurement = load_script('measurement', HERE / 'measurement.py')
    observed: dict[str, str] = {}
    measurement.fold_states(
        {
            'modules': [
                {'module': '.', 'state': 'infrastructure'},
                {'module': 'a', 'state': 'completed'},
            ]
        },
        observed,
    )
    reasons: list[str] = []
    refused = measurement.observed_ok('.', observed.get('.'), reasons)
    kept = measurement.observed_ok('a', observed.get('a'), reasons)
    check(
        "timer vs infrastructure: the record's R6 refuses a module carrying that status, naming it, "
        'so an unrecorded phase reaches no publisher as a measurement',
        ok=observed == {'.': 'infrastructure', 'a': 'success'}
        and refused is False
        and kept is True
        and reasons
        == [
            (
                'module `.` carries the host-observed status infrastructure, so no result of it '
                'is a measurement.'
            )
        ],
        detail=f'{observed} {refused} {kept} {reasons}',
    )


def main() -> int:
    if not all(p.exists() for p in (MERGE, AGGREGATE, RUNNER, SCOPE)):
        print(f'missing script: {MERGE} / {AGGREGATE} / {RUNNER} / {SCOPE}')
        return 1
    tests = [
        test_prepare_reads_module_inputs_only_out_of_git,
        test_prepare_clones_the_repository_of_the_running_ci_s_owner,
        test_aggregate_links_the_weekly_workflow_of_the_ci_it_runs_in,
        test_prepare_carries_an_option_shaped_refusal_into_its_record,
        test_prepare_names_the_selected_module_it_refused,
        test_prepare_materialises_no_working_tree_of_the_measured_repo,
        test_prepare_stops_at_the_deadline_it_was_stamped,
        test_shard_blobmap_prices_no_symlink_and_refuses_a_failed_listing,
        test_container_reaps_an_abnormally_dead_client_and_refuses_to_release_its_slot,
        test_container_refuses_a_module_whose_config_destination_is_a_directory,
        test_container_refuses_a_module_when_the_host_reserve_is_spent,
        test_container_reclaims_a_root_owned_slot_before_the_next_module,
        test_workflow_continues_past_an_ordinary_module_refusal_and_still_fails,
        test_workflow_stops_dispatching_when_a_container_cannot_be_confirmed_dead,
        test_workflow_sizes_no_later_module_after_one_cannot_be_confirmed_dead,
        test_runner_classifies_a_phase_from_the_timer_that_fired,
        test_runner_probe_keeps_a_demonstrated_pair_failure_over_an_inconclusive_half,
        test_runner_probe_gives_every_phase_a_pristine_copy,
        test_runner_probe_runs_both_pair_halves_in_one_copy,
        test_runner_refuses_a_missing_coverage_profile,
        test_runner_refuses_a_malformed_coverage_profile,
        test_runner_copies_every_phase_from_the_immutable_seed,
        test_runner_measures_a_genuinely_uncovered_module,
        test_merge_takes_only_the_passes_the_supervisor_ledger_records,
        test_merge_refuses_two_terminal_outcomes_for_one_pass,
        test_merge_refuses_a_times_header_with_no_start_row_per_pass,
        test_container_keeps_the_supervisor_ledger_outside_every_mount,
        test_aggregate_publishes_no_score_while_a_module_is_refused,
        test_aggregate_publishes_no_score_when_an_expected_module_never_reported,
        test_every_publisher_refuses_an_unmeasured_week,
        test_merge_reconciles_every_pass_against_the_registered_inventory,
        test_costs_price_only_the_completions_the_host_observed,
        test_workflow_passes_the_expected_module_set_to_both_publishers,
        test_shard_marks_a_slot_its_container_failed_unsized,
        test_shard_refuses_a_dry_report_with_no_mutant_in_either_mode,
        test_shard_requires_a_mutant_inventory_not_a_file_list,
        test_aggregate_distinguishes_two_policy_mixtures_with_equal_marginals,
        test_aggregate_claims_a_killed_verdict_only_when_it_saw_one,
        test_runner_decides_a_module_from_its_in_place_controls,
        test_smoke_asserts_the_cross_package_verdict_of_the_pinned_binary,
        test_smoke_tells_an_unadmitted_mutant_from_a_moved_verdict,
        test_container_mounts_its_private_tree_and_a_read_only_config,
        test_scope_writes_no_path_inside_a_tree_a_container_receives,
        test_sizing_invokes_git_only_against_the_authoritative_clone,
        test_an_unsearchable_slot_is_reported_not_read_as_absence,
        test_an_invalid_plan_scalar_reports_its_key_and_length,
        test_boundary_intervening_directory_symlink,
        test_boundary_fifo_go_mod,
        test_boundary_alternates,
        test_boundary_archive_copies_the_pinned_commit_whole,
        test_prepare_refuses_a_module_whose_go_mod_is_no_blob_and_measures_the_rest,
        test_a_git_diagnostic_is_escaped_and_its_status_kept,
        test_container_streams_are_escaped_at_the_host_boundary,
        test_a_replayed_stream_keeps_its_unterminated_last_line,
        test_single_module_is_identity,
        test_upstream_fixture_roundtrips,
        test_nested_module_is_measured_not_counted_uncovered,
        test_nested_verdict_in_root_run_is_fatal,
        test_inconsistent_input_is_fatal,
        test_missing_module_output_is_unmeasured_not_zero,
        test_module_nested_in_nested,
        test_prepare_scopes_root_run_off_nested_module,
        test_prepare_refuses_a_module_entry_key_refuses_and_measures_the_rest,
        test_scope_excludes_every_deeper_module,
        test_scope_excludes_an_unmeasured_module,
        test_scope_takes_a_dash_dir_as_a_module,
        test_prepare_pins_a_shard_to_its_plan,
        test_prepare_clones_anonymously,
        test_scope_refuses_what_it_cannot_scope,
        test_central_config_keys_are_read,
        test_aggregate_consumes_merged_output,
        test_aggregate_flags_disagreeing_verdicts,
        test_aggregate_tells_a_mode_difference_from_a_flaky_verdict,
        test_aggregate_flags_sudden_perfect_week,
        test_aggregate_never_names_an_older_week_as_last_week,
        test_aggregate_reads_last_week_from_the_newest_row,
        test_aggregate_quiet_on_a_stable_week,
        test_aggregate_rerun_replaces_its_own_row,
        test_aggregate_reads_a_flat_single_artifact,
        test_aggregate_skips_an_attempt_it_cannot_attribute,
        test_aggregate_ignores_another_repos_attempt,
        test_aggregate_publishes_no_figure_the_record_did_not_reconcile,
        test_timeout_coefficient_scales_with_workers,
        test_integration_decision,
        test_runner_mode_selection,
        test_retired_patch_machinery_is_gone,
        test_merge_records_the_mode,
        test_aggregate_marks_a_mode_switch,
        test_aggregate_starts_a_baseline_when_the_mutators_change,
        test_enabled_mutators_follows_gremlins,
        test_shard_projects_deadset_go_past_one_job,
        test_shard_plans_a_recorded_run_from_its_costs,
        test_shard_replays_a_recorded_run_per_mutant,
        test_runner_stamps_each_output_line,
        test_runner_logs_both_of_gremlins_streams,
        test_runner_stops_at_the_run_deadline_with_its_costs_on_record,
        test_shard_history_carries_each_unmeasured_file_from_the_last_run,
        test_shard_costs_read_the_stamped_record,
        test_shard_costs_charge_each_pass_from_its_own_start,
        test_runner_partitions_a_filename_that_holds_a_space,
        test_shard_costs_price_a_mutant_of_a_spaced_filename,
        test_scope_resolves_the_build_selection_with_a_yaml_parser,
        test_runner_records_each_pass_by_the_report_it_left,
        test_merge_refuses_a_report_with_no_mutation,
        test_merge_holds_the_pass_list_to_ordinals_and_the_launch_count,
        test_shard_prices_only_a_measure_under_the_same_timeout_policy,
        test_merge_shards_reads_an_older_shard_document,
        test_merge_names_a_policy_mixture_by_its_mapping,
        test_shard_records_a_build_only_cost_record,
        test_smoke_asserts_a_killed_mutation_in_its_fixture,
        test_smoke_pins_the_releases_per_mutant_line_against_the_shard_pattern,
        test_runner_classifies_an_expiry_by_the_clock,
        test_container_bounds_its_whole_invocation_and_kills_what_it_launched,
        test_runner_escapes_and_stops_on_a_sizing_io_failure,
        test_shard_costs_read_a_legacy_record,
        test_shard_bin_pack_longest_first,
        test_shard_small_module_stays_one_unchanged_job,
        test_shard_never_splits_an_integration_module,
        test_shard_runs_a_module_with_no_dry_report_alone,
        test_shard_falls_back_for_a_module_it_cannot_size,
        test_shard_matrix_falls_back_to_one_job,
        test_shard_matrix_stays_within_the_cap_whatever_the_prices,
        test_shard_lists_each_shards_modules,
        test_shard_scope_partitions_the_module,
        test_merge_skips_a_module_the_shard_did_not_run,
        test_merge_shards_reads_as_one_job,
        test_aggregate_merges_shards_per_attempt,
        test_runner_takes_the_mode_the_plan_set,
        test_workflow_every_attempt_runs_the_mode_the_plan_chose,
        test_runner_names_a_plan_mode_that_overruns_its_cap,
        test_runner_probe_pair_killed_at_its_own_bound_is_a_soft_timeout,
        test_runner_shard_takes_the_plans_workers,
        test_runner_probes_a_module_that_only_builds_in_place,
        test_runner_plan_probe_ends_by_the_deadline,
        test_container_passes_the_plans_workers,
        test_container_builds_the_pinned_gremlins_once_and_mounts_it,
        test_container_retries_a_bounded_build_and_annotates_its_failure,
        test_container_counts_its_build_once_into_the_job_cost,
        test_runner_times_each_package_mutant,
        test_runner_times_every_package_by_its_own_coverage,
        test_runner_stops_covering_at_the_run_deadline,
        test_runner_hands_each_pass_its_own_profile_and_elapsed,
        test_merge_folds_a_modules_passes,
        test_runner_marks_a_finished_plan,
        test_workflow_plans_then_shards_the_run,
        test_workflow_carries_costs_between_runs,
        test_shard_matrix_fuzz_plans_each_bad_input,
        test_history_measures_the_runner_slowdown_on_identical_work,
        test_prepare_seeds_the_root_only_when_it_has_a_go_mod,
        test_merge_takes_a_repo_of_nested_modules_with_no_root,
        test_merge_takes_an_errored_mutant_as_no_verdict,
        test_shard_history_measures_prior_priced_work_per_shard,
        test_shard_prices_only_history_at_the_current_blob,
        test_shard_gives_each_unsized_module_a_shard_of_its_own,
        test_shard_keeps_every_shard_under_the_safe_limit_beside_a_slow_setup,
        test_shard_prices_a_probe_under_its_tick_as_unknown,
        test_shard_leaves_a_module_with_no_dry_report_unsized,
        test_shard_history_ignores_a_refused_previous_history_whole,
        test_shard_history_keeps_a_fuller_measure_over_a_short_sample,
        test_workflow_runs_a_repo_it_cannot_read_in_its_own_call,
        test_workflow_shard_step_plans_the_call,
        test_workflow_artifact_names_are_distinct_per_job,
        test_runner_covers_a_package_whose_tests_live_elsewhere,
        test_runner_covers_the_tagged_build_it_mutates,
        test_runner_quotes_a_failing_suites_output,
        test_runner_quotes_the_probes_download_output,
        test_runner_quotes_the_tree_copys_diagnostics,
        test_runner_probe_stops_at_the_run_deadline,
        test_workflow_stamps_each_deadline_at_job_entry,
        test_workflow_records_each_assigned_modules_state,
        test_workflow_keeps_the_host_in_charge_of_its_own_paths,
        test_merge_takes_only_the_reports_the_run_recorded,
        test_aggregate_starts_a_baseline_when_the_timeout_policy_changes,
        test_aggregate_counts_the_mutants_it_could_not_judge,
        test_self_ci_smokes_the_mounted_binary,
        test_shard_pins_a_one_shard_attempt_to_the_planned_commit,
        test_shard_pins_a_fallback_row_to_the_prepared_commit,
        test_shard_history_refuses_an_attempt_that_measured_another_commit,
        test_shard_partial_policy_switch_keeps_no_old_sample,
        test_shard_failed_pulls_keep_the_build_estimate,
        test_aggregate_policy_mixture_round_trips_the_tracker,
        test_module_names_keep_their_identity_across_the_boundary,
        test_container_keeps_the_last_reap_of_every_launch,
        test_runner_leaves_the_worker_layout_to_the_release,
        test_container_enforces_its_slot_limits_and_stops_on_failed_reclamation,
        test_prepare_bounds_its_whole_process_group_and_reads_the_tree_once,
        test_prepare_measures_the_callers_own_checkout,
        test_runner_tells_timer_expiry_from_an_unrecorded_phase,
    ]
    if wanted := set(sys.argv[1:]):
        tests = [t for t in tests if t.__name__ in wanted]
    for t in tests:
        print(f'{t.__name__}:')
        with tempfile.TemporaryDirectory() as td:
            t(Path(td))
    print()
    if FAILURES:
        print(f'FAILED ({len(FAILURES)}): ' + ', '.join(FAILURES))
        return 1
    print('all gremlins script checks passed')
    return 0


if __name__ == '__main__':
    sys.exit(main())
