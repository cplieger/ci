"""The gremlins lane's one measurement record, and the only function that mints one.

A published gremlins number stands on a Measurement: mint() reconciles the host's
own writes (the plan job's sha, module set and refusals, the shard job's matrix
grid, each module's host-observed container status and its supervisor ledger)
against the artifacts a week left on disk, and either returns the record or raises
one Unmeasured carrying every violated invariant's reason. The invariants are
R1-R8 of plan-pass5.md section 1.3, R7's per-shard ordinal structure excepted:
gremlins-merge.read_ledger owns that half (plan-pass5.md section 1.5).

The record gates and sources nothing: it decides whether a week may publish, and
each publisher folds its own figures from the artifacts the record reconciled, so
no published number has two owners.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING

import workflow_commands

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from pathlib import Path

SHA_RE = re.compile(r'^[0-9a-f]{40}$')

# `go test -covermode` writes one of three modes, and gremlins reads a profile
# through golang.org/x/tools/cover, which parses those three and nothing else.
COVER_MODES = ('set', 'count', 'atomic')
# What scripts/gremlins-run.sh's cover_state prints for a profile it parsed whole:
# `missing` and `unparsable` are the states R8 refuses.
COVER_PARSED = ('covered', 'uncovered')
# The one outcome of scripts/gremlins-merge.py's OUTCOMES that is a measurement.
MEASURED_OUTCOME = 'report'
# The host-observed container status of a module whose run the host itself saw
# end well; scripts/gremlins-shard.py host_sized owns the sizing role's wording.
OBSERVED_SUCCESS = 'success'
# What the run job's own module state record calls a module it saw end well
# (.github/workflows/mutation-gremlins-repo.yaml's run step).
RAN_WHOLE = 'completed'
# The files the run job uploads per attempt or shard, all three written on the
# host: the merged result, the artifact's identity, and the state record.
RESULT_NAME = 'gremlins-out.json'
META_NAME = 'meta.json'
STATES_NAME = 'gremlins-modules.json'
# The merged counters a test's own judgment is counted from.
JUDGED = ('mutants_killed', 'mutants_lived')
# Every counter scripts/gremlins-merge.py reports for a module (its
# MODULE_COUNTERS): one of them missing means the module was not reported at
# all, which is unknown rather than zero.
REPORTED = (
    'mutants_total',
    'mutants_killed',
    'mutants_lived',
    'mutants_not_covered',
    'mutants_not_viable',
    'mutants_timed_out',
    'mutants_run_timed_out',
)


def said(value: object) -> str:
    """VALUE inside a reason: a measured repository's own data, bounded and escaped."""
    text = value if isinstance(value, str) else f'{value!r:.200}'
    return workflow_commands.escape_line(text[:200])


def leg(attempt: object, shard: object, shards: object) -> str:
    """One grid leg named as a reason names it."""
    return f'attempt {said(attempt)} shard {said(shard)} of {said(shards)}'


@dataclass(frozen=True)
class Refusal:
    """One module the host refused before it ran, with the reason it gave."""

    dir: str
    reason: str


class Unmeasured(Exception):  # noqa: N818 - the lane's refusal type, named by the contract
    """Why a week is no measurement: one whole sentence per reason, each printable in a tracker body.

    ATTEMPTS is how many of the planned attempts did arrive whole, which is what a
    publisher needs to tell a week that measured less than the repository from one
    that produced nothing at all.
    """

    def __init__(self, reasons: Iterable[str], attempts: int = 0) -> None:
        self.reasons = tuple(reasons)
        self.attempts = attempts
        super().__init__(' '.join(self.reasons))


@dataclass(frozen=True)
class Measurement:
    """One week's reconciled measurement of one repository; only mint() builds one."""

    repo: str
    sha: str
    expected: frozenset[str]
    grid: frozenset[tuple[str, int, int]]
    judged: Mapping[str, int]
    attempts: int

    def __post_init__(self) -> None:
        if bad := self.violations():
            raise Unmeasured(bad)

    def violations(self) -> tuple[str, ...]:
        """Every invariant of section 1.3 this record's own fields witness a breach of."""
        out: list[str] = []
        if not SHA_RE.fullmatch(self.sha):
            out.append(f'the commit measured is recorded as {said(self.sha)}, not a 40-hex commit.')
        if not self.expected:
            out.append('the record names no expected module, so nothing shows what it covers.')
        if not self.grid:
            out.append('the record carries no planned grid, so nothing says what was to run.')
        if self.attempts != len({a for a, _, _ in self.grid}):
            out.append(
                f'{self.attempts} attempt(s) were reconciled of the '
                f'{len({a for a, _, _ in self.grid})} the grid plans.'
            )
        if set(self.judged) != set(self.expected):
            out.append(
                f'the record holds a judgment for '
                f'{sorted(said(d) for d in set(self.judged) ^ set(self.expected))}, which is not '
                'the expected module set.'
            )
        out.extend(
            f'module `{said(m)}` reports {n} judged mutant(s), so its directory name is all that '
            'shows it was measured.'
            for m, n in sorted(self.judged.items())
            if not isinstance(n, int) or n < 1
        )
        return tuple(out)


def grid_key(row: object) -> tuple[str, int, int] | None:
    """The (attempt, shard, shards) leg a matrix row or an artifact's meta names, or None for no leg.

    An unsharded row names no shard, which is shard 1 of 1: the grid is the
    denominator either way.
    """
    if not isinstance(row, dict) or not isinstance(row.get('attempt'), str | int):
        return None
    try:
        shard, shards = int(row.get('shard', 1)), int(row.get('shards', 1))
    except TypeError, ValueError:
        return None
    if not 1 <= shard <= shards:
        return None
    return (str(row['attempt']), shard, shards)


def refusals(refused: object, out: list[str]) -> tuple[Refusal, ...]:
    """R5: REFUSED as the {dir, reason} objects its producer writes, or no refusal and a reason."""
    if refused in (None, '', []):
        return ()
    if not isinstance(refused, list) or not all(
        isinstance(r, dict) and isinstance(r.get('dir'), str) and isinstance(r.get('reason'), str)
        for r in refused
    ):
        out.append(
            f'the refusal list reads {said(refused)}, not the {{dir, reason}} objects the plan '
            'job writes, so what this week left out cannot be named.'
        )
        return ()
    return tuple(Refusal(dir=r['dir'], reason=r['reason']) for r in refused)


def planned(grid: object, out: list[str]) -> frozenset[tuple[str, int, int]]:
    """The planned grid of GRID's matrix rows, or an empty grid and a reason."""
    if not isinstance(grid, list) or not grid:
        out.append(
            f'the planned grid reads {said(grid)}, so no matrix row says what this week was to run.'
        )
        return frozenset()
    keys, bad = [], []
    for row in grid:
        key = grid_key(row)
        if key is None:
            bad.append(said(row))
        else:
            keys.append(key)
    if bad:
        out.append(f'the planned grid holds {sorted(bad)}, which name no attempt and shard.')
    twice = sorted({leg(*k) for k in keys if keys.count(k) > 1})
    if twice:
        out.append(f'the planned grid plans {twice} more than once.')
    return frozenset(keys)


def reconcile(
    artifacts: object, grid: frozenset[tuple[str, int, int]], sha: object, out: list[str]
) -> list[dict]:
    """R1 and R2: the artifacts whose leg is a member of GRID, each reconciled once and measured at SHA."""
    rows = artifacts if isinstance(artifacts, list) else []
    if not isinstance(artifacts, list):
        out.append(f'the artifacts of this week read {said(artifacts)}, not a list of them.')
    seen: dict[tuple[str, int, int], int] = {}
    kept = []
    for art in rows:
        meta = art.get('meta') if isinstance(art, dict) else None
        key = grid_key(meta)
        if key is None:
            out.append(f'an artifact records {said(meta)}, which names no attempt and shard of it.')
            continue
        if key not in grid:
            out.append(f'an artifact arrived for {leg(*key)}, which this week never planned.')
            continue
        seen[key] = seen.get(key, 0) + 1
        if seen[key] > 1:
            out.append(f'{leg(*key)} arrived {seen[key]} times, so which of them ran is unknown.')
            continue
        if meta.get('sha') != sha:
            out.append(
                f'{leg(*key)} records commit {said(meta.get("sha"))}, not the '
                f'{said(sha)} the plan job prepared.'
            )
            continue
        kept.append({'key': key, 'meta': meta, 'result': art.get('result')})
    for key in sorted(grid - set(seen)):
        out.append(f'{leg(*key)} was planned and no artifact of it arrived.')
    return kept


def module_rows(kept: list[dict], out: list[str]) -> dict[str, list[tuple[tuple, dict]]]:
    """Each reported module's rows, keyed by its directory, from the reconciled artifacts' results."""
    found: dict[str, list[tuple[tuple, dict]]] = {}
    for art in kept:
        rows = (art['result'] or {}).get('modules') if isinstance(art['result'], dict) else None
        if not isinstance(rows, list) or not rows:
            out.append(
                f'{leg(*art["key"])} names no module of its own, so what it covered is unknown.'
            )
            continue
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get('dir'), str):
                out.append(
                    f'{leg(*art["key"])} holds a module row {said(row)} naming no directory.'
                )
                continue
            found.setdefault(row['dir'].rstrip('/') or '.', []).append((art['key'], row))
    return found


def counted(rows: list[tuple[tuple, dict]], out: list[str], where: str) -> int:
    """R4: the mutants a test judged across ROWS, with a row that is no report refused.

    Every counter the merge reports is required, not just the two judged ones: a
    row missing one of them is a module that was never reported, and a sum over
    it would read as a measured zero.
    """
    total = 0
    for key, row in rows:
        values = [row.get(c) for c in REPORTED]
        if not all(isinstance(v, int) and not isinstance(v, bool) and v >= 0 for v in values):
            out.append(
                f'module `{where}` of {leg(*key)} counts {said(dict(zip(REPORTED, values, strict=True)))}, '
                'which is unknown rather than zero.'
            )
            continue
        total += sum(row[c] for c in JUDGED)
    return total


def observed_ok(module: str, status: object, out: list[str]) -> bool:
    """R6's module half: MODULE's run ended in a success the host itself saw."""
    if status == OBSERVED_SUCCESS:
        return True
    out.append(
        f'module `{said(module)}` carries the host-observed status {said(status)}, so no result of '
        'it is a measurement.'
    )
    return False


def ledger_ok(module: str, led: object, out: list[str]) -> bool:
    """R7's outcomes and R8: every pass of MODULE was judged, against a profile Go's grammar parsed whole.

    LED is the supervisor ledger of that module as the host captured it, folded
    across its shards: {passes: N, rows: [(ordinal, outcome)], cover: (state, mode)}.
    One terminal row per ordinal of 1..N is gremlins-merge.read_ledger's to refuse
    and fold_ledgers' to preserve, so the ordinal arms below only answer for a
    ledger that reached here unfolded.
    """
    before = len(out)
    rows = led.get('rows') if isinstance(led, dict) else None
    want = led.get('passes') if isinstance(led, dict) else None
    if not isinstance(want, int) or want < 1 or not isinstance(rows, list):
        out.append(
            f'module `{said(module)}` records {said(led)} outside its container, not the pass '
            'count and outcomes a supervisor ledger holds.'
        )
        return False
    terminal: dict[int, list[str]] = {}
    for row in rows:
        if not (isinstance(row, (list, tuple)) and len(row) == 2 and isinstance(row[0], int)):
            out.append(f'module `{said(module)}` records a ledger row {said(row)} naming no pass.')
            continue
        terminal.setdefault(row[0], []).append(str(row[1]))
    for n in range(1, want + 1):
        got = terminal.get(n, [])
        if len(got) != 1:
            out.append(
                f'module `{said(module)}` pass {n} reached {len(got)} terminal outcome(s) '
                f'{sorted(got)}, not the one a pass has.'
            )
        elif got[0] != MEASURED_OUTCOME:
            out.append(
                f'module `{said(module)}` pass {n} ended {said(got[0])}, so the mutants of that '
                'pass were never judged.'
            )
    for n in sorted(n for n in terminal if not 1 <= n <= want):
        out.append(f'module `{said(module)}` records pass {n} past the {want} its run undertook.')
    cover = led.get('cover')
    state, mode = cover if isinstance(cover, (list, tuple)) and len(cover) == 2 else (None, None)
    if state not in COVER_PARSED or mode not in COVER_MODES:
        out.append(
            f'module `{said(module)}` scored against a profile its run read as {said(state)} in '
            f"mode {said(mode)}, so its coverage did not come from one Go's grammar parsed whole."
        )
    return len(out) == before


def owning_module(name: str, modules: set[str]) -> str | None:
    """The module of MODULES whose directory holds NAME, or None for a file in none of them."""
    for m in sorted(modules, key=len, reverse=True):
        if m == '.' or name.startswith(f'{m}/'):
            return m
    return None


def observed_files(kept: list[dict], modules: set[str], out: list[str]) -> None:
    """R6's identity half: every file a reconciled artifact judged belongs to a module of MODULES.

    A mutant whose file belongs to no module the host observed completing is an
    observation of nothing, so it refuses rather than reaching a publisher.
    """
    for art in kept:
        result = art['result'] if isinstance(art['result'], dict) else {}
        for fe in result.get('files') or []:
            name = (fe or {}).get('file_name') or ''
            if owning_module(name, modules) is None:
                out.append(
                    f'{leg(*art["key"])} judged mutants of `{said(name)}`, which belongs to no '
                    'module whose run the host saw complete.'
                )


def mint(
    *,
    repo: str,
    sha: object,
    expected: object,
    refused: object,
    grid: object,
    artifacts: object,
    observed: object,
    ledgers: object,
) -> Measurement:
    """REPO's record for this week, or one Unmeasured carrying every reason it is not one.

    SHA, EXPECTED and REFUSED are the plan job's own GITHUB_OUTPUT values, GRID the
    shard job's matrix rows, ARTIFACTS one {meta, result} pair per artifact found on
    disk, OBSERVED each module's host-observed container status and LEDGERS each
    module's supervisor ledger. Every one of them is a host write outside the mounts
    a measured container receives, which is why no field of the record has a
    measured process for its only witness.
    """
    out: list[str] = []
    want = planned(grid, out)
    kept = reconcile(artifacts, want, sha, out)
    found = module_rows(kept, out)
    names = expected if isinstance(expected, (list, tuple, set, frozenset)) else ()
    modules = {str(m).rstrip('/') or '.' for m in names}
    if not modules:
        out.append(
            f'the plan job named {said(expected)} as the expected module set, so nothing shows '
            'what this week covers.'
        )
    for d in sorted(set(found) - modules):
        out.append(f'module `{said(d)}` reported a result and this week never expected it.')
    for d in sorted(modules - set(found)):
        out.append(f'module `{said(d)}` was expected and reported no result.')
    for a in sorted({a for a, _, _ in want}):
        reported = {d for d, rows in found.items() if any(key[0] == a for key, _ in rows)}
        out.extend(
            f'attempt {said(a)} reported no result for module `{said(d)}`.'
            for d in sorted((modules & set(found)) - reported)
        )
    judged = {}
    for m in sorted(modules & set(found)):
        rows = sorted(found[m], key=lambda pair: pair[0])
        if not observed_ok(m, (observed or {}).get(m), out):
            continue
        if not ledger_ok(m, (ledgers or {}).get(m), out):
            continue
        # R4 holds per attempt, its shards folded: an attempt that judged none of
        # a module's mutants measured that module in name only, whatever its
        # siblings did, so the week's total is no answer for it.
        by_attempt: dict[str, list[tuple[tuple, dict]]] = {}
        for key, row in rows:
            by_attempt.setdefault(key[0], []).append((key, row))
        counts = {a: counted(rs, out, said(m)) for a, rs in sorted(by_attempt.items())}
        judged[m] = sum(counts.values())
        if thin := sorted(a for a, n in counts.items() if n < 1):
            out.extend(
                f'module `{said(m)}` judged no mutant in attempt {said(a)}, so its directory name '
                'is all that shows that attempt measured it.'
                for a in thin
            )
            continue
        if judged[m] < 1:
            out.append(
                f'module `{said(m)}` judged no mutant, so its directory name is all that shows it '
                'was measured.'
            )
    observed_files(kept, set(judged), out)
    arrived = {art['key'] for art in kept}
    whole = {a for a, _, _ in want if not {k for k in want if k[0] == a} - arrived}
    refusal = refusals(refused, out)
    out.extend(
        f'module `{said(r.dir)}` was refused before it ran, so this week measures less than the '
        f'repository: {said(r.reason)}'
        for r in refusal
    )
    if out:
        raise Unmeasured(out, attempts=len(whole))
    return Measurement(
        repo=repo,
        sha=str(sha),
        expected=frozenset(modules),
        grid=want,
        judged=MappingProxyType(judged),
        attempts=len(whole),
    )


def read_doc(path: Path) -> object:
    """PATH's JSON document, or None when nothing readable is there."""
    try:
        return json.loads(path.read_text())
    except OSError, ValueError:
        return None


def fold_states(states: object, out: dict[str, str]) -> None:
    """Fold one run job's module state record into OUT, the host-observed status per module.

    A module is a success only where every shard that ran it saw it end whole:
    the state record is the host's own, written by the run step outside the
    container, and the shards of one module are halves of the same measurement.
    """
    rows = states.get('modules') if isinstance(states, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not (isinstance(row, dict) and isinstance(row.get('module'), str)):
            continue
        state = row.get('state')
        status = OBSERVED_SUCCESS if state == RAN_WHOLE else said(state)
        if out.get(row['module'], OBSERVED_SUCCESS) == OBSERVED_SUCCESS:
            out[row['module']] = status


def fold_ledgers(legs: list[object]) -> object:
    """One module's supervisor ledgers across its shards, as one pass sequence.

    Each shard numbers its own passes from 1, so the fold renumbers them and
    counts what it renumbered: which shard a pass belonged to is the merge's
    business. Each leg's declared `#passes` is not carried, because
    gremlins-merge.read_ledger already held that leg to it, so the folded ledger
    holds one terminal row per ordinal of 1..len(rows) by construction and what
    the record is left to decide is each pass's outcome and the cover state. A
    leg that carries no ledger is returned as it stands, so the reason names what
    the leg recorded instead.
    """
    for leg in legs:
        if not (isinstance(leg, dict) and isinstance(leg.get('rows'), list)):
            return leg
    rows: list[tuple[int, str]] = []
    covers = [leg.get('cover') for leg in legs]
    for leg in legs:
        for row in leg['rows']:
            got = row[1] if isinstance(row, (list, tuple)) and len(row) == 2 else row
            rows.append((len(rows) + 1, got))
    bad = [
        c
        for c in covers
        if not (isinstance(c, (list, tuple)) and len(c) == 2 and c[0] in COVER_PARSED)
    ]
    return {'passes': len(rows), 'rows': rows, 'cover': bad[0] if bad else covers[0]}


def ledgers_of(artifacts: list[dict]) -> dict[str, object]:
    """Each module's supervisor ledger, as scripts/gremlins-merge.py carried it into its result."""
    legs: dict[str, list[object]] = {}
    for art in artifacts:
        result = art['result'] if isinstance(art['result'], dict) else {}
        for row in result.get('modules') or []:
            if isinstance(row, dict) and isinstance(row.get('dir'), str):
                legs.setdefault(row['dir'].rstrip('/') or '.', []).append(row.get('ledger'))
    return {d: fold_ledgers(got) for d, got in legs.items()}


def on_disk(artifacts_dir: Path, repo: str) -> dict:
    """mint()'s disk-read arguments for REPO's week under ARTIFACTS_DIR.

    One {meta, result} pair per artifact the run job uploaded, each module's
    host-observed container status from the state record that job wrote beside
    them, and each module's supervisor ledger as the merge carried it into the
    result. The badge, the call record and the cost history read the week from
    here, so one reading of the artifacts serves every publisher.
    """
    artifacts: list[dict] = []
    observed: dict[str, str] = {}
    for meta_path in sorted(artifacts_dir.rglob(META_NAME)) if artifacts_dir.is_dir() else []:
        meta = read_doc(meta_path)
        if not isinstance(meta, dict) or meta.get('repo') != repo:
            continue
        artifacts.append(
            {'meta': meta, 'result': read_doc(meta_path.parent / RESULT_NAME), 'where': meta_path}
        )
        fold_states(read_doc(meta_path.parent / STATES_NAME), observed)
    return {'artifacts': artifacts, 'observed': observed, 'ledgers': ledgers_of(artifacts)}
