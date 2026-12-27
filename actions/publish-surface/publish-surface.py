#!/usr/bin/env python3
"""Verify a build-less TypeScript package publishes exactly its exports' import closure.

These libraries ship raw TypeScript, so the published artifact IS source and
a consumer compiles it with none of the library's own devDependencies
(vitest, fast-check, happy-dom, @types/node) installed — a green `tsc` run in
the library proves nothing about the consumer.

The exports map already declares the public API, so the TypeScript that must
be published is exactly the transitive import closure of those entry points;
everything else under src/ is test-only by construction. Linting exclusion
patterns instead of computing the closure is why they were wrong in six
places at once for one missing file, so this script computes the set and
checks each registry's real output against it via its own tooling
(`npm pack --dry-run --json`, `jsr publish --dry-run`) rather than
reimplementing glob semantics.

Three failure classes, from one `tsc --listFiles` pass over the entry points:

  leak       published but unreachable from any export. How
             @cplieger/web-terminal-ui@5.6.1 shipped a vitest-importing test
             setup file and broke every consumer's Docker build, and how
             @cplieger/web-terminal-engine@3.10.4 shipped fast-check test
             helpers to JSR — both behind correct-looking exclusion patterns.
  missing    reachable from an export but not published, so a consumer
             resolves an export to a file the tarball does not contain.
  undeclared the closure needs a node_modules package that is neither a
             dependency nor a peerDependency.

A fourth class, attribution, is independent of the closure: LICENSE and NOTICE
must be in each registry's real file set, and the bytes npm packs must equal
the package root copies (JSR's dry run lists the root files in place, so
presence is the whole check there). Package root, not repo root: the repo
job's notice-audit asserts the package root copies equal the repo root ones.
npm would ship LICENSE by default and NOTICE never; JSR ships neither unless
named, so both are listed explicitly.

Exit 0 when every registry's .ts set equals the closure, every external
edge is declared and both attribution files ship; 1 otherwise, with each offending path named. A
package.json publishing nothing (no `name`, or `private: true`) is skipped
with a notice, since ts-ci also runs against app-frontend build manifests.

Usage (JSR_VERSION names the jsr CLI; action.yml pins it):
    publish-surface.py                     # check ./
    publish-surface.py --package-dir web   # subpackage layout (engine)
    publish-surface.py --skip-jsr          # npm only
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import ghrest
import release_channels
import workflow_commands as wc

if TYPE_CHECKING:
    from collections.abc import Callable

# `jsr publish --dry-run` prints one `file:///abs/path (size)` line per file.
JSR_FILE_LINE = re.compile(r'file://(/[^\s]*?)(?:\s+\([^)]*\))?\s*$')

ATTRIBUTION_FILES = ('LICENSE', 'NOTICE')

# A node_modules path segment -> owning package name, `@scope/name` aware.
NODE_MODULES_PKG = re.compile(r'.*/node_modules/(?P<name>@[^/]+/[^/]+|[^/@][^/]*)/')

# A first-party jsr.json import of a dev build: `jsr:@cplieger/<name>@<op><X.Y.Z-dev.N>`.
FIRST_PARTY_DEV_IMPORT = re.compile(
    r'jsr:(?P<name>@cplieger/[a-z0-9._-]+)@(?P<op>[\^~]?)'
    rf'(?P<version>{release_channels.RELEASE_VERSION}{release_channels.RELEASE_DEV})'
)
STABLE_VERSION = re.compile(release_channels.RELEASE_VERSION)
JSR_META_URL = 'https://jsr.io/{name}/meta.json'


class SurfaceError(RuntimeError):
    """A condition that stops the check rather than producing a finding.

    Distinct from a finding on purpose: a finding is a defect in the package
    under test, while this is the check itself being unable to answer. Both
    fail the gate, but only one of them is the package's fault, and reporting
    "no leaks" because the closure could not be computed would be a gate that
    passes by accident.
    """


def run(
    cmd: list[str], cwd: Path, *, timeout: int = 300, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run a command, capturing text output, with a mandatory timeout."""
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise SurfaceError(f'{cmd[0]}: not found on PATH') from exc
    except subprocess.TimeoutExpired as exc:
        raise SurfaceError(f'{" ".join(cmd)}: timed out after {timeout}s') from exc
    if check and proc.returncode != 0:
        raise SurfaceError(
            f'{" ".join(cmd)}: exit {proc.returncode}\n'
            f'stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}'
        )
    return proc


def read_json(path: Path) -> dict:
    try:
        return json.loads(path.read_text())
    except FileNotFoundError as exc:
        raise SurfaceError(f'{path}: not found') from exc
    except json.JSONDecodeError as exc:
        raise SurfaceError(f'{path}: invalid JSON ({exc})') from exc


def collect_export_targets(exports: object) -> list[str]:
    """Flatten an `exports` map to its target paths.

    Handles the string form (`"./src/index.ts"`), the subpath map, and nested
    condition objects (`{"import": ..., "default": ...}`). Every leaf string is
    a target; the caller decides which are TypeScript.
    """
    out: list[str] = []
    if isinstance(exports, str):
        out.append(exports)
    elif isinstance(exports, dict):
        for value in exports.values():
            out.extend(collect_export_targets(value))
    elif isinstance(exports, list):
        for value in exports:
            out.extend(collect_export_targets(value))
    return out


def publishable(pkg: dict) -> tuple[bool, str]:
    """Decide whether this package.json describes something that gets published.

    `name` is the discriminator, not directory location or `web-lint`: a
    subdirectory library (web-terminal-engine) arrives through the same `web`
    job as an app frontend, but only a frontend's package.json omits `name`
    (it exists purely to pin build deps). Deliberately NOT "has no exports
    map" — a named package missing `exports` fails closed in entry_points
    instead of skipping quietly.
    """
    if pkg.get('private') is True:
        return False, 'package.json sets private: true, so nothing is published'
    if not pkg.get('name'):
        return False, (
            'package.json declares no name, so this is a build manifest rather '
            'than a publishable package'
        )
    return True, ''


def entry_points(pkg: dict, pkg_dir: Path) -> tuple[list[Path], list[str]]:
    """Split the exports map into TypeScript entry points and non-TS assets.

    An asset (`./wire-compatibility.json`, `./css/ui-primitives.css`) is a
    deliberate publish that no import graph reaches, so it is reported for
    context and excluded from the closure comparison, which covers .ts only.
    """
    exports = pkg.get('exports')
    if exports is None:
        raise SurfaceError(
            'package.json has no `exports` map, so the public API is not '
            'declared and the publish surface cannot be derived. Add `exports` '
            'or exclude this package from the check.'
        )
    ts: list[Path] = []
    assets: list[str] = []
    for target in collect_export_targets(exports):
        if not target.startswith('.'):
            # A bare specifier in `exports` is a re-export of a dependency,
            # not a file this package ships.
            continue
        if target.endswith('.ts'):
            resolved = (pkg_dir / target).resolve()
            if not resolved.is_file():
                raise SurfaceError(
                    f'exports target {target} does not exist at {resolved}. '
                    'The exports map names a file the repo does not have.'
                )
            ts.append(resolved)
        else:
            assets.append(target)
    if not ts:
        raise SurfaceError('exports map contains no .ts targets; nothing to close over')
    # Deduplicate while keeping a stable order for reproducible tsconfig output.
    seen: set[Path] = set()
    unique = [p for p in ts if not (p in seen or seen.add(p))]
    return unique, assets


def resolve_tsc(pkg_dir: Path) -> Path:
    """Locate the repo's OWN pinned compiler, or refuse to run.

    Not `npx --no-install tsc` and not a PATH lookup: with node_modules
    absent, npx falls through to an unrelated `tsc` stub package on npm,
    reporting a false compile defect for a package that just needs `npm ci`.
    """
    for candidate in [pkg_dir, *pkg_dir.parents]:
        binary = candidate / 'node_modules' / '.bin' / 'tsc'
        if binary.is_file():
            return binary
        if (candidate / '.git').exists():
            break
    raise SurfaceError(
        f'no node_modules/.bin/tsc found at or above {pkg_dir}. Run `npm ci` in '
        'the package directory first; the closure must be computed by the '
        'compiler this repo pins, not by whatever is on PATH.'
    )


def compute_closure(pkg_dir: Path, entries: list[Path]) -> tuple[set[Path], set[str]]:
    """Return (local .ts closure, external package names) for the public API.

    Inherits the repo's own compilerOptions via `extends`, overriding only:
    `files` to the export entry points (the program IS the public graph),
    `include` emptied (so `src/**/*.ts` can't drag in the test-only files
    this check exists to find), and `types` emptied — the load-bearing one,
    since it drops automatic @types/* inclusion so a node_modules path left
    in --listFiles is a real import edge, matching a consumer with no
    @types/node.
    """
    tsconfig = pkg_dir / 'tsconfig.json'
    if not tsconfig.is_file():
        raise SurfaceError(f'{tsconfig}: not found; cannot inherit compiler options')
    tsc = resolve_tsc(pkg_dir)

    # `extends` resolves relative paths in the inherited config against the
    # inherited config's own directory, so `rootDir: src` stays correct even
    # though this config lives in a temp dir.
    probe = {
        'extends': str(tsconfig.resolve()),
        'compilerOptions': {'noEmit': True, 'types': []},
        'files': [str(p) for p in entries],
        'include': [],
        'exclude': [],
    }

    with tempfile.TemporaryDirectory(prefix='publish-surface-') as tmp:
        probe_path = Path(tmp) / 'tsconfig.json'
        probe_path.write_text(json.dumps(probe, indent=2))
        proc = run(
            [str(tsc), '-p', str(probe_path), '--listFiles'],
            cwd=pkg_dir,
            check=False,
        )

    listed = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if not listed:
        raise SurfaceError(
            'tsc --listFiles produced no output; the compiler could not build a '
            f'program for the public API.\nstdout:\n{proc.stdout}\n'
            f'stderr:\n{proc.stderr}'
        )

    # A non-zero exit means the public graph does not compile in a
    # consumer-shaped environment. That is a finding, not a broken check, and
    # the diagnostics identify it far better than a set difference would.
    if proc.returncode != 0:
        diagnostics = '\n'.join(
            line for line in (proc.stdout + '\n' + proc.stderr).splitlines() if 'error TS' in line
        )
        raise SurfaceError(
            'the public API does not compile with only its declared types '
            '(this is what a consumer sees):\n' + (diagnostics or proc.stdout)
        )

    pkg_root = pkg_dir.resolve()
    local: set[Path] = set()
    external: set[str] = set()
    for raw in listed:
        path = Path(raw)
        text = str(path)
        if '/node_modules/' in text:
            # The compiler's own lib.*.d.ts files ship inside its package;
            # they are toolchain, not a dependency edge.
            if '/node_modules/@typescript/' in text or '/node_modules/typescript/' in text:
                continue
            match = NODE_MODULES_PKG.match(text)
            if match:
                external.add(match.group('name'))
            continue
        if path.suffix != '.ts':
            continue
        try:
            rel = path.resolve().relative_to(pkg_root)
        except ValueError:
            # Outside the package (a sibling in a monorepo, or a lib file from
            # a compiler installed outside node_modules). Not this package's
            # publish surface.
            continue
        local.add(Path(rel))
    return local, external


def npm_shipped(pkg_dir: Path) -> tuple[set[Path], dict[str, bytes]]:
    """The exact file set `npm publish` would upload, plus the packed attribution bytes.

    A real pack into a temp dir rather than `--dry-run`: the tarball is what
    lets the attribution check compare shipped bytes to the package root copy.
    """
    with tempfile.TemporaryDirectory(prefix='publish-surface-') as tmp:
        proc = run(['npm', 'pack', '--json', '--pack-destination', tmp], cwd=pkg_dir)
        entry = pack_entry(proc.stdout)
        packed: dict[str, bytes] = {}
        with tarfile.open(Path(tmp) / entry['filename']) as tar:
            for name in ATTRIBUTION_FILES:
                try:
                    member = tar.extractfile(f'package/{name}')
                except KeyError:
                    continue
                if member is not None:
                    packed[name] = member.read()
    return {Path(file['path']) for file in entry['files']}, packed


def pack_entry(stdout: str) -> dict:
    """The package's entry in `npm pack --json` output.

    npm 11 prints a list of entries and npm 12 an object keyed by package name
    (https://github.com/expo/expo/issues/48091); both carry `filename` and `files`.
    """
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise SurfaceError(f'npm pack --json returned non-JSON: {exc}\n{stdout}') from exc
    entries = list(payload.values()) if isinstance(payload, dict) else payload
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        raise SurfaceError(f'npm pack --json printed no package entry: {stdout[:400]}')
    if 'files' not in entries[0] or 'filename' not in entries[0]:
        raise SurfaceError(f'npm pack --json payload missing `files`: {stdout[:400]}')
    return entries[0]


def jsr_stable_versions(name: str) -> list[str]:
    """The non-yanked stable versions JSR holds for `name`, from its meta.json."""
    url = JSR_META_URL.format(name=name)
    # jsr.io answers 403 to urllib's default User-Agent.
    headers = {'User-Agent': 'cplieger-ci-publish-surface'}
    try:
        resp = ghrest.request('GET', url, headers=headers, timeout=60)
    except ghrest.ApiError as exc:
        raise SurfaceError(f'{url}: could not read the JSR versions ({exc})') from None
    if not 200 <= resp.status < 300:
        raise SurfaceError(f'{url}: could not read the JSR versions (HTTP {resp.status})')
    try:
        meta = json.loads(resp.body)
    except ValueError:
        raise SurfaceError(f'{url}: the JSR versions are not JSON') from None
    versions = meta.get('versions') if isinstance(meta, dict) else None
    if not isinstance(versions, dict):
        raise SurfaceError(f'{url}: no `versions` object')
    return [
        v
        for v, info in versions.items()
        if STABLE_VERSION.fullmatch(v) and not (isinstance(info, dict) and info.get('yanked'))
    ]


def dev_import_swaps(
    config: dict, stable_versions: Callable[[str], list[str]]
) -> dict[str, tuple[str, str]]:
    """Rewrite `config`'s first-party dev-build imports to the newest stable JSR version.

    The release publishes dev builds to npm only and promotion moves each dev pin
    to its stable twin, so a dev branch's jsr.json may name a version JSR does not
    hold, and the dry run would refuse to resolve it. The swap keeps the pin's
    operator and major; a third-party or stable import is never touched. Returns
    {import key: (old specifier, new specifier)}, and mutates `config` in place.
    """
    imports = config.get('imports')
    if not isinstance(imports, dict):
        return {}
    swaps: dict[str, tuple[str, str]] = {}
    for key, spec in imports.items():
        match = FIRST_PARTY_DEV_IMPORT.fullmatch(spec) if isinstance(spec, str) else None
        if not match:
            continue
        name, major = match['name'], int(match['version'].split('.', 1)[0])
        same_major = [
            tuple(int(p) for p in v.split('.'))
            for v in stable_versions(name)
            if int(v.split('.', 1)[0]) == major
        ]
        if not same_major:
            raise SurfaceError(
                f'jsr.json imports {spec}, a dev build, and JSR holds no stable '
                f'{name} {major}.x to check the dry run against.'
            )
        newest = '.'.join(str(p) for p in max(same_major))
        new = f'jsr:{name}@{match["op"]}{newest}'
        imports[key] = new
        swaps[key] = (spec, new)
    return swaps


def jsr_shipped(pkg_dir: Path) -> set[Path]:
    """The exact file set `jsr publish` would upload, from the jsr CLI.

    `--dry-run` needs no credentials and no network beyond fetching the CLI at
    $JSR_VERSION, which must be set. `--allow-dirty` is required because CI
    checks out a working tree the CLI considers dirty; it does not relax any
    file selection. For the dry run only, a dev-build import is swapped
    (dev_import_swaps) and the package's own scope is excepted from jsr's minimum
    dependency age, as the release does. jsr.json's bytes are restored afterwards.
    """
    version = os.environ.get('JSR_VERSION', '')
    if not version:
        raise SurfaceError('JSR_VERSION is unset, so there is no jsr CLI version to run')
    jsr_path = pkg_dir / 'jsr.json'
    original = jsr_path.read_bytes()
    config = read_json(jsr_path)
    swaps = dev_import_swaps(config, jsr_stable_versions)
    for key, (old, new) in swaps.items():
        wc.say(t'jsr dry run:  {key} {old} -> {new} (dev builds are not on JSR)')
    scope = str(config.get('name')).split('/', maxsplit=1)[0]
    config.setdefault('minimumDependencyAge', {'age': 'P1D', 'exclude': [f'jsr:{scope}/*']})
    try:
        jsr_path.write_text(json.dumps(config, indent=2) + '\n')
        proc = run(
            ['npx', '--yes', f'jsr@{version}', 'publish', '--dry-run', '--allow-dirty'],
            cwd=pkg_dir,
            check=False,
        )
    finally:
        jsr_path.write_bytes(original)
    combined = proc.stdout + '\n' + proc.stderr
    if proc.returncode != 0:
        # jsr runs its own publish checks (slow types, exports) in the dry run;
        # it can exit non-zero after it has listed every file.
        raise SurfaceError(
            f'jsr publish --dry-run refused the package (exit {proc.returncode}). '
            f'The release would fail the same way.\n{combined[-2000:]}'
        )
    pkg_root = pkg_dir.resolve()
    shipped: set[Path] = set()
    for line in combined.splitlines():
        match = JSR_FILE_LINE.search(line.strip())
        if not match:
            continue
        try:
            shipped.add(Path(match.group(1)).resolve().relative_to(pkg_root))
        except ValueError:
            continue
    if not shipped:
        raise SurfaceError(
            'jsr publish --dry-run listed no files; cannot verify the JSR '
            f'surface.\nexit {proc.returncode}\n{combined[-2000:]}'
        )
    return shipped


def ts_under_src(paths: set[Path]) -> set[Path]:
    """Restrict a file set to the TypeScript it publishes from src/.

    Assets (css/, scaffold/, LICENSE, README, *.json) are deliberate publishes
    that no import graph reaches, so comparing them to a closure would be a
    category error.
    """
    return {p for p in paths if p.suffix == '.ts' and p.parts and p.parts[0] == 'src'}


def declared_dependencies(pkg: dict) -> set[str]:
    """Every package name a consumer will have available.

    `dependencies` and `peerDependencies` only. devDependencies are absent in a
    consumer's install by definition, which is the whole point, and
    optionalDependencies cannot be relied on to be present.
    """
    names: set[str] = set()
    for field in ('dependencies', 'peerDependencies'):
        names.update((pkg.get(field) or {}).keys())
    return names


def report(registry: str, closure: set[Path], shipped: set[Path]) -> list[str]:
    """Compare one registry's published .ts against the closure, both ways."""
    findings: list[str] = []
    for path in sorted(shipped - closure):
        findings.append(
            f'{registry}: leak: {path} is published but no declared export '
            f'reaches it. Exclude it from the {registry} publish surface, or '
            f'export it if consumers are meant to import it.'
        )
    for path in sorted(closure - shipped):
        findings.append(
            f'{registry}: missing: {path} is reachable from a declared export '
            f'but is NOT published, so a consumer resolves an export to a file '
            f'the package does not contain. Add it to the {registry} publish surface.'
        )
    return findings


def report_attribution(
    registry: str, shipped: set[Path], pkg_dir: Path, packed: dict[str, bytes] | None
) -> list[str]:
    """LICENSE and NOTICE ship on this registry and match the package root copies.

    `packed` holds the bytes the registry's tooling produced, keyed by file
    name, when the tooling produces an artifact (npm); None when the tooling
    lists the root files in place (JSR), where presence is the whole check.
    """
    where = {
        'npm': 'package.json `files`',
        'jsr': 'jsr.json `publish.include`',
    }.get(registry, f'the {registry} publish surface')
    findings: list[str] = []
    for name in ATTRIBUTION_FILES:
        source = pkg_dir / name
        if not source.is_file():
            findings.append(
                f'{registry}: attribution: {name} is missing at the package root, so '
                f'it cannot ship. Copy the repository root {name} to {pkg_dir}/.'
            )
            continue
        if Path(name) not in shipped:
            findings.append(
                f'{registry}: attribution: {name} is not in the {registry} file set. '
                f'List it in {where}; the license text must travel with every copy.'
            )
            continue
        if packed is not None and packed.get(name) != source.read_bytes():
            findings.append(
                f'{registry}: attribution: the packed {name} differs from {pkg_dir}/{name}.'
            )
    return findings


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Verify the published file set equals the public API's import closure.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--package-dir',
        default='.',
        help='directory holding package.json (default: .)',
    )
    parser.add_argument(
        '--skip-jsr',
        action='store_true',
        help='check npm only, even when jsr.json is present',
    )
    parser.add_argument(
        '--github',
        action='store_true',
        help='emit ::error:: annotations for GitHub Actions',
    )
    args = parser.parse_args()

    pkg_dir = Path(args.package_dir).resolve()
    if not pkg_dir.is_dir():
        wc.say(t'error: --package-dir {pkg_dir} is not a directory', file=sys.stderr)
        return 2

    try:
        pkg = read_json(pkg_dir / 'package.json')

        ships, reason = publishable(pkg)
        if not ships:
            wc.say(t'skipped: {reason}')
            # A private jsr.json package still gets the dry run its stable release runs.
            if (pkg_dir / 'jsr.json').is_file() and not args.skip_jsr and pkg.get('name'):
                print(f'jsr dry run:  {len(jsr_shipped(pkg_dir))} file(s), not published')
            return 0

        entries, assets = entry_points(pkg, pkg_dir)
        closure_all, external = compute_closure(pkg_dir, entries)
        closure = ts_under_src(closure_all)

        wc.say(t'package:      {pkg.get("name")}')
        print(f'entry points: {len(entries)} exported .ts')
        if assets:
            wc.say(t'assets:       {", ".join(sorted(assets))} (not closure-checked)')
        print(f'closure:      {len(closure)} .ts under src/ reachable from exports')

        findings: list[str] = []

        npm_files, npm_packed = npm_shipped(pkg_dir)
        npm_set = ts_under_src(npm_files)
        print(f'npm ships:    {len(npm_set)} .ts under src/')
        findings.extend(report('npm', closure, npm_set))
        findings.extend(report_attribution('npm', npm_files, pkg_dir, npm_packed))

        has_jsr = (pkg_dir / 'jsr.json').is_file()
        if has_jsr and not args.skip_jsr:
            jsr_files = jsr_shipped(pkg_dir)
            jsr_set = ts_under_src(jsr_files)
            print(f'jsr ships:    {len(jsr_set)} .ts under src/')
            findings.extend(report('jsr', closure, jsr_set))
            findings.extend(report_attribution('jsr', jsr_files, pkg_dir, None))
        elif has_jsr:
            print('jsr ships:    skipped (--skip-jsr)')
        else:
            print('jsr ships:    no jsr.json; npm only')

        declared = declared_dependencies(pkg)
        undeclared = sorted(external - declared)
        reached = t' ({", ".join(sorted(external))})' if external else t''
        wc.say(t'external:     {len(external)} package(s) reached{reached}')
        for name in undeclared:
            findings.append(
                f'deps: undeclared: the published type graph requires `{name}`, '
                f'which is neither a dependency nor a peerDependency, so a '
                f'consumer cannot resolve it. Declare it, or stop importing it '
                f'from published source. One undeclared import can surface its '
                f'own type dependencies here too, so fix the import you '
                f'recognise first and re-run.'
            )
    except SurfaceError as exc:
        message = f'publish-surface check could not complete: {exc}'
        if args.github:
            print(wc.command('error', message.splitlines()[0]))
        wc.say(t'error: {message}', file=sys.stderr)
        return 1

    if not findings:
        print(
            "\nOK: every registry publishes exactly the public API's closure plus LICENSE and NOTICE."
        )
        return 0

    print(f'\n{len(findings)} finding(s):', file=sys.stderr)
    for finding in findings:
        if args.github:
            print(wc.command('error', finding))
        wc.say(t'  {finding}', file=sys.stderr)
    return 1


if __name__ == '__main__':
    sys.exit(main())
