"""Tests for release_channels.py: tag shapes, lanes, ordering and paging."""

from __future__ import annotations

import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest
from typing import ClassVar

import ghrest
import release_channels as rc

# A branch-model variable assigned from a raw default-branch comparison.
RAW_MODEL = re.compile(r'two_(?:channel|branch)\w*["\']?\]?\s*=(?!=)[^\n]*[=!]=\s*["\']dev["\']')


class TagShapes(unittest.TestCase):
    def test_stable_matches_full_semver_only(self):
        self.assertTrue(rc.is_stable_tag('v1.3.0'))
        for name in ('v1', 'v1.3', 'v1.3.0-dev.7', 'sha-' + 'a' * 40, 'yamlenv/v1.3.0', 'v1.3.0 '):
            self.assertFalse(rc.is_stable_tag(name), name)

    def test_dev_matches_dev_suffix_only(self):
        self.assertTrue(rc.is_dev_tag('v1.3.0-dev.7'))
        for name in ('v1', 'v1.3', 'v1.3.0', 'sha-' + 'a' * 40, 'v1.3.0-dev', 'v1.3.0-rc.1'):
            self.assertFalse(rc.is_dev_tag(name), name)


class NewestStableTag(unittest.TestCase):
    def test_ignores_dev_tags(self):
        self.assertEqual(rc.newest_stable_tag(['v1.3.0-dev.9', 'v1.2.0', 'v1.4.0-dev.1']), 'v1.2.0')

    def test_orders_numerically_not_lexically(self):
        self.assertEqual(rc.newest_stable_tag(['v1.9.0', 'v1.10.0', 'v1.2.0']), 'v1.10.0')

    def test_does_not_trust_list_order(self):
        self.assertEqual(rc.newest_stable_tag(['v2.0.0', 'v3.1.4', 'v3.0.9']), 'v3.1.4')

    def test_empty_when_no_stable_tag(self):
        self.assertEqual(rc.newest_stable_tag(['v1.3.0-dev.1', 'yamlenv/v1.0.0']), '')

    def test_sorted_newest_first(self):
        self.assertEqual(
            rc.stable_tags_sorted(['v1.0.0', 'v1.0.1-dev.1', 'v1.0.10', 'v1.0.2']),
            ['v1.0.10', 'v1.0.2', 'v1.0.0'],
        )


class Lanes(unittest.TestCase):
    def test_lane_shapes_carry_the_module_dir_prefix(self):
        self.assertEqual(rc.tag_lane('v1.3.0'), '')
        self.assertEqual(rc.tag_lane('v1.3.0-dev.7'), '')
        self.assertEqual(rc.tag_lane('yamlenv/v1.1.0'), 'yamlenv')
        self.assertEqual(rc.tag_lane('yamlenv/v1.1.0-dev.1'), 'yamlenv')
        self.assertEqual(rc.tag_lane('pkg/sub.mod/v2.0.0'), 'pkg/sub.mod')
        for name in (
            'v1.3',
            'yamlenv/v1.3',
            'v1.3.0-rc.1',
            'yamlenv/v1.3.0-rc.1',
            'sha-' + 'a' * 40,
        ):
            self.assertIsNone(rc.tag_lane(name), name)

    def test_root_shapes_stay_root_only(self):
        self.assertFalse(rc.is_stable_tag('yamlenv/v1.1.0'))
        self.assertFalse(rc.is_dev_tag('yamlenv/v1.1.0-dev.1'))

    def test_tags_are_grouped_and_ordered_per_lane(self):
        names = [
            'yamlenv/v1.1.0-dev.2',
            'v1.3.0',
            'yamlenv/v1.1.0',
            'v1.4.0-dev.1',
            'yamlenv/v1.1.0-dev.10',
            'yamlenv/v1.0.9',
            'v1.10.0',
            'v1.4.0-dev.1-rc.1',
            'sha-' + 'a' * 40,
        ]
        self.assertEqual(
            rc.tags_by_lane(names),
            {
                '': (['v1.10.0', 'v1.3.0'], ['v1.4.0-dev.1']),
                'yamlenv': (
                    ['yamlenv/v1.1.0', 'yamlenv/v1.0.9'],
                    ['yamlenv/v1.1.0-dev.10', 'yamlenv/v1.1.0-dev.2'],
                ),
            },
        )


class DevOrdering(unittest.TestCase):
    def test_dev_tags_sorted_by_version_then_counter(self):
        self.assertEqual(
            rc.dev_tags_sorted(
                ['v1.3.0-dev.2', 'v1.3.0', 'v1.3.0-dev.10', 'v1.10.0-dev.1', 'v1.9.0-dev.7']
            ),
            ['v1.10.0-dev.1', 'v1.9.0-dev.7', 'v1.3.0-dev.10', 'v1.3.0-dev.2'],
        )

    def test_dev_key_refuses_other_shapes(self):
        with self.assertRaises(ValueError):
            rc.dev_key('v1.3.0')


def pages_of(batches, cap=rc.TAG_PAGE_CAP, seen=None):
    """`batches` as the page iterable collect_tags reads, ending where the last
    one does and raising TagListingTruncatedError when a page past `cap` is
    needed, as the adapters over ghrest.walk_pages do for their transport's own
    cap (audit.tag_pages, classify-repos.tag_pages)."""
    batches = list(batches) or [[]]

    def pages():
        for n, batch in enumerate(batches, 1):
            if seen is not None:
                seen.append(n)
            yield list(batch)
            if n == cap and n < len(batches):
                raise rc.TagListingTruncatedError(f'{cap} pages did not reach the end')

    return pages()


def paged(names, cap=rc.TAG_PAGE_CAP, seen=None):
    """`names` in GitHub's newest-first, TAG_PAGE_SIZE-per-page shape."""
    size = rc.TAG_PAGE_SIZE
    return pages_of([names[i : i + size] for i in range(0, len(names), size)], cap, seen)


class CollectTags(unittest.TestCase):
    def test_stable_tags_behind_more_than_one_page_of_dev_tags_are_found(self):
        names = [f'v1.4.0-dev.{n}' for n in range(250, 0, -1)] + ['v1.3.0', 'v1.2.0']
        got = rc.collect_tags(paged(names), want_stable=1)
        self.assertEqual(rc.newest_stable_tag(got), 'v1.3.0')
        self.assertEqual(len(got), 252)

    def test_stops_at_the_first_page_that_satisfies_the_request(self):
        names = ['v1.3.0-dev.3', 'v1.3.0-dev.2', 'v1.3.0-dev.1', 'v1.2.0'] + [
            f'v1.1.0-dev.{n}' for n in range(200)
        ]
        seen = []
        got = rc.collect_tags(paged(names, seen=seen), want_stable=1, want_dev=3)
        self.assertEqual(seen, [1])
        self.assertEqual(len(got), 100)

    def test_keeps_paging_until_both_shapes_are_satisfied(self):
        names = [f'v1.4.0-dev.{n}' for n in range(120, 0, -1)] + [
            'v1.3.0',
            'v1.2.0',
            'v1.1.0',
            'v1.0.0',
            'v0.9.0',
        ]
        got = rc.collect_tags(paged(names), want_stable=5, want_dev=5)
        self.assertEqual(len(got), 125)

    def test_exhausted_pages_return_what_exists(self):
        got = rc.collect_tags(paged(['v1.3.0-dev.1']), want_stable=1)
        self.assertEqual(got, ['v1.3.0-dev.1'])

    def test_reaching_the_page_cap_unsatisfied_is_a_visible_failure(self):
        names = [f'v1.4.0-dev.{n}' for n in range(5000, 0, -1)] + ['v1.3.0']
        with self.assertRaises(rc.TagListingTruncatedError):
            rc.collect_tags(paged(names, cap=3), want_stable=1)

    def test_a_request_satisfied_on_the_last_allowed_page_is_not_truncated(self):
        names = [f'v1.4.0-dev.{n}' for n in range(250, 0, -1)] + ['v1.3.0']
        got = rc.collect_tags(paged(names, cap=3), want_stable=1)
        self.assertEqual(rc.newest_stable_tag(got), 'v1.3.0')

    def test_a_failed_page_read_reaches_the_caller(self):
        """The page source owns the read, so its failure is not a short list."""

        def failing():
            yield ['v1.4.0-dev.1']
            raise ghrest.ApiError(502, 'GET tags: HTTP 502')

        with self.assertRaises(ghrest.ApiError) as caught:
            rc.collect_tags(failing(), want_stable=1)
        self.assertEqual(caught.exception.status, 502)

    def test_a_short_page_advertising_a_next_page_is_followed(self):
        got = rc.collect_tags(
            pages_of([['v1.4.0-dev.2', 'v1.4.0-dev.1'], ['v1.3.0']]), want_stable=1
        )
        self.assertEqual(rc.newest_stable_tag(got), 'v1.3.0')

    def test_the_tag_model_carries_no_http_client(self):
        """The adapters between the walker and this model translate the
        transport's page cap into TagListingTruncatedError, so the model that
        decides what a lane's tags mean imports no HTTP client."""
        self.assertFalse(hasattr(rc, 'ghrest'))


class CollectAllTags(unittest.TestCase):
    def test_reads_past_a_page_that_satisfies_every_root_count(self):
        names = [f'v1.{n}.0' for n in range(5)] + [f'v1.5.0-dev.{n}' for n in range(1, 6)]
        names += [f'other-{n}' for n in range(90)] + ['yamlenv/v9.0.0']
        seen = []
        got = rc.collect_all_tags(paged(names, seen=seen))
        self.assertEqual(seen, [1, 2])
        self.assertIn('yamlenv/v9.0.0', got)

    def test_stops_where_the_listing_ends(self):
        names = [f'v1.4.0-dev.{n}' for n in range(150, 0, -1)]
        seen = []
        self.assertEqual(len(rc.collect_all_tags(paged(names, seen=seen))), 150)
        self.assertEqual(seen, [1, 2])

    def test_a_listing_longer_than_the_cap_is_a_visible_failure(self):
        names = [f'v1.4.0-dev.{n}' for n in range(400, 0, -1)]
        with self.assertRaises(rc.TagListingTruncatedError):
            rc.collect_all_tags(paged(names, cap=3))

    def test_the_cap_worth_of_full_pages_ending_the_listing_is_not_truncated(self):
        """A full last page is an end, because the end is the one the listing
        advertises; reading it as a truncation lost every lane's grade."""
        names = [f'v1.4.0-dev.{n}' for n in range(300, 0, -1)]
        got = rc.collect_all_tags(paged(names, cap=3))
        self.assertEqual(len(got), 300)

    def test_a_failed_page_read_reaches_the_caller(self):
        def failing():
            yield []
            raise ghrest.NotFoundError(404, 'GET tags: HTTP 404')

        with self.assertRaises(ghrest.NotFoundError):
            rc.collect_all_tags(failing())

    def test_a_short_page_advertising_a_next_page_is_followed(self):
        got = rc.collect_all_tags(pages_of([['other-1'], ['yamlenv/v9.0.0']]))
        self.assertEqual(got, ['other-1', 'yamlenv/v9.0.0'])


class TagReceipts(unittest.TestCase):
    def test_receipt_is_the_tags_own_context_in_state_success(self):
        statuses = [
            {'context': 'ci / validate', 'state': 'success'},
            {'context': 'release/tag/v1.3.0-dev.4', 'state': 'success'},
            {'context': 'release/tag/v1.3.0-dev.5', 'state': 'pending'},
        ]
        self.assertTrue(rc.has_tag_receipt('v1.3.0-dev.4', statuses))
        self.assertFalse(rc.has_tag_receipt('v1.3.0-dev.5', statuses))
        self.assertFalse(rc.has_tag_receipt('v1.3.0-dev.6', statuses))
        self.assertEqual(
            rc.tag_receipt_context('yamlenv/v1.1.0-dev.1'), 'release/tag/yamlenv/v1.1.0-dev.1'
        )

    def test_completion_receipt_is_per_tag_and_lane(self):
        statuses = [
            {'context': 'release/complete/v1.3.0', 'state': 'success'},
            {'context': 'release/complete/yamlenv/v1.1.0', 'state': 'pending'},
            {'context': 'release/tag/v1.4.0', 'state': 'success'},
        ]
        self.assertTrue(rc.has_completion_receipt('v1.3.0', statuses))
        self.assertFalse(rc.has_completion_receipt('yamlenv/v1.1.0', statuses))
        self.assertFalse(rc.has_completion_receipt('v1.4.0', statuses))
        self.assertEqual(
            rc.completion_receipt_context('yamlenv/v1.1.0'), 'release/complete/yamlenv/v1.1.0'
        )

    def test_the_shell_writer_uses_the_same_contexts(self):
        script = (pathlib.Path(__file__).parent / 'release-state.sh').read_text()
        self.assertIn(f"COMPLETION_PREFIX='{rc.COMPLETION_RECEIPT_PREFIX}'", script)
        self.assertIn(f"TAG_RECEIPT_PREFIX='{rc.TAG_RECEIPT_PREFIX}'", script)
        tag_ref = (pathlib.Path(__file__).parent / 'tag-ref.sh').read_text()
        self.assertIn(f"TAG_HANDOFF_PREFIX='{rc.HANDOFF_PREFIX}'", tag_ref)

    def test_a_dev_tag_is_accounted_for_by_its_receipt_or_its_handoff_record(self):
        receipt = [{'context': 'release/tag/v1.3.0-dev.4', 'state': 'success'}]
        handoff = [{'context': 'release/handoff/v1.3.0-dev.4', 'state': 'success'}]
        pending = [{'context': 'release/handoff/v1.3.0-dev.4', 'state': 'pending'}]
        other = [{'context': 'release/handoff/v1.3.0-dev.5', 'state': 'success'}]
        self.assertTrue(rc.dev_tag_accounted('v1.3.0-dev.4', iter(receipt)))
        self.assertTrue(rc.dev_tag_accounted('v1.3.0-dev.4', iter(handoff)))
        self.assertFalse(rc.dev_tag_accounted('v1.3.0-dev.4', pending))
        self.assertFalse(rc.dev_tag_accounted('v1.3.0-dev.4', other))
        self.assertFalse(rc.has_tag_receipt('v1.3.0-dev.4', handoff))

    def test_release_receipt_is_the_actions_author(self):
        self.assertTrue(
            rc.release_is_pipeline_authored({'author': {'login': 'github-actions[bot]'}})
        )
        self.assertFalse(rc.release_is_pipeline_authored({'author': {'login': 'cplieger'}}))
        self.assertFalse(rc.release_is_pipeline_authored({}))


class Tables(unittest.TestCase):
    def test_single_main_repos_are_never_deployed_images(self):
        self.assertFalse(rc.SINGLE_MAIN_REPOS & rc.DEPLOYED_IMAGE_REPOS)

    def test_machine_prefixes_end_with_slash(self):
        for prefix in rc.MACHINE_HEAD_PREFIXES:
            self.assertTrue(prefix.endswith('/'), prefix)

    def test_every_main_intake_head_is_a_machine_head(self):
        for head in rc.MAIN_INTAKE_PREFIXES:
            self.assertTrue(head.startswith(rc.MACHINE_HEAD_PREFIXES), head)


class MainIntakeKind(unittest.TestCase):
    def test_heads_main_takes(self):
        cases = {
            'renovate/main-weekly-dependencies': 'renovate',
            'renovate/main-github.com-x-y-vulnerability': 'renovate',
            'rebuild/main-2026-10-04': 'rebuild',
        }
        for head, kind in cases.items():
            self.assertEqual(rc.main_intake_kind(head), kind, head)

    def test_a_sync_head_is_not_a_branch_main_takes(self):
        """main takes a synced file from dev at its next promotion, so no sync head is an
        intake: scripts/sync-files.py opens one pull request, into dev."""
        for head in ('repo-sync/ci/main', 'repo-sync/ci/dev', 'repo-sync/ci/default'):
            self.assertIsNone(rc.main_intake_kind(head), head)

    def test_every_other_head_is_refused(self):
        for head in (
            'renovate/main-',
            'rebuild/main-',
            'renovate/dev-weekly-dependencies',
            'renovate/go-1.x',
            'repo-sync/ci/main-2',
            'rebuild/dev-2026-10-04',
            'feat/main-thing',
            'main',
            '',
        ):
            self.assertIsNone(rc.main_intake_kind(head), head)


class TwoBranch(unittest.TestCase):
    ROOT = pathlib.Path(__file__).resolve().parent.parent
    # Every place that decides a repository's branch model, and how it asks.
    CONSUMERS: ClassVar[dict] = {
        'scripts/classify-repos.py': 'release_channels.has_main_channel(',
        'scripts/release_maintenance.py': 'rc.is_two_branch(',
        'scripts/audit.py': 'release_channels.has_main_channel(',
        'scripts/apply-rulesets.sh': 'rc.has_main_channel(',
        'scripts/promote.py': 'rc.is_two_branch(',
        'scripts/rebuild-stale.sh': 'release_channels.py" two-branch',
        'scripts/inventory-corpus.sh': 'release_channels.py" two-branch',
        '.github/workflows/daily-security.yaml': 'python3 scripts/dispatch_scans.py',
        'scripts/dispatch_scans.py': 'release_channels.has_main_channel(',
        '.github/workflows/release.yaml': 'release_channels.py" dev-only',
        '.github/workflows/docker-release.yaml': 'release_channels.py" dev-only',
    }

    @staticmethod
    def repo(name='subflux', default_branch='dev', **over) -> dict:
        return {
            'name': name,
            'default_branch': default_branch,
            'visibility': 'public',
            'fork': False,
            'archived': False,
            **over,
        }

    def test_the_predicate(self):
        self.assertTrue(rc.is_two_branch(self.repo()))
        self.assertFalse(rc.is_two_branch(self.repo(default_branch='main')))
        self.assertFalse(rc.is_two_branch(self.repo('tool-catalog')))

    def test_a_dev_only_repo_is_two_branch_with_no_main_channel(self):
        self.assertEqual(rc.DEV_ONLY_REPOS, {'subflux'})
        self.assertFalse(rc.DEV_ONLY_REPOS & rc.SINGLE_MAIN_REPOS)
        for name in rc.DEV_ONLY_REPOS:
            with self.subTest(name):
                self.assertTrue(rc.is_two_branch(self.repo(name)))
                self.assertFalse(rc.has_main_channel(self.repo(name)))
        self.assertTrue(rc.has_main_channel(self.repo('knell')))
        for repo in (self.repo('knell', 'main'), self.repo('tool-catalog'), {'name': 'knell'}):
            with self.subTest(repo=repo):
                self.assertFalse(rc.has_main_channel(repo))

    def test_the_main_channel_command_line_filter_drops_a_dev_only_repo(self):
        script = self.ROOT / 'scripts' / 'release_channels.py'
        listing = ''.join(
            json.dumps(r) + '\n'
            for r in (self.repo('subflux'), self.repo('knell'), self.repo('docker-age', 'main'))
        )
        for argv, want in (('two-branch', 'subflux\nknell\n'), ('main-channel', 'knell\n')):
            with self.subTest(argv):
                proc = subprocess.run(
                    [sys.executable, str(script), argv],
                    input=listing,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual((proc.returncode, proc.stdout), (0, want))

    def test_the_dev_only_command_line_verb(self):
        source = (self.ROOT / 'scripts' / 'release_channels.py').read_text()
        patched, n = re.subn(
            r'^DEV_ONLY_REPOS = frozenset\(\{[^}]*\}\)$',
            "DEV_ONLY_REPOS = frozenset({'devonly-app'})",
            source,
            flags=re.MULTILINE,
        )
        self.assertEqual(n, 1)
        with tempfile.TemporaryDirectory() as tmp:
            script = pathlib.Path(tmp) / 'release_channels.py'
            script.write_text(patched)

            def run(*argv):
                return subprocess.run(
                    [sys.executable, str(script), *argv],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=False,
                )

            for name, want in (('devonly-app', 'true\n'), ('knell', 'false\n')):
                with self.subTest(name):
                    proc = run('dev-only', name)
                    self.assertEqual((proc.returncode, proc.stdout), (0, want))
            for argv in (
                ['dev-only'],
                ['dev-only', 'a', 'b'],
                ['dev-only', 'a b'],
                ['dev-only', ''],
            ):
                with self.subTest(argv=argv):
                    proc = run(*argv)
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertEqual(proc.stdout, '')
                    self.assertIn('dev-only <repository name>', proc.stderr)

    def test_a_private_fork_or_archived_dev_default_repo_is_not_enrolled(self):
        for over in (
            {'visibility': 'private'},
            {'visibility': 'internal'},
            {'fork': True},
            {'archived': True},
        ):
            with self.subTest(**over):
                self.assertFalse(rc.is_two_branch(self.repo(**over)))

    def test_a_missing_or_mistyped_field_is_not_enrolled(self):
        for field in ('name', 'default_branch', 'visibility', 'fork', 'archived'):
            with self.subTest(missing=field):
                repo = self.repo()
                del repo[field]
                self.assertFalse(rc.is_two_branch(repo))
        for over in ({'fork': None}, {'archived': 0}, {'visibility': 'PUBLIC'}, {'name': 7}):
            with self.subTest(**over):
                self.assertFalse(rc.is_two_branch(self.repo(**over)))

    def test_names_from_repository_objects(self):
        lines = [
            json.dumps(self.repo()) + '\n',
            json.dumps(self.repo('docker-age', 'main')) + '\n',
            json.dumps(self.repo('tool-catalog')) + '\n',
            json.dumps(self.repo('secret', visibility='private')) + '\n',
            '\n',
        ]
        self.assertEqual(rc.two_branch_names(lines), ['subflux'])
        for bad in ('subflux dev\n', '["subflux"]\n'):
            with self.subTest(bad=bad), self.assertRaises((ValueError, TypeError)):
                rc.two_branch_names([bad])

    def test_the_command_line_filter(self):
        script = self.ROOT / 'scripts' / 'release_channels.py'
        listing = ''.join(
            json.dumps(r) + '\n'
            for r in (
                self.repo(),
                self.repo('knell'),
                self.repo('docker-age', 'main'),
                self.repo('tool-catalog'),
                self.repo('secret', visibility='private'),
            )
        )
        proc = subprocess.run(
            [sys.executable, str(script), 'two-branch'],
            input=listing,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual((proc.returncode, proc.stdout), (0, 'subflux\nknell\n'))
        for argv, stdin in (([], ''), (['two-branch'], 'subflux dev\n')):
            with self.subTest(argv=argv):
                bad = subprocess.run(
                    [sys.executable, str(script), *argv],
                    input=stdin,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(bad.returncode, 0)
                self.assertEqual(bad.stdout, '')

    def test_every_consumer_asks_this_module_and_restates_nothing(self):
        for path, call in self.CONSUMERS.items():
            with self.subTest(path):
                text = (self.ROOT / path).read_text()
                self.assertIn(call, text)
                self.assertNotIn('def is_two_branch', text)
                self.assertNotIn('single_main', text)
                self.assertNotRegex(text, RAW_MODEL)
        defined = [
            p.name
            for p in (self.ROOT / 'scripts').glob('*.py')
            if not p.name.startswith('test') and 'def is_two_branch' in p.read_text()
        ]
        self.assertEqual(defined, ['release_channels.py'])


if __name__ == '__main__':
    unittest.main()
