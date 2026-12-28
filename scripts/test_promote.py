"""Tests for promote.py: the promotion checks, the reconciliation commit and the job boundaries."""

from __future__ import annotations

import base64
import functools
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
import unittest.mock
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import ClassVar

import ghrest
import owner
import owner_fixture
import workflow_replay
import yaml

owner_fixture.set_context()

import promote  # noqa: E402
import test_https_fake as fake  # noqa: E402

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
DIGEST = 'sha256:' + 'a' * 64
GIT_ENV = {
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@example.invalid',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@example.invalid',
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_CONFIG_NOSYSTEM': '1',
}
GO_MOD = 'module github.com/cplieger/demo\n\ngo 1.27\n'


def cliff_bin() -> str:
    found = os.environ.get('CLIFF_BIN') or shutil.which('git-cliff') or ''
    return found if found and Path(found).exists() else ''


CLIFF_STABLE = (ROOT / 'configs/cliff-stable.toml').read_text()


class Fixture:
    """A source repository with `main` and `dev`, published as a bare origin that
    promote.CLONE_URL points at."""

    def __init__(self, tmp: str, name: str = 'demo'):
        self.tmp = Path(tmp)
        self.name = name
        self.src = self.tmp / 'src'
        self.origin = self.tmp / 'origin' / f'{name}.git'
        self.work = self.tmp / 'work'
        self.work.mkdir()
        self.g('init', '-q', '-b', 'main', str(self.src), cwd=self.tmp)

    def g(self, *args, cwd=None) -> str:
        return subprocess.run(
            ['git', *args],
            cwd=cwd or self.src,
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, **GIT_ENV},
        ).stdout.strip()

    def commit(self, message: str, files: dict[str, str] | None = None, *, empty=False) -> str:
        for path, text in (files or {}).items():
            target = self.src / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
            self.g('add', path)
        self.g('commit', '-q', *(['--allow-empty'] if empty else []), '-m', message)
        return self.g('rev-parse', 'HEAD')

    def publish(self) -> None:
        shutil.rmtree(self.origin, ignore_errors=True)
        self.origin.parent.mkdir(parents=True, exist_ok=True)
        self.g('clone', '-q', '--bare', str(self.src), str(self.origin), cwd=self.tmp)

    def url(self) -> str:
        return str(self.tmp / 'origin' / '{repo}.git')


def go_repo(fx: Fixture) -> tuple[str, str]:
    """main at v1.0.0 and dev one feature past it: (M, T)."""
    m = fx.commit('feat: init', {'go.mod': GO_MOD, 'main.go': 'package main\n'})
    fx.g('tag', 'v1.0.0')
    fx.g('checkout', '-q', '-b', 'dev')
    t = fx.commit('feat: add greeting', {'main.go': 'package main\n\n// hi\n'})
    return m, t


def declared_major_repo(fx: Fixture, lane: str, module: str, tag: str) -> tuple[str, str]:
    """(M, T) of a repository whose `lane` ('.' for the root) declares `module` in its go.mod,
    with `tag` its stable tag on main and a breaking commit on dev, so the stable run numbers it
    one major above `tag`."""
    at = '' if lane == '.' else f'{lane}/'
    files = {
        'cliff.toml': CLIFF_STABLE,
        'go.mod': GO_MOD,
        'main.go': 'package main\n',
        f'{at}go.mod': f'module {module}\n\ngo 1.27\n',
    }
    source = 'main.go' if lane == '.' else f'{lane}/{lane}.go'
    files[source] = 'package main\n' if lane == '.' else f'package {lane}\n'
    m = fx.commit('feat: init', files)
    fx.g('tag', 'v1.0.0')
    fx.g('tag', tag)
    fx.g('checkout', '-q', '-b', 'dev')
    scope = '' if lane == '.' else f'({lane})'
    t = fx.commit(f'feat{scope}!: drop the old helper (#7)', {source: files[source] + '\n// hi\n'})
    return m, t


SUFFIX_MODULE = 'github.com/cplieger/demo/sub/v2'
SUFFIX_REFUSAL = f"sub/go.mod module path '{SUFFIX_MODULE}' must end in /v3 to release sub/v3.0.0"
PLAIN_MODULE = 'github.com/cplieger/demo/sub'
PLAIN_REFUSAL = f"sub/go.mod module path '{PLAIN_MODULE}' must end in /v2 to release sub/v2.0.0"
ROOT_MODULE = 'github.com/cplieger/demo/v2'
ROOT_REFUSAL = f"go.mod module path '{ROOT_MODULE}' must end in /v3 to release v3.0.0"
# (lane, its module path, its stable tag on main, the refusal, the release-plan line). The root
# is a case of the same rule, and it reaches the one code path a lane's does not: the plan's '.'
# key, which preview names `root` and the check prefixes `lane .`.
DECLARED_MAJOR_CASES = (
    ('sub', SUFFIX_MODULE, 'sub/v2.0.0', SUFFIX_REFUSAL, '{".":"","sub":"refused"}'),
    ('sub', PLAIN_MODULE, 'sub/v1.0.0', PLAIN_REFUSAL, '{".":"","sub":"refused"}'),
    ('.', ROOT_MODULE, 'v2.0.0', ROOT_REFUSAL, '{".":"refused"}'),
)
# A shape outside the module-line forms go-module-path.sh reads a path out of, so compute.sh can
# number no version at all. A go.mod with no module directive is the other such shape and is the
# root's case; for a lane it never reaches the computation, inventory's lane rule dropping a lane
# whose module path has no domain in its first segment.
UNREADABLE_GO_MOD = 'module (github.com/cplieger/demo/v2)\n\ngo 1.27\n'


def unreadable_module_repo(fx: Fixture, lane: str) -> tuple[str, str]:
    """(M, T) of a repository whose `lane` ('.' for the root) carries a go.mod no module path can
    be read out of, beside an `ok` lane declaring its path properly; both ship a change on dev, so
    the stable run numbers `ok` and can number `lane` not at all."""
    files = {
        'cliff.toml': CLIFF_STABLE,
        'go.mod': GO_MOD,
        'main.go': 'package main\n',
        'ok/go.mod': 'module github.com/cplieger/demo/ok\n\ngo 1.27\n',
        'ok/ok.go': 'package ok\n',
        'sub/go.mod': 'module github.com/cplieger/demo/sub\n\ngo 1.27\n',
        'sub/sub.go': 'package sub\n',
    }
    files['go.mod' if lane == '.' else f'{lane}/go.mod'] = UNREADABLE_GO_MOD
    m = fx.commit('feat: init', files)
    for tag in ('v1.0.0', 'ok/v1.0.0', 'sub/v1.0.0'):
        fx.g('tag', tag)
    fx.g('checkout', '-q', '-b', 'dev')
    changed = 'main.go' if lane == '.' else f'{lane}/{lane}.go'
    t = fx.commit(
        'feat: add a helper (#7)',
        {changed: files[changed] + '\n// hi\n', 'ok/ok.go': files['ok/ok.go'] + '\n// hi\n'},
    )
    return m, t


UNNUMBERABLE = (
    'at HEAD declares no module path the rule can read, so the major it publishes inside is '
    'unknown: it wraps its module path in parentheses on the module line, as '
    "'module (github.com/cplieger/demo/v2)'. Write 'module <path>' with no parentheses"
)


def fake_classify(patterns=('.editorconfig',), sources=None):
    return types.SimpleNamespace(
        sync_owned_patterns=lambda: list(patterns),
        canonical_sources=lambda repo: dict(sources or {}),
        ClassifyError=RuntimeError,
    )


class CloneRepo(unittest.TestCase):
    """clone_repo clones `<owner>/<name>` from that owner, whatever owner ci serves."""

    def test_clones_from_the_named_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            fx.commit('feat: init', {'a': '1\n'})
            fx.publish()
            moved = fx.tmp / 'origin' / 'escarcelle' / 'demo.git'
            moved.parent.mkdir()
            fx.origin.rename(moved)
            url = str(fx.tmp / 'origin' / '{owner}' / '{repo}.git')
            with unittest.mock.patch.object(promote, 'CLONE_URL', url):
                clone = promote.clone_repo('escarcelle/demo', fx.work / 'c', bare=True)
            self.assertEqual(fx.g('rev-parse', 'main', cwd=clone), fx.g('rev-parse', 'HEAD'))

    def test_refuses_a_name_without_a_known_owner(self):
        with tempfile.TemporaryDirectory() as tmp:
            for repository in ('demo', 'someone/demo', 'cplieger/..', 'cplieger/a/b'):
                with self.subTest(repository=repository), self.assertRaises(owner.OwnerError):
                    promote.clone_repo(repository, Path(tmp) / 'c', bare=True)


class Purity(unittest.TestCase):
    def test_go_mod_single_line_and_block(self):
        text = (
            'module github.com/cplieger/subflux\n\n'
            'require github.com/cplieger/httpx v5.0.4-dev.1\n'
            'require (\n'
            '\tgithub.com/cplieger/envx v2.1.0\n'
            '\tgithub.com/cplieger/health v1.4.0-dev.2 // indirect\n'
            '\tgolang.org/x/text v0.38.0-dev.9\n'
            ')\n'
        )
        got = promote.purity_violations({'go.mod': text})
        self.assertEqual(
            got,
            [
                'go.mod: github.com/cplieger/httpx v5.0.4-dev.1',
                'go.mod: github.com/cplieger/health v1.4.0-dev.2',
            ],
        )

    def test_go_mod_stable_pins_are_pure(self):
        text = 'module x\nrequire (\n\tgithub.com/cplieger/envx v2.1.0\n)\n'
        self.assertEqual(promote.purity_violations({'go.mod': text}), [])

    def test_go_mod_replace_to_a_dev_version_single_line_and_block(self):
        text = (
            'module x\n'
            'require github.com/cplieger/httpx v5.0.4\n'
            'replace github.com/cplieger/httpx => github.com/cplieger/httpx v5.0.5-dev.1\n'
            'replace (\n'
            '\tgithub.com/cplieger/envx v2.1.0 => github.com/cplieger/envx v2.2.0-dev.3\n'
            '\tgithub.com/cplieger/health => ../health\n'
            '\tgolang.org/x/text => golang.org/x/text v0.38.0-dev.9\n'
            ')\n'
        )
        got = promote.purity_violations({'go.mod': text})
        self.assertEqual(
            got,
            [
                'go.mod: replace github.com/cplieger/httpx => github.com/cplieger/httpx v5.0.5-dev.1',
                'go.mod: replace github.com/cplieger/envx => github.com/cplieger/envx v2.2.0-dev.3',
            ],
        )

    def test_go_mod_replace_to_a_stable_version_is_pure(self):
        text = 'module x\nreplace github.com/cplieger/httpx => github.com/cplieger/httpx v5.0.5\n'
        self.assertEqual(promote.purity_violations({'go.mod': text}), [])

    def test_package_json_alias_spec_naming_a_first_party_dev_version(self):
        text = (
            '{"dependencies": {"httpx-alias": "npm:@cplieger/httpx@5.0.5-dev.1",'
            ' "zod-alias": "npm:zod@3.0.0-dev.1"}}'
        )
        got = promote.purity_violations({'package.json': text})
        self.assertEqual(
            got, ['package.json: dependencies httpx-alias npm:@cplieger/httpx@5.0.5-dev.1']
        )

    def test_package_json_shipping_sections_only(self):
        text = (
            '{"dependencies": {"@cplieger/reactive": "1.2.0-dev.3"},'
            ' "peerDependencies": {"@cplieger/actions": "^2.0.0"},'
            ' "optionalDependencies": {"@cplieger/fetch": "3.0.0-dev.1"},'
            ' "devDependencies": {"@cplieger/ui-primitives": "1.0.0-dev.7"}}'
        )
        got = promote.purity_violations({'web/package.json': text})
        self.assertEqual(
            got,
            [
                'web/package.json: dependencies @cplieger/reactive 1.2.0-dev.3',
                'web/package.json: optionalDependencies @cplieger/fetch 3.0.0-dev.1',
            ],
        )

    def test_jsr_json_imports(self):
        text = '{"imports": {"@cplieger/reactive": "jsr:@cplieger/reactive@1.2.0-dev.3", "zod": "npm:zod@3.0.0-dev.1"}}'
        got = promote.purity_violations({'jsr.json': text})
        self.assertEqual(
            got, ['jsr.json: imports @cplieger/reactive jsr:@cplieger/reactive@1.2.0-dev.3']
        )

    def test_a_json_manifest_of_the_wrong_shape_is_a_named_input_error(self):
        cases = {
            'package.json': [
                ('[]', 'package.json is not a JSON object'),
                ('null', 'package.json is not a JSON object'),
                ('"x"', 'package.json is not a JSON object'),
                ('{"dependencies": []}', 'dependencies in package.json is not an object'),
                (
                    '{"peerDependencies": ["@cplieger/x"]}',
                    'peerDependencies in package.json is not an object',
                ),
                (
                    '{"optionalDependencies": "x"}',
                    'optionalDependencies in package.json is not an object',
                ),
                ('{', 'package.json is not valid JSON'),
            ],
            'jsr.json': [
                ('[]', 'jsr.json is not a JSON object'),
                ('7', 'jsr.json is not a JSON object'),
                ('{"imports": []}', 'imports in jsr.json is not an object'),
                ('{"imports": ["@cplieger/x"]}', 'imports in jsr.json is not an object'),
            ],
        }
        for path, shapes in cases.items():
            for text, want in shapes:
                with self.subTest(path=path, text=text):
                    with self.assertRaises(promote.PurityInputError) as caught:
                        promote.purity_violations({path: text})
                    self.assertTrue(str(caught.exception).startswith(want), str(caught.exception))

    def test_absent_and_null_sections_are_no_pins(self):
        for path in ('package.json', 'jsr.json'):
            for text in ('{}', '{"dependencies": null, "imports": null}'):
                with self.subTest(path=path, text=text):
                    self.assertEqual(promote.purity_violations({path: text}), [])

    def test_dockerfile_from_and_args(self):
        text = (
            'FROM ghcr.io/cplieger/knell:v2.0.17-dev.3 AS base\n'
            'FROM alpine:3.23.1-dev.1\n'
            '# renovate: datasource=npm depName=@cplieger/web-terminal-ui\n'
            'ARG WTUI_VERSION=5.6.1-dev.2\n'
            '# renovate: datasource=npm depName=@xterm/xterm\n'
            'ARG XTERM_VERSION=5.5.0-dev.1\n'
            'ARG ENGINE=github.com/cplieger/web-terminal-engine@v5.1.0-dev.4\n'
            'ARG PKG_REFRESH=static\n'
        )
        got = promote.purity_violations({'Dockerfile': text})
        self.assertEqual(
            got,
            [
                'Dockerfile: FROM ghcr.io/cplieger/knell:v2.0.17-dev.3',
                'Dockerfile: ARG WTUI_VERSION=5.6.1-dev.2',
                'Dockerfile: ARG ENGINE=github.com/cplieger/web-terminal-engine@v5.1.0-dev.4',
            ],
        )

    def test_renovate_hint_applies_to_the_next_arg_only(self):
        text = (
            '# renovate: datasource=npm depName=@cplieger/web-terminal-ui\n'
            'ARG WTUI_VERSION=5.6.1\n'
            'ARG OTHER=1.0.0-dev.1\n'
        )
        self.assertEqual(promote.purity_violations({'Dockerfile': text}), [])

    def test_renovate_hint_is_disowned_by_any_line_in_between(self):
        # Renovate reads the marker on the line right above the ARG, so a
        # marker followed by other instructions annotates nothing.
        text = (
            '# renovate: datasource=docker depName=ghcr.io/cplieger/knell\n'
            'FROM alpine:3.23 AS base\n'
            'RUN apk add --no-cache ca-certificates\n'
            'ARG OTHER=1.0.0-dev.1\n'
        )
        self.assertEqual(promote.purity_violations({'Dockerfile': text}), [])


class PurityPerLane(unittest.TestCase):
    def test_root_and_pin_file_violations_refuse_and_a_nested_lane_is_held(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            fx.commit(
                'feat: init',
                {
                    'go.mod': GO_MOD + 'require github.com/cplieger/httpx v5.0.4-dev.1\n',
                    'main.go': 'package main\n',
                    'sub/go.mod': 'module github.com/cplieger/demo/sub\n\nrequire github.com/cplieger/envx v2.2.0-dev.3\n',
                    'sub/x.go': 'package sub\n',
                    'entrypoint.sh': '# renovate: datasource=github-releases depName=cplieger/toolbelt\nTOOLBELT_VERSION=v3.3.0-dev.2\n',
                    'package-lock.json': '{"lockfileVersion": 3, "packages": {"node_modules/@cplieger/x": {"version": "1.0.0-dev.1"}}}',
                },
            )
            repo = promote.inventory.Repo(str(fx.src))
            head = fx.g('rev-parse', 'HEAD')
            got = promote.check_purity(repo, head)
            held = promote.held_lanes(repo, head)
        self.assertEqual(len(got), 2, got)
        self.assertIn('lane .:', got[0])
        self.assertIn('(go.mod: github.com/cplieger/httpx v5.0.4-dev.1)', got[0])
        self.assertIn('lane .:', got[1])
        self.assertIn('(entrypoint.sh: cplieger/toolbelt v3.3.0-dev.2)', got[1])
        self.assertEqual(held, {'sub': ['sub/go.mod: github.com/cplieger/envx v2.2.0-dev.3']})

    def test_a_dev_pin_in_a_nested_module_no_artifact_ships_refuses_and_holds_nothing(self):
        dev = 'require github.com/cplieger/envx v2.2.0-dev.3\n'
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            fx.commit(
                'feat: init',
                {
                    'go.mod': GO_MOD,
                    'main.go': 'package main\n',
                    'internal/gen/go.mod': 'module github.com/cplieger/demo/internal/gen\n\n' + dev,
                    'sub/go.mod': 'module github.com/cplieger/demo/sub\n',
                    'sub/x.go': 'package sub\n',
                    'sub/internal/gen/go.mod': 'module github.com/cplieger/demo/sub/internal/gen\n\n'
                    + dev,
                },
            )
            repo = promote.inventory.Repo(str(fx.src))
            head = fx.g('rev-parse', 'HEAD')
            self.assertEqual(
                (promote.check_purity(repo, head), promote.held_lanes(repo, head)), ([], {})
            )
            # A docker root builds its image from the whole tree, so it ships the root-level one.
            fx.commit('feat: image', {'Dockerfile': 'FROM scratch\n'})
            head = fx.g('rev-parse', 'HEAD')
            got = promote.check_purity(repo, head)
            held = promote.held_lanes(repo, head)
        self.assertEqual(len(got), 1, got)
        self.assertIn('(internal/gen/go.mod: github.com/cplieger/envx v2.2.0-dev.3)', got[0])
        self.assertEqual(held, {})


class Reconciliation(unittest.TestCase):
    """The writer here and scripts/reconciliation.sh, the stable pipeline's reader, agree."""

    def sh(self, cwd, script, *args):
        return subprocess.run(
            ['bash', '-c', f'. "$0"; {script}', str(HERE / 'reconciliation.sh'), *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_the_subject_is_the_one_the_shell_reader_matches(self):
        got = self.sh(HERE, 'printf %s "$RECONCILIATION_SUBJECT"').stdout
        self.assertEqual(got, promote.RECONCILIATION_SUBJECT)

    def test_r_has_t_tree_parents_m_then_t_and_one_digest_trailer(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            r = promote.build_reconciliation(fx.src, m, t, DIGEST)
            self.assertEqual(r['parents'], [m, t])
            self.assertEqual(r['tree'], fx.g('rev-parse', f'{t}^{{tree}}'))
            self.assertEqual(fx.g('rev-list', '--parents', '-n1', r['sha']).split()[1:], [m, t])
            self.assertEqual(fx.g('rev-parse', f'{r["sha"]}^{{tree}}'), r['tree'])
            self.assertEqual(self.sh(fx.src, 'is_reconciliation "$1"', r['sha']).returncode, 0)
            got = self.sh(fx.src, 'promoted_digest "$1"', r['sha'])
            self.assertEqual(got.stdout.strip(), DIGEST)
            self.assertEqual(
                r['message'], f'{promote.RECONCILIATION_SUBJECT}\n\nPromoted-Digest: {DIGEST}\n'
            )

    def test_a_promotion_without_an_image_carries_no_trailer(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            r = promote.build_reconciliation(fx.src, m, t, '')
            self.assertEqual(r['message'], promote.RECONCILIATION_SUBJECT + '\n')
            self.assertEqual(self.sh(fx.src, 'is_reconciliation "$1"', r['sha']).returncode, 0)
            self.assertEqual(self.sh(fx.src, 'promoted_digest "$1"', r['sha']).returncode, 1)

    def test_a_writer_the_reader_does_not_recognise_is_refused_before_any_write(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            with (
                unittest.mock.patch.object(promote, 'RECONCILIATION_SUBJECT', 'release: promote'),
                self.assertRaisesRegex(promote.GhError, 'does not recognise'),
            ):
                promote.build_reconciliation(fx.src, m, t, '')


RUNS_PATH = '/actions/workflows/release.yaml/runs'


def run_snapshot(fx, repo='demo', target='', meta=None, runs=None, on_poll=None):
    """(rc, outputs, REST paths read) of cmd_snapshot over the published fixture.
    `runs` answers each poll of main's release runs in turn (default: one completed
    run); on_poll(i) runs before the i-th answer."""
    out = fx.tmp / 'github_output'
    out.write_text('')
    meta = {
        'name': repo,
        'full_name': f'{promote.OWNER}/{repo}',
        'default_branch': 'dev',
        'visibility': 'public',
        'archived': False,
        'fork': False,
        **(meta or {}),
    }
    answers = iter(runs if runs is not None else [[{'status': 'completed'}]])
    calls = []

    def gh_json(path):
        calls.append(path)
        return meta

    def gh_pages(path, key=None):
        calls.append(path)
        polled = sum(RUNS_PATH in c for c in calls) - 1
        if on_poll:
            on_poll(polled)
        answer = next(answers)
        if isinstance(answer, Exception):
            raise answer
        return answer

    def release_runs(name, sha):
        return gh_pages(f'repos/{promote.OWNER}/{name}{RUNS_PATH}?branch=main&head_sha={sha}')

    real_wait = promote.wait_for_main_release
    clock = iter(range(0, 10**6, promote.MAIN_RUN_POLL_SECONDS))

    def wait(repo, main, committed):
        return real_wait(repo, main, committed, sleep=lambda _: None, clock=lambda: next(clock))

    args = promote.parse_args(
        ['--work-dir', str(fx.work), 'snapshot', '--repo', repo, '--target', target]
    )
    with (
        unittest.mock.patch.object(promote, 'gh_json', side_effect=gh_json),
        unittest.mock.patch.object(promote, 'gh_pages', side_effect=gh_pages),
        unittest.mock.patch.object(promote, 'release_runs', side_effect=release_runs),
        unittest.mock.patch.object(promote, 'wait_for_main_release', side_effect=wait),
        unittest.mock.patch.object(promote, 'CLONE_URL', fx.url()),
        unittest.mock.patch.dict(
            os.environ, {'GITHUB_OUTPUT': str(out), 'GITHUB_STEP_SUMMARY': os.devnull}
        ),
    ):
        rc = promote.cmd_snapshot(args)
    values = dict(line.split('=', 1) for line in out.read_text().splitlines())
    return rc, values, calls


# Every run state but `completed`, as the run listing documents them.
UNFINISHED = ('requested', 'queued', 'waiting', 'pending', 'in_progress')


class ReleaseRuns(unittest.TestCase):
    """release_runs over the real walker, with only the `gh` process faked: a
    page is served at the target the page before it advertised and nowhere else,
    and a URL no fixture names is a 404."""

    SHA = 'm' * 40

    def runs(self, served: dict):
        asked = []

        def run(args, stdin=None, timeout=None):
            url = args[-1].removeprefix('https://api.github.com/')
            asked.append(url)
            if url not in served:
                return subprocess.CompletedProcess(
                    ['gh'], 1, b'HTTP/2.0 404 R\r\n\r\n{"message": "Not Found"}', b''
                )
            body, nxt = served[url]
            head = 'HTTP/2.0 200 OK\n'
            if nxt:
                head += f'Link: <https://api.github.com/{nxt}>; rel="next"\r\n'
            out = (head + '\r\n').encode() + json.dumps(body).encode()
            return subprocess.CompletedProcess(['gh'], 0, out, b'')

        client = ghrest.Client(run=run, sleep=lambda _s: None)
        with (
            unittest.mock.patch.object(ghrest, 'runs', client.runs),
            unittest.mock.patch.object(ghrest, 'pages', client.pages),
        ):
            return promote.release_runs('demo', self.SHA), asked

    def path(self, tail=''):
        return f'repos/cplieger/demo{RUNS_PATH}?branch=main&head_sha={self.SHA}{tail}'

    def first(self, status=''):
        return self.path(
            f'&status={status}&per_page=100&page=1' if status else '&per_page=100&page=1'
        )

    def served(self, **pages):
        """Every status search answering no run, the listing answering none, then `pages`."""
        out = {self.first(s): ({'total_count': 0, 'workflow_runs': []}, None) for s in UNFINISHED}
        out[self.first()] = ({'total_count': 0, 'workflow_runs': []}, None)
        return {**out, **pages}

    @staticmethod
    def listing(runs, total=None):
        return {'total_count': len(runs) if total is None else total, 'workflow_runs': runs}

    def test_an_unfinished_run_behind_a_saturated_listing_holds_the_gate(self):
        """Ten full pages of completed runs end the unfiltered search at its
        1,000-result ceiling while an unfinished run of main sits past them."""
        pages = {}
        for n in range(1, 11):
            url = self.first() if n == 1 else self.path(f'&per_page=100&after=c{n}')
            nxt = self.path(f'&per_page=100&after=c{n + 1}') if n < 10 else None
            done = [{'id': n * 1000 + i, 'status': 'completed'} for i in range(100)]
            pages[url] = (self.listing(done, 1500), nxt)
        busy = {'id': 1, 'status': 'in_progress'}
        got, _ = self.runs(
            self.served(**{self.first('in_progress'): (self.listing([busy]), None)}, **pages)
        )
        committed = datetime.now(UTC)
        with unittest.mock.patch.object(promote, 'release_runs', return_value=got):
            self.assertEqual(promote.main_release_in_flight('demo', self.SHA, committed), [busy])

    def test_an_unfinished_run_on_a_later_page_of_its_search_holds_the_gate(self):
        later = self.path('&status=queued&per_page=100&after=t2')
        busy = {'id': 2, 'status': 'queued'}
        got, asked = self.runs(
            self.served(
                **{
                    self.first('queued'): (self.listing([], 1), later),
                    later: (self.listing([busy], 1), None),
                }
            )
        )
        self.assertEqual(got, [busy])
        self.assertIn(later, asked)

    def test_each_run_is_named_once_and_the_listing_is_read_to_its_first_run(self):
        busy = {'id': 7, 'status': 'in_progress'}
        got, asked = self.runs(
            self.served(
                **{
                    self.first('in_progress'): (self.listing([busy]), None),
                    self.first(): (self.listing([busy, {'id': 6, 'status': 'completed'}]), 'x'),
                }
            )
        )
        self.assertEqual(got, [busy])
        self.assertEqual(asked, [*(self.first(s) for s in UNFINISHED), self.first()])

    def test_no_run_listed_at_all_is_an_empty_answer(self):
        got, _ = self.runs(self.served())
        self.assertEqual(got, [])

    def test_a_completed_run_alone_clears_the_gate(self):
        done = {'id': 3, 'status': 'completed'}
        got, _ = self.runs(self.served(**{self.first(): (self.listing([done]), None)}))
        self.assertEqual(got, [done])
        with unittest.mock.patch.object(promote, 'release_runs', return_value=got):
            self.assertIsNone(promote.main_release_in_flight('demo', self.SHA, datetime.now(UTC)))

    def test_a_status_search_at_the_ceiling_is_a_gh_error(self):
        full = self.path('&status=waiting&per_page=100&after=w2')
        with self.assertRaises(promote.GhError) as caught:
            self.runs(
                self.served(
                    **{
                        self.first('waiting'): (self.listing([], 1000), full),
                        full: (self.listing([], 1000), None),
                    }
                )
            )
        self.assertIn('search ceiling', str(caught.exception))

    def test_a_bare_list_continuation_is_a_gh_error_not_the_end(self):
        later = self.path('&status=pending&per_page=100&after=t2')
        pages = {self.first('pending'): (self.listing([], 1), later), later: ([], None)}
        with self.assertRaises(promote.GhError):
            self.runs(self.served(**pages))

    def test_a_run_without_an_id_or_status_is_a_gh_error(self):
        for run in (
            {'status': 'queued'},
            {'id': 1, 'status': None},
            {'id': '1', 'status': 'queued'},
        ):
            with self.subTest(run=run), self.assertRaises(promote.GhError):
                self.runs(self.served(**{self.first('queued'): (self.listing([run]), None)}))

    def test_a_failed_page_is_a_gh_error_not_an_empty_listing(self):
        with self.assertRaises(promote.GhError):
            self.runs({})


class Snapshot(unittest.TestCase):
    run_snapshot = staticmethod(run_snapshot)

    def test_outputs_wait_for_every_release_run_of_main(self):
        busy, done = [{'status': 'in_progress'}], [{'status': 'completed'}]
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            rc, values, calls = self.run_snapshot(fx, runs=[busy, [{'status': 'queued'}], done])
        self.assertEqual((rc, values), (0, {'repo': 'demo', 'target': t, 'main': m}))
        polls = [c for c in calls if RUNS_PATH in c]
        self.assertEqual(len(polls), 3)
        self.assertIn(f'head_sha={m}', polls[0])

    def test_a_release_of_main_that_does_not_finish_is_refused(self):
        polls = promote.MAIN_RUN_WAIT_SECONDS // promote.MAIN_RUN_POLL_SECONDS + 1
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, _ = go_repo(fx)
            fx.publish()
            with redirect_stderr(io.StringIO()) as err:
                rc, values, _ = self.run_snapshot(fx, runs=[[{'status': 'in_progress'}]] * polls)
        self.assertEqual((rc, values), (1, {}))
        self.assertIn(
            f"::error::refused: main's head {m[:12]} has 1 release run(s) still running after "
            f'{promote.MAIN_RUN_WAIT_SECONDS // 60} minutes, so rerun once it finishes',
            err.getvalue(),
        )

    def test_a_failed_read_of_main_s_release_runs_fails_the_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            go_repo(fx)
            fx.publish()
            with redirect_stderr(io.StringIO()) as err:
                rc, values, _ = self.run_snapshot(fx, runs=[promote.GhError('HTTP 502')])
        self.assertEqual((rc, values), (1, {}))
        self.assertIn('::error::HTTP 502', err.getvalue())

    def test_outputs_are_the_dev_head_and_main_head(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            rc, values, _ = self.run_snapshot(fx)
        self.assertEqual(rc, 0)
        self.assertEqual(values, {'repo': 'demo', 'target': t, 'main': m})

    def test_an_abbreviated_target_on_dev_resolves_to_its_full_sha(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.commit('feat: later', {'b.go': 'package main\n'})
            fx.publish()
            rc, values, _ = self.run_snapshot(fx, target=t[:10])
        self.assertEqual((rc, values['target'], values['main']), (0, t, m))

    def test_single_main_repos_are_refused_before_any_read(self):
        # A malformed name never reaches here: RepositoryName below.
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            for repo in ('tool-catalog', 'ci'):
                with self.subTest(repo=repo):
                    rc, values, calls = self.run_snapshot(fx, repo=repo)
                    self.assertEqual((rc, values, calls), (1, {}, []))

    def test_a_dev_only_repo_is_refused_before_any_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            rc, values, calls = self.run_snapshot(Fixture(tmp), repo='subflux')
            self.assertEqual((rc, values, calls), (1, {}, []))

    def test_a_main_default_archived_forked_or_private_repo_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            go_repo(fx)
            fx.publish()
            self.assertEqual(self.run_snapshot(fx)[0], 0)
            for meta, why in (
                ({'default_branch': 'main'}, 'the default branch of demo is main, not dev'),
                ({'archived': True}, 'demo is archived or a fork'),
                ({'fork': True}, 'demo is archived or a fork'),
                ({'visibility': 'private'}, 'demo is not public'),
                ({'visibility': None}, 'demo is not public'),
                ({'archived': None}, 'demo is not a two-branch repository'),
            ):
                with self.subTest(meta=meta), redirect_stderr(io.StringIO()) as err:
                    rc, values, _ = self.run_snapshot(fx, meta=meta)
                self.assertEqual((rc, values), (1, {}))
                self.assertIn(f'::error::refused: {why}', err.getvalue())

    def test_a_target_off_dev_first_parent_history_or_already_on_main_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, _ = go_repo(fx)
            fx.g('checkout', '-q', '-b', 'side', m)
            side = fx.commit('feat: side', {'s.go': 'package main\n'})
            fx.g('checkout', '-q', 'dev')
            fx.g('merge', '-q', '--no-ff', '-m', 'merge side', 'side')
            fx.publish()
            for target in (side, m, 'not-a-sha'):
                with self.subTest(target=target):
                    rc, values, _ = self.run_snapshot(fx, target=target)
                    self.assertEqual((rc, values), (1, {}))

    def test_each_owner_snapshots_only_its_own_repository(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            for as_owner in promote.owner.KNOWN_OWNERS:
                with (
                    self.subTest(owner=as_owner),
                    unittest.mock.patch.object(promote, 'OWNER', as_owner),
                ):
                    rc, values, calls = self.run_snapshot(fx)
                    self.assertEqual((rc, values), (0, {'repo': 'demo', 'target': t, 'main': m}))
                    self.assertEqual(calls[0], f'repos/{as_owner}/demo')
                    self.assertTrue(all(c.startswith(f'repos/{as_owner}/demo') for c in calls))

    def test_a_repository_github_answers_under_another_name_is_refused_before_any_clone(self):
        """GitHub answers a moved or renamed repository at its old path, so a ci of one
        owner would otherwise promote a repository that moved to the other."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            for as_owner, full in (
                ('cplieger', 'escarcelle/demo'),
                ('escarcelle', 'cplieger/demo'),
                ('cplieger', 'cplieger/demo-renamed'),
                ('cplieger', 'evil/demo'),
                ('cplieger', None),
            ):
                with (
                    self.subTest(owner=as_owner, full=full),
                    unittest.mock.patch.object(promote, 'OWNER', as_owner),
                    redirect_stderr(io.StringIO()) as err,
                ):
                    rc, values, calls = self.run_snapshot(fx, meta={'full_name': full})
                self.assertEqual((rc, values, calls), (1, {}, [f'repos/{as_owner}/demo']))
                self.assertIn(
                    f'::error::refused: GitHub answers {as_owner}/demo as {full}, '
                    f'not a repository of {as_owner}',
                    err.getvalue(),
                )


class GoModuleGate(unittest.TestCase):
    """declares_go_module decides whether check 6 reads the plan at all, so its predicate must
    stay wider than compute.sh's, which refuses on any module path a release would leave."""

    def gate(self, *paths):
        repo = types.SimpleNamespace(paths=lambda _sha: list(paths))
        return promote.declares_go_module(repo, 'a' * 40)

    def test_every_go_mod_opens_the_gate_whatever_major_its_path_declares(self):
        for paths in (
            ('go.mod',),
            ('sub/go.mod',),
            ('a/b/c/go.mod',),
            ('main.go', 'sub/go.mod', 'package.json'),
        ):
            with self.subTest(paths=paths):
                self.assertTrue(self.gate(*paths))

    def test_a_tree_with_no_module_needs_no_plan_read(self):
        for paths in ((), ('package.json', 'Dockerfile'), ('notgo.mod',), ('go.mod.tmpl',)):
            with self.subTest(paths=paths):
                self.assertFalse(self.gate(*paths))


class Checks(unittest.TestCase):
    def run_check(self, fx, m, t, *, classify=None, extra=(), patches=()):
        plan = fx.work / 'plan.json'
        summary = fx.work / 'summary.md'
        args = promote.parse_args(
            [
                '--work-dir',
                str(fx.work),
                'check',
                '--repo',
                fx.name,
                '--main',
                m,
                '--target',
                t,
                '--plan-file',
                str(plan),
                *extra,
            ]
        )
        with (
            unittest.mock.patch.object(promote, 'CLONE_URL', fx.url()),
            unittest.mock.patch.object(
                promote, 'load_classify', return_value=classify or fake_classify()
            ),
            unittest.mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}),
        ):
            for p in patches:
                p.start()
            try:
                rc = promote.cmd_check(args)
            finally:
                for p in patches:
                    p.stop()
        written = summary.read_text() if summary.exists() else ''
        return rc, (json.loads(plan.read_text()) if plan.exists() else None), written

    def test_every_check_passing_plans_r_from_exactly_m_and_t(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            rc, plan, summary = self.run_check(fx, m, t, extra=['--dry-run'])
            tree = fx.g('rev-parse', f'{t}^{{tree}}')
        self.assertEqual(rc, 0, summary)
        self.assertEqual(plan['repo'], 'demo')
        self.assertEqual(plan['parents'], [m, t])
        self.assertEqual(plan['tree'], tree)
        self.assertEqual(plan['message'], promote.RECONCILIATION_SUBJECT + '\n')
        self.assertIn('Dry run: main is not moved.', summary)

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_lane_numbered_outside_its_declared_major_is_held_and_main_still_moves(self):
        for lane, module, tag, refusal, _ in DECLARED_MAJOR_CASES:
            if lane == '.':
                continue
            with self.subTest(module=module), tempfile.TemporaryDirectory() as tmp:
                fx = Fixture(tmp)
                m, t = declared_major_repo(fx, lane, module, tag)
                fx.publish()
                rc, plan, summary = self.run_check(fx, m, t)
                self.assertEqual(rc, 0, summary)
                self.assertEqual(plan['parents'], [m, t])
                self.assertIn(
                    f'\n[module-path.major-outside] Held back: lane `{lane}` publishes nothing '
                    f'at R. ` {refusal}',
                    summary,
                )

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_root_numbered_outside_its_declared_major_refuses_before_any_move(self):
        lane, module, tag, refusal, _ = next(c for c in DECLARED_MAJOR_CASES if c[0] == '.')
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = declared_major_repo(fx, lane, module, tag)
            fx.publish()
            with redirect_stderr(io.StringIO()) as err:
                rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn(f'\n- ` [module-path.major-outside] lane .: {refusal}', summary)
        self.assertIn(f'::error::[module-path.major-outside] lane .: {refusal}', err.getvalue())

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_lane_whose_go_mod_carries_no_readable_module_path_is_held_and_main_still_moves(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, 'sub')
            fx.publish()
            rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual(rc, 0, summary)
        self.assertEqual(plan['parents'], [m, t])
        self.assertIn(
            '\n[manifest.path-parenthesised] Held back: lane `sub` publishes nothing at R. '
            f'` sub/go.mod {UNNUMBERABLE}',
            summary,
        )

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_root_whose_go_mod_carries_no_readable_module_path_refuses_before_any_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, '.')
            fx.publish()
            with redirect_stderr(io.StringIO()) as err:
                rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn(f'\n- ` [manifest.path-parenthesised] lane .: go.mod {UNNUMBERABLE}', summary)
        self.assertIn(
            f'::error::[manifest.path-parenthesised] lane .: go.mod {UNNUMBERABLE}', err.getvalue()
        )

    def test_each_refused_lane_writes_its_code_before_its_line(self):
        plan = {
            '.': {'refused': 'go.mod why', 'refused_code': 'module-path.major-outside'},
            'a': {'refused': 'a/go.mod why', 'refused_code': 'manifest.path-parenthesised'},
            'b': {'refused': 'b/go.mod why', 'refused_code': 'module-path.major-outside'},
            'c': {'refused': '', 'refused_code': ''},
        }
        self.assertEqual(
            promote.check_declared_major(plan), ['[module-path.major-outside] lane .: go.mod why']
        )
        self.assertEqual(
            promote.refused_lines(plan),
            [
                (
                    '[manifest.path-parenthesised] Held back: lane `a` publishes nothing at R. '
                    '` a/go.mod why `'
                ),
                (
                    '[module-path.major-outside] Held back: lane `b` publishes nothing at R. '
                    '` b/go.mod why `'
                ),
            ],
        )

    def test_accepted_ids_reach_the_checks_and_the_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            seen = {}

            def checks(*args, accepted=frozenset(), **kwargs):
                seen['accepted'] = accepted
                return [], '', {}

            with unittest.mock.patch.object(promote, 'run_checks', side_effect=checks):
                rc, _, summary = self.run_check(
                    fx, m, t, extra=['--accept-vulnerabilities', 'CVE-2026-1, GHSA-x1y2-z3w4-v5u6']
                )
        self.assertEqual(rc, 0, summary)
        self.assertEqual(seen['accepted'], {'CVE-2026-1', 'GHSA-x1y2-z3w4-v5u6'})
        self.assertIn('Accepted without a fix here: CVE-2026-1, GHSA-x1y2-z3w4-v5u6.', summary)

    def test_a_malformed_accepted_id_is_a_usage_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            err = io.StringIO()
            with redirect_stderr(err):
                rc, plan, _ = self.run_check(fx, m, t, extra=['--accept-vulnerabilities', '$(x)'])
        self.assertEqual((rc, plan), (2, None))
        self.assertIn('not a vulnerability ID: $(x)', err.getvalue())

    def test_main_moved_since_the_snapshot_is_refused_before_any_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.g('checkout', '-q', 'main')
            fx.commit('fix(deps): bump', {'go.sum': 'x\n'})
            fx.publish()
            with unittest.mock.patch.object(
                promote, 'run_checks', side_effect=AssertionError('checked')
            ):
                rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn('main moved since the snapshot', summary)

    def test_a_target_whose_tree_equals_mains_has_nothing_to_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init',
                {'go.mod': GO_MOD, 'main.go': 'package main\n', 'cliff.toml': CLIFF_STABLE},
            )
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('fix(deps): rebuild', empty=True)
            fx.publish()
            rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn(
            "nothing to move: the target's tree equals main's, so a promotion would change no file",
            summary,
        )

    def test_a_test_only_target_passes_every_check_and_plans_r(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init',
                {'go.mod': GO_MOD, 'main.go': 'package main\n', 'cliff.toml': CLIFF_STABLE},
            )
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('test: cover main', {'x_test.go': 'package main\n'})
            fx.publish()
            rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual(rc, 0, summary)
        self.assertEqual(plan['parents'], [m, t])
        self.assertIn('Every check passed', summary)

    def test_dominance_refuses_a_hotfix_the_target_lacks_naming_its_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            _, t = go_repo(fx)
            fx.g('checkout', '-q', 'main')
            m = fx.commit('fix: hotfix', {'main.go': 'package main\n\n// fixed\n'})
            fx.publish()
            rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn("main.go: line 3 '// fixed' is not a line of the target's copy", summary)

    def test_dominance_accepts_a_hotfix_the_target_carries(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            go_repo(fx)
            t = fx.commit('feat: farewell', {'bye.go': 'package main\n'})
            fx.g('checkout', '-q', 'main')
            m = fx.commit('fix: hotfix', {'main.go': 'package main\n\n// hi\n'})
            fx.publish()
            rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual(rc, 0, summary)
        self.assertEqual(plan['parents'], [m, t])

    def test_dominance_accepts_a_sync_owned_file_equal_to_the_canonical_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            _, t0 = go_repo(fx)
            canonical = (ROOT / '.editorconfig').read_text()
            t = fx.commit('chore(sync): editorconfig', {'.editorconfig': canonical})
            fx.g('checkout', '-q', 'main')
            m = fx.commit('chore(sync): editorconfig', {'.editorconfig': 'root = true\n'})
            fx.publish()
            classify = fake_classify(sources={'.editorconfig': '.editorconfig'})
            rc, _, summary = self.run_check(fx, m, t, classify=classify)
            self.assertEqual(rc, 0, summary)
            fx.g('checkout', '-q', 'dev')
            t2 = fx.commit('chore: drift', {'.editorconfig': canonical + '# drift\n'})
            fx.publish()
            rc, _, summary = self.run_check(fx, m, t2, classify=classify)
        self.assertNotEqual(t0, t2)
        self.assertEqual(rc, 1)
        self.assertIn('sync-owned, target equals neither main nor a recent canonical copy', summary)

    def test_dominance_accepts_only_a_copy_the_sync_wrote_lately(self):
        old, new = 'root = true\n# v2\n', 'root = true\n# v3\n'
        root = 'root = true\n'
        for name, dev, main, days, want in (
            ('replaced yesterday', old, root, 1, 0),
            ('replaced two weeks ago', old, root, 14, 1),
            ('older than what main has', old, new, 1, 1),
            ('never the sync', old + '# mine\n', root, 1, 1),
        ):
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                ci = Path(tmp) / 'ci'
                ci.mkdir()
                at = (datetime.now(UTC) - timedelta(days=days)).isoformat()
                git = functools.partial(
                    subprocess.run,
                    cwd=ci,
                    check=True,
                    env={**os.environ, **GIT_ENV, 'GIT_COMMITTER_DATE': at},
                )
                git(['git', 'init', '-q'])
                for text in (old, new):
                    (ci / 'editorconfig').write_text(text)
                    git(['git', 'add', 'editorconfig'])
                    git(['git', 'commit', '-q', '-m', 'x'])
                fx = Fixture(tmp)
                go_repo(fx)
                t = fx.commit('chore(sync): files', {'.editorconfig': dev})
                fx.g('checkout', '-q', 'main')
                m = fx.commit('chore(sync): files', {'.editorconfig': main})
                fx.publish()
                classify = fake_classify(sources={'.editorconfig': 'editorconfig'})
                with unittest.mock.patch.object(promote, 'CI_ROOT', ci):
                    rc, _, summary = self.run_check(fx, m, t, classify=classify)
                self.assertEqual(rc, want, summary)

    def test_the_job_that_checks_has_the_whole_history(self):
        doc = yaml.safe_load((ROOT / '.github' / 'workflows' / 'promote.yaml').read_text())
        checking = [
            job['steps']
            for job in doc['jobs'].values()
            if any('promote" check ' in str(step.get('run')) for step in job.get('steps', ()))
        ]
        self.assertEqual(len(checking), 1)
        self.assertEqual(checking[0][0]['with']['fetch-depth'], 0)

    def test_a_dominance_refusal_is_one_literal_summary_item_and_annotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            _, t = go_repo(fx)
            fx.g('checkout', '-q', 'main')
            fixed = {'main.go': 'package main\n\n// hi\n\tfixed()\n', 'NOTES.md': '**Note** a\\b\n'}
            m = fx.commit('fix: hotfix', fixed)
            fx.publish()
            with redirect_stderr(io.StringIO()) as err:
                rc, plan, summary = self.run_check(fx, m, t)
        self.assertEqual((rc, plan), (1, None))
        tab = "main.go: line 4 '\\tfixed()' is not a line of the target's copy"
        note = (
            "NOTES.md: line 1 '**Note** a\\\\b' is not a line of the target, which has no such file"
        )
        for reason in (tab, note):
            self.assertIn(f'\n- ` dominance: FAIL {reason} `\n', summary)
            self.assertIn(f'::error::dominance: FAIL {reason}\n', err.getvalue())

    def test_a_passing_dominance_report_shows_each_name_once_in_the_log(self):
        names = {'a\\b.md': 'kept\n', 'tab\tname.md': 'kept\n'}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            go_repo(fx)
            t = fx.commit('docs: notes', names)
            fx.g('checkout', '-q', 'main')
            m = fx.commit('docs: notes', names)
            fx.publish()
            with redirect_stdout(io.StringIO()) as out:
                rc, _, summary = self.run_check(fx, m, t)
        self.assertEqual(rc, 0, summary)
        for shown in ('a\\\\b.md', 'tab\\tname.md'):
            self.assertIn(
                f'- ok   {shown}: every line main added is a line of the target', out.getvalue()
            )

    def test_the_summary_write_keeps_a_name_that_is_not_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            summary = Path(tmp) / 'summary.md'
            with (
                unittest.mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': str(summary)}),
                redirect_stdout(io.StringIO()),
            ):
                promote.write_summary('a\udcffb\n')
            self.assertEqual(summary.read_text(), 'a\\udcffb\n')

    def test_a_summary_value_is_a_code_span_of_its_shown_text(self):
        self.assertEqual(promote.md_literal('bad\nname'), '` bad\\nname `')
        self.assertEqual((promote.md_literal(''), promote.md_literal('  ')), ('', '`  `'))
        self.assertEqual(promote.md_literal('a `b` ``c'), '``` a `b` ``c ```')
        (held,) = promote.held_lines({'sub': ['go.mod: x v1\nhint']})
        self.assertIn('(` go.mod: x v1\\nhint `)', held)
        plan = {'sub': {'refused_code': 'c', 'refused': 'bad\nname'}}
        self.assertEqual(
            promote.refused_lines(plan),
            ['[c] Held back: lane `sub` publishes nothing at R. ` bad\\nname `'],
        )

    def test_dominance_fails_closed_until_classify_repos_publishes_the_sync_set(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            rc, _, summary = self.run_check(fx, m, t, classify=types.SimpleNamespace())
        self.assertEqual(rc, 1)
        self.assertIn('publishes no sync_owned_patterns()/canonical_sources()', summary)

    def test_a_failed_classifier_tags_read_is_a_named_dominance_refusal(self):
        classify = promote.load_classify()
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            with unittest.mock.patch.object(classify, 'api_json', return_value=None):
                rc, plan, summary = self.run_check(fx, m, t, classify=classify)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn(
            '- ` dominance: classify-repos.py: tags read failed for demo; aborting rather than '
            'guessing the cliff tier `',
            summary,
        )

    def test_a_wrong_shape_classifier_tags_page_is_a_named_dominance_refusal(self):
        classify = promote.load_classify()
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            with unittest.mock.patch.object(classify, 'api_json', return_value={'message': 'x'}):
                rc, plan, summary = self.run_check(fx, m, t, classify=classify)
        self.assertEqual((rc, plan), (1, None))
        self.assertIn(
            '- ` dominance: classify-repos.py: tags read failed for demo; aborting', summary
        )

    def test_purity_refuses_a_first_party_dev_pin(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, _ = go_repo(fx)
            t = fx.commit(
                'fix(deps): pre-release',
                {'go.mod': GO_MOD + 'require github.com/cplieger/httpx v5.0.4-dev.1\n'},
            )
            fx.publish()
            rc, _, summary = self.run_check(fx, m, t)
        self.assertEqual(rc, 1)
        self.assertIn('lane .: a first-party dependency is pinned at a dev version', summary)
        self.assertIn('github.com/cplieger/httpx v5.0.4-dev.1', summary)

    def test_purity_refuses_a_manifest_it_cannot_read_and_still_judges_the_rest(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, _ = go_repo(fx)
            t = fx.commit(
                'fix(deps): pre-release',
                {
                    'go.mod': GO_MOD + 'require github.com/cplieger/httpx v5.0.4-dev.1\n',
                    'package.json': '{"dependencies": []}',
                },
            )
            fx.publish()
            rc, _, summary = self.run_check(fx, m, t)
        self.assertEqual(rc, 1)
        self.assertIn(
            'lane .: dependencies in package.json is not an object, so the first-party pins in '
            'package.json cannot be judged. Fix package.json on dev',
            summary,
        )
        self.assertIn('github.com/cplieger/httpx v5.0.4-dev.1', summary)

    def test_an_image_repo_resolves_and_scans_its_dev_digest_and_trails_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init', {'Dockerfile': 'FROM scratch\n', 'main.go': 'package main\n'}
            )
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('feat: more', {'main.go': 'package main\n// more\n'})
            fx.publish()
            seen = {}

            def vulns(clone, repo, main, digest, accepted):
                seen['vulns'] = (repo, main, digest)
                return []

            patches = (
                unittest.mock.patch.object(promote, 'check_digest', return_value=(DIGEST, [])),
                unittest.mock.patch.object(promote, 'check_vulnerabilities', side_effect=vulns),
            )
            rc, plan, summary = self.run_check(fx, m, t, patches=patches)
        self.assertEqual(rc, 0, summary)
        self.assertEqual(seen['vulns'], ('demo', m, DIGEST))
        self.assertEqual(
            plan['message'], f'{promote.RECONCILIATION_SUBJECT}\n\nPromoted-Digest: {DIGEST}\n'
        )

    def test_a_test_only_image_target_still_trails_its_dev_digest(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init', {'Dockerfile': 'FROM scratch\n', 'main.go': 'package main\n'}
            )
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('test: cover main', {'main_test.go': 'package main\n'})
            fx.publish()
            patches = (
                unittest.mock.patch.object(promote, 'check_digest', return_value=(DIGEST, [])),
                unittest.mock.patch.object(promote, 'check_vulnerabilities', return_value=[]),
            )
            rc, plan, summary = self.run_check(fx, m, t, patches=patches)
        self.assertEqual(rc, 0, summary)
        self.assertEqual(plan['parents'], [m, t])
        self.assertEqual(
            plan['message'], f'{promote.RECONCILIATION_SUBJECT}\n\nPromoted-Digest: {DIGEST}\n'
        )

    def test_a_tampered_preview_output_changes_nothing_check_plans(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            forged = {
                'repo': 'demo',
                'sha': '0' * 40,
                'tree': '1' * 40,
                'parents': ['2' * 40, '3' * 40],
                'message': 'x',
            }
            (fx.work / 'plan.json').write_text(json.dumps(forged))
            (fx.work / 'demo-notes.md').write_text('forged')
            (fx.work / 'demo.output').write_text('state={"forged": true}\n')
            rc, plan, _ = self.run_check(fx, m, t)
        self.assertEqual(rc, 0)
        self.assertEqual(plan['parents'], [m, t])
        self.assertNotEqual(plan['tree'], forged['tree'])


STUB_CURL = r"""#!/usr/bin/env bash
out="" url="" head=false status_out=false
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    -w) status_out=true; shift ;;
    -H | --connect-timeout | --max-time | --retry | --retry-max-time) shift ;;
    -*I*) head=true ;;
    -*) ;;
    *) url=$1 ;;
  esac
  shift
done
echo "$url" >>"$STUB_LOG"
case "$url" in
  */token*)
    echo '{"token":"t"}' >"$out"
    if [ "$status_out" = true ]; then printf 200; fi
    ;;
  */manifests/sha-*)
    sha=${url##*/sha-}
    if grep -qx "$sha" "$STUB_IMAGES"; then
      printf 'HTTP/2 200\r\ndocker-content-digest: sha256:%s\r\n\r\n' "$(printf '%064d' 7)"
    else
      exit 22
    fi
    ;;
  *) exit 22 ;;
esac
"""
STUB_COSIGN = r"""#!/usr/bin/env bash
echo "cosign $*" >>"$STUB_LOG"
if [ "${STUB_SIGNED:-yes}" = yes ]; then exit 0; fi
echo 'Error: no matching signatures' >&2
exit 1
"""


class RetainedDigest(unittest.TestCase):
    """The retained-digest check runs the real promote-digest.sh against stubbed registry and cosign answers."""

    def run_digest(self, built: list[str], signed: bool, *, target: str = 'docs'):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            fx.commit('feat: init', {'Dockerfile': 'FROM scratch\n', 'main.go': 'package main\n'})
            fx.g('checkout', '-q', '-b', 'dev')
            b = fx.commit('feat: build', {'main.go': 'package main\n// b\n'})
            if target == 'rebuild':
                t = fx.commit('fix(deps): rebuild against refreshed base packages', empty=True)
            else:
                t = fx.commit('docs: readme', {'README.md': '# x\n'})
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            for name, body in (('curl', STUB_CURL), ('cosign', STUB_COSIGN)):
                (bin_dir / name).write_text(body)
                (bin_dir / name).chmod(0o755)
            images = Path(tmp) / 'images'
            images.write_text(''.join({'b': b, 't': t}[x] + '\n' for x in built))
            log = Path(tmp) / 'log'
            env = {
                'PATH': f'{bin_dir}:{os.environ["PATH"]}',
                'STUB_IMAGES': str(images),
                'STUB_LOG': str(log),
                'STUB_SIGNED': 'yes' if signed else 'no',
            }
            repo = promote.inventory.Repo(str(fx.src))
            layout = promote.layout_of(repo, t)
            with unittest.mock.patch.dict(os.environ, env):
                sig = promote.path_significance(fx.src, b, t, layout)
                got = promote.check_digest(fx.src, 'demo', t, layout, sig)
            return got, log.read_text() if log.exists() else '', b

    def test_a_docs_only_target_re_tags_its_nearest_built_ancestor(self):
        (digest, refusals), log, b = self.run_digest(['b'], signed=True)
        self.assertEqual((digest, refusals), ('sha256:' + '0' * 63 + '7', []))
        self.assertIn('--certificate-github-workflow-repository cplieger/demo', log)
        self.assertIn(f'--certificate-github-workflow-sha {b}', log)

    def test_a_dev_head_that_is_a_skipped_rebuild_re_tags_its_parents_image(self):
        (digest, refusals), log, b = self.run_digest(['b'], signed=True, target='rebuild')
        self.assertEqual((digest, refusals), ('sha256:' + '0' * 63 + '7', []))
        self.assertIn(f'--certificate-github-workflow-sha {b}', log)

    def test_no_retained_image_is_refused(self):
        (digest, refusals), _, _ = self.run_digest([], signed=True)
        self.assertEqual(digest, '')
        self.assertEqual(len(refusals), 1)
        self.assertIn('no complete dev image to re-tag', refusals[0])

    def test_an_image_whose_build_stopped_before_signing_is_refused(self):
        (digest, refusals), log, _ = self.run_digest(['b'], signed=False)
        self.assertIn('cosign verify', log)
        self.assertEqual(digest, '')
        self.assertIn('no complete dev image to re-tag', refusals[0])


class ResolvedDigest(unittest.TestCase):
    """`create` resolves the promoted digest itself rather than trusting the plan file, and that
    resolution reads the registry, so it runs here against the real promote-digest.sh and the
    same stubbed registry and cosign answers the retained-digest cases use."""

    def resolve(self, files: dict[str, str], *, built: bool, signed: bool = True):
        """(resolved_digest for a promotion of T, the stub's request log), raising as cmd_create
        sees it."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit('feat: init', files)
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('feat: more', {'main.go': 'package main\n// more\n'})
            fx.publish()
            bin_dir = Path(tmp) / 'bin'
            bin_dir.mkdir()
            for name, body in (('curl', STUB_CURL), ('cosign', STUB_COSIGN)):
                (bin_dir / name).write_text(body)
                (bin_dir / name).chmod(0o755)
            images = Path(tmp) / 'images'
            images.write_text(f'{t}\n' if built else '')
            log = Path(tmp) / 'log'
            env = {
                'PATH': f'{bin_dir}:{os.environ["PATH"]}',
                'STUB_IMAGES': str(images),
                'STUB_LOG': str(log),
                'STUB_SIGNED': 'yes' if signed else 'no',
            }
            with (
                unittest.mock.patch.object(promote, 'CLONE_URL', fx.url()),
                unittest.mock.patch.dict(os.environ, env),
            ):
                digest = promote.resolved_digest('demo', m, t, fx.work)
            return digest, log.read_text() if log.exists() else ''

    def test_an_image_repository_resolves_the_digest_the_registry_serves(self):
        digest, log = self.resolve(
            {'Dockerfile': 'FROM scratch\n', 'main.go': 'package main\n'}, built=True
        )
        self.assertEqual(digest, 'sha256:' + '0' * 63 + '7')
        self.assertIn('cosign verify', log)

    def test_a_repository_that_builds_no_image_resolves_no_digest_and_reads_no_registry(self):
        digest, log = self.resolve({'go.mod': GO_MOD, 'main.go': 'package main\n'}, built=False)
        self.assertEqual((digest, log), ('', ''))

    def test_no_retained_image_raises_rather_than_resolving_an_empty_digest(self):
        # An empty digest is a legal value downstream: it skips `tag` and takes move's no-image
        # arm, so a refusal that became one would promote an image no check read.
        with self.assertRaises(promote.GhError) as caught:
            self.resolve({'Dockerfile': 'FROM scratch\n', 'main.go': 'package main\n'}, built=False)
        self.assertIn('no complete dev image to re-tag', str(caught.exception))


class Vulnerabilities(unittest.TestCase):
    def run_vulns(self, ours, theirs, findings, *, tag='v1.0.0', accepted=frozenset()):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit('feat: init', {'Dockerfile': 'FROM scratch\n'})
            if tag:
                fx.g('tag', tag)
            refs = {}

            def platforms(repo, digest, token):
                return ours if digest == DIGEST else theirs

            def tag_digest(repo, name, token):
                refs['tag'] = name
                return 'sha256:main'

            def scan(ref):
                refs.setdefault('scanned', []).append(ref)
                return findings.get(ref.rsplit('@', 1)[1], set())

            with (
                unittest.mock.patch.object(promote, 'release_runs', side_effect=AssertionError),
                unittest.mock.patch.object(promote, 'registry_token', return_value='t'),
                unittest.mock.patch.object(promote, 'tag_digest', side_effect=tag_digest),
                unittest.mock.patch.object(promote, 'platforms', side_effect=platforms),
                unittest.mock.patch.object(promote, 'trivy_findings', side_effect=scan),
            ):
                return promote.check_vulnerabilities(fx.src, 'demo', m, DIGEST, accepted), refs

    def test_an_accepted_id_passes_and_every_other_new_finding_still_refuses(self):
        findings = {'t': {('CVE-1', 'undici'), ('CVE-2', 'zlib')}, 'm': set()}
        out = io.StringIO()
        with redirect_stdout(out):
            got, _ = self.run_vulns(
                {'linux/amd64': 't'}, {'linux/amd64': 'm'}, findings, accepted=frozenset({'CVE-1'})
            )
        self.assertEqual(len(got), 1, got)
        self.assertIn('CVE-2 in zlib', got[0])
        self.assertIn('accept_vulnerabilities naming it', got[0])
        self.assertIn('CVE-1 in undici accepted', out.getvalue())

    def test_a_fixable_finding_main_lacks_is_refused_per_platform(self):
        ours = {'linux/amd64': 't-amd', 'linux/arm64': 't-arm'}
        theirs = {'linux/amd64': 'm-amd', 'linux/arm64': 'm-arm'}
        findings = {
            't-amd': {('CVE-1', 'openssl'), ('CVE-2', 'zlib')},
            'm-amd': {('CVE-2', 'zlib')},
            't-arm': {('CVE-3', 'musl')},
            'm-arm': set(),
        }
        got, refs = self.run_vulns(ours, theirs, findings)
        self.assertEqual(refs['tag'], 'v1.0.0')
        self.assertEqual(len(refs['scanned']), 4)
        self.assertEqual(len(got), 2, got)
        self.assertIn('linux/amd64: CVE-1 in openssl', got[0])
        self.assertIn('linux/arm64: CVE-3 in musl', got[1])

    def test_findings_main_also_has_pass(self):
        got, _ = self.run_vulns(
            {'linux/amd64': 't'},
            {'linux/amd64': 'm'},
            {'t': {('CVE-1', 'x')}, 'm': {('CVE-1', 'x')}},
        )
        self.assertEqual(got, [])

    def test_a_platform_main_never_published_holds_every_finding_against_t(self):
        got, _ = self.run_vulns(
            {'linux/amd64': 't', 'linux/arm64': 'ta'},
            {'linux/amd64': 'm'},
            {'ta': {('CVE-9', 'y')}},
        )
        self.assertEqual(len(got), 1)
        self.assertIn('linux/arm64: CVE-9 in y', got[0])

    def test_a_platform_main_publishes_and_the_dev_image_lacks_is_refused(self):
        got, refs = self.run_vulns(
            {'linux/amd64': 't'},
            {'linux/amd64': 'm', 'linux/arm64': 'ma', 'linux/arm/v7': 'mv7'},
            {},
        )
        self.assertEqual(len(got), 2, got)
        self.assertIn("image linux/arm/v7: main's v1.0.0 publishes this platform", got[0])
        self.assertIn("image linux/arm64: main's v1.0.0 publishes this platform", got[1])
        self.assertEqual(sorted(r.rsplit('@', 1)[1] for r in refs['scanned']), ['m', 't'])

    def test_one_manifest_against_an_index_is_refused_as_a_shape_mismatch(self):
        index = {'linux/amd64': 'x', 'linux/arm64': 'xa'}
        for ours, theirs, main_shape, dev_shape in (
            ({'single': 't'}, index, 'a multi-platform index', 'one manifest'),
            (index, {'single': 'm'}, 'one manifest', 'a multi-platform index'),
        ):
            got, refs = self.run_vulns(ours, theirs, {})
            self.assertEqual(len(got), 1, got)
            self.assertIn(
                f"image: main's v1.0.0 is {main_shape} and the dev image is {dev_shape}", got[0]
            )
            self.assertNotIn('scanned', refs)

    def test_one_manifest_on_both_sides_is_scanned_as_one_platform(self):
        got, refs = self.run_vulns(
            {'single': 't'}, {'single': 'm'}, {'t': {('CVE-1', 'x')}, 'm': set()}
        )
        self.assertEqual(len(got), 1, got)
        self.assertIn('image single: CVE-1 in x', got[0])
        self.assertEqual(sorted(r.rsplit('@', 1)[1] for r in refs['scanned']), ['m', 't'])

    def test_no_stable_image_on_main_passes_without_a_scan(self):
        got, refs = self.run_vulns({'linux/amd64': 't'}, {}, {'t': {('CVE-1', 'x')}}, tag='')
        self.assertEqual((got, refs), ([], {}))


class StableImageOfARenamedRepo(unittest.TestCase):
    """check_vulnerabilities over GHCR answers: `packages` maps a package name to the
    stable tags it serves, every other tag read is a 404 (or `demo_head`'s HTTP code for
    demo's), and a pull token of a package other than demo and `packages` is a 403, as GHCR
    denies one for a package that does not exist. A GhError raised is returned as the result."""

    TAG = 'v1.0.0'

    def run_vulns(self, packages, statuses, demo_head=404):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit('feat: init', {'Dockerfile': 'FROM scratch\n'})
            fx.g('tag', self.TAG)
            seen = {'heads': [], 'platforms': [], 'scanned': [], 'statuses': []}

            def answer(sent):
                url = sent.url
                if '/token?' in url:
                    name = url.split(f'repository:{promote.OWNER}/', 1)[1].split(':', 1)[0]
                    if name != 'demo' and name not in packages:
                        return fake.Reply(403, b'')
                    return fake.Reply(200, {'token': f'tok-{name}'})
                name, ref = url.split(f'/v2/{promote.OWNER}/', 1)[1].split('/manifests/')
                seen['heads'].append(f'{name}:{ref}')
                digest = packages.get(name, {}).get(ref)
                if digest is None:
                    return fake.Reply((demo_head if name == 'demo' else 404), b'')
                return fake.Reply(200, b'', {'Docker-Content-Digest': digest})

            fake.install(self, fake.Served(answer, 'ghcr.io'))

            def pages(path, *args, **kwargs):
                seen['statuses'].append(path)
                return statuses

            def platforms(repo, digest, token):
                seen['platforms'].append((repo, digest, token))
                return {'linux/amd64': 't' if digest == DIGEST else 'm'}

            def scan(ref):
                seen['scanned'].append(ref)
                return set()

            with (
                unittest.mock.patch.object(promote.ghrest, 'pages', side_effect=pages),
                unittest.mock.patch.object(promote, 'platforms', side_effect=platforms),
                unittest.mock.patch.object(promote, 'trivy_findings', side_effect=scan),
            ):
                try:
                    got = promote.check_vulnerabilities(fx.src, 'demo', m, DIGEST)
                except promote.GhError as err:
                    got = err
            seen['tag_commit'] = m
            return got, seen

    @staticmethod
    def receipt(name, tag='v1.0.0', owner='cplieger', state='success'):
        return {
            'context': f'release/complete/{tag}',
            'state': state,
            'target_url': f'https://github.com/{owner}/{name}/actions/runs/7',
        }

    def test_a_renamed_repo_scans_main_s_tag_in_the_package_it_was_released_under(self):
        got, seen = self.run_vulns(
            {'old-demo': {self.TAG: 'sha256:main'}},
            [self.receipt('demo', 'v0.9.0'), self.receipt('old-demo')],
        )
        self.assertEqual(got, [])
        self.assertEqual(seen['heads'], [f'demo:{self.TAG}', f'old-demo:{self.TAG}'])
        self.assertEqual(
            seen['statuses'], [f'repos/cplieger/demo/commits/{seen["tag_commit"]}/statuses']
        )
        self.assertEqual(
            seen['platforms'],
            [('demo', DIGEST, 'tok-demo'), ('old-demo', 'sha256:main', 'tok-old-demo')],
        )
        self.assertEqual(
            seen['scanned'], ['ghcr.io/cplieger/demo@t', 'ghcr.io/cplieger/old-demo@m']
        )

    def test_a_repo_serving_main_s_tag_under_its_own_name_reads_no_receipt(self):
        got, seen = self.run_vulns({'demo': {self.TAG: 'sha256:main'}}, [])
        self.assertEqual(got, [])
        self.assertEqual(seen['heads'], [f'demo:{self.TAG}'])
        self.assertEqual(seen['statuses'], [])
        self.assertEqual(
            seen['platforms'], [('demo', DIGEST, 'tok-demo'), ('demo', 'sha256:main', 'tok-demo')]
        )
        self.assertEqual(seen['scanned'], ['ghcr.io/cplieger/demo@t', 'ghcr.io/cplieger/demo@m'])

    def test_a_failed_read_of_main_s_tag_other_than_a_404_reads_no_receipt(self):
        for code in (401, 403, 500):
            with self.subTest(code=code):
                got, seen = self.run_vulns({}, [self.receipt('old-demo')], demo_head=code)
                self.assertIsInstance(got, promote.GhError)
                self.assertNotIsInstance(got, promote.RegistryNotFoundError)
                self.assertIn(f'demo/manifests/{self.TAG}: HTTP {code}', str(got))
                self.assertEqual(seen['heads'], [f'demo:{self.TAG}'])
                self.assertEqual(seen['statuses'], [])

    def test_an_organization_owner_takes_only_its_own_receipts(self):
        """A receipt posted before a move names the old owner, whose package the
        organization's ci never serves."""
        packages = {'old-demo': {self.TAG: 'sha256:main'}, 'older': {self.TAG: 'sha256:main'}}
        with unittest.mock.patch.object(promote, 'OWNER', 'escarcelle'):
            got, seen = self.run_vulns(
                packages,
                [
                    self.receipt('old-demo', owner='cplieger'),
                    self.receipt('older', owner='escarcelle'),
                ],
            )
            self.assertEqual(got, [])
            self.assertEqual(seen['heads'], [f'demo:{self.TAG}', f'older:{self.TAG}'])
            self.assertEqual(
                seen['statuses'], [f'repos/escarcelle/demo/commits/{seen["tag_commit"]}/statuses']
            )
            self.assertEqual(
                seen['scanned'], ['ghcr.io/escarcelle/demo@t', 'ghcr.io/escarcelle/older@m']
            )
            got, seen = self.run_vulns(packages, [self.receipt('old-demo', owner='cplieger')])
            self.assertEqual(len(got), 1, got)
            self.assertIn(f'ghcr.io/escarcelle/demo:{self.TAG}', got[0])
            self.assertEqual(seen['heads'], [f'demo:{self.TAG}'])
            self.assertEqual(seen['scanned'], [])

    def test_main_s_tag_in_no_package_a_receipt_of_it_names_is_refused(self):
        other_tag_package = {'other': {self.TAG: 'sha256:other'}, 'stale': {'v0.9.0': 'x'}}
        for label, statuses in (
            ('no receipt', []),
            ('a receipt naming a package without the tag', [self.receipt('stale')]),
            ('a receipt naming a package GHCR denies', [self.receipt('old-demo')]),
            (
                'receipts that are not this tag completing in this owner',
                [
                    self.receipt('other', 'v0.9.0'),
                    self.receipt('other', state='failure'),
                    self.receipt('other', owner='someone'),
                ],
            ),
        ):
            with self.subTest(label):
                got, seen = self.run_vulns(other_tag_package, statuses)
                self.assertEqual(len(got), 1, got)
                self.assertIn(f"main's {self.TAG} image", got[0])
                self.assertIn(f'ghcr.io/cplieger/demo:{self.TAG}', got[0])
                self.assertIn('then dispatch again', got[0])
                self.assertNotIn(f'other:{self.TAG}', seen['heads'])
                self.assertEqual(seen['scanned'], [])


class WaitForMainRelease(unittest.TestCase):
    def wait(self, answers, committed_ago):
        calls = iter(answers)
        clock = iter(range(0, 10**6, promote.MAIN_RUN_POLL_SECONDS))
        slept = []
        with unittest.mock.patch.object(
            promote, 'release_runs', side_effect=lambda repo, sha: next(calls)
        ):
            got = promote.wait_for_main_release(
                'demo',
                'm' * 40,
                datetime.now(UTC) - timedelta(seconds=committed_ago),
                sleep=slept.append,
                clock=lambda: next(clock),
            )
        return got, len(slept)

    def test_waits_until_every_run_of_main_is_complete(self):
        busy, done = [{'status': 'in_progress'}], [{'status': 'completed'}]
        self.assertEqual(self.wait([busy, busy, done], 30), ('', 2))

    def test_a_young_main_with_no_run_listed_yet_waits_for_one(self):
        self.assertEqual(self.wait([[], [{'status': 'completed'}]], 30), ('', 1))

    def test_an_old_main_with_no_run_has_none_in_flight(self):
        self.assertEqual(self.wait([[]], promote.MAIN_RUN_GRACE_SECONDS + 1), ('', 0))

    def test_gives_up_with_a_refusal(self):
        polls = promote.MAIN_RUN_WAIT_SECONDS // promote.MAIN_RUN_POLL_SECONDS + 1
        got, _ = self.wait([[{'status': 'queued'}]] * polls, 30)
        self.assertIn('still running', got)

    def test_one_read_names_the_runs_still_in_flight(self):
        busy, done = {'id': 7, 'status': 'in_progress'}, {'id': 6, 'status': 'completed'}
        young = datetime.now(UTC) - timedelta(seconds=30)
        old = datetime.now(UTC) - timedelta(seconds=promote.MAIN_RUN_GRACE_SECONDS + 1)
        for runs, committed, want in (
            ([busy, done], old, [busy]),
            ([], young, []),
            ([], old, None),
            ([done], young, None),
        ):
            with (
                self.subTest(runs=runs, young=committed is young),
                unittest.mock.patch.object(promote, 'release_runs', return_value=runs),
            ):
                self.assertEqual(promote.main_release_in_flight('demo', 'm' * 40, committed), want)


class Trivy(unittest.TestCase):
    def test_one_db_snapshot_fixable_high_and_critical_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            argv = Path(tmp) / 'argv'
            stub = Path(tmp) / 'trivy'
            report = {
                'Results': [
                    {'Vulnerabilities': [{'VulnerabilityID': 'CVE-1', 'PkgName': 'openssl'}]},
                    {'Vulnerabilities': None},
                ]
            }
            stub.write_text(
                f"#!/bin/sh\nprintf '%s\\n' \"$@\" >{argv}\necho '{json.dumps(report)}'\n"
            )
            stub.chmod(0o755)
            with unittest.mock.patch.dict(
                os.environ, {'TRIVY_BIN': str(stub), 'TRIVY_CACHE_DIR': '/db'}
            ):
                got = promote.trivy_findings('ghcr.io/cplieger/demo@sha256:x')
            args = argv.read_text().split('\n')
        self.assertEqual(got, {('CVE-1', 'openssl')})
        for flag in (
            '--skip-db-update',
            '--skip-java-db-update',
            '--ignore-unfixed',
            'HIGH,CRITICAL',
        ):
            self.assertIn(flag, args)
        self.assertEqual(args[args.index('--cache-dir') + 1], '/db')
        self.assertEqual(args[-2], 'ghcr.io/cplieger/demo@sha256:x')

    def test_a_failed_scan_is_a_read_failure(self):
        with (
            unittest.mock.patch.dict(os.environ, {'TRIVY_BIN': 'false'}),
            self.assertRaises(promote.GhError),
        ):
            promote.trivy_findings('x')


class Platforms(unittest.TestCase):
    def test_attestation_manifests_are_not_platforms(self):
        index = {
            'mediaType': 'application/vnd.oci.image.index.v1+json',
            'manifests': [
                {'digest': 'sha256:a', 'platform': {'os': 'linux', 'architecture': 'amd64'}},
                {
                    'digest': 'sha256:b',
                    'platform': {'os': 'linux', 'architecture': 'arm64', 'variant': 'v8'},
                },
                {'digest': 'sha256:c', 'platform': {'os': 'unknown', 'architecture': 'unknown'}},
            ],
        }
        with unittest.mock.patch.object(promote, 'registry_json', return_value=index):
            got = promote.platforms('demo', 'sha256:i', 't')
        self.assertEqual(got, {'linux/amd64': 'sha256:a', 'linux/arm64/v8': 'sha256:b'})


R_SHA = 'c' * 40
MAIN_SHA = '1' * 40
TARGET_SHA = '2' * 40
TREE_SHA = 'e' * 40
R_MESSAGE = f'{promote.RECONCILIATION_SUBJECT}\n\nPromoted-Digest: {DIGEST}\n'


def commit_doc(**over):
    doc = {
        'sha': R_SHA,
        'tree': {'sha': TREE_SHA},
        'parents': [{'sha': MAIN_SHA}, {'sha': TARGET_SHA}],
        'message': R_MESSAGE.rstrip('\n'),
    }
    doc.update(over)
    return doc


class Create(unittest.TestCase):
    PLAN: ClassVar[dict] = {
        'repo': 'demo',
        'digest': DIGEST,
        'sha': 'r' * 40,
        'tree': TREE_SHA,
        'parents': [MAIN_SHA, TARGET_SHA],
        'message': R_MESSAGE,
    }

    def run_create(self, answer, plan=None, tree=TREE_SHA, derived=DIGEST):
        calls = []

        def gh_send(method, path, body):
            calls.append((method, path, body))
            return answer

        with tempfile.TemporaryDirectory() as tmp:
            plan_file = Path(tmp) / 'plan.json'
            plan_file.write_text(json.dumps(plan or self.PLAN))
            out = Path(tmp) / 'out'
            out.write_text('')
            with (
                unittest.mock.patch.object(promote, 'gh_send', side_effect=gh_send),
                unittest.mock.patch.object(
                    promote, 'gh_json', return_value={'tree': {'sha': tree}}
                ),
                unittest.mock.patch.object(promote, 'resolved_digest', return_value=derived),
                unittest.mock.patch.dict(os.environ, {'GITHUB_OUTPUT': str(out)}),
            ):
                rc = promote.cmd_create(
                    promote.parse_args(
                        [
                            'create',
                            '--repo',
                            'demo',
                            '--main',
                            MAIN_SHA,
                            '--target',
                            TARGET_SHA,
                            '--plan-file',
                            str(plan_file),
                        ]
                    )
                )
            return rc, calls, out.read_text()

    def test_creates_r_and_outputs_it_with_the_digest_and_moves_no_ref(self):
        rc, calls, out = self.run_create(commit_doc())
        self.assertEqual(rc, 0)
        self.assertEqual([c[:2] for c in calls], [('POST', 'repos/cplieger/demo/git/commits')])
        self.assertEqual(calls[0][2]['parents'], [MAIN_SHA, TARGET_SHA])
        self.assertIn(f'r={R_SHA}', out.splitlines())
        self.assertIn(f'digest={DIGEST}', out.splitlines())

    def test_a_repository_that_builds_no_image_creates_r_with_no_digest(self):
        plan = self.PLAN | {'digest': '', 'message': promote.reconciliation_message('')}
        rc, _, out = self.run_create(commit_doc(message=plan['message']), plan=plan, derived='')
        self.assertEqual(rc, 0)
        self.assertIn('digest=', out.splitlines())

    def test_a_plan_naming_anything_the_snapshot_does_not_creates_nothing(self):
        other = 'sha256:' + 'b' * 64
        for over, tree in (
            ({'repo': 'other'}, TREE_SHA),
            ({'parents': [MAIN_SHA, 'f' * 40]}, TREE_SHA),
            ({'parents': [TARGET_SHA, MAIN_SHA]}, TREE_SHA),
            ({'tree': 'f' * 40}, TREE_SHA),
            ({}, 'f' * 40),
            ({'message': 'release: promote dev into main\n'}, TREE_SHA),
            ({'digest': 'sha256:not-a-digest'}, TREE_SHA),
            ({'digest': other}, TREE_SHA),
            # The digest and the trailer substituted together: the message agrees with the plan's
            # own digest, so only the digest create resolves itself catches the pair. tag would
            # otherwise push `promoted-<R>` onto an image no check read.
            ({'digest': other, 'message': promote.reconciliation_message(other)}, TREE_SHA),
            # And the pair emptied, which skips tag and moves main with no retention tag on the
            # image the promotion publishes.
            ({'digest': '', 'message': promote.reconciliation_message('')}, TREE_SHA),
        ):
            with self.subTest(over=over, tree=tree):
                rc, calls, out = self.run_create(commit_doc(), plan=self.PLAN | over, tree=tree)
                self.assertEqual((rc, calls, out), (1, [], ''))

    def test_a_created_commit_unlike_the_checked_one_outputs_nothing(self):
        for over in (
            {'tree': {'sha': 'f' * 40}},
            {'parents': [{'sha': TARGET_SHA}, {'sha': MAIN_SHA}]},
            {'message': 'release: promote dev into main'},
        ):
            with self.subTest(over=over):
                rc, _, out = self.run_create(commit_doc(**over))
                self.assertEqual((rc, out), (1, ''))


class FakeRegistry(fake.Peer):
    """ghcr.io: a token endpoint, one index manifest, and the tags pushed."""

    def __init__(self, body=b'{"manifests": []}', put_error=None, answer_digest=None):
        super().__init__('ghcr.io')
        self.body = body
        self.digest = 'sha256:' + __import__('hashlib').sha256(body).hexdigest()
        self.tags: dict[str, bytes] = {}
        self.calls: list[tuple[str, str]] = []
        self.put_error = put_error
        self.answer_digest = answer_digest

    def answer(self, sent):
        url, method = sent.url, sent.method
        self.calls.append((method, url.rsplit('/', 1)[-1]))
        if '/token?' in url:
            assert sent.headers['authorization'].startswith('Basic ')
            return fake.Reply(200, b'{"token": "push"}')
        name = url.rsplit('/', 1)[-1]
        if method == 'PUT':
            if self.put_error:
                return self.put_error
            self.tags[name] = sent.data
            self.put_type = sent.headers.get('content-type')
            return fake.Reply(201, b'')
        if name == self.digest:
            return fake.Reply(
                200, self.body, {'Content-Type': 'application/vnd.oci.image.index.v1+json'}
            )
        if name in self.tags:
            digest = (
                self.answer_digest
                or 'sha256:' + __import__('hashlib').sha256(self.tags[name]).hexdigest()
            )
            return fake.Reply(200, b'', {'Docker-Content-Digest': digest})
        return fake.Reply(404, b'')


class Tag(unittest.TestCase):
    def run_tag(self, registry, digest=None, env=None):
        args = ['tag', '--repo', 'demo', '--digest', digest or registry.digest, '--r', R_SHA]
        fake.install(self, registry)
        with unittest.mock.patch.dict(
            os.environ, {'GHCR_TOKEN': 'pat', 'GITHUB_STEP_SUMMARY': os.devnull, **(env or {})}
        ):
            return promote.cmd_tag(promote.parse_args(args))

    def test_pushes_the_digests_own_bytes_under_promoted_r_then_reads_it_back(self):
        registry = FakeRegistry()
        self.assertEqual(self.run_tag(registry), 0)
        tag = f'promoted-{R_SHA}'
        self.assertEqual(registry.tags, {tag: registry.body})
        self.assertEqual(registry.put_type, 'application/vnd.oci.image.index.v1+json')
        self.assertEqual(
            [m for m, _ in registry.calls], ['GET', 'GET', 'PUT', 'HEAD'], registry.calls
        )
        self.assertEqual(registry.calls[-1], ('HEAD', tag))

    def test_a_failed_write_or_a_different_read_back_fails(self):
        refused = fake.Reply('403 canary-reason', b'canary-body')
        for name, registry in (
            ('write refused', FakeRegistry(put_error=refused)),
            ('read back names another digest', FakeRegistry(answer_digest='sha256:' + 'b' * 64)),
        ):
            with self.subTest(name):
                self.assertEqual(self.run_tag(registry), 1)

    def test_bytes_that_are_not_the_digest_are_never_pushed(self):
        registry = FakeRegistry()
        registry.digest = DIGEST
        self.assertEqual(self.run_tag(registry, digest=DIGEST), 1)
        self.assertEqual(registry.tags, {})

    def test_refuses_without_a_credential_or_with_a_malformed_digest(self):
        self.assertEqual(self.run_tag(FakeRegistry(), env={'GHCR_TOKEN': ''}), 2)
        self.assertEqual(self.run_tag(FakeRegistry(), digest='sha256:short'), 2)

    def test_each_owner_tags_only_its_own_package(self):
        for as_owner in promote.owner.KNOWN_OWNERS:
            registry = FakeRegistry()
            with (
                self.subTest(owner=as_owner),
                unittest.mock.patch.object(promote, 'OWNER', as_owner),
            ):
                self.assertEqual(self.run_tag(registry), 0)
                seen = [(s.url, s.headers.get('authorization', '')) for s in registry.sent]
                token_url, basic = seen[0]
                self.assertEqual(
                    token_url,
                    f'https://ghcr.io/token?scope=repository:{as_owner}/demo:pull,push'
                    '&service=ghcr.io',
                )
                user = base64.b64decode(basic.removeprefix('Basic ')).decode()
                self.assertEqual(user, f'{as_owner}:pat')
                for url, _ in seen[1:]:
                    self.assertTrue(url.startswith(f'https://ghcr.io/v2/{as_owner}/demo/'), url)


class RegistryErrors(unittest.TestCase):
    """registry_request: a failed answer is named by its request and status alone."""

    URL = 'https://ghcr.io/v2/cplieger/demo/manifests/v1'

    def test_a_refusal_names_the_request_and_its_status_never_the_registry_s_words(self):
        for status, cls in (
            (404, promote.RegistryNotFoundError),
            (401, promote.RegistryDeniedError),
            (403, promote.RegistryDeniedError),
            (500, promote.GhError),
            (302, promote.GhError),
        ):
            with self.subTest(status=status):
                peer = fake.install(
                    self,
                    fake.Served(
                        lambda _s, code=status: fake.Reply(
                            f'{code} canary-reason',
                            b'canary-body',
                            {'Location': 'https://elsewhere.example/', 'X-Note': 'canary-field'},
                        ),
                        'ghcr.io',
                    ),
                )
                with self.assertRaises(promote.GhError) as caught:
                    promote.registry_request(self.URL, 'Bearer canary-token')
                self.assertIs(type(caught.exception), cls)
                self.assertEqual(str(caught.exception), f'GET {self.URL}: HTTP {status}')
                self.assertEqual(len(peer.connections), 1)

    def test_a_registry_that_does_not_answer_is_a_gherror(self):
        fake.install(self, fake.Served(lambda _s: ConnectionRefusedError(), 'ghcr.io'))
        with self.assertRaises(promote.GhError) as caught:
            promote.registry_request(self.URL, '')
        self.assertIn('no HTTP response', str(caught.exception))


class Move(unittest.TestCase):
    def run_move(self, created=None, tagged=DIGEST, patch=None, digest=DIGEST):
        sends = []

        def gh_json(path):
            if path.endswith(f'/git/commits/{R_SHA}'):
                return created or commit_doc()
            if path.endswith(f'/git/commits/{TARGET_SHA}'):
                return {'sha': TARGET_SHA, 'tree': {'sha': TREE_SHA}}
            raise AssertionError(path)

        def gh_send(method, path, body):
            sends.append((method, path, body))
            if isinstance(patch, Exception):
                raise patch
            return {}

        def tag_digest(repo, tag, token):
            self.assertEqual((repo, tag), ('demo', f'promoted-{R_SHA}'))
            if isinstance(tagged, Exception):
                raise tagged
            return tagged

        args = ['move', '--repo', 'demo', '--main', MAIN_SHA, '--target', TARGET_SHA]
        args += ['--digest', digest, '--r', R_SHA]
        with (
            unittest.mock.patch.object(promote, 'gh_json', side_effect=gh_json),
            unittest.mock.patch.object(promote, 'gh_send', side_effect=gh_send),
            unittest.mock.patch.object(promote, 'registry_token', return_value='pull'),
            unittest.mock.patch.object(promote, 'tag_digest', side_effect=tag_digest),
            unittest.mock.patch.dict(os.environ, {'GITHUB_STEP_SUMMARY': os.devnull}),
        ):
            rc = promote.cmd_move(promote.parse_args(args))
        return rc, sends

    def test_moves_main_to_r_once_without_force_after_its_tag(self):
        rc, sends = self.run_move()
        self.assertEqual(rc, 0)
        self.assertEqual(
            sends,
            [('PATCH', 'repos/cplieger/demo/git/refs/heads/main', {'sha': R_SHA, 'force': False})],
        )

    def test_an_image_lane_without_its_promoted_tag_never_moves_main(self):
        for tagged in (promote.GhError('HEAD x: 404'), 'sha256:' + 'b' * 64):
            with self.subTest(tagged=tagged):
                rc, sends = self.run_move(tagged=tagged)
                self.assertEqual((rc, sends), (1, []))

    def test_no_image_lane_moves_main_without_a_tag(self):
        message = f'{promote.RECONCILIATION_SUBJECT}'
        rc, sends = self.run_move(
            created=commit_doc(message=message), digest='', tagged=AssertionError
        )
        self.assertEqual((rc, len(sends)), (0, 1))

    def test_an_r_unlike_the_checked_one_never_moves_main(self):
        for over in (
            {'tree': {'sha': 'f' * 40}},
            {'parents': [{'sha': TARGET_SHA}, {'sha': MAIN_SHA}]},
            {'message': promote.RECONCILIATION_SUBJECT},
        ):
            with self.subTest(over=over):
                rc, sends = self.run_move(created=commit_doc(**over))
                self.assertEqual((rc, sends), (1, []))

    def test_main_moved_since_the_snapshot_fails_with_main_untouched(self):
        refused = promote.GhError('gh api -X PATCH failed: Update is not a fast forward (HTTP 422)')
        rc, sends = self.run_move(patch=refused)
        self.assertEqual(rc, 1)
        self.assertEqual(json.dumps(sends[0][2]['force']), 'false')


class Workflow(unittest.TestCase):
    doc = yaml.safe_load((ROOT / '.github/workflows/promote.yaml').read_text())
    text = (ROOT / '.github/workflows/promote.yaml').read_text()

    def test_manual_only_with_four_inputs(self):
        on = self.doc[True]
        self.assertEqual(list(on), ['workflow_dispatch'])
        self.assertEqual(
            list(on['workflow_dispatch']['inputs']),
            ['repo', 'target', 'dry_run', 'accept_vulnerabilities'],
        )

    def test_apply_reads_only_snapshot_outputs_and_dispatch_inputs(self):
        apply = self.doc['jobs']['apply']
        body = json.dumps(apply)
        self.assertNotIn('needs.preview', body)
        # It hands its own plan forward and restores nothing another job wrote.
        self.assertNotRegex(body, r'download-artifact|actions/cache')
        exprs = set(re.findall(r'\$\{\{\s*([^}]*?)\s*\}\}', body))
        allowed = {
            'github.token',
            'inputs.dry_run',
            '!inputs.dry_run',
            'inputs.accept_vulnerabilities',
            'runner.temp',
            "!cancelled() && needs.snapshot.result == 'success'",
            'needs.snapshot.outputs.repo',
            'needs.snapshot.outputs.target',
            'needs.snapshot.outputs.main',
        }
        self.assertLessEqual(exprs, allowed, exprs - allowed)
        self.assertIn('preview', apply['needs'])

    def test_only_the_job_holding_no_promoted_configuration_creates_r(self):
        for job in ('preview', 'apply'):
            body = json.dumps(self.doc['jobs'][job])
            self.assertIn('git-cliff', body, job)
            self.assertNotIn('secrets.', body, job)
        create = json.dumps(self.doc['jobs']['create'])
        self.assertNotIn('git-cliff', create)
        self.assertIn('secrets.PROMOTE_PAT', create)
        exprs = set(re.findall(r'\$\{\{\s*([^}]*?)\s*\}\}', create))
        self.assertLessEqual(
            exprs,
            {
                'secrets.PROMOTE_PAT',
                'runner.temp',
                "!cancelled() && needs.apply.result == 'success' && !inputs.dry_run",
                'needs.snapshot.outputs.repo',
                'needs.snapshot.outputs.main',
                'needs.snapshot.outputs.target',
                'steps.create.outputs.r',
                'steps.create.outputs.digest',
            },
            exprs,
        )
        # Every value R is made of comes from the snapshot, so the plan the checks uploaded
        # cannot name another repository, parent or tree than the one that was checked.
        for name in ('repo', 'main', 'target'):
            self.assertIn(f'needs.snapshot.outputs.{name}', create)

    def test_tag_and_move_read_only_snapshot_and_create_outputs(self):
        for job in ('tag', 'move'):
            body = json.dumps(self.doc['jobs'][job])
            refs = set(re.findall(r'\b(needs\.\w+\.\w+(?:\.\w+)?|inputs\.\w+|steps\.\w+)', body))
            outside = {
                r for r in refs if not re.fullmatch(r'needs\.(snapshot|create|tag)\.\w+(\.\w+)?', r)
            }
            self.assertEqual(outside, set(), job)
            self.assertNotIn('git-cliff', body)

    def job_runs(
        self,
        job,
        digest,
        r,
        tag='skipped',
        create='success',
        apply='success',
        preview='success',
        dry_run=False,
    ):
        needs = {
            'snapshot': {'result': 'success', 'outputs': {}},
            'preview': {'result': preview, 'outputs': {}},
            'apply': {'result': apply, 'outputs': {}},
            'create': {'result': create, 'outputs': {'r': r, 'digest': digest}},
            'tag': {'result': tag, 'outputs': {}},
        }
        contexts = {'needs': needs, 'inputs': {'dry_run': dry_run}}
        return workflow_replay.job_condition(self.doc, job, contexts, [])

    def test_r_is_created_only_behind_the_checks_and_never_on_a_dry_run(self):
        self.assertEqual(self.doc['jobs']['create']['needs'], ['snapshot', 'apply'])
        self.assertTrue(self.job_runs('create', '', ''))
        self.assertFalse(self.job_runs('create', '', '', apply='failure'))
        self.assertFalse(self.job_runs('create', '', '', dry_run=True))

    def test_main_moves_only_after_an_image_lane_is_tagged(self):
        r = 'c' * 40
        self.assertEqual(self.doc['jobs']['tag']['needs'], ['snapshot', 'create'])
        self.assertIn('tag', self.doc['jobs']['move']['needs'])
        self.assertTrue(self.job_runs('tag', DIGEST, r))
        self.assertFalse(self.job_runs('tag', '', r), 'no image lane, no tag')
        self.assertFalse(self.job_runs('tag', DIGEST, ''), 'a dry run creates no R')
        self.assertFalse(self.job_runs('tag', DIGEST, r, create='failure'))
        self.assertFalse(
            self.job_runs('tag', DIGEST, r, create='skipped'), 'a dry run skips create'
        )
        for digest, r_sha, tag, create, moves in (
            (DIGEST, r, 'success', 'success', True),
            (DIGEST, r, 'failure', 'success', False),
            (DIGEST, r, 'skipped', 'success', False),
            (DIGEST, r, 'cancelled', 'success', False),
            ('', r, 'skipped', 'success', True),
            ('', '', 'skipped', 'success', False),
            ('', r, 'skipped', 'failure', False),
            ('', r, 'skipped', 'skipped', False),
        ):
            with self.subTest(digest=digest, r=r_sha, tag=tag, create=create):
                self.assertEqual(self.job_runs('move', digest, r_sha, tag, create), moves)

    def test_a_failed_preview_blocks_no_lane_kind(self):
        r = 'c' * 40
        self.assertTrue(self.job_runs('tag', DIGEST, r, preview='failure'))
        for digest, tag in ((DIGEST, 'success'), ('', 'skipped')):
            with self.subTest(digest=digest):
                self.assertTrue(self.job_runs('move', digest, r, tag, preview='failure'))

    def test_every_job_behind_the_preview_names_a_status_function(self):
        jobs = self.doc['jobs']

        def ancestors(job):
            needs = jobs[job].get('needs') or []
            direct = [needs] if isinstance(needs, str) else needs
            return set(direct).union(*(ancestors(n) for n in direct))

        behind = {j for j in jobs if 'preview' in ancestors(j)}
        self.assertEqual(behind, {'apply', 'create', 'tag', 'move', 'notify'})
        for job in behind:
            self.assertRegex(str(jobs[job]['if']), workflow_replay.STATUS_CALL.pattern, job)

    def test_each_token_reaches_only_its_steps(self):
        def holders(secret):
            return [
                (job, step.get('name'))
                for job, spec in self.doc['jobs'].items()
                for step in spec.get('steps') or []
                if f'secrets.{secret}' in json.dumps(step)
            ]

        self.assertEqual(holders('PROMOTE_PAT'), [('create', 'Create R'), ('move', 'Promote')])
        self.assertEqual(self.text.count('secrets.PROMOTE_PAT'), 2)
        self.assertEqual(holders('PACKAGES_PAT'), [('tag', 'Tag the promoted image')])
        self.assertEqual(self.text.count('secrets.PACKAGES_PAT'), 1)
        last = self.doc['jobs']['apply']['steps'][-1]
        self.assertEqual((last['name'], last['if']), ('Upload the plan', '${{ !inputs.dry_run }}'))
        runs = {
            job: re.search(r'promote\.py (?:--\S+ \S+ )*(\w+)', spec['steps'][-1]['run']).group(1)
            for job, spec in self.doc['jobs'].items()
            if job in ('create', 'tag', 'move')
        }
        self.assertEqual(runs, {'create': 'create', 'tag': 'tag', 'move': 'move'})

    def test_snapshot_and_preview_hold_no_secret_and_preview_no_token(self):
        for job in ('snapshot', 'preview'):
            self.assertNotIn('secrets.', json.dumps(self.doc['jobs'][job]))
        self.assertNotIn('GH_TOKEN', json.dumps(self.doc['jobs']['preview']))
        for job in ('snapshot', 'preview', 'apply', 'create', 'tag', 'move'):
            self.assertEqual(self.doc['jobs'][job]['permissions'], {'contents': 'read'})

    def test_snapshot_outlasts_its_wait_for_main_s_release(self):
        self.assertGreater(
            self.doc['jobs']['snapshot']['timeout-minutes'] * 60,
            promote.MAIN_RUN_WAIT_SECONDS + promote.MAIN_RUN_POLL_SECONDS,
        )

    def test_notify_waits_for_every_job(self):
        jobs = set(self.doc['jobs']) - {'notify'}
        self.assertEqual(set(self.doc['jobs']['notify']['needs']), jobs)

    def test_runs_queue_per_repository_and_notify_globally_and_carry_the_repo_name(self):
        self.assertEqual(
            self.doc['concurrency'],
            {'group': 'promote-${{ inputs.repo }}', 'cancel-in-progress': False, 'queue': 'max'},
        )
        self.assertEqual(
            self.doc['jobs']['notify']['concurrency'],
            {'group': 'promote:notify', 'cancel-in-progress': False, 'queue': 'max'},
        )
        self.assertEqual(
            self.doc['run-name'],
            "Promote ${{ inputs.repo }}${{ inputs.dry_run && ' (dry run)' || '' }}",
        )


REBUILD_SUBJECT = re.search(
    r"^REBUILD_SUBJECT='(.*)'$", (HERE / 'path-significance.sh').read_text(), re.MULTILINE
).group(1)


@unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
class Preview(unittest.TestCase):
    def run_preview(self, fx, m, t, run_tool=None):
        """(rc, summary, stdout, stderr) of cmd_preview over the published fixture."""
        summary = fx.work / 'summary.md'
        args = promote.parse_args(
            ['--work-dir', str(fx.work), 'preview', '--repo', 'demo', '--target', t, '--main', m]
        )
        env = {'GITHUB_STEP_SUMMARY': str(summary), 'CLIFF_BIN': cliff_bin(), 'GH_TOKEN': 'x'}
        out, err = io.StringIO(), io.StringIO()
        with (
            unittest.mock.patch.object(promote, 'CLONE_URL', fx.url()),
            unittest.mock.patch.object(promote, 'run_tool', run_tool or promote.run_tool),
            unittest.mock.patch.dict(os.environ, env),
            redirect_stdout(out),
            redirect_stderr(err),
        ):
            rc = promote.cmd_preview(args)
        text = summary.read_text() if summary.exists() else ''
        return rc, text, out.getvalue(), err.getvalue()

    def plan_line(self, stdout: str) -> str:
        return [line for line in stdout.splitlines() if line.startswith('- release-plan: ')][-1]

    def release_plan_of(self, fx, m, t) -> dict[str, dict[str, str]]:
        """The release plan cmd_preview read over the published fixture."""
        plans, real = [], promote.release_plan

        def release_plan(*a):
            plans.append(real(*a))
            return plans[-1]

        with unittest.mock.patch.object(promote, 'release_plan', release_plan):
            rc, text, _, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertEqual(len(plans), 1)
        return plans[0]

    def go_main(self, fx) -> str:
        m = fx.commit(
            'feat: init',
            {'go.mod': GO_MOD, 'main.go': 'package main\n', 'cliff.toml': CLIFF_STABLE},
        )
        fx.g('tag', 'v1.0.0')
        return m

    def test_the_stable_release_steps_number_and_render_the_promotion(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = self.go_main(fx)
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('feat: add greeting (#7)', {'main.go': 'package main\n\n// hi\n'})
            fx.g('tag', 'v1.1.0-dev.1')
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn('### root v1.1.0', text)
        self.assertIn('Promoted from `v1.1.0-dev.1`', text)
        self.assertIn('- Add greeting (#7)', text)
        self.assertIn('compare/v1.0.0...v1.1.0', text)
        self.assertEqual(stdout.splitlines()[-1], '- release-plan: {".":"v1.1.0"}')

    def test_a_test_only_promotion_previews_no_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = self.go_main(fx)
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('test: cover main', {'main_test.go': 'package main\n'})
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn(
            '### root: no release\n\nNo path root ships changed since `v1.0.0`, so it cuts no version.',
            text,
        )
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":""}')

    def test_only_the_nested_lane_a_promotion_changes_is_planned(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init',
                {
                    'go.mod': GO_MOD,
                    'main.go': 'package main\n',
                    'cliff.toml': CLIFF_STABLE,
                    'sub/go.mod': 'module github.com/cplieger/demo/sub\n\ngo 1.27\n',
                    'sub/sub.go': 'package sub\n',
                },
            )
            fx.g('tag', 'v1.0.0')
            fx.g('tag', 'sub/v0.1.0')
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('feat: add a helper (#7)', {'sub/sub.go': 'package sub\n\n// hi\n'})
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn(
            '### root: no release\n\nNo path root ships changed since `v1.0.0`, so it cuts no version.',
            text,
        )
        self.assertIn('### sub sub/v0.2.0', text)
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":"","sub":"sub/v0.2.0"}')

    def test_a_version_numbered_outside_its_declared_major_previews_the_refusal(self):
        for lane, module, tag, refusal, plan in DECLARED_MAJOR_CASES:
            with self.subTest(lane=lane, module=module), tempfile.TemporaryDirectory() as tmp:
                fx = Fixture(tmp)
                m, t = declared_major_repo(fx, lane, module, tag)
                fx.publish()
                rc, text, stdout, _ = self.run_preview(fx, m, t)
                self.assertEqual(rc, 0, text)
                self.assertRegex(
                    text,
                    f'### {"root" if lane == "." else lane}: refused\n\n'
                    rf'\[module-path\.major-outside\] ` {re.escape(refusal)}[^`\n]* `\n',
                )
                self.assertEqual(self.plan_line(stdout), f'- release-plan: {plan}')

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_lane_whose_go_mod_carries_no_readable_module_path_is_the_only_one_it_costs(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, 'sub')
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertRegex(
            text,
            rf'### sub: refused\n\n\[manifest\.path-parenthesised\] ` sub/go\.mod '
            rf'{re.escape(UNNUMBERABLE)}[^`\n]* `\n',
        )
        self.assertIn('### ok ok/v1.1.0', text)
        self.assertEqual(
            self.plan_line(stdout), '- release-plan: {".":"","ok":"ok/v1.1.0","sub":"refused"}'
        )

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_root_whose_go_mod_carries_no_readable_module_path_previews_that_condition(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, '.')
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertRegex(
            text,
            rf'### root: refused\n\n\[manifest\.path-parenthesised\] ` go\.mod '
            rf'{re.escape(UNNUMBERABLE)}[^`\n]* `\n',
        )
        self.assertIn('No lane is priced until that module directive is readable.', text)
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":"refused"}')

    @unittest.skipUnless(cliff_bin(), 'needs git-cliff (CLIFF_BIN or PATH)')
    def test_a_held_lane_previews_its_dev_pin_as_a_code_span(self):
        lane = {'version': '', 'refused': '', 'refused_code': '', 'kind_note': '', 'h_tag': ''}
        plan = {'sub': {**lane, 'held': 'sub/go.mod: github.com/cplieger/x v1.0.0-dev.1\tx'}}
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = go_repo(fx)
            fx.publish()
            with unittest.mock.patch.object(promote, 'plan_at_r', return_value=('0' * 40, plan)):
                rc, text, _, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn(
            'dev version (` sub/go.mod: github.com/cplieger/x v1.0.0-dev.1\\tx `), so', text
        )

    def test_a_root_nobody_can_number_plans_its_unnumberable_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, '.')
            fx.publish()
            plan = self.release_plan_of(fx, m, t)
        self.assertEqual(list(plan), ['.'])
        self.assertEqual(plan['.']['refused_code'], 'manifest.path-parenthesised')

    def test_a_root_outside_its_declared_major_plans_its_refusal_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = declared_major_repo(fx, '.', ROOT_MODULE, 'v2.0.0')
            fx.publish()
            plan = self.release_plan_of(fx, m, t)
        self.assertIn(ROOT_REFUSAL, plan['.']['refused'])
        self.assertEqual(plan['.']['refused_code'], 'module-path.major-outside')

    def test_a_lane_nobody_can_number_plans_its_unnumberable_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, 'sub')
            fx.publish()
            plan = self.release_plan_of(fx, m, t)
        self.assertIn(f'sub/go.mod {UNNUMBERABLE}', plan['sub']['refused'])
        self.assertEqual(plan['sub']['refused_code'], 'manifest.path-parenthesised')

    def test_a_lane_outside_its_declared_major_plans_its_refusal_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = declared_major_repo(fx, 'sub', SUFFIX_MODULE, 'sub/v2.0.0')
            fx.publish()
            plan = self.release_plan_of(fx, m, t)
        self.assertIn(SUFFIX_REFUSAL, plan['sub']['refused'])
        self.assertEqual(plan['sub']['refused_code'], 'module-path.major-outside')

    def test_a_lane_that_is_not_refused_plans_no_refusal_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m, t = unreadable_module_repo(fx, 'sub')
            fx.publish()
            plan = self.release_plan_of(fx, m, t)
        self.assertEqual(plan['ok']['version'], 'ok/v1.1.0')
        self.assertEqual((plan['ok']['refused'], plan['ok']['refused_code']), ('', ''))
        self.assertEqual((plan['.']['refused'], plan['.']['refused_code']), ('', ''))

    def test_a_tagless_test_only_promotion_previews_no_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init',
                {'go.mod': GO_MOD, 'main.go': 'package main\n', 'cliff.toml': CLIFF_STABLE},
            )
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('test: cover main', {'main_test.go': 'package main\n'})
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn(
            '### root: no release\n\nNo path root ships changed, so it cuts no version.', text
        )
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":""}')

    def test_main_s_unreleased_patch_is_previewed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            self.go_main(fx)
            fx.g('checkout', '-q', '-b', 'dev')
            bump = {'go.mod': GO_MOD + 'require example.com/dep v1.2.1\n'}
            fx.commit('fix(deps): update module example.com/dep to v1.2.1 (#8)', bump)
            t = fx.commit('test: cover main', {'main_test.go': 'package main\n'})
            fx.g('checkout', '-q', 'main')
            m = fx.commit('fix(deps): update module example.com/dep to v1.2.1 (#9)', bump)
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn('### root v1.0.1', text)
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":"v1.0.1"}')

    def test_main_s_release_in_flight_at_the_snapshot_is_planned_after_it_tags(self):
        """M's own run tags v1.0.1 while snapshot waits, so the preview plans what
        R's release does: nothing, rather than the v1.0.1 M already took."""
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            self.go_main(fx)
            fx.g('checkout', '-q', '-b', 'dev')
            bump = {'go.mod': GO_MOD + 'require example.com/dep v1.2.1\n'}
            fx.commit('fix(deps): update module example.com/dep to v1.2.1 (#8)', bump)
            t = fx.commit('test: cover main', {'main_test.go': 'package main\n'})
            fx.g('checkout', '-q', 'main')
            m = fx.commit('fix(deps): update module example.com/dep to v1.2.1 (#9)', bump)
            fx.publish()

            def main_release(poll):
                if poll == 1:
                    fx.g('tag', 'v1.0.1', m)
                    fx.publish()

            rc, values, _ = run_snapshot(
                fx,
                runs=[[{'status': 'in_progress'}], [{'status': 'completed'}]],
                on_poll=main_release,
            )
            self.assertEqual((rc, values['main'], values['target']), (0, m, t))
            rc, text, stdout, _ = self.run_preview(fx, values['main'], values['target'])
        self.assertEqual(rc, 0, text)
        self.assertIn(
            '### root: no release\n\nNo path root ships changed since `v1.0.1`, so it cuts no version.',
            text,
        )
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":""}')

    def test_an_image_promotion_reaching_only_a_dev_rebuild_previews_no_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init',
                {
                    'Dockerfile': 'FROM scratch\n',
                    'main.go': 'package main\n',
                    'cliff.toml': CLIFF_STABLE,
                },
            )
            fx.g('tag', 'v1.0.0')
            fx.g('checkout', '-q', '-b', 'dev')
            fx.commit(f'{REBUILD_SUBJECT} (#5)', empty=True)
            t = fx.commit('test: cover main', {'main_test.go': 'package main\n'})
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn('### root: no release', text)
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":""}')

    def test_an_image_promotion_previews_its_notes_with_no_token_and_no_kind_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit(
                'feat: init',
                {
                    'Dockerfile': 'FROM scratch\n',
                    'main.go': 'package main\n',
                    'cliff.toml': CLIFF_STABLE,
                },
            )
            fx.g('tag', 'v1.0.0')
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('feat: add greeting (#7)', {'main.go': 'package main\n\n// hi\n'})
            fx.g('tag', 'v1.1.0-dev.1')
            fx.publish()
            tokens, plans = [], []
            real_run, real_plan = subprocess.run, promote.release_plan

            def run(cmd, **kw):
                if cmd[0] == 'bash':
                    tokens.append((Path(cmd[1]).name, kw.get('env', os.environ).get('GH_TOKEN')))
                return real_run(cmd, **kw)

            def release_plan(*a):
                plans.append(real_plan(*a))
                return plans[-1]

            with (
                unittest.mock.patch.object(promote.subprocess, 'run', run),
                unittest.mock.patch.object(promote, 'release_plan', release_plan),
            ):
                rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertEqual(self.plan_line(stdout), '- release-plan: {".":"v1.1.0"}')
        tools = {'release-state.sh', 'compute.sh', 'path-significance.sh'}
        self.assertEqual({name for name, _ in tokens} & tools, tools)
        self.assertEqual({token for name, token in tokens if name in tools}, {None})
        self.assertEqual(plans[0]['.']['kind_note'], '')
        self.assertNotIn('Promoted from', text)
        self.assertIn('### root v1.1.0\n\n### Added\n\n- Add greeting (#7)', text)
        self.assertIn(
            'compare/v1.0.0...v1.1.0\n\nWhen the release run writes these notes, their first line '
            "names the promoted commit's nearest `dev` build when it is proven published by then, "
            'or the `dev` commit otherwise.',
            text,
        )

    def test_a_repository_with_no_release_lane_says_so(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = fx.commit('feat: init', {'run.sh': 'echo hi\n', 'cliff.toml': CLIFF_STABLE})
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('fix: say more', {'run.sh': 'echo hello\n'})
            fx.publish()
            rc, text, stdout, _ = self.run_preview(fx, m, t)
        self.assertEqual(rc, 0, text)
        self.assertIn('This repository has no release lane.', text)
        self.assertEqual(self.plan_line(stdout), '- release-plan: {}')

    def test_a_tool_output_missing_a_field_fails_the_preview_naming_it(self):
        real = promote.run_tool

        def run_tool(clone, script, *args, **env):
            out = real(clone, script, *args, **env)
            if script.name == 'release-state.sh' and args == ('pending',):
                out.pop('state')
            return out

        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(tmp)
            m = self.go_main(fx)
            fx.g('checkout', '-q', '-b', 'dev')
            t = fx.commit('feat: add greeting', {'main.go': 'package main\n\n// hi\n'})
            fx.publish()
            rc, _, stdout, stderr = self.run_preview(fx, m, t, run_tool)
        self.assertEqual(rc, 1)
        self.assertIn('::error::preview: release-state.sh pending printed no state', stderr)
        self.assertNotIn('release-plan:', stdout)

    def test_a_malformed_state_fails_the_release_plan(self):
        for state, why in (
            ('{".": {"h_tag": "", "kind_note": "", "in_range": "yes"}}', 'malformed state'),
            ('["."]', 'malformed state'),
            ('{"."', 'malformed state'),
        ):
            with (
                self.subTest(state=state),
                unittest.mock.patch.object(promote, 'run_tool', return_value={'state': state}),
                self.assertRaisesRegex(
                    promote.GhError, f'^release-state.sh pending printed {why}$'
                ),
            ):
                promote.release_plan(Path('.'), 'm', 'r', promote.Layout('go', [], []))

    def test_a_malformed_module_list_fails_the_release_plan(self):
        state = json.dumps({'.': {'h_tag': '', 'kind_note': '', 'in_range': False}})
        for modules in ('"tools"', '[["tools"]]', '[{"x": 1}]', '["tools"]'):

            def run_tool(clone, script, *args, modules=modules, **env):
                if args == ('pending',):
                    return {'state': state, 'root_in_range': 'false', 'in_range_any': 'false'}
                if script.name == 'path-significance.sh':
                    return {
                        'root_changed': 'false',
                        'subpackages_to_publish': '[]',
                        'go_modules_to_release': modules,
                    }
                return {'anchor_sha': 'a' * 40, 'base': 'v0.1.0'}

            with (
                self.subTest(modules=modules),
                unittest.mock.patch.object(promote, 'run_tool', run_tool),
                self.assertRaisesRegex(promote.GhError, 'printed malformed go_modules_to_release$'),
            ):
                promote.release_plan(Path('.'), 'm', 'r', promote.Layout('go', [], []))

    def test_a_declared_refusal_and_its_code_must_come_together(self):
        state = json.dumps({'.': {'h_tag': '', 'kind_note': '', 'in_range': False}})
        for fields, why in (
            ({'declared_refusal': 'x'}, 'printed no declared_refusal_code'),
            (
                {'declared_refusal': 'x', 'declared_refusal_code': ''},
                'printed declared_refusal without declared_refusal_code',
            ),
            (
                {'declared_refusal': '', 'declared_refusal_code': 'module-path.major-outside'},
                'printed declared_refusal_code without declared_refusal',
            ),
        ):

            def run_tool(clone, script, *args, fields=fields, **env):
                if args == ('pending',):
                    return {'state': state, 'root_in_range': 'false', 'in_range_any': 'false'}
                if script.name == 'path-significance.sh':
                    return {
                        'root_changed': 'true',
                        'subpackages_to_publish': '[]',
                        'go_modules_to_release': '[]',
                    }
                return {'anchor_sha': 'a' * 40, 'base': 'v2.0.0', **fields}

            with (
                self.subTest(fields=fields),
                unittest.mock.patch.object(promote, 'run_tool', run_tool),
                unittest.mock.patch.object(promote, 'held_lanes', return_value={}),
                self.assertRaisesRegex(promote.GhError, f'^compute.sh {re.escape(why)}$'),
            ):
                promote.release_plan(Path('.'), 'm', 'r', promote.Layout('go', [], []))

    def test_an_unnumberable_lane_carries_its_code_and_one_without_a_code_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            clone = Path(tmp) / 'clone'
            clone.mkdir()
            script = Path(tmp) / 'compute.sh'
            with self.subTest(body='unnumberable with its code'):
                script.write_text(
                    "printf 'unnumberable=why\\nunnumberable_code=manifest.no-directive\\n'"
                    ' >>"$GITHUB_OUTPUT"\nexit 1\n'
                )
                with self.assertRaises(promote.ModuleUnnumberableError) as caught:
                    promote.run_tool(clone, script)
                self.assertEqual(
                    (str(caught.exception), caught.exception.code), ('why', 'manifest.no-directive')
                )
            for body in ('unnumberable=why\\n', 'unnumberable=why\\nunnumberable_code=\\n'):
                with self.subTest(body=body):
                    script.write_text(f'printf \'{body}\' >>"$GITHUB_OUTPUT"\nexit 1\n')
                    with self.assertRaisesRegex(
                        promote.GhError,
                        '^compute.sh printed unnumberable with no unnumberable_code$',
                    ) as caught:
                        promote.run_tool(clone, script)
                    self.assertNotIsInstance(caught.exception, promote.ModuleUnnumberableError)

    def test_the_root_version_is_scoped_by_the_layouts_lanes_and_type(self):
        state = json.dumps({'.': {'h_tag': '', 'kind_note': '', 'in_range': False}})
        seen: dict[str, str] = {}

        def run_tool(clone, script, *args, **env):
            if args == ('pending',):
                return {'state': state, 'root_in_range': 'false', 'in_range_any': 'false'}
            if script == promote.COMPUTE:
                seen.update(env)
                return {'anchor_sha': 'a' * 40, 'base': 'v0.1.0'}
            return {'root_changed': 'false', 'subpackages_to_publish': '[]'}

        with (
            unittest.mock.patch.object(promote, 'run_tool', run_tool),
            self.assertRaisesRegex(promote.GhError, 'printed no go_modules_to_release$'),
        ):
            promote.release_plan(Path('.'), 'm', 'r', promote.Layout('go', [], ['alpha']))
        self.assertEqual(
            (seen.get('GO_LANES_JSON'), seen.get('REPO_TYPE'), seen.get('CHANNEL')),
            ('["alpha"]', 'go', 'stable'),
        )


class Context(unittest.TestCase):
    def test_the_script_refuses_a_third_owner_or_none_before_any_call(self):
        base = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        for env, named in (
            ({'GITHUB_REPOSITORY_OWNER': 'evil'}, "'evil'"),
            ({}, 'GITHUB_REPOSITORY_OWNER is not set'),
        ):
            with self.subTest(env=env):
                done = subprocess.run(
                    [sys.executable, str(Path(promote.__file__)), 'snapshot', '--repo', 'demo'],
                    env={**base, **env, 'GH_TOKEN': '', 'PATH': '/nonexistent'},
                    capture_output=True,
                    text=True,
                    timeout=60,
                )
                self.assertNotEqual(done.returncode, 0)
                self.assertIn(named, done.stderr)


class RepositoryName(unittest.TestCase):
    SHA = 'a' * 40

    def argv(self, command: str, repo: str) -> list[str]:
        sha = self.SHA
        rest = {
            'snapshot': [],
            'preview': ['--target', sha, '--main', sha],
            'check': ['--target', sha, '--main', sha, '--plan-file', 'p.json'],
            'create': ['--main', sha, '--target', sha, '--plan-file', 'p.json'],
            'tag': ['--digest', DIGEST, '--r', sha],
            'move': ['--main', sha, '--target', sha, '--r', sha],
        }[command]
        return [command, '--repo', repo, *rest]

    def test_every_command_refuses_a_name_that_leaves_the_owner_before_any_call(self):
        for command in ('snapshot', 'preview', 'check', 'create', 'tag', 'move'):
            for repo in ('../x', 'a/b', '..', '.', '', 'a b', '../../github/docs'):
                with self.subTest(command, repo=repo):
                    err = io.StringIO()
                    with (
                        unittest.mock.patch.object(promote, 'gh_json') as gh_json,
                        unittest.mock.patch.object(promote, 'clone_repo') as clone,
                        redirect_stderr(err),
                        self.assertRaises(SystemExit) as caught,
                    ):
                        promote.parse_args(self.argv(command, repo))
                    self.assertEqual(caught.exception.code, 2)
                    self.assertIn(f'the name is {repo!r}, not one repository name', err.getvalue())
                    gh_json.assert_not_called()
                    clone.assert_not_called()
            with self.subTest(command, repo='demo'):
                self.assertEqual(promote.parse_args(self.argv(command, 'demo')).repo, 'demo')


class RestTransport(unittest.TestCase):
    """gh_json and gh_send read and write through scripts/ghrest.py."""

    def test_reads_and_writes_go_over_rest_and_failures_are_gh_errors(self):
        seen = []

        def run(args, stdin=None, timeout=None):
            seen.append((list(args), stdin))
            if args[-1] == 'repos/cplieger/x':
                out = b'HTTP/2.0 200 OK\n\r\n{"default_branch": "dev"}'
            else:
                out = b'HTTP/2.0 422 Unprocessable\n\r\n{"message": "Reference already exists"}'
            return subprocess.CompletedProcess(args, 0 if b' 200 ' in out else 1, out, b'')

        with unittest.mock.patch.object(promote.ghrest.DEFAULT, 'run', run):
            self.assertEqual(promote.gh_json('repos/cplieger/x'), {'default_branch': 'dev'})
            with self.assertRaises(promote.GhError) as caught:
                promote.gh_send('POST', 'repos/cplieger/x/git/refs', {'ref': 'refs/heads/r'})
        self.assertIn('HTTP 422 Reference already exists', str(caught.exception))
        self.assertEqual(seen[0], (['api', '-i', 'repos/cplieger/x'], None))
        self.assertEqual(
            seen[1][0], ['api', '-i', '-X', 'POST', 'repos/cplieger/x/git/refs', '--input', '-']
        )
        self.assertEqual(json.loads(seen[1][1]), {'ref': 'refs/heads/r'})


if __name__ == '__main__':
    unittest.main()
