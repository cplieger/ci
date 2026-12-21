"""Tests for runner_images.py: the plan, and which dev builds a promotion reuses."""

from __future__ import annotations

import contextlib
import email.utils
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

import runner_images as ri
import test_https_fake as fake

PKG = 'ghcr.io/owner/app-runner'
SHA = 'c' * 40
# The four images the pool ships, each built on the one before it.
POOL = {
    'base': 'FROM ghcr.io/actions/actions-runner:2.330.0\n',
    'build': f'FROM {PKG}:base-dev\nRUN apt-get install -y build-essential\n',
    'browser': f'FROM {PKG}:build-dev\n',
    'docker': f'FROM {PKG}:build-dev\nCOPY images/docker/run /usr/local/bin/run\n',
}


class Plan(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.addCleanup(self.tmp.cleanup)

    def write(self, images: dict[str, str]) -> None:
        for name, text in images.items():
            (self.root / 'images' / name).mkdir(parents=True, exist_ok=True)
            (self.root / 'images' / name / 'Dockerfile').write_text(text)

    def run_plan(self, channel='dev', tag='v1.3.0-dev.4', licenses='{}', default=''):
        argv = [
            'plan',
            '--package',
            PKG,
            '--channel',
            channel,
            '--tag',
            tag,
            '--sha',
            SHA,
            '--repo',
            'owner/app',
            '--date',
            '2026-11-10',
            '--created',
            '2026-11-10T09:00:00Z',
            '--licenses',
            licenses,
            '--default-licenses',
            default,
        ]
        out, err = io.StringIO(), io.StringIO()
        cwd = Path.cwd()
        os.chdir(self.root)
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = ri.main(argv)
        finally:
            os.chdir(cwd)
        return rc, (json.loads(out.getvalue()) if rc == 0 else None), err.getvalue()

    def refused(self, images: dict[str, str]) -> str:
        self.write(images)
        rc, _, err = self.run_plan()
        self.assertEqual(rc, 1, err)
        self.assertTrue(err.startswith('::error::'), err)
        return err

    def test_a_repository_without_images_plans_nothing(self):
        self.assertEqual(self.run_plan()[:2], (0, []))
        (self.root / 'images' / 'notes').mkdir(parents=True)
        self.assertEqual(self.run_plan()[:2], (0, []))

    def test_each_image_builds_after_the_image_it_names(self):
        self.write(POOL)
        _, plan, _ = self.run_plan()
        self.assertEqual([i['name'] for i in plan], ['base', 'build', 'browser', 'docker'])
        self.assertEqual(
            {i['name']: i['parents'] for i in plan},
            {
                'base': {},
                'build': {f'{PKG}:base-dev': 'base'},
                'browser': {f'{PKG}:build-dev': 'build'},
                'docker': {f'{PKG}:build-dev': 'build'},
            },
        )
        self.assertEqual(plan[1]['dockerfile'], 'images/build/Dockerfile')

    def test_dev_tags_the_dev_version_and_moves_the_dev_and_major_dev_tags(self):
        self.write(POOL)
        _, plan, _ = self.run_plan('dev', 'v1.3.0-dev.4')
        self.assertEqual(
            (plan[0]['version_tag'], plan[0]['moving_tags']),
            ('base-v1.3.0-dev.4', ['base-dev', 'base-v1-dev']),
        )
        self.assertEqual(plan[0]['index_tag'], f'base-sha-{SHA}')

    def test_stable_tags_the_version_and_moves_the_bare_name_and_the_major(self):
        self.write(POOL)
        _, plan, _ = self.run_plan('stable', 'v1.3.0')
        self.assertEqual(
            (plan[2]['version_tag'], plan[2]['moving_tags']),
            ('browser-v1.3.0', ['browser', 'browser-v1']),
        )
        self.assertEqual(plan[2]['index_tag'], f'browser-sha-{SHA}')

    def test_the_major_tag_is_the_versions_whole_major_number(self):
        self.write({'base': 'FROM scratch\n'})
        for channel, tag, want in (
            ('dev', 'v12.0.0-dev.3', ['base-dev', 'base-v12-dev']),
            ('stable', 'v2.10.3', ['base', 'base-v2']),
        ):
            with self.subTest(tag=tag):
                _, plan, _ = self.run_plan(channel, tag)
                self.assertEqual(plan[0]['moving_tags'], want)

    def test_a_version_below_1_0_0_moves_the_channel_tag_alone(self):
        # Below 1.0.0 a breaking change takes the next minor, so major 0 promises nothing.
        self.write({'base': 'FROM scratch\n'})
        for channel, tag, want in (
            ('dev', 'v0.9.0-dev.1', ['base-dev']),
            ('stable', 'v0.9.0', ['base']),
        ):
            with self.subTest(channel=channel, tag=tag):
                _, plan, _ = self.run_plan(channel, tag)
                self.assertEqual(
                    (plan[0]['version_tag'], plan[0]['moving_tags']), (f'base-{tag}', want)
                )

    def test_a_tag_that_is_not_a_version_moves_the_channel_tag_alone(self):
        self.write({'base': 'FROM scratch\n'})
        for tag in ('ci', 'v1.3', 'v1.3.0.1', 'version-1.3.0', 'v1.3.0-'):
            with self.subTest(tag=tag):
                _, plan, _ = self.run_plan('dev', tag)
                self.assertEqual(
                    (plan[0]['version_tag'], plan[0]['moving_tags']), (f'base-{tag}', ['base-dev'])
                )

    def test_a_stable_moving_tag_names_a_sibling_too(self):
        self.write({'base': 'FROM scratch\n', 'build': f'FROM {PKG}:base\n'})
        _, plan, _ = self.run_plan()
        self.assertEqual(plan[1]['parents'], {f'{PKG}:base': 'base'})

    def test_build_args_follow_the_dockerfiles_own_args(self):
        self.write(
            {
                'base': 'FROM scratch\nARG PKG_REFRESH=static\nARG BUILD_VERSION\n',
                'build': f'FROM {PKG}:base-dev\nARG PKG_REFRESH_X=1\n',
            }
        )
        _, plan, _ = self.run_plan(tag='v1.3.0-dev.4')
        self.assertEqual(
            plan[0]['build_args'], ['PKG_REFRESH=2026-11-10', 'BUILD_VERSION=v1.3.0-dev.4']
        )
        self.assertEqual(plan[1]['build_args'], [])

    def test_labels_name_the_image_its_version_and_its_licences(self):
        self.write(POOL)
        _, plan, _ = self.run_plan(
            licenses='{"docker": "GPL-3.0-or-later AND Apache-2.0"}', default='GPL-3.0-or-later'
        )
        labels = {i['name']: dict(label.split('=', 1) for label in i['labels']) for i in plan}
        self.assertEqual(
            labels['docker'],
            {
                'org.opencontainers.image.created': '2026-11-10T09:00:00Z',
                'org.opencontainers.image.revision': SHA,
                'org.opencontainers.image.source': 'https://github.com/owner/app',
                'org.opencontainers.image.title': 'app-runner:docker',
                'org.opencontainers.image.version': 'docker-v1.3.0-dev.4',
                'org.opencontainers.image.licenses': 'GPL-3.0-or-later AND Apache-2.0',
            },
        )
        self.assertEqual(labels['base']['org.opencontainers.image.licenses'], 'GPL-3.0-or-later')

    def test_no_licence_sets_no_licence_label(self):
        self.write({'base': 'FROM scratch\n'})
        _, plan, _ = self.run_plan()
        self.assertFalse([label for label in plan[0]['labels'] if 'licenses' in label])

    def test_a_policy_entry_for_a_missing_image_warns(self):
        self.write({'base': 'FROM scratch\n'})
        rc, _, err = self.run_plan(licenses='{"gone": "MIT"}')
        self.assertEqual(rc, 0)
        self.assertIn('::warning::', err)
        self.assertIn('gone', err)

    def test_a_reference_is_found_in_copy_and_continued_lines_but_not_comments(self):
        self.write(
            {
                'base': 'FROM scratch\n',
                'tools': 'FROM scratch\n',
                'build': (
                    f'# FROM {PKG}:nope\n'
                    f'FROM {PKG}:base-dev\n'
                    'COPY \\\n'
                    f'  # was {PKG}:base-v1.0.0\n'
                    '\n'
                    f'  --from={PKG}:tools-dev /x /x\n'
                ),
            }
        )
        _, plan, _ = self.run_plan()
        self.assertEqual([i['name'] for i in plan], ['base', 'tools', 'build'])
        self.assertEqual(
            plan[2]['parents'], {f'{PKG}:base-dev': 'base', f'{PKG}:tools-dev': 'tools'}
        )

    def test_each_form_a_build_context_replaces_names_a_parent(self):
        forms = (
            f'FROM --platform=$BUILDPLATFORM {PKG}:base-dev AS tools\n',
            f'FROM scratch\nCOPY --link --from={PKG}:base-dev /x /x\n',
            f'FROM scratch\nRUN --mount=type=bind,from={PKG}:base-dev,target=/b true\n',
        )
        for i, text in enumerate(forms):
            with self.subTest(text=text):
                self.root = Path(self.tmp.name) / str(i)
                self.write({'base': 'FROM scratch\n', 'build': text})
                _, plan, err = self.run_plan()
                self.assertIsNotNone(plan, err)
                self.assertEqual(plan[1]['parents'], {f'{PKG}:base-dev': 'base'})

    def test_a_mention_no_build_context_replaces_is_refused(self):
        cases = (
            ('RUN', f'RUN docker pull {PKG}:base-dev'),
            ('ENV', f'ENV PARENT={PKG}:base-dev'),
            ('LABEL', f'LABEL parent={PKG}:base-dev'),
            ('RUN', f'RUN --mount=from={PKG}:base-dev,target=/b ls {PKG}:base-dev'),
        )
        for i, (keyword, line) in enumerate(cases):
            with self.subTest(line=line):
                self.root = Path(self.tmp.name) / str(i)
                err = self.refused({'base': 'FROM scratch\n', 'build': f'FROM scratch\n{line}\n'})
                self.assertIn(f'names {PKG}:base-dev in a {keyword} instruction', err)
                self.assertIn('does not rewrite', err)

    def test_a_longer_package_name_is_another_package(self):
        self.write({'base': f'FROM {PKG}2:base-dev\nFROM {PKG}/sub:base-dev\n'})
        _, plan, _ = self.run_plan()
        self.assertEqual(plan[0]['parents'], {})

    def test_names_must_be_lowercase_letters_and_digits(self):
        for i, bad in enumerate(('Base', 'my-image', 'a_b', 'x' * 33)):
            with self.subTest(bad=bad):
                self.root = Path(self.tmp.name) / str(i)
                self.assertIn(f'images/{bad}/Dockerfile', self.refused({bad: 'FROM scratch\n'}))

    def test_a_sibling_is_named_only_by_its_channel_tag(self):
        refs = (
            f'{PKG}:base-v1.2.3',
            f'{PKG}:base-v1-dev',
            f'{PKG}:base-v1',
            PKG,
            f'{PKG}:base-dev@sha256:{"0" * 64}',
            f'{PKG}:nope',
        )
        for i, ref in enumerate(refs):
            with self.subTest(ref=ref):
                self.root = Path(self.tmp.name) / str(i)
                err = self.refused({'base': 'FROM scratch\n', 'build': f'FROM {ref}\n'})
                self.assertIn(f'names {ref}', err)
                self.assertIn('names a sibling only by its channel tag', err)

    def test_an_image_cannot_name_itself(self):
        self.assertIn('the image itself', self.refused({'base': f'FROM {PKG}:base-dev\n'}))

    def test_a_cycle_is_refused(self):
        err = self.refused(
            {'a': f'FROM {PKG}:b-dev\n', 'b': f'FROM {PKG}:a\n', 'c': 'FROM scratch\n'}
        )
        self.assertIn('cycle: a on b, b on a', err)

    def test_bake_loads_each_image_under_every_moving_tag_and_its_version_tag(self):
        self.write({'base': 'FROM scratch\n', 'build': f'FROM {PKG}:base-dev\n'})
        _, plan, _ = self.run_plan('dev', 'v1.3.0-dev.4')
        targets = ri.bake(json.dumps(plan), 'linux/amd64', '/ctx', PKG)['target']
        self.assertEqual(
            {n: t['tags'] for n, t in targets.items()},
            {
                n: [f'{PKG}:{n}-dev', f'{PKG}:{n}-v1-dev', f'{PKG}:{n}-v1.3.0-dev.4']
                for n in ('base', 'build')
            },
        )


# release-state.sh complete exits STUB_RC for the image STUB_RC_FOR names.
STATE_STUB = r"""printf '%s\n' "$*" >>"$STUB_LOG"
[ "$2" != "${STUB_RC_FOR:-}" ] || exit "$STUB_RC"
"""
SOURCE = 'a' * 40
DOCKER_LIST = 'application/vnd.docker.distribution.manifest.list.v2+json'


def served(tag: str) -> str:
    return 'sha256:' + hashlib.sha256(tag.encode()).hexdigest()


class Promoted(unittest.TestCase):
    """promoted over a fake ghcr.io: the token endpoint answers `token`; a
    manifest HEAD serves the sha256 of the tag with the manifest's length, as
    GHCR does, after a 503 (with `retry_after` as its Retry-After) for a ref in
    `retried`, a 404 for one in `missing`, `status_for`'s code for its ref and no
    answer for one in `down`."""

    PACKAGE = 'owner/app-runner'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        # promoted runs release-state.sh from TOOLS.
        (self.tmp / 'release-state.sh').write_text(STATE_STUB)
        self.enterContext(unittest.mock.patch.object(ri, 'TOOLS', self.tmp))
        self.slept = []
        self.enterContext(unittest.mock.patch.object(ri.time, 'sleep', self.slept.append))
        self.log = self.tmp / 'calls.log'

    def promoted(
        self,
        names=('base', 'build'),
        token=200,
        missing=(),
        status_for=(),
        down=(),
        retried=(),
        retry_after=None,
        **env,
    ):
        tried = set()

        def answer(sent):
            if sent.url.startswith('https://ghcr.io/token'):
                return (
                    ConnectionRefusedError()
                    if token is None
                    else fake.Reply(token, {'token': 'tkn'})
                )
            ref = sent.url.rpartition('/')[2]
            if ref in down:
                return ConnectionRefusedError()
            if ref in missing:
                return fake.Reply(404, b'')
            if ref in dict(status_for):
                return fake.Reply(dict(status_for)[ref], b'')
            if ref in retried and ref not in tried:
                tried.add(ref)
                return fake.Reply(
                    503, b'', {} if retry_after is None else {'Retry-After': retry_after}
                )
            return fake.Reply(
                200, b'', {'Docker-Content-Digest': served(ref), 'Content-Length': '1234'}
            )

        self.ghcr = fake.install(self, fake.Served(answer, 'ghcr.io'))
        out = io.StringIO()
        with (
            tempfile.TemporaryFile('w+') as err,
            unittest.mock.patch.dict(os.environ, {'STUB_LOG': str(self.log), **env}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            rc = ri.main(
                [
                    'promoted',
                    '--package',
                    self.PACKAGE,
                    '--source',
                    SOURCE,
                    '--names',
                    json.dumps(names),
                ]
            )
            err.seek(0)
            text = err.read()
        return rc, (json.loads(out.getvalue()) if rc == 0 else None), text

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_every_complete_dev_build_of_the_commit_is_reused(self):
        rc, found, err = self.promoted()
        self.assertEqual(rc, 0, err)
        self.assertEqual(found, {n: served(f'{n}-sha-{SOURCE}') for n in ('base', 'build')})
        token, head, *_ = self.ghcr.sent
        self.assertEqual(
            (token.method, token.url),
            ('GET', f'https://ghcr.io/token?scope=repository:{self.PACKAGE}:pull'),
        )
        self.assertNotIn('authorization', token.headers)
        self.assertEqual(
            (head.method, head.url),
            ('HEAD', f'https://ghcr.io/v2/{self.PACKAGE}/manifests/base-sha-{SOURCE}'),
        )
        self.assertEqual(
            (head.headers['authorization'], head.headers['accept']),
            ('Bearer tkn', 'application/vnd.oci.image.index.v1+json, ' + DOCKER_LIST),
        )
        self.assertEqual(
            self.calls()[0],
            f'complete ghcr.io/{self.PACKAGE}@{served(f"base-sha-{SOURCE}")} {SOURCE}',
        )

    def test_one_image_without_a_dev_build_sends_them_all_to_a_source_build(self):
        rc, found, err = self.promoted(missing={f'build-sha-{SOURCE}'})
        self.assertEqual((rc, found), (0, {}))
        self.assertIn(f'::notice::ghcr.io/{self.PACKAGE} has no build-sha-{SOURCE}', err)

    def test_a_retried_read_takes_its_last_answer(self):
        rc, found, err = self.promoted(retried={f'base-sha-{SOURCE}'})
        self.assertEqual(rc, 0, err)
        self.assertEqual(found['base'], served(f'base-sha-{SOURCE}'))
        self.assertEqual(self.slept, [1])

    def test_a_retry_waits_the_retry_after_ghcr_names_up_to_a_minute(self):
        soon = email.utils.formatdate(time.time() + 30, usegmt=True)
        for after, slept in (('7', [7]), ('soon', [1]), ('\u00b2', [1]), (soon, [30])):
            with self.subTest(after=after):
                self.slept.clear()
                rc, _, err = self.promoted(retried={f'base-sha-{SOURCE}'}, retry_after=after)
                self.assertEqual(rc, 0, err)
                self.assertEqual([round(s, -1) for s in self.slept], [round(s, -1) for s in slept])
        self.slept.clear()
        rc, _, err = self.promoted(retried={f'base-sha-{SOURCE}'}, retry_after='120')
        self.assertEqual((rc, self.slept), (1, []))
        self.assertIn('ghcr.io answered HTTP 503', err)

    def test_a_dev_build_ghcr_cannot_answer_for_fails_instead_of_building(self):
        ref = f'build-sha-{SOURCE}'
        for kw, want, slept in (
            (
                {'status_for': {ref: 503}},
                f'ghcr.io answered HTTP 503 for {self.PACKAGE}:{ref}',
                [1, 2, 4],
            ),
            (
                {'status_for': {ref: 401}},
                f'ghcr.io answered HTTP 401 for {self.PACKAGE}:{ref}',
                [],
            ),
            (
                {'status_for': {ref: 302}},
                f'ghcr.io answered HTTP 302 for {self.PACKAGE}:{ref}',
                [],
            ),
            ({'down': {ref}}, f'no answer from ghcr.io for {self.PACKAGE}:{ref}', [1, 2, 4]),
        ):
            with self.subTest(kw=kw):
                self.slept.clear()
                rc, _, err = self.promoted(**kw)
                self.assertEqual(rc, 1)
                self.assertIn(f'::error::{want}', err)
                self.assertEqual(self.slept, slept)

    def test_one_incomplete_dev_build_sends_them_all_to_a_source_build(self):
        ref = f'ghcr.io/{self.PACKAGE}@{served(f"build-sha-{SOURCE}")}'
        self.assertEqual(self.promoted(STUB_RC_FOR=ref, STUB_RC='3')[:2], (0, {}))

    def test_a_completeness_check_that_cannot_answer_fails(self):
        ref = f'ghcr.io/{self.PACKAGE}@{served(f"base-sha-{SOURCE}")}'
        rc, _, err = self.promoted(STUB_RC_FOR=ref, STUB_RC='1')
        self.assertEqual(rc, 1)
        self.assertIn(f'::error::cannot tell whether {ref} was signed and attested', err)

    def test_a_package_missing_or_private_builds_from_source_naming_both_causes(self):
        rc, found, err = self.promoted(token=403)
        self.assertEqual((rc, found), (0, {}))
        self.assertIn('does not exist yet or is private', err)
        self.assertIn('makes a private package public in the package settings', err)
        self.assertEqual(len(self.ghcr.sent), 1)

    def test_a_token_endpoint_that_fails_fails_the_run(self):
        for token, want in (
            (500, 'answered HTTP 500'),
            (None, 'no answer from the ghcr.io token endpoint'),
        ):
            with self.subTest(token=token):
                rc, _, err = self.promoted(token=token)
                self.assertEqual(rc, 1)
                self.assertIn(want, err)


if __name__ == '__main__':
    unittest.main()
