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
    def test_an_added_upgrade_heading_is_refused(self):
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
            (['```', 'a\rb', '```', heading], [4]),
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


class VersionHeadings(Harness):
    def test_a_migrating_heading_titled_only_by_versions_is_refused(self):
        headings = (
            '## v3.3.0',
            '## 3.3.0',
            '### `v3.3.0`',
            '## v3.3.0 ##',
            '## v3.3.0 ##\r',
            '## v3.1.0-dev.5 to v3.1.0-dev.6',
            '## v3.1.0-dev.5 TO v3.1.0-dev.6',
            '## v1.2.0..v1.3.0',
            '## `v1.2.0` ... `v1.3.0`',
        )
        for path in ('docs/migrating.md', 'httpclient/docs/migrating.md'):
            for heading in headings:
                with self.subTest(path=path, heading=heading):
                    tags = ('v9.0.0', 'httpclient/v9.0.0')
                    self.assertEqual(self.added(path, heading, tags), [(path, 3)])

    def test_a_heading_holding_more_than_versions_or_outside_migrating_passes(self):
        for heading in (
            '## Changes in v3.3.0',
            '## v3.3.0 changes',
            '## v3.3.0, v3.4.0',
            '## 1.2.3.4',
        ):
            with self.subTest(heading=heading):
                self.assertEqual(self.added('docs/migrating.md', heading, ('v1.0.0',)), [])
        for path in ('docs/guide.md', 'docs/a/migrating.md', 'migrating.md'):
            with self.subTest(path=path):
                self.assertEqual(self.added(path, '## v3.3.0', ('v1.0.0',)), [])

    def test_an_untouched_or_fenced_version_heading_passes(self):
        path = 'docs/migrating.md'
        old = '# Migrating\n\n## v3.3.0\n\nStep one.\n'
        new = '# Migrating\n\n## v3.3.0\n\nStep one, then two.\n\n```md\n## v3.4.0\n```\n'
        self.assertEqual(self.check({path: old}, {path: new}, ('v1.0.0',)), [])
        old = '# Migrating\n\n## v4.0.0-dev.17 to v4.0.0-dev.18\n\nStep one.\n'
        new = '# Migrating\n\n## v4.0.0-dev.17 to v4.0.0-dev.18\n\nStep one, then two.\n'
        self.assertEqual(self.check({path: old}, {path: new}, ('v4.0.0-dev.18',)), [])

    def test_a_version_heading_is_refused_when_its_tags_exist(self):
        cases = (
            ('docs/guide.md', '## Upgrading to v1.2.0', ('v1.2.0',)),
            ('docs/migrating.md', '## v1.2.0', ('v1.2.0',)),
            ('docs/migrating.md', '## v1.2.0..v1.3.0', ('v1.2.0', 'v1.3.0')),
        )
        for path, heading, tags in cases:
            with self.subTest(heading=heading):
                self.assertEqual(self.added(path, heading, tags), [(path, 3)])


class Ranges(Harness):
    def test_a_range_end_that_is_no_tag_is_refused(self):
        path = 'docs/migrating.md'
        cases = (
            ('Run `git diff v1.2.0..v1.3.0 -- x`.', 1),
            ('Run git diff v1.1.0..v1.2.0.', 1),
            ('Run git diff v1.2.0..v1.3.0.', 1),
            ('Run git diff v1.2.0...v1.3.0', 1),
            ('Run git diff --stat v1.2.0..1.2.0 -- x', 1),
            ('Run git diff <old tag>..v1.3.0 -- x', 1),
            ('Run git diff v1.1.0..v1.3.0 and git diff v1.0.0..HEAD', 3),
            ('Run git diff v1.2.0+build.2..HEAD', 1),
            ('Run git diff refs/tags/v1.2.0..refs/tags/v1.9.0', 1),
            ('Run git diff "v9.0.0".."v1.2.0"', 1),
            ('Run git diff "v9.0.0..v1.2.0"', 1),
            ("Run git diff 'v9.0.0..v1.2.0'", 1),
            ('Run **git diff v1.2.0..v1.9.0**', 1),
            ('Run [git diff v1.2.0..v1.9.0](https://example.com)', 1),
        )
        for line, count in cases:
            with self.subTest(line=line):
                found = self.added(path, line, ('v1.2.0', 'v1.2.0+build.1'))
                self.assertEqual(found, [(path, 3)] * count)

    def test_a_range_end_that_is_a_tag_or_a_placeholder_passes(self):
        path = 'docs/migrating.md'
        for line in (
            'Run `git diff v1.2.0..HEAD -- x`.',
            'Run git diff v1.2.0+build.1..v1.2.0.',
            'Run git diff refs/tags/v1.2.0..tags/v1.2.0+build.1',
            'Run `git diff <your tag>..<new tag>`.',
            'Run git diff connect/<your tag>..connect/<new tag> -- connect/docs/migrating.md',
            'Run `git diff <old tag>..<new tag> -- docs/migrating.md`.',
            'Run git diff scheduler/<old tag>..scheduler/<new tag> -- scheduler/docs/migrating.md',
            'Run git diff jobhttp/v1.0.0-dev.<old>..jobhttp/v1.0.0-dev.<new> -- x',
            'Run git diff v1.3.0 -- x, or git diff -- x.',
            'Compare v1.3.0..v1.4.0 by hand.',
        ):
            with self.subTest(line=line):
                self.assertEqual(self.added(path, line, ('v1.2.0', 'v1.2.0+build.1')), [])
        self.assertEqual(self.added('docs/guide.md', 'git diff v1.2.0..v1.3.0', ('v1.2.0',)), [])

    def test_a_lane_prefixed_range_end_is_read_as_its_full_tag_name(self):
        path = 'httpclient/docs/migrating.md'
        tags = (
            'httpclient/v2.0.0-dev.12',
            'httpclient/v2.0.0-dev.14',
            'mapread/v0.3.4-dev.1',
            'mapread/v0.4.0-dev.3',
        )
        for line in (
            'git diff httpclient/v2.0.0-dev.12..httpclient/v2.0.0-dev.14',
            'git diff mapread/v0.3.4-dev.1..mapread/v0.4.0-dev.3 -- mapread/docs/migrating.md',
        ):
            with self.subTest(line=line):
                self.assertEqual(self.added(path, line, tags), [])
        line = 'git diff httpclient/v2.0.0-dev.14..httpclient/v2.0.0-dev.16'
        self.assertEqual(self.added(path, line, tags), [(path, 3)])
        self.assertEqual(self.added(path, 'git diff v2.0.0-dev.12..HEAD', tags), [(path, 3)])

    def test_a_range_inside_a_code_fence_is_read(self):
        path = 'docs/migrating.md'
        text = '# M\n\n```sh\ngit diff v1.2.0..v1.3.0 -- x\n```\n'
        self.assertEqual(self.check({}, {path: text}, ('v1.2.0',)), [(path, 4)])


class Prose(Harness):
    def test_body_prose_is_never_read(self):
        lines = (
            'Requires `github.com/o/other/v2 v2.0.0`.',
            'Move httpserver to `v3.0.0-dev.38`.',
            'Since v9.0.0 the flag is gone.',
            'WCAG 2.5.8',
            'npm install @scope/pkg@1.5.0',
        )
        for path in ('docs/migrating.md', 'docs/guide.md'):
            with self.subTest(path=path):
                text = '# Migrating\n\n' + '\n'.join(lines) + '\n'
                self.assertEqual(self.check({}, {path: text}, ('v1.0.0',)), [])


class FileNames(Harness):
    def test_a_docs_file_named_for_an_untagged_version_is_refused(self):
        cases = (
            (('v1.0.0',), 'docs/v1.1.0.md'),
            (('v1.0.0',), 'docs/upgrades/2.0.0'),
            (('v1.0.0',), 'docs/1.1.0-beta'),
            (('v1.4.0',), 'docs/1.5.0.md'),
            (('v1.2.0',), 'docs/v1.2.1.md'),
            (('v1.2.0',), 'docs/v2.0.0-rc.1.md'),
            (('v2.0.0-rc.1',), 'docs/v2.0.0.md'),
            (('v1.2.0', 'v1.10.0'), 'docs/v1.10.1.md'),
            (('v1.2.3+build.1',), 'docs/v1.2.4.md'),
            ((), 'docs/v0.1.0.md'),
            (('v1.0.0',), 'pkg/docs/v1.1.0.md'),
            (('v5.0.0', 'httpclient/v2.0.0-dev.14'), 'httpclient/docs/v2.0.0-dev.16.md'),
            (('v5.0.0', 'httpclient/v2.0.0-dev.14'), 'httpclient/docs/v2.0.0-dev.16'),
        )
        for tags, path in cases:
            with self.subTest(tags=tags, path=path):
                self.assertEqual(self.check({}, {path: 'Steps.\n'}, tags), [(path, 1)])

    def test_a_file_named_for_a_tagged_version_or_outside_docs_passes(self):
        cases = (
            (('v1.0.0',), 'docs/v1.0.0.md'),
            (('v1.4.0',), 'docs/1.4.0.md'),
            (('v1.2.0',), 'docs/v1.1.9.md'),
            (('v1.2.0',), 'docs/v1.2.0-rc.1.md'),
            (('v1.2.3+build.1',), 'docs/v1.2.3.md'),
            (('v1.0.0',), 'pkg/docs/v1.0.0.md'),
            (('v1.0.0', 'httpclient/v2.0.0-dev.14'), 'httpclient/docs/v2.0.0-dev.12.md'),
            (('v1.0.0', 'httpclient/v2.0.0-dev.14'), 'httpclient/docs/v2.0.0-dev.14.md'),
            (('v1.0.0', 'httpclient/v2.0.0-dev.14'), 'httpclient/docs/v2.0.0-dev.9.md'),
            (('v1.0.0',), 'notes/v9.0.0.md'),
        )
        for tags, path in cases:
            with self.subTest(tags=tags, path=path):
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
