#!/usr/bin/env python3
"""Render a repo's weekly gremlins attempts into its tracker issue body.

Reads each attempt's gremlins-out.json under --artifacts-dir and prints the new
body on stdout, diagnostics on stderr. Only the `<!-- gremlins-data -->` and
`<!-- live-mutants -->` sentinel blocks are replaced, so notes outside them
survive; the sentinel and history mechanics are trackerlib's.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

import measurement
import mutation_cost
import owner
import trackerlib
import workflow_commands
import yaml

_spec = importlib.util.spec_from_file_location(
    'gremlins_merge', Path(__file__).with_name('gremlins-merge.py')
)
gremlins_merge = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gremlins_merge)

MAX_LIVE_MUTANTS_INLINE = 50  # cap; remainder goes to artifact link
REGRESSION_THRESHOLD_PCT = 5.0  # mean drops > 5% below rolling-mean → flag
HISTORY_SENTINEL = 'gremlins-data'
CENTRAL_CONFIG = Path(__file__).resolve().parent.parent / 'configs' / 'gremlins.yaml'

# Every gremlins v0.8.0 mutator type and whether it runs when the config leaves
# it out (internal/configuration/mutantenabled.go).
GREMLINS_MUTATORS = {
    'arithmetic-base': True,
    'conditionals-boundary': True,
    'conditionals-negation': True,
    'increment-decrement': True,
    'invert-assignments': False,
    'invert-bitwise': False,
    'invert-bwassign': False,
    'invert-logical': False,
    'invert-loopctrl': False,
    'invert-negatives': True,
    'remove-self-assignments': False,
}
DEFAULT_MUTATORS = frozenset(t for t, on in GREMLINS_MUTATORS.items() if on)


class Yaml12Loader(yaml.SafeLoader):
    """A SafeLoader that resolves only YAML 1.2 booleans, as gremlins' yaml.v3 does.

    PyYAML follows YAML 1.1 (https://yaml.org/type/bool.html), where yes, no, on and
    off are bools too; gremlins reads them as strings, so `enabled: yes` leaves a type off.
    """


Yaml12Loader.yaml_implicit_resolvers = {
    first: [(tag, rx) for tag, rx in resolvers if tag != 'tag:yaml.org,2002:bool']
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
Yaml12Loader.add_implicit_resolver(
    'tag:yaml.org,2002:bool', re.compile(r'^(?:true|True|TRUE|false|False|FALSE)$'), list('tTfF')
)


def load_config(text: str) -> object:
    """A .gremlins.yaml parsed with the booleans gremlins reads; raises yaml.YAMLError."""
    return yaml.load(text, Loader=Yaml12Loader)  # noqa: S506 - a SafeLoader subclass


def enabled_mutators(config: object) -> frozenset[str]:
    """The mutator types gremlins v0.6.0 runs under a parsed .gremlins.yaml.

    gremlins reads only the top-level `mutants.<type>.enabled` key
    (configuration.MutantTypeEnabledKey). A type with no enabled value (absent or null)
    keeps its default; any other non-bool reads as off.
    """
    mutants = config.get('mutants') if isinstance(config, dict) else None
    mutants = mutants if isinstance(mutants, dict) else {}
    on = set()
    for name, default in GREMLINS_MUTATORS.items():
        entry = mutants.get(name)
        value = entry.get('enabled') if isinstance(entry, dict) else None
        if value is True or (value is None and default):
            on.add(name)
    return frozenset(on)


def mutators_label(enabled: frozenset[str]) -> str:
    """One space-free word naming a mutator set: the History table's Mutators cell."""
    if enabled == frozenset(GREMLINS_MUTATORS):
        return 'all'
    if enabled == DEFAULT_MUTATORS:
        return 'default'
    return '+'.join(sorted(enabled)) or 'none'


def readable(raw: str) -> object:
    """RAW as the JSON document it should be, or RAW itself for the record to refuse."""
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


def mutant_key(m: dict) -> tuple:
    """Stable identifier for a mutant across runs.

    Gremlins JSON layout (v0.6): a mutant entry looks like:
        {"mutator_name": "...", "type": "CONDITIONALS_BOUNDARY", "status": "LIVED",
         "position": {"file": "...", "row": ..., "column": ...},
         "current_token": ">", "new_token": ">="}

    Older versions used "relative_position" / different key names; we read both
    so the script tolerates schema drift.
    """
    pos = m.get('position') or m.get('relative_position') or {}
    return (
        m.get('file') or pos.get('file'),
        pos.get('row') or pos.get('line'),
        pos.get('column') or pos.get('col'),
        m.get('type') or m.get('mutator') or m.get('mutator_name'),
    )


def mutant_label(m: dict) -> str:
    pos = m.get('position') or m.get('relative_position') or {}
    row = pos.get('row') or pos.get('line') or '?'
    typ = m.get('type') or m.get('mutator') or m.get('mutator_name') or '?'
    # gremlins v0.6.0's JSON carries no before/after tokens; only render the
    # arrow when an older/richer schema supplies them.
    cur = m.get('current_token') or m.get('token_old')
    new = m.get('new_token') or m.get('token_new')
    if cur and new:
        return f'L{row} — {typ}: `{cur}` → `{new}`'
    return f'L{row} — {typ}'


def file_of(m: dict) -> str:
    pos = m.get('position') or m.get('relative_position') or {}
    return m.get('file') or pos.get('file') or '(unknown)'


def safe_div(a: float, b: float) -> float:
    return (a / b) if b else 0.0


def badge_color(efficacy: float) -> str:
    """Shields color for a mutation efficacy (kill rate, 0..100).

    Bands are tuned lower than coverage: a healthy suite kills most but rarely
    all runnable mutants (equivalent mutants form a noise floor), so 75%+ is
    strong and 85%+ is excellent.
    """
    if efficacy >= 85:
        return 'brightgreen'
    if efficacy >= 75:
        return 'green'
    if efficacy >= 50:
        return 'yellow'
    if efficacy >= 30:
        return 'orange'
    return 'red'


def load_run(path: Path):
    """Parse one gremlins `--output` JSON into (mutants, summary).

    gremlins v0.6.0 layout:
        {"go_module": ..., "test_efficacy": 81.8, "mutations_coverage": 78.5,
         "mutants_total": 11, "mutants_killed": 9, "mutants_lived": 2,
         "mutants_not_viable": 0, "mutants_not_covered": 3,
         "files": [{"file_name": "calc.go",
                    "mutations": [{"type": "...", "status": "LIVED",
                                   "line": 10, "column": 11}]}]}

    Returns None for anything that isn't a real gremlins result (e.g. the
    {"gremlins_error": true} marker the workflow writes when a run fails, or a
    truncated/invalid file). The discriminator is the presence of the "files"
    key — present on every genuine result, absent on the error marker. Skipped
    runs don't count toward `attempts`, so a repo whose every attempt errored
    publishes nothing instead of a misleading 0%.

    Each mutation is normalised to the shape the rest of this module already
    expects ({"status", "type", "position": {"file", "row", "column"}}) so the
    cross-run bucketing in aggregate() is unchanged. Per-run efficacy and
    coverage are read straight from gremlins' own top-level fields rather than
    recomputed, so the numbers always match what gremlins reports.
    """
    try:
        with open(path) as fp:
            data = json.load(fp)
    except json.JSONDecodeError, FileNotFoundError:
        return None
    return parse_run(data)


def module_policies(data: dict) -> list[str]:
    """Each `<dir>=<policy>` of a merged result's module rows, or the attempt's own identifier
    alone for a result that names no module."""
    rows = data.get('modules')
    if (
        isinstance(rows, list)
        and rows
        and all(
            isinstance(r, dict)
            and isinstance(r.get('dir'), str)
            and isinstance(r.get('timeout_policy'), str)
            for r in rows
        )
    ):
        return [f'{r["dir"]}={r["timeout_policy"]}' for r in rows]
    return [data.get('timeout_policy') or 'suite-product']


def policy_of_attempts(summaries: list[dict]) -> str:
    """The week's one-word timeout-policy identifier.

    The attempts' own when they share one, else a histogram of the COMPLETE
    per-attempt mappings, each counted: counting every module's policy on its own
    makes the attempt sets [AA, BB, AA] and [AB, BA, AA] one token, though their
    attempt means are built from different runs. An attempt that maps no module at
    all cannot join the histogram, and measurement.mint refuses that week too.
    """
    if len({s['timeout_policy'] for s in summaries}) == 1:
        return summaries[0]['timeout_policy']
    mappings = [tuple(sorted(dict.fromkeys(s['module_policies']))) for s in summaries]
    if not all(m and all('=' in pair for pair in m) for m in mappings):
        return gremlins_merge.mixture(['unmapped'])
    counts = Counter(mappings)
    return gremlins_merge.mixture(
        [','.join(m) if n == 1 else f'{",".join(m)}x{n}' for m, n in counts.items()]
    )


def module_modes(data: dict, attempt_mode: str) -> list[tuple[str, str]]:
    """Each (dir, mode) of a merged result's module rows, a row naming none taking ATTEMPT_MODE."""
    return [
        (r['dir'], r.get('mode') or attempt_mode)
        for r in data.get('modules') or []
        if isinstance(r, dict) and isinstance(r.get('dir'), str)
    ]


def file_mode(name: str, modes: list[tuple[str, str]], attempt_mode: str) -> str:
    """The mode the module holding merged file NAME ran in, else the attempt's own.

    gremlins-merge.py prefixes every file outside the root with its module's dir,
    and a nested module's files are its own, so the longest dir matching wins.
    """
    for dir_, mode in sorted(modes, key=lambda d: (d[0] == '.', -len(d[0]))):
        if dir_ == '.' or name.startswith(f'{dir_}/'):
            return mode
    return attempt_mode


def parse_run(data: object):
    """load_run's parse of an already-read document."""
    if not isinstance(data, dict) or 'files' not in data:
        return None

    # gremlins-merge.py's attempt mode; absent reads as per-package.
    attempt_mode = data.get('mode') or 'per-package'
    modes = module_modes(data, attempt_mode)
    muts = []
    for fe in data.get('files') or []:
        fname = fe.get('file_name')
        mode = file_mode(fname or '', modes, attempt_mode)
        for m in fe.get('mutations') or []:
            muts.append(
                {
                    'status': (m.get('status') or '').upper().replace(' ', '_'),
                    'type': m.get('type'),
                    'position': {'file': fname, 'row': m.get('line'), 'column': m.get('column')},
                    'mode': mode,
                }
            )
    summary = {
        'efficacy': float(data.get('test_efficacy') or 0.0),
        'mutant_coverage': float(data.get('mutations_coverage') or 0.0),
        'killed': int(data.get('mutants_killed') or 0),
        'lived': int(data.get('mutants_lived') or 0),
        'not_covered': int(data.get('mutants_not_covered') or 0),
        'not_viable': int(data.get('mutants_not_viable') or 0),
        'total': int(data.get('mutants_total') or 0),
        'mode': attempt_mode,
        'module_modes': modes,
        # The budget a mutant ran under (gremlins-merge.py). Absent is a run
        # from before the word existed, whose mutants were bounded by the whole
        # suite's own product.
        'timeout_policy': data.get('timeout_policy') or 'suite-product',
        'module_policies': module_policies(data),
    }
    return muts, summary


def aggregate(attempt_files: list[Path | dict]) -> dict:
    """Cross-reference mutants across N runs.

    Each attempt is its gremlins-out.json, or the document merge_shards made
    from its shards.

    Returns a dict with:
        attempts:        N
        per_attempt:     [{killed, lived, not_covered, ...} for each run]
        efficacy_mean:   float (0..100)
        efficacy_stddev: float
        mutant_coverage_mean: float
        live_buckets:    {lived_count: [mutant detail, ...]}
        live_count:      every mutant that LIVED in at least one run
        killed_and_lived: mutants KILLED and LIVED in runs of one mode
        mode_split:      mutants KILLED in the runs of one mode, LIVED in another's
        run_modes:       each run's mode, in the order the runs were read
    """
    runs = []  # list of normalised mutant lists, one per parseable attempt
    summaries = []  # gremlins' own per-attempt efficacy/coverage/counts
    for f in attempt_files:
        loaded = parse_run(f) if isinstance(f, dict) else load_run(f)
        if loaded is None:
            continue
        muts, summary = loaded
        runs.append(muts)
        summaries.append(summary)

    if not runs:
        return {
            'attempts': 0,
            'per_attempt': [],
            'efficacy_mean': 0.0,
            'efficacy_stddev': 0.0,
            'mutant_coverage_mean': 0.0,
            'live_buckets': {},
            'live_count': 0,
            'n_runs': 0,
            'mode': 'per-package',
            'timeout_policy': 'suite-product',
            'timed_out': 0,
            'errored': 0,
            'killed_and_lived': 0,
            'mode_split': 0,
            'lived_unjudged': 0,
            'run_modes': [],
        }

    # Per-run figures come straight from gremlins' own top-level fields, so the
    # rolling history matches what gremlins reports. Note what those fields do
    # NOT include: gremlins counts `mutants_total` as killed+lived+not_viable and
    # computes efficacy as killed/(killed+lived), so a TIMED OUT or ERRORED mutant
    # is in `files[]` but in neither side of the fraction (gremlins internal/report).
    per_attempt = []
    for s in summaries:
        per_attempt.append(
            {
                'killed': s['killed'],
                'lived': s['lived'],
                'not_covered': s['not_covered'],
                'not_viable': s['not_viable'],
                'runnable': s['killed'] + s['lived'],
                'efficacy': round(s['efficacy'], 1),
                'mutant_coverage': round(s['mutant_coverage'], 1),
            }
        )

    efficacies = [a['efficacy'] for a in per_attempt]
    eff_mean = round(statistics.mean(efficacies), 1)
    eff_stddev = round(statistics.pstdev(efficacies), 1) if len(efficacies) > 1 else 0.0
    cov_mean = round(statistics.mean([a['mutant_coverage'] for a in per_attempt]), 1)

    by_key: dict[tuple, dict] = {}
    for run in runs:
        for m in run:
            k = mutant_key(m)
            if k not in by_key:
                by_key[k] = {'statuses': [], 'modes': [], 'detail': m}
            by_key[k]['statuses'].append((m.get('status') or '').upper())
            by_key[k]['modes'].append(m['mode'])

    # Bucket every mutant that LIVED at least once by its lived-frequency.
    # Rare flakes (LIVED 1/N) are the most actionable — a test that USUALLY
    # catches a mutant but occasionally doesn't is a flaky-test signal worth
    # surfacing prominently. Solid gaps (LIVED N/N) are also reported but
    # are the "known gap" tier.
    n_runs = len(runs)
    live_buckets: dict[int, list[dict]] = {i: [] for i in range(1, n_runs + 1)}
    for entry in by_key.values():
        statuses = entry['statuses']
        lived_count = sum(1 for s in statuses if s == 'LIVED')
        if lived_count >= 1:
            entry['detail']['_lived_count'] = lived_count
            entry['detail']['_runs_seen'] = len(statuses)
            # A verdict is confirmed only where every required attempt judged it;
            # what the others observed is the rest of the evidence.
            entry['detail']['_judged'] = sum(1 for s in statuses if s in ('KILLED', 'LIVED'))
            entry['detail']['_observed'] = dict(sorted(Counter(statuses).items()))
            if split := mode_split(entry):
                entry['detail']['_mode_split'] = split
            live_buckets[lived_count].append(entry['detail'])

    # Each identity's observed status SET, not just how often it lived: the
    # disagreement warning asserts a KILLED verdict, which only a KILLED among
    # them shows. One that lived once and was never judged again disagrees with
    # nothing.
    killed_and_lived = 0
    split_count = 0
    lived_unjudged = 0
    for entry in by_key.values():
        seen = set(entry['statuses'])
        if 'LIVED' not in seen:
            continue
        if '_mode_split' in entry['detail']:
            split_count += 1
        elif 'KILLED' in seen:
            killed_and_lived += 1
        elif seen - {'LIVED'} or len(entry['statuses']) < n_runs:
            lived_unjudged += 1

    total_live = sum(len(v) for v in live_buckets.values())
    # A mutant that timed out in any attempt is one the week could not judge:
    # gremlins leaves it out of both the numerator and the denominator, so the
    # score is silent about it and the count is what says it was measured.
    timed_out = sum(1 for e in by_key.values() if 'TIMED_OUT' in e['statuses'])
    # v0.8.0's ERRORED is the other verdict the week never got, and gremlins
    # leaves it out of the same fraction, so it needs the same count beside it.
    errored = sum(1 for e in by_key.values() if 'ERRORED' in e['statuses'])
    modes = {s['mode'] for s in summaries}

    return {
        'attempts': len(runs),
        'per_attempt': per_attempt,
        'efficacy_mean': eff_mean,
        'efficacy_stddev': eff_stddev,
        'mutant_coverage_mean': cov_mean,
        'live_buckets': live_buckets,  # {lived_count: [mutant detail, ...]}
        'live_count': total_live,
        'n_runs': n_runs,
        'mode': modes.pop() if len(modes) == 1 else 'mixed',
        'timeout_policy': policy_of_attempts(summaries),
        'timed_out': timed_out,
        'errored': errored,
        'killed_and_lived': killed_and_lived,
        'mode_split': split_count,
        'lived_unjudged': lived_unjudged,
        'run_modes': [run_mode(s) for s in summaries],
    }


def mode_split(entry: dict) -> dict[str, list[str]] | None:
    """The modes a mutant was KILLED in and the ones it LIVED in, when no mode saw both.

    A mutant only another package's test kills dies under integration and lives
    under per-package on every run, so a disagreement that crosses modes is the
    modes measuring different things; one inside a mode is a flaky verdict.
    """
    verdicts: dict[str, set[str]] = defaultdict(set)
    for status, mode in zip(entry['statuses'], entry['modes'], strict=True):
        if status in ('KILLED', 'LIVED'):
            verdicts[mode].add(status)
    if any(len(v) > 1 for v in verdicts.values()):
        return None
    split = {s: sorted(mode for mode, v in verdicts.items() if s in v) for s in ('KILLED', 'LIVED')}
    return split if split['KILLED'] and split['LIVED'] else None


def run_mode(summary: dict) -> str:
    """One run's mode, with each module's own when its modules ran more than one."""
    if summary['mode'] != 'mixed':
        return summary['mode']
    return 'mixed (' + ', '.join(f'{d}={m}' for d, m in summary['module_modes']) + ')'


HEADER_TPL = """# Gremlins mutation testing tracker

Auto-updated weekly by [`{ci}/.github/workflows/weekly-gremlins.yaml`](https://github.com/{ci}/blob/main/.github/workflows/weekly-gremlins.yaml).
Last update: {week_ending}

**This week**: {eff_mean}% efficacy (±{eff_stddev}% across {attempts} runs), {cov_mean}% mutant coverage. {live_count} live mutant{plural}.
{trend_line}{caution_lines}
## Rolling 12-week history
"""

UNMEASURED_TPL = """# Gremlins mutation testing tracker

Auto-updated weekly by [`{ci}/.github/workflows/weekly-gremlins.yaml`](https://github.com/{ci}/blob/main/.github/workflows/weekly-gremlins.yaml).
Last update: {week_ending}

**This week is not a measurement of the whole repository**, so it publishes no score and the history below is unchanged:
{reason_lines}
## Rolling 12-week history
"""

HISTORY_HEADER = """| Run (UTC) | Mean efficacy | Stddev | Mutant coverage | Live mutants | Δ efficacy | Mode | Mutators | Timeout policy | Timed out | Errored |
|---|---|---|---|---|---|---|---|---|---|---|"""

LIVE_BLOCK_TPL = """## Current live mutants{header_suffix}
<!-- live-mutants -->
{confirmed_block}{flaky_block}{overflow_block}
<!-- /live-mutants -->"""

LIVE_DETAILS_TPL = """<details>
<summary>{summary} — {count}</summary>

{body}

</details>
"""

LEGEND = """## How to read

- **Mean efficacy**: % of KILLED over KILLED + LIVED mutants, averaged across the N runs; TIMED OUT and ERRORED mutants count in neither
- **Stddev**: variance across runs — high stddev (>3%) signals flaky tests
- **Mutant coverage**: % of mutants reached by the test suite (test depth)
- **Mode**: `per-package` runs each mutant against its own package's tests;
  `integration` runs the whole module's suite with coverage credited across
  packages. The weekly run plan picks integration when its measured cost fits
  a quarter of the job's time cap, and its mode binds every run of that week;
  a module the plan did not size runs per-package on every run. A row marked
  as switched starts a new baseline, so its score jump is expected.
- **Mutators**: the gremlins mutator types the week ran: `all` eleven,
  gremlins' `default` five, or the enabled types joined by `+`. Rows from
  before this column ran `default`. A row marked as switched starts a new
  baseline, so its score shift is expected.
- **Timeout policy**: the time budget each mutant ran under. `min<seconds>` or
  `suite` is the floor under it, `coef<n>` the multiple of its pass's measured
  test time. Rows from before this column ran `suite-product`. A row marked as
  switched starts a new baseline, so its score shift is expected.
- **Timed out**: mutants that ran out of time in at least one attempt. gremlins
  counts them in neither side of the efficacy fraction, so the score says
  nothing about them and a rise here is a budget problem, not a suite one.
- **Errored**: mutants gremlins could not judge in at least one attempt, either
  because it failed to apply the mutation or because the test run reached no
  verdict. It counts them in neither side of the efficacy fraction either, so a
  rise here is a measurement fault rather than a suite one. An empty cell is a
  week measured before this column existed, not a week without them.

The "Current live mutants" section is bucketed by **how many of the N runs the
mutant LIVED in** (N = attempts that week, normally 3):

- **Rare flake (1/N)**: a mutant your tests KILLED in every other run and let
  through in one. **Most actionable** — almost always means a flaky test that's
  not reliable. Open the section to see the file:line; expect to fix the test,
  not the production code.
- **Weakly flaky (k/N for 1<k<N)**: tests catch this mutant inconsistently.
  Less ideal than rare-flake but still worth investigating.
- **Solid gap (N/N)**: every run lets this mutant through. Either there's no
  test exercising the path, or the test asserts the wrong thing. Action: add a
  test or strengthen an existing assertion.
- **Unconfirmed**: it lived in some runs and the others never judged it — they
  timed out, reported NOT COVERED, or never reported it at all. The bullet
  carries what each run did observe. Nothing here says the suite catches it, so
  the first thing to fix is the budget or the run, not the test.
- **Mode difference**: the runs of one mode killed it and the runs of another
  let it live, which happens when only another package's test kills it:
  `integration` runs that test, `per-package` does not. It is not a flaky test;
  a test in the mutant's own package closes it in both modes.

The three frequency buckets count only identities every run judged, and none
whose verdicts differ only between modes, so "usually catches it" is never said
over fewer verdicts than runs.

The `mutation-regression` label is added when this week's mean efficacy drops
>5% below the rolling 12-week mean of the weeks run in the same mode with the
same mutators.

A ⚠️ line under "This week" means the number describes the measurement, not the
suite: either the attempts disagreed about which mutants survive (one verdict per
disagreement is false), or the score jumped to a flawless 100% from a week with
live mutants. Equivalent mutants are a permanent noise floor, so a reproducible
100% is not something a test suite can reach.

## Free-form notes

Add anything below — won't be touched by the auto-updater.
"""


def render_mutant_section(name: str, mutants: list[dict], cap: int) -> tuple[str, int]:
    """Group mutants by file, render as collapsible section. Returns (markdown, overflow_count)."""
    if not mutants:
        return '', 0
    # Group by file, sort within file by line.
    by_file: dict[str, list[dict]] = defaultdict(list)
    for m in mutants:
        by_file[file_of(m)].append(m)
    for f in by_file:
        by_file[f].sort(
            key=lambda m: (m.get('position') or m.get('relative_position') or {}).get('row') or 0
        )

    rendered = 0
    overflow = 0
    parts = []
    for file in sorted(by_file):
        if rendered >= cap:
            overflow += len(by_file[file])
            continue
        parts.append(f'### `{file}`')
        for m in by_file[file]:
            if rendered >= cap:
                overflow += 1
                continue
            parts.append(f'- {mutant_label(m)}')
            rendered += 1
        parts.append('')
    body = '\n'.join(parts).rstrip()
    return LIVE_DETAILS_TPL.format(summary=name, count=len(mutants), body=body), overflow


def live_label(n: int, n_runs: int, *, judged: bool) -> tuple[str, str]:
    """One live-mutant section's summary line and its `open` attribute.

    "Confirmed" belongs to an identity every required attempt judged. With one
    attempt silent about it — a timeout, NOT COVERED, or no report at all — a
    frequency over fewer verdicts than attempts is not one, so the section says
    that instead of calling the suite reliable.
    """
    if not judged:
        return (
            f'Unconfirmed — LIVED in {n} of {n_runs} runs and judged in fewer than all of them',
            ' open',
        )
    if n == n_runs:
        return f'Solid gap — LIVED in all {n_runs} runs (known coverage hole)', ''
    if n == 1:
        return f'Rare flake — LIVED in 1 of {n_runs} runs, KILLED in the others', ' open'
    return f'Weakly flaky — LIVED in {n} of {n_runs} runs, KILLED in the others', ''


def split_suffix(m: dict) -> str:
    """Which modes killed a mode-difference mutant and which let it live."""
    split = m['_mode_split']
    return f' — LIVED under {"/".join(split["LIVED"])}, KILLED under {"/".join(split["KILLED"])}'


def observed_suffix(m: dict) -> str:
    """What a mutant's attempts reported, for a verdict fewer than all of them judged."""
    got = m.get('_observed') or {}
    return (' — ' + ', '.join(f'{status} {n}' for status, n in got.items())) if got else ''


def render_bucketed_live_mutants(
    buckets: dict[int, list[dict]], n_runs: int, cap: int
) -> tuple[str, int]:
    """Render live mutants by what their attempts observed, rare-first.

    Each lived-count bucket splits in two: the identities every attempt judged,
    whose frequency is a measurement, and the ones it did not, which carry their
    own observed status counts instead. A mutant whose verdicts differ only
    between modes is in neither, and has its own section before the solid gaps.
    Within each section, group by file. The rare bucket takes priority for the
    cap budget since it is the most actionable signal.
    """
    overflow_total = 0
    remaining_cap = cap
    parts = []

    def section(label: str, open_attr: str, mutants: list[dict], suffix) -> None:
        nonlocal overflow_total, remaining_cap
        by_file: dict[str, list[dict]] = defaultdict(list)
        for m in mutants:
            by_file[file_of(m)].append(m)
        for f in by_file:
            by_file[f].sort(
                key=lambda m: (
                    (m.get('position') or m.get('relative_position') or {}).get('row') or 0
                )
            )

        body_parts = []
        for file in sorted(by_file):
            if remaining_cap <= 0:
                overflow_total += len(by_file[file])
                continue
            body_parts.append(f'### `{file}`')
            for m in by_file[file]:
                if remaining_cap <= 0:
                    overflow_total += 1
                    continue
                body_parts.append(f'- {mutant_label(m)}{suffix(m)}')
                remaining_cap -= 1
            body_parts.append('')

        body_md = '\n'.join(body_parts).rstrip()
        parts.append(
            f'<details{open_attr}>\n<summary>{label} — {len(mutants)}</summary>\n\n'
            f'{body_md}\n\n</details>\n'
        )

    # It was KILLED in some run, so it sits in a bucket below n_runs.
    split = [m for n in range(1, n_runs) for m in buckets.get(n) or [] if '_mode_split' in m]
    for n in range(1, n_runs + 1):
        if n == n_runs and split:
            section(
                'Mode difference — KILLED in the runs of one mode, LIVED in the runs of another',
                '',
                split,
                split_suffix,
            )
        for judged in (True, False):
            mutants = [
                m
                for m in buckets.get(n) or []
                if (m.get('_judged') == n_runs) is judged and '_mode_split' not in m
            ]
            if mutants:
                label, open_attr = live_label(n, n_runs, judged=judged)
                section(label, open_attr, mutants, (lambda _: '') if judged else observed_suffix)

    return '\n'.join(parts), overflow_total


def row_cell(cells: list[str], index: int, absent: str) -> str:
    """The first word of a history row's cell at index, or absent for an older row.

    An older row may carry its run marker at that index instead.
    """
    if len(cells) > index and not cells[index].startswith('<!--'):
        return cells[index].split()[0]
    return absent


def row_mode(cells: list[str]) -> str:
    """A history row's mode; a row without a Mode cell reads as per-package."""
    return row_cell(cells, 6, 'per-package')


def row_mutators(cells: list[str]) -> str:
    """A history row's mutator set; a row without a Mutators cell ran gremlins' defaults.

    configs/gremlins.yaml nested its mutants block under unleash until the
    Mutators column existed, so gremlins ran only its default types.
    """
    return row_cell(cells, 7, 'default')


def row_policy(cells: list[str]) -> str:
    """A history row's timeout policy; a row without the cell ran under the suite's product."""
    return row_cell(cells, 8, 'suite-product')


def switch_cell(now: str, before: str | None, expected: str) -> str:
    """A Mode, Mutators or Timeout policy cell, marking the week its value changed."""
    return now if before is None else f'{now} (switched from {before}; {expected})'


def measurement_cautions(
    agg: dict,
    prev_live_count: int | None,
    *,
    switched_from: str | None,
    mutators: str,
    mutators_from: str | None,
    policy_from: str | None,
) -> list[str]:
    """Lines warning that this week's number measures the harness, not the suite.

    Equivalent mutants make a reproducible 100% impossible, so two shapes are
    measurement failures: attempts disagreeing about which mutants survive, and a
    flawless week right after one with live mutants. prev_live_count is None when
    last week's count is unreadable, which silences the second shape;
    switched_from, mutators_from and policy_from, last week's mode, mutator set
    and timeout policy when they differ, replace it with a note.
    """
    lines = []
    if switched_from:
        lines.append(
            f'> 🔀 **Mode switched from {switched_from} to {agg["mode"]}.** The mutants run and '
            'the tests they run against changed, so a score jump this week is expected. The trend '
            'and the `mutation-regression` label compare only weeks run in the same mode.'
        )
    if mutators_from:
        lines.append(
            f'> 🔀 **Mutators switched from {mutators_from} to {mutators}.** gremlins ran other '
            'mutant types, so efficacy and mutant counts shift this week. The trend and the '
            '`mutation-regression` label compare only weeks run with the same mutators.'
        )
    if policy_from:
        lines.append(
            f'> 🔀 **Timeout policy switched from {policy_from} to {agg["timeout_policy"]}.** Each '
            'mutant ran under another time budget, so mutants that timed out before may be judged '
            'this week and the other way round. The trend and the `mutation-regression` label '
            'compare only weeks run under the same policy.'
        )
    n = agg['n_runs']
    unstable = agg['killed_and_lived']
    if n > 1 and unstable:
        lines.append(
            f'> ⚠️ **Verdicts disagree across attempts.** {unstable} mutant'
            f'{"" if unstable == 1 else "s"} came back LIVED in some of the {n} runs and KILLED in '
            'others, so one verdict per disagreement is false and the mean is partly noise. Either a '
            'flaky test, or cross-worker interference in the runner — gremlins workers share one '
            '`/tmp`, so a test bound to a fixed absolute path can delete a marker another worker is '
            'polling for (the weekly runner probes for that and drops to `--workers 1` when it '
            'reproduces). Equivalent mutants cannot all be killed, so a 100% attempt next to a '
            'survivor in another attempt is a measurement failure, not a perfect score.'
            + (
                f' The {n} runs ran {", ".join(agg["run_modes"])}.'
                if len(set(agg['run_modes'])) > 1
                else ''
            )
        )
    split = agg['mode_split']
    if n > 1 and split:
        lines.append(
            f'> 🔀 **Verdicts differ between modes.** The {n} runs ran '
            f'{", ".join(agg["run_modes"])}, and {split} mutant{"" if split == 1 else "s"} came '
            'back KILLED in the runs of one mode and LIVED in the runs of another. Integration mode '
            "runs every package's tests against a mutant and per-package mode only its own "
            "package's, so a mutant only another package's test kills lives under per-package: "
            'that is a mode difference, not a flaky test.'
        )
    unjudged = agg['lived_unjudged']
    if n > 1 and unjudged:
        lines.append(
            f'> ⚠️ **{unjudged} mutant{"" if unjudged == 1 else "s"} lived in some '
            f'attempts and {"was" if unjudged == 1 else "were"} judged in none of the '
            'others.** No attempt killed them: the rest timed out, came back NOT COVERED or '
            'never appeared, so the efficacy mean rests on fewer verdicts than the attempt '
            'count suggests. A mutant no attempt judged is unmeasured, not survived.'
        )
    if (
        agg['efficacy_mean'] >= 99.95
        and agg['live_count'] == 0
        and prev_live_count is not None
        and prev_live_count > 0
        and not switched_from
        and not mutators_from
        and not policy_from
    ):
        lines.append(
            f'> ⚠️ **A jump to 100% efficacy.** Last week reported {prev_live_count} live '
            'mutant(s) and this week reports none. Absent a change to the tests, that is evidence of '
            'a measurement failure rather than a fixed suite: equivalent mutants cannot all be '
            "killed. Check the run's per-attempt logs before believing the score."
        )
    return lines


def build_body(
    repo: str,
    week: str,
    agg: dict,
    run_url: str,
    existing: str,
    mutators: str,
    ci: str,
    reasons: list[str] | None = None,
) -> tuple[str, bool]:
    """Returns (new_body, regression_flag); mutators is this run's mutators_label and
    ci the <owner>/<name> of the ci whose weekly workflow the header links.

    REASONS, from Unmeasured.reasons, are why this week is no measurement of the
    whole repository: with any of them the body names them and carries no score,
    the history keeps last week's rows and no regression is claimed.
    """
    eff_mean = agg['efficacy_mean']
    eff_stddev = agg['efficacy_stddev']
    cov_mean = agg['mutant_coverage_mean']
    live_count = agg['live_count']

    new_row = f'| {week} | {eff_mean}% | ±{eff_stddev}% | {cov_mean}% | {live_count} |'
    run_id = trackerlib.run_id_of(run_url)
    history_rows = trackerlib.history_rows(existing, HISTORY_SENTINEL, run_id)
    mode = agg['mode']
    prev_mode = row_mode(history_rows[0]) if history_rows else mode
    switched_from = prev_mode if prev_mode != mode else None
    prev_mutators = row_mutators(history_rows[0]) if history_rows else mutators
    mutators_from = prev_mutators if prev_mutators != mutators else None
    policy = agg['timeout_policy']
    prev_policy = row_policy(history_rows[0]) if history_rows else policy
    policy_from = prev_policy if prev_policy != policy else None
    if reasons:
        # No row: a week whose modules did not all report has no score to roll
        # into the history, and last week's rows are the record that stands.
        inner = trackerlib.sentinel_inner(existing, HISTORY_SENTINEL)
        history_block = trackerlib.sentinel_block(
            HISTORY_SENTINEL, inner.strip('\n') if inner else HISTORY_HEADER
        )
    else:
        history_block = trackerlib.update_history_block(
            existing,
            HISTORY_SENTINEL,
            HISTORY_HEADER,
            new_row,
            run_id,
            after_delta=(
                switch_cell(mode, switched_from, 'score jump expected'),
                switch_cell(mutators, mutators_from, 'score shift expected'),
                switch_cell(policy, policy_from, 'score shift expected'),
                str(agg['timed_out']),
                str(agg['errored']),
            ),
        )

    # Only rows with this mode, mutator set and timeout policy feed the trend
    # and regression mean: each change runs other mutants or bounds them
    # differently, so a switch would read as a regression.
    history_means = [
        value
        for cells in history_rows
        if row_mode(cells) == mode
        and row_mutators(cells) == mutators
        and row_policy(cells) == policy
        and (value := trackerlib.percent_cell(cells, 1)) is not None
    ]

    # Live-mutant count (column 5) feeds the jump-to-100% caution, which names
    # LAST week. That one IS positional: rows are newest-first
    # (update_history_block inserts at 0), so read the first row or report
    # unknown. Collecting the counts into a list and reading [0] instead would
    # make an older week's number read as last week's every time the newest
    # row's cell failed to parse.
    prev_live_count = None
    if history_rows and len(history_rows[0]) >= 5:
        try:
            prev_live_count = int(history_rows[0][4])
        except ValueError:
            # The newest row states no readable count, so the caution stays
            # silent. Two shapes reach here: rows written before 2026-06-22
            # (da611ef) fused the efficacy delta into this cell ("1 +28.5%"),
            # and the cell split drops empty cells, so one blank column shifts
            # every later index.
            prev_live_count = None

    trend_line = trackerlib.trend_marker(eff_mean, history_means)
    cautions = measurement_cautions(
        agg,
        prev_live_count,
        switched_from=switched_from,
        mutators=mutators,
        mutators_from=mutators_from,
        policy_from=policy_from,
    )
    caution_lines = ('\n' + '\n'.join(cautions) + '\n') if cautions else '\n'

    live_block_inner, overflow = render_bucketed_live_mutants(
        agg['live_buckets'], agg['n_runs'], MAX_LIVE_MUTANTS_INLINE
    )
    overflow_block = (
        f'\n_… and {overflow} more in the [full report]({run_url}#artifacts)._\n'
        if overflow
        else ''
    )

    if not live_block_inner:
        # A week with no survivor still owes the mutants no attempt judged: a
        # TIMED OUT or ERRORED mutant sits in neither side of gremlins' fraction,
        # and a week the header refused never ran part of the repository, so
        # "every mutant killed" would claim a verdict the week never got.
        inner = 'None — every mutant killed by the test suite this week. 🎉'
        if reasons:
            inner = (
                'None lived in the part of the repository this week did measure. The header above '
                'names what it did not measure, so nothing here says the suite catches those '
                'mutants.'
            )
        elif agg['timed_out'] or agg['errored']:
            unjudged = []
            if agg['timed_out']:
                unjudged.append(f'{agg["timed_out"]} mutant(s) timed out')
            if agg['errored']:
                unjudged.append(f'{agg["errored"]} mutant(s) errored')
            inner = (
                f'None lived, and {" and ".join(unjudged)} in at least one '
                'attempt, so the suite was never shown to catch those.'
            )
        live_block = (
            f'## Current live mutants\n<!-- live-mutants -->\n{inner}\n<!-- /live-mutants -->'
        )
    else:
        measured = 'from the part this week measured' if reasons else 'this week'
        live_block = (
            f'## Current live mutants ({live_count}, {measured})\n'
            f'<!-- live-mutants -->\n'
            f'{live_block_inner}{overflow_block}\n'
            f'<!-- /live-mutants -->'
        )

    if reasons:
        header = UNMEASURED_TPL.format(
            ci=ci,
            week_ending=week,
            reason_lines=''.join(f'- {r}\n' for r in reasons),
        )
    else:
        header = HEADER_TPL.format(
            ci=ci,
            week_ending=week,
            eff_mean=eff_mean,
            eff_stddev=eff_stddev,
            attempts=agg['attempts'],
            cov_mean=cov_mean,
            live_count=live_count,
            plural='' if live_count == 1 else 's',
            trend_line=trend_line,
            caution_lines=caution_lines,
        )

    body = (
        header
        + history_block
        + '\n\n'
        + live_block
        + '\n\n'
        + LEGEND.rsplit('\n## Free-form notes', 1)[0]
        + '\n## Free-form notes\n\n'
        + trackerlib.preserve_notes(existing)
        + '\n'
    )

    regression = not reasons and trackerlib.regression(
        eff_mean, history_means, REGRESSION_THRESHOLD_PCT
    )

    return body, regression


def merged_attempt(repo: str, attempt: str, shards: list[tuple[dict, Path]]) -> dict | None:
    """One sharded attempt's shard results merged, or None (with a warning) when incomplete.

    An attempt missing a shard, or with a shard that failed, would publish the
    score of part of the module, so it is skipped like a failed attempt.
    """
    where = f'[{repo}] attempt {attempt}'
    counts = sorted({str(meta.get('shards')) for meta, _ in shards})
    indices = sorted(str(meta.get('shard')) for meta, _ in shards)
    k = counts[0] if len(counts) == 1 and counts[0].isdigit() else None
    if k is None or indices != sorted(str(n) for n in range(1, int(k) + 1)):
        mutation_cost.annotate(
            'warning', t'{where} has shards {indices} of {"/".join(counts)}, so it is skipped'
        )
        return None
    docs = []
    for meta, path in sorted(shards, key=lambda s: int(s[0]['shard'])):
        try:
            doc = json.loads(path.read_text())
        except OSError, json.JSONDecodeError:
            doc = None
        if not isinstance(doc, dict) or 'files' not in doc:
            mutation_cost.annotate(
                'warning', t'{where} shard {meta["shard"]} has no result, so it is skipped'
            )
            return None
        docs.append(doc)
    try:
        return gremlins_merge.merge_shards(docs)
    except SystemExit as exc:
        mutation_cost.annotate('warning', t'{where} is skipped: {exc}')
        return None


def main() -> int:
    p = argparse.ArgumentParser(
        description='Aggregate weekly gremlins runs into the tracker issue body.'
    )
    p.add_argument('--repo', required=True, help='repo name without owner')
    p.add_argument(
        '--ci-repository', required=True, help='<owner>/<name> of the ci the header links'
    )
    p.add_argument('--artifacts-dir', required=True, type=Path)
    p.add_argument('--week', required=True, help='YYYY-MM-DD')
    p.add_argument('--run-url', required=True, help='Workflow run URL for artifact link')
    p.add_argument(
        '--existing-body-file',
        type=Path,
        default=None,
        help='Path to existing issue body (or omit if creating fresh)',
    )
    p.add_argument(
        '--regression-marker-file',
        type=Path,
        default=None,
        help="Write 'true' or 'false' here for the workflow to read",
    )
    p.add_argument(
        '--badge-file',
        type=Path,
        default=None,
        help="Write a shields `endpoint` JSON (label 'mutation', "
        # Escaped: argparse validates help strings as %-format
        # templates (3.14+ raises ValueError on a bare %).
        "message '<efficacy_mean>%%') here for the README badge",
    )
    p.add_argument(
        '--attempts-marker-file',
        type=Path,
        default=None,
        help='Write the count of attempts that arrived whole against the planned '
        'grid here. The workflow reads it to leave the tracker issue untouched '
        'for a week none of them reached.',
    )
    p.add_argument(
        '--expected-modules',
        required=True,
        metavar='DIRS',
        help='the module directories the plan job expects a result for, space '
        'separated: its prepare step writes them on the host before any module runs, '
        'and no score is published while one of them is missing from an attempt',
    )
    p.add_argument(
        '--refused',
        required=True,
        metavar='JSON',
        help='the JSON list of {dir, reason} objects the plan job refused, as its prepare '
        "step writes them. A refusal is named in the body, with that module's own reason, "
        'instead of scored',
    )
    p.add_argument(
        '--sha',
        required=True,
        metavar='COMMIT',
        help='the commit the plan job prepared, written on the host before any measured code '
        "ran: every artifact's own meta.sha is checked against it",
    )
    p.add_argument(
        '--grid',
        required=True,
        metavar='JSON',
        help="the shard job's matrix, the grid of attempts and shards this week planned: a "
        'planned leg whose artifact never arrived leaves the week unmeasured',
    )
    p.add_argument(
        '--config',
        type=Path,
        default=CENTRAL_CONFIG,
        help='the .gremlins.yaml the attempts ran under. Its mutator set keys '
        "the baseline (default: this checkout's configs/gremlins.yaml)",
    )
    args = p.parse_args()
    try:
        owner.check_repository(args.ci_repository, '--ci-repository')
    except owner.OwnerError as err:
        sys.exit(str(err))
    try:
        mutators = mutators_label(enabled_mutators(load_config(args.config.read_text())))
    except (OSError, yaml.YAMLError) as e:
        print(
            workflow_commands.command(
                'error', f'gremlins-aggregate: cannot read {args.config}: {e}'
            ),
            file=sys.stderr,
        )
        return 1

    # Attempts are matched by the meta.json each artifact carries, and searched at
    # ANY depth: actions/download-artifact only creates the per-artifact directory
    # when MORE THAN ONE artifact matched its pattern, so a run with a single
    # matching artifact extracts flat and both the old
    # `gremlins-{repo}-*/gremlins-out.json` glob and the directory-name parsing it
    # depended on find nothing. A missing or unreadable meta.json means the file
    # cannot be attributed to a repo, so it is skipped rather than guessed at.
    attempt_files: list[Path | dict] = []
    sharded: dict[str, list[tuple[dict, Path]]] = {}
    week = measurement.on_disk(args.artifacts_dir, args.repo)
    for art in week['artifacts']:
        meta, out_path = art['meta'], art['where'].parent / measurement.RESULT_NAME
        if 'shards' in meta:
            sharded.setdefault(str(meta.get('attempt')), []).append((meta, out_path))
        else:
            attempt_files.append(out_path)
    for attempt in sorted(sharded):
        merged = merged_attempt(args.repo, attempt, sharded[attempt])
        if merged is not None:
            attempt_files.append(merged)
    workflow_commands.say(
        t'[{args.repo}] found {len(attempt_files)} attempt files', file=sys.stderr
    )

    agg = aggregate(attempt_files)
    workflow_commands.say(
        t'[{args.repo}] efficacy={agg["efficacy_mean"]}±{agg["efficacy_stddev"]} '
        t'cov={agg["mutant_coverage_mean"]} live={agg["live_count"]} '
        t'attempts={agg["attempts"]} mode={agg["mode"]} '
        t'buckets={ {k: len(v) for k, v in agg["live_buckets"].items()} }',
        file=sys.stderr,
    )

    # One record for the four publishers below, minted from the plan and shard
    # jobs' outputs and the host's own writes beside each artifact: nothing a
    # measured run wrote decides whether this week publishes.
    record = None
    arrived = 0
    try:
        record = measurement.mint(
            repo=args.repo,
            sha=args.sha,
            expected=[d.rstrip('/') or '.' for d in args.expected_modules.split()],
            refused=readable(args.refused),
            grid=readable(args.grid),
            artifacts=week['artifacts'],
            observed=week['observed'],
            ledgers=week['ledgers'],
        )
        reasons: list[str] = []
        arrived = record.attempts
    except measurement.Unmeasured as exc:
        reasons = list(exc.reasons)
        arrived = exc.attempts

    # The record decides whether this week may publish; every figure below comes
    # from aggregate()'s own fold of the same artifacts, which drops an attempt
    # merge_shards refuses (a file measured twice, a shard whose counters
    # disagree with its files) and one whose document holds no `files` key. The
    # record reads none of those, so a mean over fewer attempts than it
    # reconciled would stand on a set nothing checked.
    if record is not None and agg['attempts'] != record.attempts:
        reasons.append(
            f"{agg['attempts']} of this week's {record.attempts} reconciled attempt(s) folded "
            'into a score, so no figure here stands on the attempts the record measured.'
        )
        record = None
    for reason in reasons:
        workflow_commands.say(t'[{args.repo}] no score: {reason}', file=sys.stderr)

    # The attempts that arrived whole against the planned grid: at 0 nothing of
    # this week reached the tracker, so the aggregate step leaves the issue be.
    if args.attempts_marker_file:
        args.attempts_marker_file.write_text(str(arrived))

    # The README badge endpoint JSON (one line), written only on a record: with
    # none the file stays absent and the badge step leaves the badge untouched.
    if args.badge_file and record is not None:
        eff = agg['efficacy_mean']
        badge = {
            'schemaVersion': 1,
            'label': 'mutation',
            'message': f'{eff}%',
            'color': badge_color(eff),
        }
        args.badge_file.write_text(json.dumps(badge))
        workflow_commands.say(
            t'[{args.repo}] wrote badge {args.badge_file}: {eff}% ({badge["color"]})',
            file=sys.stderr,
        )

    existing = ''
    if args.existing_body_file and args.existing_body_file.exists():
        existing = args.existing_body_file.read_text()

    body, regression = build_body(
        args.repo, args.week, agg, args.run_url, existing, mutators, args.ci_repository, reasons
    )
    print(body)

    if args.regression_marker_file:
        args.regression_marker_file.write_text('true' if regression else 'false')

    return 0


if __name__ == '__main__':
    sys.exit(workflow_commands.run_main(main))
