"""scripts/migrating-tags.py on throwaway repositories: a base commit holding the
tags, and one pull request commit on top of it."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent / 'migrating-tags.py'
ENV = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
GIT = ['git', '-c', 'user.name=t', '-c', 'user.email=t@example.com']
FIX = (
    'name the section by its change; '
    '`git diff <old tag>..<new tag> -- <path>` gives the steps between two pins'
)
ERROR = re.compile(r'::error file=(?P<file>[^,]*),line=(?P<line>\d+)::(?P<message>.*)')


class Harness(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def check(
        self, base: dict[str, str], head: dict[str, str], tags: tuple[str, ...] = ()
    ) -> list[tuple[str, int]]:
        """The (file, line) of each refusal for a pull request turning BASE's files into
        HEAD's, with TAGS on the base commit."""
        repo = self.tmp / f'repo-{len(list(self.tmp.iterdir()))}'
        repo.mkdir()

        def git(*args: str) -> str:
            return subprocess.run(
                [*GIT, *args], cwd=repo, env=ENV, check=True, capture_output=True, text=True
            ).stdout

        def write(files: dict[str, str]) -> None:
            for name, text in files.items():
                (repo / name).parent.mkdir(parents=True, exist_ok=True)
                (repo / name).write_text(text)
            git('add', '-A')

        git('init', '-q')
        write(base)
        git('commit', '-q', '--allow-empty', '-m', 'base')
        for tag in tags:
            git('tag', tag)
        sha = git('rev-parse', 'HEAD').strip()
        for name in base.keys() - head.keys():
            git('rm', '-q', name)
        write(head)
        git('commit', '-q', '--allow-empty', '-m', 'head')
        r = self.run_script(sha, repo)
        errors = [ERROR.fullmatch(line) for line in r.stdout.splitlines() if '::error' in line]
        self.assertEqual(r.returncode, 1 if errors else 0, r.stdout + r.stderr)
        for e in errors:
            self.assertIsNotNone(e, r.stdout)
            self.assertTrue(e['message'].endswith(f'. Fix: {FIX}'), e['message'])
        return [(e['file'], int(e['line'])) for e in errors]

    def run_script(self, base: str, cwd: Path) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, SCRIPT, base], cwd=cwd, env=ENV, capture_output=True, text=True
        )

    def added(self, path: str, line: str, tags: tuple[str, ...]) -> list[tuple[str, int]]:
        """The refusals for a pull request adding LINE as line 3 of PATH."""
        return self.check({path: '# Title\n\nlast\n'}, {path: f'# Title\n\n{line}\nlast\n'}, tags)


class Headings(Harness):
    def test_an_added_upgrade_heading_is_refused_even_for_a_cut_tag(self):
        headings = (
            '## Upgrading to v1.2.0',
            '# From 1.2.0',
            '### since v2.0.0-rc.1',
            '   ## UPGRADING TO 1.2.0 ##',
        )
        for path in ('docs/guide.md', 'docs/a/b/upgrade.md', 'httpclient/docs/migrating.md'):
            for heading in headings:
                with self.subTest(path=path, heading=heading):
                    tags = ('v9.0.0', 'httpclient/v9.0.0')
                    self.assertEqual(self.added(path, heading, tags), [(path, 3)])

    def test_a_heading_that_does_not_open_with_an_upgrade_phrase_passes(self):
        for heading in ('## Changes in v1.2.0', '## Fromage 1.2.0', '## From the first release'):
            with self.subTest(heading=heading):
                self.assertEqual(self.added('docs/guide.md', heading, ('v9.0.0',)), [])

    def test_a_dotted_number_longer_than_a_version_names_none(self):
        for heading in ('## Since 192.168.1.1', '## From 1.2.3.4', '## Since v1.2.3.4'):
            with self.subTest(heading=heading):
                self.assertEqual(self.added('docs/guide.md', heading, ('v9.0.0',)), [])

    def test_an_upgrade_heading_inside_a_code_fence_passes(self):
        heading = '# Since v1.2.0'
        documents = (
            (['```sh', heading, '```', heading], [4]),
            (['~~~', '```', heading, '```', '~~~', heading], [6]),
            (['````', '```', heading, '```', '````', heading], [6]),
            (['```', '```sh', heading, '```', heading], [5]),
            (['```js` is code', heading], [2]),
            (['   ```', heading], []),
        )
        for lines, refused in documents:
            with self.subTest(lines=lines):
                path = 'docs/guide.md'
                text = '\n'.join(lines) + '\n'
                found = self.check({}, {path: text}, ('v9.0.0',))
                self.assertEqual(found, [(path, n) for n in refused])

    def test_an_upgrade_heading_in_an_unchanged_fence_passes(self):
        path = 'docs/guide.md'
        base = '# T\n\n```sh\necho\n```\n'
        head = '# T\n\n```sh\n# Since v1.2.0\necho\n```\n'
        self.assertEqual(self.check({path: base}, {path: head}, ('v9.0.0',)), [])

    def test_a_path_git_quotes_is_read_back(self):
        for path in ('docs/a b.md', 'docs/\u00e9t\u00e9.md', 'docs/a"b.md', 'docs/a\\b.md'):
            with self.subTest(path=path):
                self.assertEqual(self.added(path, '## Since v1.0.0', ('v9.0.0',)), [(path, 3)])

    def test_an_upgrade_heading_outside_a_docs_markdown_file_passes(self):
        for path in ('README.md', 'docsite/guide.md', 'docs/notes.txt', 'pkg/README.md'):
            with self.subTest(path=path):
                self.assertEqual(self.added(path, '## Upgrading to v1.2.0', ('v9.0.0',)), [])

    def test_an_accurate_old_heading_left_untouched_passes(self):
        old = '# Migrating\n\n## Upgrading to v1.0.0\n\nStep one.\n'
        new = '# Migrating\n\n## Upgrading to v1.0.0\n\nStep one, then two.\n'
        files = ('docs/migrating.md', 'docs/guide.md')
        refused = self.check(dict.fromkeys(files, old), dict.fromkeys(files, new), ('v1.0.0',))
        self.assertEqual(refused, [])


class LaneLines(Harness):
    def test_a_version_above_the_lane_highest_tag_is_refused(self):
        cases = (
            (('v1.2.0',), 'Run the v1.3.0 codemod.'),
            (('v1.2.0',), 'Pin v1.2.1 first.'),
            (('v1.2.0',), 'Try v2.0.0-rc.1 early.'),
            (('v2.0.0-rc.1',), 'Then move to v2.0.0.'),
            (('v1.2.0', 'v1.10.0'), 'Pin v1.10.1.'),
            (('v1.2.0',), 'Run git diff v1.2.0..v1.3.0.'),
            (('v1.2.0',), 'Run git diff v1.2.0...v1.3.0.'),
        )
        for tags, line in cases:
            with self.subTest(tags=tags, line=line):
                self.assertEqual(
                    self.added('docs/migrating.md', line, tags), [('docs/migrating.md', 3)]
                )

    def test_a_version_at_or_below_the_highest_tag_passes(self):
        for line in ('Since v1.2.0, run it.', 'v1.1.9 kept it.', 'v1.2.0-rc.1 had it.'):
            with self.subTest(line=line):
                self.assertEqual(self.added('docs/migrating.md', line, ('v1.2.0',)), [])

    def test_a_bare_dotted_number_is_no_version_of_the_lane(self):
        for line in ('WCAG 2.5.8 asks for 24px targets.', 'Bump cldr-json 49.0.0.', 'See 1.2.3.4.'):
            with self.subTest(line=line):
                self.assertEqual(self.added('docs/migrating.md', line, ('v1.3.0',)), [])

    def test_a_tag_with_build_metadata_sets_its_lane(self):
        tags = ('v1.2.3+build.1',)
        self.assertEqual(self.added('docs/migrating.md', 'Pin v1.2.3.', tags), [])
        self.assertEqual(
            self.added('docs/migrating.md', 'Pin v1.2.4.', tags), [('docs/migrating.md', 3)]
        )

    def test_a_lane_with_no_tag_has_every_version_above(self):
        self.assertEqual(
            self.added('docs/migrating.md', 'Start at v0.1.0.', ()), [('docs/migrating.md', 3)]
        )

    def test_a_lane_prefixed_tag_sets_its_lane_highest_version(self):
        path = 'httpclient/docs/migrating.md'
        tags = ('v5.0.0', 'httpclient/v2.0.0-dev.14')
        self.assertEqual(self.added(path, 'Pin v2.0.0-dev.16.', tags), [(path, 3)])
        for line in ('Pin v2.0.0-dev.12.', 'Pin v2.0.0-dev.9.', 'Pin httpclient/v2.0.0-dev.14.'):
            with self.subTest(line=line):
                self.assertEqual(self.added(path, line, tags), [])

    def test_a_version_outside_a_docs_migrating_page_passes(self):
        for path in ('docs/guide.md', 'docs/a/migrating.md', 'migrating.md'):
            with self.subTest(path=path):
                self.assertEqual(self.added(path, 'Pin v9.9.9.', ('v1.0.0',)), [])

    def test_a_directory_without_its_own_tags_is_in_the_root_lane(self):
        path = 'pkg/docs/migrating.md'
        self.assertEqual(self.added(path, 'Pin v1.0.0.', ('v1.0.0',)), [])
        self.assertEqual(self.added(path, 'Pin v1.1.0.', ('v1.0.0',)), [(path, 3)])

    def test_a_version_with_another_lane_prefix_reads_that_lane(self):
        path = 'docs/migrating.md'
        tags = ('v1.0.0', 'httpclient/v2.0.0')
        for line in (
            'Pin httpclient/v2.0.0.',
            'See https://github.com/o/r/releases/tag/httpclient/v2.0.0.',
            'Pin foo/httpclient/v2.0.0.',
        ):
            with self.subTest(line=line):
                self.assertEqual(self.added(path, line, tags), [])
        self.assertEqual(self.added(path, 'Pin httpclient/v2.1.0.', tags), [(path, 3)])

    def test_a_version_after_a_lane_name_reads_that_lane(self):
        path = 'jobhttp/docs/migrating.md'
        named = (
            'httpwire/v1.0.0-dev.56',
            'httpserver/v3.0.0-dev.37',
            'ssrf/v2.0.0',
            'sse/v3.0.0-dev.1',
            'a/v1.0.0',
            'x/a/v2.0.0',
        )
        tagged = (
            'Needs httpwire `v1.0.0-dev.56`.',
            'Needs httpserver/v3 `v3.0.0-dev.37`.',
            'Needs github.com/cplieger/go/ssrf@v2.0.0.',
            'Needs sse/v3@v3.0.0-dev.1.',
            'Needs x/a v2.0.0.',
        )
        untagged = (
            'Needs httpwire `v1.0.0-dev.57`.',
            'Needs httpserver/v3 `v3.0.0-dev.38`.',
            'Needs github.com/cplieger/go/ssrf@v2.0.1.',
            'Needs sse/v3@v3.0.0-dev.2.',
            'Needs a v1.0.1.',
        )
        for line in tagged:
            with self.subTest(line=line):
                self.assertEqual(self.added(path, line, ('jobhttp/v0.1.0', *named)), [])
        for line in untagged:
            with self.subTest(line=line):
                found = self.added(path, line, ('jobhttp/v9.0.0', *named))
                self.assertEqual(found, [(path, 3)])
        tags = ('jobhttp/v9.0.0', 'client/v1.0.0')
        self.assertEqual(self.added(path, 'Needs httpclient v2.0.0.', tags), [])

    def test_a_root_npm_version_without_v_counts_as_the_same_version(self):
        path = 'docs/migrating.md'
        tags = ('v1.4.0',)
        self.assertEqual(self.added(path, 'npm install @scope/pkg@1.5.0', tags), [(path, 3)])
        self.assertEqual(self.added(path, 'npm install @scope/pkg@1.4.0', tags), [])


class FileNames(Harness):
    def test_a_docs_file_named_for_an_untagged_version_is_refused(self):
        tags = ('v1.0.0', 'httpclient/v2.0.0-dev.14')
        for path in (
            'docs/v1.1.0.md',
            'docs/upgrades/2.0.0',
            'docs/1.1.0-beta',
            'httpclient/docs/v2.0.0-dev.16.md',
            'httpclient/docs/v2.0.0-dev.16',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.check({}, {path: 'Steps.\n'}, tags), [(path, 1)])

    def test_a_file_named_for_a_tagged_version_or_outside_docs_passes(self):
        tags = ('v1.0.0', 'httpclient/v2.0.0-dev.14')
        for path in (
            'docs/v1.0.0.md',
            'httpclient/docs/v2.0.0-dev.12.md',
            'httpclient/docs/v2.0.0-dev.14.md',
            'notes/v9.0.0.md',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.check({}, {path: 'Steps.\n'}, tags), [])

    def test_an_existing_file_named_for_an_untagged_version_passes(self):
        path = 'docs/v9.0.0.md'
        self.assertEqual(self.check({path: 'Steps.\n'}, {path: 'More steps.\n'}, ('v1.0.0',)), [])


class Renames(Harness):
    PAGE = '# Guide\n\n## Upgrading to v1.0.0\n\nStep one.\nStep two.\nStep three.\n'

    def test_a_renamed_page_keeps_its_untouched_headings(self):
        for text in (self.PAGE, self.PAGE + 'Step four.\n'):
            with self.subTest(text=text):
                found = self.check(
                    {'docs/guide.md': self.PAGE}, {'docs/setup.md': text}, ('v1.0.0',)
                )
                self.assertEqual(found, [])

    def test_a_page_renamed_for_an_untagged_version_is_refused(self):
        found = self.check({'docs/guide.md': self.PAGE}, {'docs/v9.0.0.md': self.PAGE}, ('v1.0.0',))
        self.assertEqual(found, [('docs/v9.0.0.md', 1)])


class Events(Harness):
    def test_an_event_with_no_base_passes_without_reading_the_repository(self):
        r = self.run_script('', self.tmp)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn('nothing to check', r.stdout)


if __name__ == '__main__':
    unittest.main()
