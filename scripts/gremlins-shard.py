#!/usr/bin/env python3
"""Size each repo's weekly gremlins work and split it across jobs when one job cannot hold it.

The plan job sizes each module (`plan`): per file of a per-package module its
RUNNABLE mutants, keyed by position and type, and a prior cost per mutant, the
package's measured cost of one surviving mutant (gremlins-run.sh
time_package_mutants); an integration module, a suite per mutant, with each
module's git blob per Go file (`blobs`). The shard job prices each mutant from
the repo's last measured runs (`history`, built from each shard's `costs`) where
they measured it at its file's current blob, its prior times PRIOR_ERROR where
not (scripts/mutation_cost.py price),
and packs files into shards that each end inside the band mutation_cost.TOP_SECS
derives from runner speed, longest first, with more shards where the bound on every
job needs them (`matrix`, mutation_cost.fit). A file is the smallest unit gremlins can scope, and a mutant's
verdict does not depend on its shard: each mutant runs its own package's tests
under that package's timeout.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import measurement
import mutation_cost
import workflow_commands
from mutation_cost import Bin, Item

_spec = importlib.util.spec_from_file_location(
    'gremlins_merge', Path(__file__).with_name('gremlins-merge.py')
)
gremlins_merge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gremlins_merge)

if TYPE_CHECKING:
    from string.templatelib import Template

MODES = ('integration', 'per-package')
SHA = re.compile(r'[0-9a-f]{40}')
# The two statuses gremlins' dry run gives a mutant it listed: one its coverage
# profile admits a test for, and one no test of its pass reaches. A module of only
# the second is uncovered, which is a repository state and not a lost measurement.
RUNNABLE = 'RUNNABLE'
DRY_STATUSES = (RUNNABLE, 'NOT COVERED')
# gremlins-run.sh's own floor under a mutant's timeout, in seconds, which is half
# the policy word it composes (MUTANT_TIMEOUT_MIN there); the other half is its
# coefficient, 3 per worker.
MUTANT_TIMEOUT_MIN_SECS = 60
COEFFICIENT_PER_WORKER = 3
# Every phase marker scripts/gremlins-run.sh writes beside its OUT, and nothing
# else. The run job puts the value in a tab-separated row that `jq` splits and
# reads an exit code out of, inside the container-writable results directory, so
# a value outside this set is a field of the measured suite's choosing.
PHASES = frozenset(
    {
        'probe download',
        'probe suite',
        'probe pair',
        'probe dry-run',
        'coverage',
        'inventory',
        'mutating',
    }
)
# The gate on a file name the sizing, a shard's exclude-files config and the
# tracker all carry onward: anything outside [A-Za-z0-9._/-], a space included,
# makes size_module raise UnsizedError, so its module runs unsized and unsharded.
SAFE_PATH = re.compile(r'[A-Za-z0-9._/-]+')
# The run job's steps outside gremlins-run.sh (checkout, Python, clone, image
# pull, merge, upload) took 90 s to 2 min per shard in run 42584241747.
JOB_OVERHEAD_SECS = 120
# The tail v0.8.0 ends every per-mutant line with: the mutant's own id in
# brackets, ' [path:decl:TYPE#n]' (internal/report/report.go:412-416, over the id
# internal/engine/engine.go:326 gives every mutant), so a real line reads
#       KILLED ARITHMETIC_BASE at add.go:4:11 [add.go:Add:ARITHMETIC_BASE#1]
# Optional, because v0.7.0 printed the same line without one and a record a
# v0.7.0 run wrote is still priced. An id ends '#n]', so a pattern anchored on
# ':\d+:\d+$' reads it as no position and matches no v0.8.0 line at all.
MUTANT_ID = r'(?: \[[^]]*\])?'
# gremlins prints one of these per mutant it ran, as it finishes; NOT COVERED
# lines cost nothing. The position is read from the right, because a Go filename
# may hold spaces and its own coverage parser preserves them. v0.8.0's ERRORED
# is out: that mutant reached no verdict, so its seconds price nothing.
COMPLETION = re.compile(
    r'^\s*(?:KILLED|LIVED|TIMED OUT|NOT VIABLE)\s+(?P<type>\S+)'
    rf' at (?P<file>.+):(?P<line>\d+):(?P<col>\d+){MUTANT_ID}\s*$'
)
# Every line gremlins prints per mutant, whatever became of it, ERRORED included,
# in the shape internal/report/report.go:412-416 gives it: the status padded to 12
# columns (report.go:499-501), the mutant type, its position and its id. gremlins
# prints nothing between the coverage profile it reuses and the first of them, so
# the first one is where a pass stopped analysing and started dispatching, and an
# ERRORED line left out would charge that mutant's wall time to setup.
REPORTED = re.compile(
    r'^\s*(?:KILLED|LIVED|TIMED OUT|NOT VIABLE|NOT COVERED|SKIPPED|RUNNABLE|ERRORED)'
    rf'\s+\S+ at .+:\d+:\d+{MUTANT_ID}\s*$'
)
# A record from before the runner opened each pass with its own '#start' row:
# its one pass began where gremlins reported the coverage it had gathered.
LEGACY_START = 'Gathering coverage... done'
# The rows the runner writes into the times file: a '#start'/'#end' pair per
# pass. The pool, the start and the budget are the supervisor ledger's.
HEADER_ROWS = ('#start', '#end')
# A mutant whose measure is kept: the merged result holds a verdict for it, which
# is the host's own record of a completion (gremlins-merge.EXECUTED_STATUSES).
COMPLETED = gremlins_merge.EXECUTED_STATUSES


def policy_of(mode: str, workers: int) -> str:
    """The timeout policy a module planned in MODE on WORKERS will run under.

    The word gremlins-run.sh composes and publishes in its manifest and its cost
    record: a mutant's measured seconds belong to the budget it ran under, so a
    measure taken under another policy prices nothing (assign).
    """
    base = 'suite' if mode == 'integration' else f'min{MUTANT_TIMEOUT_MIN_SECS}'
    return f'{base}-coef{COEFFICIENT_PER_WORKER * workers}'


def recorded_policy(rec: object) -> str:
    """The timeout policy a cost record was measured under; a record from before the
    row existed read as the policy those runs had (gremlins-merge.ABSENT_POLICY)."""
    value = rec.get('timeout_policy') if isinstance(rec, dict) else None
    if isinstance(value, str) and gremlins_merge.POLICY_RE.match(value):
        return value
    return gremlins_merge.ABSENT_POLICY


class UnsizedError(Exception):
    """A module whose measurements are missing or unusable, so it runs whole and unmeasured."""


def read_env(path: Path) -> dict[str, str]:
    """The `key=value` lines of the plan PATH gremlins-run.sh wrote in the measured container,
    {} when PATH is absent from a searchable directory.

    Raises UnsizedError when PATH is there but is not a bounded regular file, so a
    name the measured suite repointed at a host file sizes nothing and quotes nothing.
    """
    try:
        text = mutation_cost.read_regular(path).decode(errors='replace')
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise UnsizedError(mutation_cost.describe(exc)) from None
    out = {}
    for line in text.splitlines():
        if '=' in line:
            key, value = line.split('=', 1)
            out[key] = value
    return out


def number(env: dict[str, str], key: str, *, required: bool = True) -> float | None:
    raw = env.get(key, '')
    if raw == '' and not required:
        return None
    try:
        value = float(raw)
    except ValueError:
        raise UnsizedError(f'{key}, {len(raw)} characters, is not a number') from None
    if not math.isfinite(value) or value < 0:
        raise UnsizedError(f'{key}, {len(raw)} characters, is not a finite number at or above 0')
    return value


def mutant_times(text: str) -> dict[str, float]:
    """Seconds per import path from time_package_mutants' `<path>\t<ms>` lines."""
    out = {}
    for line in text.splitlines():
        path, _, ms = line.partition('\t')
        if path and ms.isdigit():
            out[path] = int(ms) / 1000
    return out


def file_counts(inv: dict[str, list[tuple[str, str]]]) -> dict[str, int]:
    """RUNNABLE mutants per module-relative file of an inventory, 0 for a file with none."""
    return {name: sum(1 for st, _ in muts if st == RUNNABLE) for name, muts in inv.items()}


def mutant_keys(inv: dict[str, list[tuple[str, str]]]) -> dict[str, list[str]]:
    """Each file's RUNNABLE mutants, as the '<line>:<column> <type>' keys a cost record holds."""
    return {
        name: [key for st, key in muts if st == RUNNABLE]
        for name, muts in inv.items()
        if any(st == RUNNABLE for st, _ in muts)
    }


def dry_report(dry: object) -> dict[str, list[tuple[str, str]]]:
    """DRY's mutant inventory, per file, as (status, '<line>:<column> <type>') pairs.

    Raises UnsizedError unless DRY is a gremlins dry report whose every file names
    well-formed mutants of its own. A nonempty file list is no inventory: an
    exit-zero report naming a file with an empty mutation list priced its module at
    zero work, and v0.8.0 writes no report at all for a module with no mutant, so an
    empty inventory is a lost measurement. A module whose every mutant is NOT
    COVERED keeps its inventory, which is a repository state and not a failure.
    """
    if (
        not isinstance(dry, dict)
        or not isinstance(dry.get('go_module'), str)
        or not dry['go_module']
    ):
        raise UnsizedError('dry-run.json names no go_module')
    files = dry.get('files')
    if not isinstance(files, list) or not files:
        raise UnsizedError('dry-run.json lists no file')
    out: dict[str, list[tuple[str, str]]] = {}
    for fe in files:
        name = fe.get('file_name') if isinstance(fe, dict) else None
        if not isinstance(name, str) or not name:
            raise UnsizedError(f'dry-run.json holds a file entry naming no file: {fe!r:.200}')
        muts = fe.get('mutations')
        if not isinstance(muts, list) or not muts:
            raise UnsizedError(f'dry-run.json names no mutant of {name!r:.200}')
        for m in muts:
            status = (m.get('status') if isinstance(m, dict) else None) or ''
            if status.upper() not in DRY_STATUSES:
                raise UnsizedError(
                    f'dry-run.json gives a mutant of {name!r:.200} status {status!r:.200}, '
                    f'neither of {DRY_STATUSES}'
                )
            line, col, kind = m.get('line'), m.get('column'), m.get('type')
            if not (
                mutation_cost.count(line)
                and mutation_cost.count(col)
                and isinstance(kind, str)
                and kind
            ):
                raise UnsizedError(
                    f'dry-run.json holds a mutant of {name!r:.200} with no identity of its own: '
                    f'{m!r:.200}'
                )
            key = f'{line}:{col} {kind}'
            if key in [k for _, k in out.get(name, [])]:
                raise UnsizedError(f'dry-run.json lists {key!r} of {name!r:.200} twice')
            out.setdefault(name, []).append((status.upper(), key))
    return out


def package_of(path: str) -> str:
    return path.rsplit('/', 1)[0] if '/' in path else '.'


# The status a module gets when the plan deadline passed before its sizing
# container started, so the host observed no exit of its own for it.
NO_SIZING_RUN = 'none'


def parse_sizing_exit(raw: str) -> tuple[str, str]:
    """A `--sizing-exit DIR=STATUS` value, as (module dir, status).

    STATUS is the exit the HOST saw gremlins-container.sh return for that module's
    sizing run, or `none` for a module no container ran for.
    """
    dir_, sep, status = raw.partition('=')
    if not sep or not (status == NO_SIZING_RUN or re.fullmatch(r'[0-9]{1,3}', status)):
        raise SystemExit(
            f'--sizing-exit expects DIR=STATUS, STATUS a decimal exit or {NO_SIZING_RUN}, '
            f'got {raw!r:.200}'
        )
    return dir_.rstrip('/') or '.', status


def host_sized(dir_: str, exits: dict[str, str]) -> None:
    """Raise UnsizedError unless the host saw DIR_'s sizing container exit 0.

    Read before plan.env, because the file is the child's and the status is the
    host's: a container can write `sized=1` and then die, and its own file cannot
    clear the run it belongs to.
    """
    status = exits.get(dir_)
    if status == '0':
        return
    if status is None:
        raise UnsizedError('the host recorded no exit status for its sizing run')
    if status == NO_SIZING_RUN:
        raise UnsizedError('no sizing run started for it')
    raise UnsizedError(f'its sizing run exited {status} on the host')


def size_module(plan_dir: Path) -> dict:
    """One module's sizing entry.

    Raises UnsizedError when gremlins-run.sh did not finish the module's plan or left
    files the planner cannot use.
    """
    env_path = plan_dir / 'plan.env'
    env = read_env(env_path)
    if env.get('sized') != '1':
        raise UnsizedError('its sizing did not finish')
    mode = env.get('mode', '')
    if mode not in MODES:
        raise UnsizedError(f'mode, {len(mode)} characters, is neither of {MODES}')
    workers = int(number(env, 'workers') or 0)
    if workers < 1:
        raise UnsizedError('workers must be at least 1')
    setup = number(env, 'setup_secs')
    if mode == 'integration':
        suite = number(env, 'suite_secs')
        mutants = number(env, 'mutants')
        per_mutant = mutation_cost.known(suite, mutation_cost.SECOND_TICK)
        entry = {
            'mode': mode,
            'workers': workers,
            'setup_secs': setup + suite,
            'mutants': int(mutants),
            'prior_secs': None if per_mutant is None else round(per_mutant * mutants, 1),
            'mutant_prior': per_mutant,
            'packages': {},
            'files': {},
        }
        dry_path = plan_dir / 'dry-run.json'
        # An absent report is unsized like a refused one: keys missing for a
        # reason nobody recorded would pair this module's measures by count alone.
        try:
            dry = mutation_cost.load_json(dry_path)
        except (OSError, ValueError) as exc:
            raise UnsizedError(mutation_cost.describe(exc)) from None
        keys = mutant_keys(dry_report(dry))
        # Keys that do not number the mutants priced would pair measures with the
        # wrong mutants; the inventory itself is what says the module has work, so
        # a priced zero beside a keyed zero is two readings of nothing, not a module
        # whose mutants all ran.
        runnable = sum(len(v) for v in keys.values())
        if runnable != entry['mutants']:
            raise UnsizedError(
                f'dry-run.json keys {runnable} mutants, not the {entry["mutants"]} priced'
            )
        entry['keys'] = dict(sorted(keys.items()))
        return entry

    # The run's own coverage phase comes after its setup and covers one package at a
    # time (gremlins-run.sh cover_passes), which measured 1.26x the one parallel
    # `go test ./...` suite_secs holds (deadset-go, 26 packages: 345.4 s against
    # 274.0 s). This estimate carries neither that 0.26 of a suite nor each pass's
    # own re-analysis (6.0 s a pass measured there), and the first run's own record
    # replaces it (module_costs).
    suite = number(env, 'suite_secs', required=False) or 0.0
    entry = {
        'mode': mode,
        'workers': workers,
        'setup_secs': setup + suite,
        'packages': {},
        'files': {},
    }
    dry_path = plan_dir / 'dry-run.json'
    # gremlins v0.8.0 writes no report for an empty mutant list, and an absent or
    # empty one is just as likely a lost report, so neither prices the module at
    # zero: it runs whole and unmeasured in its own shard.
    try:
        raw = mutation_cost.read_regular(dry_path)
    except (OSError, ValueError) as exc:
        raise UnsizedError(mutation_cost.describe(exc)) from None
    if not raw:
        raise UnsizedError('dry-run.json is empty')
    try:
        dry = json.loads(raw.decode())
        tsv = mutation_cost.read_regular(plan_dir / 'mutant-ms.tsv')
        times = mutant_times(tsv.decode(errors='replace'))
    except Exception as exc:
        raise UnsizedError(mutation_cost.describe(exc)) from None
    inv = dry_report(dry)
    module = dry['go_module']
    keys = mutant_keys(inv)
    counts = file_counts(inv)
    # A report with no runnable mutant beside an empty timing file is a module
    # nothing measured, not one with no work: the pinned release writes no report
    # at all for an empty mutant list, so this pair is a lost measurement.
    if not any(counts.values()) and not times:
        raise UnsizedError('dry-run.json runs no mutant and mutant-ms.tsv times none')
    for path, runnable in sorted(counts.items()):
        if not SAFE_PATH.fullmatch(path):
            raise UnsizedError(f'file {path!r:.200} has characters outside [A-Za-z0-9._/-]')
        pkg = package_of(path)
        if pkg not in entry['packages']:
            # A package with no row (its tests failed, or the plan reached its
            # deadline first) costs as much as the dearest one.
            secs = times.get(
                module if pkg == '.' else f'{module}/{pkg}', max(times.values(), default=None)
            )
            entry['packages'][pkg] = {'mutant_secs': secs}
        p = entry['packages'][pkg]
        if p['mutant_secs'] is None and runnable:
            raise UnsizedError(f'no package has a mutant time, so {pkg} cannot be sized')
        secs = mutation_cost.known(p['mutant_secs'] or 0.0, mutation_cost.MILLISECOND_TICK)
        entry['files'][path] = {
            'runnable': runnable,
            'prior_secs': None if runnable and secs is None else round(runnable * (secs or 0.0), 3),
            'mutant_prior': None if runnable and secs is None else secs or 0.0,
        }
        # Both the count and the keys are that file's own rows of the one
        # inventory dry_report parsed, so a file cannot price more mutants than it
        # names.
        entry['files'][path]['keys'] = keys.get(path, [])
    return entry


def blobs(source: Path, sha: str, dir_: str) -> dict[str, str]:
    """Each Go source file of module DIR_ at commit SHA of the clone SOURCE, module-relative,
    with its git blob: the version a file's measured cost belongs to.

    Only a regular file is priced: a .go symlink is a blob too, but its id is its LINK TEXT,
    which does not change when the source it names does, so it is named unpriced instead.

    A name that does not decode as UTF-8 is left unpriced and named too, rather than keyed
    through errors='replace', which can collapse two raw names that differ onto one key and
    price one file's history against another's bytes.

    Raises UnsizedError when git cannot list the tree, since an empty map and a map of a
    repository with no Go file are the same document.

    SOURCE is the host's own clone, never a tree a container receives: git follows a
    repository's own metadata (objects/info/alternates), so a tree a measured suite
    wrote could name objects from anywhere on the host."""
    proc = subprocess.run(
        ['git', '-C', str(source), 'ls-tree', '-r', '-z', sha, '--', dir_],
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        raise UnsizedError(f'git ls-tree of {dir_} at {sha} exited {proc.returncode}')
    prefix = b'' if dir_ == '.' else f'{dir_}/'.encode()
    out = {}
    unpriced = []
    for row in proc.stdout.split(b'\0'):
        meta, _, raw = row.partition(b'\t')
        fields = meta.split()
        if (
            len(fields) != 3
            or fields[1] != b'blob'
            or not raw.startswith(prefix)
            or not raw.endswith(b'.go')
            or raw.endswith(b'_test.go')
            or not mutation_cost.GIT_BLOB.fullmatch(fields[2].decode())
        ):
            continue
        try:
            name = raw.decode()
        except UnicodeDecodeError:
            unpriced.append(f'{raw!r} (not UTF-8)')
            continue
        if fields[0] not in (b'100644', b'100755'):
            unpriced.append(f'{name} (mode {fields[0].decode()})')
            continue
        out[name.removeprefix(prefix.decode())] = fields[2].decode()
    if unpriced:
        named = ' '.join(sorted(unpriced))
        workflow_commands.say(t'{dir_} at {sha}: unpriced: {named}', file=sys.stderr)
    return dict(sorted(out.items()))


def read_blobmap(path: Path, dir_: str, sha: str) -> dict[str, str]:
    """The blob map `blobmap` recorded at PATH for module DIR_ at SHA.

    Raises UnsizedError when PATH is unreadable or records another module or commit.
    """
    try:
        doc = mutation_cost.load_json(path)
    except (OSError, ValueError) as exc:
        raise UnsizedError(mutation_cost.describe(exc)) from None
    if not isinstance(doc, dict) or doc.get('dir') != dir_ or doc.get('sha') != sha:
        raise UnsizedError(f'{path} is no blob map of module {dir_} at {sha}')
    found = doc.get('blobs')
    if not isinstance(found, dict) or not all(
        isinstance(b, str) and mutation_cost.GIT_BLOB.fullmatch(b) for b in found.values()
    ):
        raise UnsizedError(f'{path} holds no blob map')
    return found


def sizing(
    repo: str,
    sha: str,
    modules: list[tuple[str, Path]],
    exits: dict[str, str],
    blob_dir: Path | None = None,
) -> tuple[dict, list[str]]:
    """The repo's sizing and the modules it could not size; with BLOB_DIR, where `blobmap`
    wrote <slot>.json for the module at index slot of MODULES, each sized module's blobs,
    limited to its files when it lists them. EXITS is the status the host observed for each
    module's sizing container, which decides before any file that container wrote."""
    entries, unsized = {}, []
    for slot, (dir_, plan_dir) in enumerate(modules):
        try:
            host_sized(dir_, exits)
            entries[dir_] = size_module(plan_dir)
            if blob_dir is not None:
                found = read_blobmap(blob_dir / f'{slot}.json', dir_, sha)
                files = entries[dir_]['files']
                entries[dir_]['blobs'] = {p: b for p, b in found.items() if not files or p in files}
        except Exception as exc:
            why = str(exc) if isinstance(exc, UnsizedError) else mutation_cost.describe(exc)
            mutation_cost.annotate(
                'error',
                t'{repo}: module {dir_} could not be sized ({why}, in {str(plan_dir)}), so it runs '
                t'whole and unmeasured in a shard of its own (gremlins-shard.py assign)',
            )
            entries[dir_] = {
                'mode': None,
                'workers': None,
                'setup_secs': None,
                'packages': {},
                'files': {},
            }
            unsized.append(dir_)
    return {'repo': repo, 'sha': sha, 'modules': entries}, unsized


def module_history(history: dict | None, dir_: str) -> dict:
    modules = history.get('modules') if isinstance(history, dict) else None
    h = modules.get(dir_) if isinstance(modules, dict) else None
    return h if isinstance(h, dict) else {}


def reusable(rec: object, policy: str, blobs: dict[str, str]) -> dict[str, dict[str, list[float]]]:
    """History record REC's measures a module run under POLICY may reuse: each file's at the blob
    BLOBS gives it now, and none when REC was measured under another policy."""
    if recorded_policy(rec) != policy or not isinstance(rec, dict):
        return {}
    return mutation_cost.at_blobs(rec.get('files'), blobs)


def pairs(
    keys: object, mutant_prior: float | None, n: int, prior: float | None, measured: dict
) -> list[tuple[float | None, float | None]]:
    """A unit's mutants for mutation_cost.price: each of its N KEYS with MUTANT_PRIOR and its
    measure in MEASURED ({key: [seconds]}); with no keys to pair measures by, one mutant of its
    whole PRIOR, unmeasured."""
    if isinstance(keys, list) and len(keys) == n:
        return mutation_cost.pair(keys, [mutant_prior] * n, measured)
    return [(prior, None)] if n else []


def integration_price(e: dict, measured: dict) -> mutation_cost.Priced:
    """An integration module's price over all its files' mutants, from MEASURED at their current blobs."""
    keys = e.get('keys') if isinstance(e.get('keys'), dict) else None
    if keys is None:
        return mutation_cost.price(pairs(None, None, e['mutants'], e['prior_secs'], {}))
    return mutation_cost.price(
        [
            pr
            for path, ks in sorted(keys.items())
            for pr in pairs(ks, e.get('mutant_prior'), len(ks), None, measured.get(path, {}))
        ]
    )


def item(
    group: str, unit: str | None, priced: mutation_cost.Priced, workers: int, worst: str | None
) -> Item:
    """The packed unit of a price on WORKERS, with the part a measure set."""
    known = None if priced.source == 'measured' else priced.measured / workers
    return Item(group, unit, priced.secs / workers, known, worst)


def worst_key(keys: object, priced: mutation_cost.Priced, where: str) -> str | None:
    """The costliest measured mutant of a unit as '<where> <key>', or None."""
    if priced.worst is None or not isinstance(keys, list) or priced.worst >= len(keys):
        return None
    return f'{where} {keys[priced.worst]}'


def assign(
    doc: dict,
    history: dict | None,
    limit: int = mutation_cost.MAX_SHARDS,
    most: int = mutation_cost.MATRIX_LIMIT,
) -> tuple[dict, list[Template]]:
    """The run plan, doc's files priced from HISTORY and packed by mutation_cost.fit into at most
    LIMIT shards inside the band (mutation_cost.TOP_SECS), or up to MOST where the bound needs
    them, and its warnings.

    A module the plan could not size, or a module or file whose probe measured
    nothing and has no history, is of unknown cost, so it gets a shard of its
    own, which its job's deadline bounds. Raises mutation_cost.UnsafePlanError,
    naming the repo and the unit or the count, when no plan of up to MOST
    shards keeps every job within mutation_cost.BOUND_SECS.
    """
    plan = json.loads(json.dumps(doc))
    entries, items, setup = plan['modules'], [], {}
    unsized: list[Item] = []
    unknown: list[str] = []
    warnings: list[Template] = []
    for dir_, e in entries.items():
        e.pop('packages', None)
        if e['mode'] is None:
            unsized.append(Item(dir_, None, 0.0))
            continue
        h = module_history(history, dir_)
        workers = e['workers']
        # A mutant's measured seconds are the seconds it took under the budget it
        # ran: move the floor or the coefficient and the same mutant times out or
        # stops timing out, so a record taken under another policy prices nothing
        # and each file falls back to its prior.
        want = policy_of(e['mode'], workers)
        stale = h.get('files') and recorded_policy(h) != want
        measured = reusable(h, want, e.get('blobs') or {})
        if stale:
            warnings.append(
                t'{plan["repo"]}: module {dir_} was measured under timeout policy '
                t'{recorded_policy(h)} and runs under {want}, so its files are priced from '
                t'their priors'
            )
        # The measured setup of the module plus the fixed allowance for the steps
        # outside this run (JOB_OVERHEAD_SECS), which no record measures.
        setup[dir_] = JOB_OVERHEAD_SECS + mutation_cost.setup_price(
            h.get('setup_secs'), e['setup_secs']
        )
        if e['mode'] == 'integration':
            priced = integration_price(e, measured) if e['mutants'] else mutation_cost.price([])
            e['cost'] = priced.source
            e['work_secs'] = None if priced.secs is None else round(priced.secs / workers, 1)
            if priced.secs is None:
                unsized.append(Item(dir_, None, 0.0))
                unknown.append(dir_)
            else:
                flat = [f'{p} {k}' for p, ks in sorted((e.get('keys') or {}).items()) for k in ks]
                items.append(item(dir_, None, priced, workers, worst_key(flat, priced, dir_)))
            continue
        for p, f in e['files'].items():
            priced = mutation_cost.price(
                pairs(
                    f.get('keys'),
                    f.get('mutant_prior'),
                    f['runnable'],
                    f['prior_secs'],
                    measured.get(p, {}),
                )
            )
            f.update(
                work_secs=None if priced.secs is None else round(priced.secs / workers, 1),
                cost=priced.source,
            )
            if priced.secs is None:
                unsized.append(Item(dir_, p, 0.0))
                unknown.append(f'{dir_}:{p}')
            else:
                items.append(
                    item(dir_, p, priced, workers, worst_key(f.get('keys'), priced, f'{dir_}:{p}'))
                )
        if not e['files']:
            items.append(Item(dir_, None, 0.0))
    if unknown:
        warnings.append(
            t'{plan["repo"]}: no measured or probed cost for {len(unknown)} item(s), so each is '
            t'planned as a full shard of its own: {", ".join(unknown):.1000}'
        )
    # Every shard pays the one gremlins build this job measured, before any work
    # of its own: it is each shard's starting load, so the hard bound counts it
    # and the published projection includes it (mutation_cost.pack).
    raw_build = history.get('build_secs') if history else None
    build = mutation_cost.build_secs_of(raw_build)
    if items and not mutation_cost.nonnegative(raw_build):
        warnings.append(
            t"{plan['repo']}: no measured gremlins build, so each shard's projection leaves "
            t'out the build it pays first'
        )
    one_job = build + sum(setup.values()) + sum(it.work for it in items)
    top_secs = mutation_cost.TOP_SECS
    own = len(unsized)
    room = max(1, limit - own)
    if own + bool(items) > most:
        raise mutation_cost.UnsafePlanError(
            f'{plan["repo"]}: its {own} unit(s) of unknown cost need a shard each, which with its '
            f'sized work is more than the {most} shards it may run, so its plan fails'
        )
    try:
        k, bins = (
            mutation_cost.fit(items, setup, top_secs, room, most - own, build) if items else (0, [])
        )
    except mutation_cost.UnsafePlanError as exc:
        raise mutation_cost.UnsafePlanError(f'{plan["repo"]}: {exc}, so its plan fails') from None
    projected: list[float | None] = [round(b.load / 60, 1) for b in bins]
    top = round(top_secs / 60, 1)
    alone = [
        it.group if it.unit is None else f'{it.group}:{it.unit}'
        for i in mutation_cost.deadline_bound(bins, setup, build=build)
        for it in bins[i].items
        if it.known is not None
    ]
    if items and mutation_cost.capped(k, bins, items, top_secs, room):
        plan['capped'] = mutation_cost.cap_reason(limit)
    elif items and max(projected) > top:
        slowest = max(items, key=lambda it: it.work)
        warnings.append(
            t'{plan["repo"]}: {slowest.group}:{slowest.unit or "(module)"} alone '
            t'projects {slowest.work / 60:.0f} min, so its shard ends past {top:.1f} min, the top of '
            t'its band'
        )
    for it in unsized:
        bins.append(Bin(items=[it]))
        projected.append(None)
    for e in entries.values():
        e['shards'] = []
    for n, b in enumerate(bins, start=1):
        for it in b.items:
            e = entries[it.group]
            if it.unit is not None:
                e['files'][it.unit]['shard'] = n
            if n not in e['shards']:
                e['shards'].append(n)
    for e in entries.values():
        e['shards'].sort()
    plan.update(
        top_minutes=top,
        shards=len(bins),
        one_job_minutes=round(one_job / 60, 1),
        projected_minutes=projected,
        deadline=sorted(alone),
    )
    if note := mutation_cost.cap_note(plan['repo'], plan):
        warnings.append(note)
    return plan, warnings


def priced_or_unknown(entry: dict) -> bool:
    """ENTRY holds a prior: a measure, or None for a probe that measured nothing, and the same of
    one mutant when it gives one."""
    return all(
        k in entry and (entry[k] is None or mutation_cost.nonnegative(entry[k]))
        for k in ('prior_secs', *(['mutant_prior'] if 'mutant_prior' in entry else []))
    )


def key_list(keys: object, n: int) -> bool:
    """KEYS is N mutant keys."""
    return isinstance(keys, list) and len(keys) == n and all(isinstance(k, str) for k in keys)


def valid_module(dir_: str, e: object, *, planned: int | None) -> str:
    """Why module entry E cannot be trusted, or ''; PLANNED is the plan's shard count, None for a sizing."""
    if not isinstance(dir_, str) or (
        dir_ != '.'
        and not all(
            mutation_cost.DIR_PART.fullmatch(p) and p not in ('.', '..') for p in dir_.split('/')
        )
    ):
        return (
            f"module dir {dir_!r:.200} is neither '.' nor a relative path of [A-Za-z0-9._-] names"
        )
    if not isinstance(e, dict):
        return f'module {dir_!r:.200} is not an object'
    # Neither is set for a module the plan could not size, which runs per-package.
    mode, workers = e.get('mode'), e.get('workers')
    if (mode, workers) != (None, None):
        if not mutation_cost.count(workers) or workers < 1:
            return f'module {dir_!r:.200} has workers {workers!r:.200}, not a positive integer'
        if mode not in MODES:
            return f'module {dir_!r:.200} has mode {mode!r:.200}, neither of {MODES}'
        if not mutation_cost.nonnegative(e.get('setup_secs')):
            return f'module {dir_!r:.200} has setup_secs {e.get("setup_secs")!r:.200}'
    if mode == 'integration' and (
        not mutation_cost.count(e.get('mutants')) or not priced_or_unknown(e)
    ):
        return (
            f'module {dir_!r:.200} is an integration module with no usable mutants and prior_secs'
        )
    keys = e.get('keys', {})
    if not isinstance(keys, dict) or not all(
        isinstance(p, str) and key_list(v, len(v) if isinstance(v, list) else -1)
        for p, v in keys.items()
    ):
        return f'module {dir_!r:.200} has mutant keys that are not lists of keys per file'
    if keys and sum(len(v) for v in keys.values()) != e.get('mutants'):
        return f'module {dir_!r:.200} has mutant keys that do not number its mutants'

    packages = e.get('packages', {})
    if not isinstance(packages, dict) or not all(
        isinstance(p, dict)
        and set(p) == {'mutant_secs'}
        and (p['mutant_secs'] is None or mutation_cost.nonnegative(p['mutant_secs']))
        for p in packages.values()
    ):
        return f'module {dir_!r:.200} has no usable package map'
    versions = e.get('blobs', {})
    if not isinstance(versions, dict) or not all(
        isinstance(p, str) and isinstance(b, str) and mutation_cost.GIT_BLOB.fullmatch(b)
        for p, b in versions.items()
    ):
        return f'module {dir_!r:.200} has blobs that are not all git object ids'
    files = e.get('files')
    if not isinstance(files, dict) or not all(isinstance(f, dict) for f in files.values()):
        return f'module {dir_!r:.200} has no file map'
    if bad := next(
        (p for p in files if not isinstance(p, str) or not SAFE_PATH.fullmatch(p)), None
    ):
        return f'module {dir_!r:.200} has file {bad!r:.200} outside [A-Za-z0-9._/-]'
    if mode != 'per-package' and files:
        return f'module {dir_!r:.200} is not per-package but splits its files'
    for p, f in files.items():
        if not mutation_cost.count(f.get('runnable')) or not priced_or_unknown(f):
            return (
                f'module {dir_!r:.200} file {p!r:.200} has no usable runnable count and prior_secs'
            )
        if 'keys' in f and not key_list(f['keys'], f['runnable']):
            return (
                f'module {dir_!r:.200} file {p!r:.200} has keys that are not its runnable mutants'
            )

    if planned is None:
        return ''
    # Each shard of a module mutates only the files given to it, so the files'
    # shards must be exactly the module's: one more drops a file, one fewer runs
    # a shard with nothing to mutate. A module with no file list runs whole, so
    # only once.
    used = e.get('shards')
    if (
        not isinstance(used, list)
        or not used
        or any(not isinstance(n, int) or isinstance(n, bool) or not 1 <= n <= planned for n in used)
    ):
        return f'module {dir_!r:.200} has shards {used!r:.200}, outside 1..{planned}'
    given = {f.get('shard') for f in files.values()} if files else None
    if (given is None and len(used) != 1) or (given is not None and given != set(used)):
        return f'module {dir_!r:.200} runs in shards {used!r:.200} but its files in {given!r:.200}'
    return ''


def valid_sizing(doc: object) -> str:
    """Why a plan job's sizing cannot be trusted to plan from, or '' when it can."""
    if not isinstance(doc, dict):
        return 'not a JSON object'
    if not isinstance(doc.get('sha'), str) or not SHA.fullmatch(doc['sha']):
        return f'sha {doc.get("sha")!r:.200} is not a 40-hex commit'
    modules = doc.get('modules')
    if not isinstance(modules, dict) or not modules:
        return 'no modules'
    return next((why for d, e in modules.items() if (why := valid_module(d, e, planned=None))), '')


def valid_plan(doc: object) -> str:
    """Why a plan cannot be trusted to scope a shard, or '' when it can."""
    if why := valid_sizing(doc):
        return why
    k = doc.get('shards')
    if not isinstance(k, int) or isinstance(k, bool) or k < 1:
        return f'shards {k!r:.200} is not a positive integer'
    modules = doc['modules']
    if why := next((why for d, e in modules.items() if (why := valid_module(d, e, planned=k))), ''):
        return why
    covered = {n for e in modules.values() for n in e['shards']}
    if covered != set(range(1, k + 1)):
        return f'shards {sorted(set(range(1, k + 1)) - covered)} run no module'
    return ''


def history_fault(doc: object, repo: str) -> str:
    """Why DOC is not REPO's whole cost history, or ''; a history is used whole or not at all."""
    if (
        not isinstance(doc, dict)
        or not set(doc) <= {'repo', 'modules', 'slowdown', 'prior_error', 'build_secs'}
        or doc.get('repo') != repo
        or not isinstance(doc.get('modules'), dict)
    ):
        return f"it is not {repo}'s {{repo, modules, slowdown, prior_error, build_secs}} object"
    for key in ('slowdown', 'prior_error'):
        if doc.get(key) is not None and not mutation_cost.nonnegative(doc[key]):
            return f'its {key} {doc[key]!r:.200} is not a ratio'
    if doc.get('build_secs') is not None and not mutation_cost.nonnegative(doc['build_secs']):
        return f'its build_secs {doc["build_secs"]!r:.200} is not a measure'
    for d, rec in doc['modules'].items():
        if why := mutation_cost.record_fault(rec):
            return f'module {d!r:.200}: {why}'
    return ''


def read_history(path: Path | None, repo: str) -> dict | None:
    """REPO's last cost history at PATH, or None when it has none; raises what mutation_cost.load_json
    raises, and ValueError for a value that is not REPO's history of cost records."""
    if path is None or not path.is_file():
        return None
    doc = mutation_cost.load_json(path)
    if why := history_fault(doc, repo):
        raise ValueError(why)
    return doc


def plan_repo(
    repo: str, plan_path: Path, history_path: Path | None, most: int = mutation_cost.MATRIX_LIMIT
) -> tuple[dict, dict | None, list[Template]] | None:
    """REPO's run plan, the history it priced from and its warnings, or None when it runs one job per attempt.

    A refused history prices every file from the probe; a refused or unreadable
    plan runs each attempt in one job, which tests everything all the same.
    """
    try:
        history = read_history(history_path, repo)
    except Exception as exc:
        mutation_cost.annotate(
            'warning',
            t'{repo}: its cost history failed to load ({mutation_cost.describe(exc)}), so every '
            t"file is priced from the plan job's probe",
        )
        history = None
    try:
        doc = mutation_cost.load_json(plan_path) if plan_path.is_file() else None
    except Exception as exc:
        mutation_cost.annotate(
            'warning',
            t'{repo}: its shard plan failed to load ({mutation_cost.describe(exc)}), so each '
            t'attempt runs in one job',
        )
        return None
    if doc is None:
        mutation_cost.annotate('warning', t'{repo}: no shard plan, so each attempt runs in one job')
        return None
    named = doc.get('repo') if isinstance(doc, dict) else None
    why = f'it names repo {named!r:.200}' if named != repo else valid_sizing(doc)
    if why:
        mutation_cost.annotate(
            'warning', t'{repo}: shard plan refused ({why}), so each attempt runs in one job'
        )
        return None
    plan, warnings = assign(doc, history, most=most)
    return plan, history, warnings


def matrix(
    repo: str,
    plan_path: Path,
    attempts: int,
    sha: str,
    *,
    history_path: Path | None = None,
    out_plan: Path | None = None,
) -> list[dict]:
    """REPO's run matrix, attempt x shard.

    An accepted plan, one shard included, is written to OUT_PLAN as the run plan.
    SHA is the commit the plan job prepared, written on the host before any
    measured code ran, and every row carries it: a row with no commit of its own
    leaves its attempt following whatever the default branch then points at.
    Raises SystemExit when SHA is no commit, and when no plan of at most
    MATRIX_LIMIT jobs over the ATTEMPTS keeps every job within the bound (assign).
    """
    mutation_cost.entry_key(repo)
    if not SHA.fullmatch(sha):
        raise SystemExit(
            f'gremlins-shard: the plan job prepared no commit of {repo} ({sha!r:.200}), so no '
            'attempt of it can be pinned to one'
        )
    k = 1
    pin = {'sha': sha}
    try:
        planned = plan_repo(
            repo, plan_path, history_path, max(1, mutation_cost.MATRIX_LIMIT // attempts)
        )
    except mutation_cost.UnsafePlanError as exc:
        raise SystemExit(str(exc)) from None
    if planned is not None:
        plan, history, warnings = planned
        k = plan['shards']
        if plan['sha'] != sha:
            # A plan sized against another commit prices this one's files by
            # name: the attempt runs whole rather than sharded by it.
            mutation_cost.annotate(
                'warning',
                t'{repo}: the shard plan sized {plan["sha"]}, not the prepared {sha}, so each '
                t'attempt runs in one job',
            )
            return [{'repo': repo, 'attempt': n, **pin} for n in range(1, attempts + 1)]
        if out_plan is not None:
            out_plan.parent.mkdir(parents=True, exist_ok=True)
            out_plan.write_text(json.dumps(plan, indent=1) + '\n')
        for w in warnings:
            mutation_cost.annotate('warning', w)
        if note := mutation_cost.deadline_note(repo, plan):
            mutation_cost.annotate('warning', note, summary=True)
        measured = sum(
            1
            for e in plan['modules'].values()
            for f in e.get('files', {}).values()
            if f.get('cost') == 'measured'
        )
        workflow_commands.say(
            t'{repo}: {k} shard(s), projected {plan["projected_minutes"]} min '
            t'(one job: {plan["one_job_minutes"]} min, {measured} file(s) priced from '
            t'{"history" if history else "no history"})',
            file=sys.stderr,
        )
    if k == 1:
        return [{'repo': repo, 'attempt': n, **pin} for n in range(1, attempts + 1)]
    return [
        {'repo': repo, 'attempt': n, 'shard': i, 'shards': k, **pin}
        for n in range(1, attempts + 1)
        for i in range(1, k + 1)
    ]


def shard_modules(doc: dict, shard: int, modules: list[str]) -> list[str]:
    if why := valid_plan(doc):
        raise SystemExit(f'gremlins-shard: the plan cannot be used ({why})')
    if not 1 <= shard <= doc['shards']:
        raise SystemExit(f"gremlins-shard: shard {shard} is outside the plan's 1..{doc['shards']}")
    planned = doc['modules']
    if sorted(planned) != sorted(modules):
        raise SystemExit(
            f'gremlins-shard: this checkout has modules {sorted(modules)} but the plan sized '
            f'{sorted(planned)}'
        )
    return [
        ' '.join(
            str(v) for v in ('run', d, planned[d]['mode'], planned[d]['workers']) if v is not None
        )
        if shard in planned[d]['shards']
        else f'skip {d}'
        for d in modules
    ]


@dataclass
class Pass:
    """One mutation pass of a cost record: when it opened, when it dispatched its first
    mutant (None for a pass that reported none), when it returned, and its completions.

    dispatched_mutant: the line the dispatch stamp was read from is a mutant's own
    completion, so the workers started at an unknown moment before it.
    """

    start: float
    dispatch: float | None = None
    end: float | None = None
    dispatched_mutant: bool = False
    events: list[tuple[float, str, str]] = field(default_factory=list)


def read_passes(path: Path) -> list[Pass]:
    """The passes of one `<epoch>\t<line>` record and the mutants each completed.

    A record older than the `#start` row holds one pass, which gremlins opened
    where it reported the coverage it had gathered (LEGACY_START).

    Raises OSError when PATH is not a regular file opened without following a
    link, ValueError when it is past the reader's bound; costs() then prices the
    module from its probe.
    """
    passes: list[Pass] = []
    for row in mutation_cost.read_regular(path).decode(errors='replace').splitlines():
        stamp, sep, line = row.partition('\t')
        try:
            value = float(line if stamp in HEADER_ROWS else stamp)
        except ValueError:
            continue
        if stamp == '#start':
            passes.append(Pass(value))
        elif stamp == '#end':
            if passes:
                passes[-1].end = value
        elif not sep:
            continue
        else:
            if not passes and LEGACY_START in line:
                passes.append(Pass(value))
            if not passes:
                continue
            if passes[-1].dispatch is None and REPORTED.match(line):
                passes[-1].dispatch = value
                passes[-1].dispatched_mutant = COMPLETION.match(line) is not None
            if m := COMPLETION.match(line):
                passes[-1].events.append((value, m['file'], f'{m["line"]}:{m["col"]} {m["type"]}'))
    return passes


def module_costs(dir_: str, path: Path, ledger: Path, done: set[tuple[str, str]]) -> dict:
    """One module's measured costs from the `<epoch>\t<line>` record gremlins-run.sh writes.

    The pool size, the container's start and the budget come from the supervisor
    LEDGER the host captured, never from this file: the results directory is the
    measured phases' to write. Each pass carries its own `#start`: the first ends
    the setup every job pays, and each pass charges from its first mutant line,
    so neither the gap between two passes nor the analysis a pass opens with
    lands on a mutant. A pass that reported no mutant at all is setup whole. DONE
    is the (file, position) of every mutant the merged result holds a verdict
    for, and a measure of any other mutant is dropped: nothing outside the
    container saw it complete.
    """
    led = gremlins_merge.read_ledger(dir_, ledger)
    passes = read_passes(path)
    workers = int(led['workers']) if led['workers'].isdigit() else 0
    launch = float(led['launch']) if led['launch'].replace('.', '', 1).isdigit() else None
    if workers < 1 or launch is None or not passes:
        raise ValueError(f'{path} has no worker count, no launch time or no mutation start')
    files: dict[str, dict[str, list[float]]] = {}
    setup = max(0.0, passes[0].start - launch)
    for p in passes:
        ended = p.dispatch if p.dispatch is not None else p.end
        # A pass whose dispatch stamp came off a mutant's own completion is a pass
        # whose work began at an unknown moment: that interval is one mutant's
        # work, so it is neither charged to that mutant as the zero gap between a
        # line and itself nor added to the setup every job pays.
        if ended is not None and not p.dispatched_mutant:
            setup += max(0.0, ended - p.start)
        if p.dispatch is None or not p.events:
            continue
        events, start = p.events, p.dispatch
        if p.dispatched_mutant:
            events, start = p.events[1:], p.events[0][0]
        for name, secs in mutation_cost.attribute(events, start, workers).items():
            for key, values in secs.items():
                if (name, key) in done:
                    files.setdefault(name, {}).setdefault(key, []).extend(values)
    return {
        # Measured setup alone: the plan adds JOB_OVERHEAD_SECS where it packs.
        'setup_secs': round(setup, 1),
        'files': files,
        'timeout_policy': recorded_policy({'timeout_policy': led['policy']}),
    }


def completed(merged: object) -> dict[str, set[tuple[str, str]]]:
    """Per module, the (file, position) of every mutant the merged result judged.

    gremlins-merge.py writes that document on the host once the run has ended, so
    a mutant it holds no verdict for is one no record outside the container says
    completed, whatever the slot's own times file counted.
    """
    out: dict[str, set[tuple[str, str]]] = {}
    dirs = sorted(
        (
            m['dir'].rstrip('/') or '.'
            for m in (merged.get('modules') or [])
            if isinstance(m, dict) and isinstance(m.get('dir'), str)
        ),
        key=len,
        reverse=True,
    )
    for fe in (merged.get('files') or []) if isinstance(merged, dict) else []:
        name = fe.get('file_name') if isinstance(fe, dict) else None
        if not isinstance(name, str):
            continue
        for d in dirs:
            if d == '.' or name.startswith(f'{d}/'):
                rel = name if d == '.' else name[len(d) + 1 :]
                out.setdefault(d, set()).update(
                    (rel, f'{m.get("line")}:{m.get("column")} {m.get("type")}')
                    for m in fe.get('mutations') or []
                    if gremlins_merge.norm_status(m.get('status')) in COMPLETED
                )
                break
    return out


def costs(
    modules: list[tuple[str, Path]],
    ledgers: dict[str, Path],
    merged: object,
    build_secs: float | None = None,
) -> dict:
    """What this shard measured: the gremlins build it paid once for the whole job, and each
    module's cost per mutant under the timeout policy that module ran.

    A job that built the tool and measured no module still records the build,
    which is the one cost every shard of the next run pays (assign). A job with
    no build figure records None, which history averages past.
    """
    out = {}
    done = completed(merged)
    for dir_, path in modules:
        try:
            out[dir_] = module_costs(dir_, path, ledgers[dir_], done.get(dir_, set()))
        except (OSError, ValueError, KeyError, SystemExit) as exc:
            mutation_cost.annotate(
                'warning',
                t'module {dir_}: no cost record ({mutation_cost.describe(exc)}), so next week '
                t'prices it from its probe',
            )
    build = float(build_secs) if mutation_cost.nonnegative(build_secs) else None
    return {'job': {'build_secs': build}, 'modules': out}


def read_json(raw: str) -> object:
    """RAW as the JSON document it should be, or RAW itself for the record to refuse."""
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def read_doc(path: Path | None) -> dict:
    """A JSON object from PATH, or {} when it is absent or unusable."""
    try:
        doc = mutation_cost.load_json(path) if path else None
    except Exception:
        doc = None
    return doc if isinstance(doc, dict) else {}


def slowdown(runs: dict[str, dict[str, tuple[float, int]]]) -> float | None:
    """The largest ratio of two attempts' seconds per mutant on one shard's identical work, or None.

    RUNS is, per shard, each attempt's (worker-seconds, mutants); only attempts
    that measured the shard's most mutants did its whole work.
    """
    ratios = []
    for attempts in runs.values():
        most = max((n for _, n in attempts.values()), default=0)
        rates = [secs / n for secs, n in attempts.values() if n == most and n > 0 and secs > 0]
        if len(rates) > 1:
            ratios.append(max(rates) / min(rates))
    return round(max(ratios), 2) if ratios else None


def prior_rows(e: object, measured: dict) -> list[tuple[object, float, float]]:
    """(shard, measured seconds, prior seconds) of each unit of plan module E priced from its prior alone,
    and measured whole, for mutation_cost.prior_error; MEASURED is this run's mean per mutant over
    its attempts, {file: {key: [seconds]}}."""
    if not isinstance(e, dict):
        return []
    if e.get('mode') == 'integration':
        shards = e.get('shards') or [None]
        if e.get('cost') != 'prior' or not mutation_cost.nonnegative(e.get('prior_secs')):
            return []
        secs, n = mutation_cost.totals(measured)
        if not mutation_cost.count(e.get('mutants')) or not 0 < e['mutants'] <= n:
            return []
        return [(shards[0], secs, e['prior_secs'])]
    files = e.get('files') if isinstance(e.get('files'), dict) else {}
    out = []
    for p, f in files.items():
        if not isinstance(f, dict) or f.get('cost') != 'prior' or p not in measured:
            continue
        secs, n = mutation_cost.totals({p: measured[p]})
        if (
            mutation_cost.nonnegative(f.get('prior_secs'))
            and mutation_cost.count(f.get('runnable'))
            and 0 < f['runnable'] <= n
        ):
            out.append((f.get('shard'), secs, f['prior_secs']))
    return out


def history(
    repo: str,
    artifacts_dir: Path,
    previous: Path | None = None,
    plan: Path | None = None,
    *,
    sha: object = None,
    expected: object = (),
    refused: object = None,
    grid: object = None,
) -> dict | None:
    """The repo's history: this run's cost records bound to it by meta.json, over PREVIOUS.

    The week is priced only as one measurement: SHA, EXPECTED, REFUSED and GRID are
    the plan and shard jobs' own outputs, and a week the record refuses keeps every
    module's previous measures and records no new one, so no price and no slowdown
    note follows from attempts nothing reconciled.

    Each mutant's measure is its mean over the attempts that measured it
    (mutation_cost.attempt_mean), and a mutant this run did not reach keeps its
    PREVIOUS measure while its file's blob is the one PLAN gives it. With this
    run's PLAN, only its modules, and in a per-package module only its files,
    are kept, each with its blob. A module no PLAN gives blobs keeps its
    PREVIOUS record and records no new measure. The gremlins build is a job's
    own cost, so its measure is the mean over the jobs that built it.
    """
    try:
        measurement.mint(
            repo=repo,
            sha=sha,
            expected=expected,
            refused=refused,
            grid=grid,
            **measurement.on_disk(artifacts_dir, repo),
        )
        priced = True
    except measurement.Unmeasured as exc:
        for reason in exc.reasons:
            mutation_cost.annotate('warning', t'{repo}: no measure of a module is kept: {reason}')
        # No module is priced and no slowdown computed; the gremlins build stays,
        # being this job's own cost rather than a measure of the repository.
        priced = False
    attempts: dict[str, dict[str, dict[str, dict]]] = {}
    setups: dict[str, list[object]] = {}
    policies: dict[str, set[str]] = {}
    builds: list[object] = []
    runs: dict[str, dict[str, tuple[float, int]]] = {}
    plan_doc = read_doc(plan)
    for meta_path in sorted(artifacts_dir.rglob('meta.json')) if artifacts_dir.is_dir() else []:
        meta, doc = read_doc(meta_path), read_doc(meta_path.parent / 'gremlins-costs.json')
        if meta.get('repo') != repo or not isinstance(doc.get('modules'), dict):
            continue
        attempt = str(meta.get('attempt'))
        if isinstance(doc.get('job'), dict):
            builds.append(doc['job'].get('build_secs'))
        if not priced:
            continue
        shard_files: dict[str, dict[str, list[float]]] = {}
        for dir_, rec in doc['modules'].items():
            if not (isinstance(dir_, str) and isinstance(rec, dict)):
                continue
            setups.setdefault(dir_, []).append(rec.get('setup_secs'))
            policies.setdefault(dir_, set()).add(recorded_policy(rec))
            files = rec.get('files') if isinstance(rec.get('files'), dict) else {}
            mine = attempts.setdefault(dir_, {}).setdefault(attempt, {})
            for path, secs in files.items():
                if isinstance(path, str) and (clean := mutation_cost.clean_secs(secs)):
                    mine.setdefault(path, {}).update(clean)
                    shard_files[f'{dir_}\0{path}'] = clean
        runs.setdefault(str(meta.get('shard', '')), {})[attempt] = mutation_cost.totals(shard_files)
    try:
        history_doc = read_history(previous, repo)
    except Exception as exc:
        mutation_cost.annotate(
            'warning',
            t'{repo}: the history this run priced from failed to load '
            t"({mutation_cost.describe(exc)}), so only this run's measures are kept",
        )
        history_doc = None
    old = history_doc['modules'] if history_doc else {}
    planned = plan_doc.get('modules')
    dirs = set(attempts) | set(setups) | set(policies) | {d for d in old if isinstance(d, str)}
    if isinstance(planned, dict):
        dirs &= set(planned)
    modules = {}
    rows: list[tuple[object, float, float]] = []
    for d in sorted(dirs):
        e = planned.get(d) if isinstance(planned, dict) else None
        prev = old.get(d) if isinstance(old.get(d), dict) else {}
        by_attempt = list(attempts.get(d, {}).values())
        new = {
            path: mutation_cost.attempt_mean([a[path] for a in by_attempt if path in a])
            for path in sorted({path for a in by_attempt for path in a})
        }
        setup = mutation_cost.mean_of(setups.get(d, []))
        if setup is None and mutation_cost.nonnegative(prev.get('setup_secs')):
            setup = float(prev['setup_secs'])
        # The budget this run's measures were taken under, which is what next
        # week's plan prices from only where it runs the module the same way
        # (assign). Two shards of one module under two policies make the module's
        # own measures unusable, which `mixed` is: no planned policy equals it.
        mine = policies.get(d) or set()
        policy = mine.pop() if len(mine) == 1 else ('mixed' if mine else recorded_policy(prev))
        if not new:
            policy = recorded_policy(prev)
        versions = e.get('blobs') if isinstance(e, dict) else None
        if not isinstance(versions, dict):
            # No plan names this run's versions, so its measures price nothing and the last stay as they were.
            modules[d] = {
                'files': mutation_cost.clean_files(prev.get('files')),
                'setup_secs': setup,
                'timeout_policy': recorded_policy(prev),
            }
            continue
        rows += prior_rows(e, new)
        files = e.get('files') if e.get('mode') == 'per-package' else None
        keep = set(files) if isinstance(files, dict) and files else None
        prior_secs = reusable(prev, policy, versions)
        out = {}
        for path in sorted(set(new) | set(prior_secs)):
            if (keep is None or path in keep) and isinstance(versions.get(path), str):
                if secs := mutation_cost.merged(new.get(path, {}), prior_secs.get(path, {})):
                    out[path] = {'blob': versions[path], 'secs': secs}
        modules[d] = {'files': out, 'setup_secs': setup, 'timeout_policy': policy}
    # A run that built the tool and measured nothing else still knows what that
    # build cost, and a run that measured no build keeps the last estimate: every
    # shard of the next run pays it (assign).
    build = mutation_cost.mean_of(builds)
    if (
        build is None
        and history_doc is not None
        and mutation_cost.nonnegative(history_doc.get('build_secs'))
    ):
        build = float(history_doc['build_secs'])
    if (
        not any(m['files'] or m['setup_secs'] is not None for m in modules.values())
        and build is None
    ):
        return None
    return {
        'repo': repo,
        'modules': modules,
        'slowdown': slowdown(runs),
        'prior_error': mutation_cost.prior_error(rows),
        'build_secs': build,
    }


def phase(path: Path) -> str:
    """The phase marker at PATH when it is one gremlins-run.sh writes, else ''.

    PATH is written inside the measured container, so it is read as a bounded
    regular file and its value is passed on only when it is in PHASES: nothing
    else reaches the run job's state record.
    """
    try:
        raw = mutation_cost.read_regular(path, 64)
    except FileNotFoundError:
        # No marker is the module that stopped before it wrote one, and it is the
        # only outcome that records nothing: a name that IS there and refuses the
        # read is annotated below, so the two can never leave the same record.
        return ''
    except OSError as exc:
        mutation_cost.annotate(
            'warning', t'{path} is no readable phase marker: {mutation_cost.describe(exc)}'
        )
        return ''
    except ValueError as exc:
        mutation_cost.annotate(
            'warning', t'{path} is no phase marker: {mutation_cost.describe(exc)}'
        )
        return ''
    try:
        value = raw.decode().strip('\n')
    except UnicodeDecodeError:
        value = ''
    if value in PHASES:
        return value
    mutation_cost.annotate(
        'warning', t'{path} names no phase this runner writes, so none is recorded'
    )
    return ''


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest='command', required=True)
    pl = sub.add_parser('plan', help="size one repo's modules")
    pl.add_argument('--repo', required=True)
    pl.add_argument('--sha', required=True)
    pl.add_argument('--module', action='append', required=True, metavar='DIR=PLAN_DIR')
    pl.add_argument(
        '--sizing-exit',
        action='append',
        required=True,
        metavar='DIR=STATUS',
        help="the exit status the host saw this module's sizing container return, or "
        f'`{NO_SIZING_RUN}` for a module no container ran for (repeatable once per module)',
    )
    pl.add_argument('--out', required=True, type=Path)
    pl.add_argument(
        '--blobs', type=Path, help="the directory `blobmap` wrote each module's <slot>.json into"
    )
    bm = sub.add_parser('blobmap', help="record one module's git blobs at the pinned commit")
    bm.add_argument('--source', required=True, type=Path, help="the host's own clone")
    bm.add_argument('--sha', required=True)
    bm.add_argument('--module', required=True, metavar='DIR')
    bm.add_argument('--out', required=True, type=Path)
    mx = sub.add_parser('matrix', help="one repo's run plan and its run job's matrix")
    mx.add_argument('--repo', required=True)
    mx.add_argument('--plan', required=True, type=Path, help="the plan job's sizing")
    mx.add_argument('--sha', required=True, help='the commit the plan job prepared')
    mx.add_argument('--attempts', required=True, type=int)
    mx.add_argument('--history', type=Path, help="the repo's last cost history")
    mx.add_argument('--out-plan', type=Path, help='where to write the run plan of an accepted plan')
    md = sub.add_parser('modules', help='which modules one shard runs')
    md.add_argument('--plan', required=True, type=Path)
    md.add_argument('--shard', required=True, type=int)
    md.add_argument('--modules', required=True, help='space-separated module dirs of this checkout')
    co = sub.add_parser('costs', help="one shard's measured cost per mutant")
    # No module is a job that built the tool and measured nothing: its build is
    # still the cost every shard of the next run pays.
    co.add_argument('--module', action='append', default=[], metavar='DIR=TIMES')
    co.add_argument(
        '--ledger',
        action='append',
        default=[],
        metavar='DIR=PATH',
        help='the supervisor ledger gremlins-container.sh captured for that module, which '
        'records the pool size, the launch time and the budget its measures were taken under',
    )
    co.add_argument(
        '--merged',
        type=Path,
        default=None,
        help='the result gremlins-merge.py folded this shard into, whose verdicts are the '
        'completions the host observed: a measure of any other mutant is dropped',
    )
    co.add_argument(
        '--build-secs',
        type=float,
        default=None,
        help='seconds this job spent building the gremlins binary, omitted when it measured none',
    )
    co.add_argument('--out', required=True, type=Path)
    hi = sub.add_parser(
        'history', help="one repo's cost history from this run's artifacts and the last one"
    )
    hi.add_argument('--repo', required=True)
    hi.add_argument('--artifacts-dir', required=True, type=Path)
    hi.add_argument('--previous', type=Path, help="the history this run's shard job planned from")
    hi.add_argument('--plan', type=Path, help="this run's plan for the repo")
    hi.add_argument(
        '--sha',
        required=True,
        help='the commit the plan job prepared, which every artifact of this week is checked '
        'against before any measure of it is kept',
    )
    hi.add_argument(
        '--expected-modules',
        required=True,
        metavar='DIRS',
        help='the module directories the plan job expects a result for, space separated',
    )
    hi.add_argument(
        '--refused',
        required=True,
        metavar='JSON',
        help='the JSON list of {dir, reason} objects the plan job refused',
    )
    hi.add_argument(
        '--grid',
        required=True,
        metavar='JSON',
        help="the shard job's matrix, the attempts and shards this week planned",
    )
    hi.add_argument('--out', required=True, type=Path)
    ca = sub.add_parser('capped', help='name the repo when its run plan was capped')
    ca.add_argument('--repo', required=True)
    ca.add_argument('--plan', required=True, type=Path, help="this run's plan for the repo")
    ph = sub.add_parser('phase', help="one module's phase marker, when its runner wrote one")
    ph.add_argument(
        '--path', required=True, type=Path, help='the marker beside the OUT that run was given'
    )
    args = p.parse_args()

    if args.command == 'plan':
        if not SHA.fullmatch(args.sha):
            raise SystemExit(f'--sha {args.sha!r:.200} is not a 40-hex commit')
        doc, unsized = sizing(
            args.repo,
            args.sha,
            [mutation_cost.parse_module_arg(m) for m in args.module],
            dict(parse_sizing_exit(x) for x in args.sizing_exit),
            args.blobs,
        )
        args.out.write_text(json.dumps(doc, indent=1) + '\n')
        files = sum(len(e['files']) for e in doc['modules'].values())
        workflow_commands.say(
            t'{args.repo}: sized {len(doc["modules"])} module(s), {files} file(s)', file=sys.stderr
        )
        if unsized:
            return 1
    elif args.command == 'blobmap':
        if not SHA.fullmatch(args.sha):
            raise SystemExit(f'--sha {args.sha!r:.200} is not a 40-hex commit')
        # A map that cannot name every file it would price is no map of the module:
        # the prepare step fails for it rather than writing a partial one.
        try:
            found = blobs(args.source, args.sha, args.module)
        except UnsizedError as exc:
            raise SystemExit(f'no blob map of module {args.module!r:.200}: {exc}') from None
        doc = {'dir': args.module, 'sha': args.sha, 'blobs': found}
        args.out.write_text(json.dumps(doc, indent=1) + '\n')
    elif args.command == 'matrix':
        out = matrix(
            args.repo,
            args.plan,
            args.attempts,
            args.sha,
            history_path=args.history,
            out_plan=args.out_plan,
        )
        print(json.dumps(out, separators=(',', ':')))
    elif args.command == 'modules':
        doc = json.loads(args.plan.read_text())
        print('\n'.join(shard_modules(doc, args.shard, args.modules.split())))
    elif args.command == 'costs':
        doc = costs(
            [mutation_cost.parse_module_arg(m) for m in args.module],
            dict(mutation_cost.parse_module_arg(x, '--ledger') for x in args.ledger),
            read_doc(args.merged),
            args.build_secs,
        )
        args.out.write_text(json.dumps(doc) + '\n')
    elif args.command == 'phase':
        print(phase(args.path))
    elif args.command == 'capped':
        if note := mutation_cost.cap_note(args.repo, read_doc(args.plan)):
            mutation_cost.annotate('warning', note, summary=True)
    else:
        doc = history(
            args.repo,
            args.artifacts_dir,
            args.previous,
            args.plan,
            sha=args.sha,
            expected=args.expected_modules.split(),
            refused=read_json(args.refused),
            grid=read_json(args.grid),
        )
        if doc is None:
            workflow_commands.say(t'{args.repo}: no cost record this week', file=sys.stderr)
            return 0
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(doc, indent=1) + '\n')
        if (measured := doc['slowdown']) is not None:
            line = t'{args.repo}: runner slowdown this week {measured}x on identical work'
            workflow_commands.say(line, file=sys.stderr)
            mutation_cost.summarize(line)
            if measured > mutation_cost.SLOWDOWN:
                mutation_cost.annotate(
                    'warning',
                    t'{args.repo}: attempts ran {measured}x apart on identical work, past the '
                    t'{mutation_cost.SLOWDOWN}x mutation_cost.SLOWDOWN plans for',
                    summary=True,
                )
        mutation_cost.note_prior_error(args.repo, doc['prior_error'])
    return 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
