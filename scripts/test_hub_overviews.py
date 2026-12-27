"""Tests for the Docker Hub overview renderer and the out-of-band sync script."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import gh_stub
import ghrest
import owner
import owner_fixture
import test_https_fake as fake
import workflow_replay

HERE = Path(__file__).resolve().parent
RENDERER = HERE.parent / 'actions/render-hub-overview/render-hub-overview.py'


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = load('render_hub_overview', RENDERER)
sync = load('sync_hub_overviews', HERE / 'sync-hub-overviews.py')

BLOB = 'https://github.com/cplieger/demo/blob/main'


class GithubAbout(unittest.TestCase):
    """The About line read goes through ghrest.py, whose failure reads as unreadable."""

    def test_the_description_an_unset_one_and_a_failed_read(self):
        for answer, want in (
            ({'description': ' A line. '}, 'A line.'),
            ({'description': None}, ''),
            (ghrest.ApiError(502, 'GET repos/cplieger/demo: HTTP 502'), None),
        ):
            with self.subTest(want=want):
                kw = (
                    {'side_effect': answer}
                    if isinstance(answer, Exception)
                    else {'return_value': answer}
                )
                with (
                    unittest.mock.patch.object(sync.ghrest, 'get', **kw) as get,
                    unittest.mock.patch('sys.stderr'),
                ):
                    self.assertEqual(sync.github_about('cplieger', 'demo'), want)
                get.assert_called_once_with('repos/cplieger/demo')


class HubCalls(unittest.TestCase):
    """The Hub login, read and write go through ghrest.request, and a refusal is
    named by its status alone."""

    def hub(self, *replies):
        def answer(sent):
            return replies[len(peer.sent) - 1]

        peer = fake.install(self, fake.Served(answer, 'hub.docker.com'))
        return peer

    def test_the_login_posts_the_secret_once_and_returns_the_jwt(self):
        peer = self.hub(fake.Reply(200, {'token': 'jwt'}))
        self.assertEqual(sync.hub_login('me', 'canary-secret'), 'jwt')
        [sent] = peer.sent
        self.assertEqual(
            (sent.method, sent.url, sent.body),
            (
                'POST',
                'https://hub.docker.com/v2/users/login/',
                {'username': 'me', 'password': 'canary-secret'},
            ),
        )
        self.assertEqual(sent.headers['content-type'], 'application/json')

    def test_a_login_refused_or_unanswered_exits_naming_only_the_status(self):
        for reply, want in (
            (
                fake.Reply('401 canary-reason', b'canary-body'),
                'rejected the credentials for me (HTTP 401)',
            ),
            (
                fake.Reply('500 canary-reason', b'canary-body'),
                'login failed: POST /users/login/: HTTP 500',
            ),
            (ConnectionRefusedError('canary'), 'Docker Hub unreachable'),
            (
                fake.Reply(200, fake.Stream(b'{"tok', ConnectionResetError('canary'))),
                'HTTP 200, its body was lost (ConnectionResetError)',
            ),
            (fake.Reply(200, b'canary-not-json'), 'HTTP 200, not a JSON object'),
            (fake.Reply(200, {'canary': 'no token'}), 'Docker Hub login answered no token'),
        ):
            with self.subTest(want), self.assertRaises(SystemExit) as caught:
                self.hub(reply)
                sync.hub_login('me', 'canary-secret')
            self.assertIn(want, str(caught.exception.code))
            self.assertNotIn('canary', str(caught.exception.code))

    def test_a_read_and_a_write_carry_the_jwt_and_a_refusal_prints_its_status_alone(self):
        peer = self.hub(fake.Reply(200, {'description': 'd'}), fake.Reply(200, {}))
        self.assertEqual(sync.hub_get_repo('jwt', 'o/i'), {'description': 'd'})
        self.assertTrue(sync.hub_patch('jwt', 'o/i', {'description': 'n'}))
        self.assertEqual([s.method for s in peer.sent], ['GET', 'PATCH'])
        self.assertEqual({s.headers['authorization'] for s in peer.sent}, {'JWT jwt'})
        self.assertEqual(peer.sent[1].body, {'description': 'n'})
        self.hub(
            fake.Reply('403 canary-reason', b'canary-body'),
            fake.Reply('422 canary-reason', b'canary-body'),
        )
        with unittest.mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertIsNone(sync.hub_get_repo('jwt', 'o/i'))
            self.assertFalse(sync.hub_patch('jwt', 'o/i', {'description': 'n'}))
        self.assertEqual(
            err.getvalue(),
            '    read failed: GET /repositories/o/i/: HTTP 403\n'
            '    write failed: PATCH /repositories/o/i/: HTTP 422\n',
        )

    def test_an_answer_whose_body_is_lost_is_a_failed_read_or_write_not_no_answer(self):
        lost = fake.Reply(200, fake.Stream(b'{"desc', ConnectionResetError()))
        self.hub(lost, lost)
        with unittest.mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertIsNone(sync.hub_get_repo('jwt', 'o/i'))
            self.assertFalse(sync.hub_patch('jwt', 'o/i', {'description': 'n'}))
        self.assertEqual(
            err.getvalue(),
            '    read failed: GET /repositories/o/i/: HTTP 200, its body was lost'
            ' (ConnectionResetError)\n'
            '    write failed: PATCH /repositories/o/i/: HTTP 200, its body was lost'
            ' (ConnectionResetError)\n',
        )

    def test_an_empty_read_is_unreadable_and_an_empty_write_answer_is_taken(self):
        self.hub(fake.Reply(200, b''), fake.Reply(204, b''))
        with unittest.mock.patch('sys.stderr', new_callable=io.StringIO) as err:
            self.assertIsNone(sync.hub_get_repo('jwt', 'o/i'))
            self.assertTrue(sync.hub_patch('jwt', 'o/i', {'description': 'n'}))
        self.assertEqual(
            err.getvalue(), '    read failed: GET /repositories/o/i/: HTTP 200, not a JSON object\n'
        )

    def test_a_redirect_is_a_refusal_never_followed(self):
        peer = self.hub(fake.Reply(302, b'', {'Location': 'https://elsewhere.example/'}))
        with unittest.mock.patch('sys.stderr', new_callable=io.StringIO):
            self.assertFalse(sync.hub_patch('jwt', 'o/i', {'description': 'n'}))
        self.assertEqual(len(peer.connections), 1)


class DocLinks(unittest.TestCase):
    def test_readme_link_is_plain_text_with_its_contents(self):
        with tempfile.TemporaryDirectory() as tmp:
            links = render.doc_links(Path(tmp), 'cplieger', 'demo', 'main')
        self.assertEqual(
            links[0],
            f'[Full documentation]({BLOB}/README.md): setup, settings, troubleshooting and security',
        )

    def test_docs_pages_follow_the_readme_link_by_title(self):
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / 'docs'
            docs.mkdir()
            (docs / 'monitoring.md').write_text('# Monitoring and alerts\n')
            links = render.doc_links(Path(tmp), 'cplieger', 'demo', 'main')
        self.assertEqual(links[1], f'[Monitoring and alerts]({BLOB}/docs/monitoring.md)')


PAGE = '# demo\n\nbody\n'
ABOUT = 'Keeps a library on the best releases'


class PendingFields(unittest.TestCase):
    def test_nothing_pending_when_page_and_short_description_match(self):
        current = {'full_description': PAGE, 'description': ABOUT}
        self.assertEqual(sync.pending_fields(PAGE, ABOUT, current), ({}, []))

    def test_changed_page_is_pending(self):
        current = {'full_description': 'old', 'description': ABOUT}
        fields, _ = sync.pending_fields(PAGE, ABOUT, current)
        self.assertEqual(fields, {'full_description': PAGE})

    def test_changed_about_line_becomes_the_short_description(self):
        current = {'full_description': PAGE, 'description': 'stale'}
        fields, _ = sync.pending_fields(PAGE, ABOUT, current)
        self.assertEqual(fields, {'description': ABOUT})

    def test_unset_hub_short_description_is_filled(self):
        current = {'full_description': PAGE, 'description': None}
        fields, _ = sync.pending_fields(PAGE, ABOUT, current)
        self.assertEqual(fields, {'description': ABOUT})

    def test_empty_about_line_leaves_the_short_description_alone(self):
        current = {'full_description': PAGE, 'description': 'kept'}
        fields, notes = sync.pending_fields(PAGE, '', current)
        self.assertEqual(fields, {})
        self.assertEqual(len(notes), 1)

    def test_unreadable_about_line_leaves_the_short_description_alone(self):
        current = {'full_description': PAGE, 'description': 'kept'}
        self.assertEqual(sync.pending_fields(PAGE, None, current), ({}, []))

    def test_about_line_over_the_hub_limit_is_cut_on_a_character_boundary(self):
        current = {'full_description': PAGE, 'description': 'kept'}
        long_about = 'x' * 99 + '\u2014'
        fields, notes = sync.pending_fields(PAGE, long_about, current)
        self.assertEqual(fields, {'description': 'x' * 99})
        self.assertIn('102 bytes, cut to 99', notes[0])

    def test_multibyte_character_ending_at_the_limit_is_kept(self):
        current = {'full_description': PAGE, 'description': 'kept'}
        about = 'x' * 97 + '\u2014' + 'tail'
        fields, _ = sync.pending_fields(PAGE, about, current)
        self.assertEqual(fields, {'description': 'x' * 97 + '\u2014'})
        self.assertEqual(len(fields['description'].encode()), 100)

    def test_cut_line_already_on_hub_is_not_rewritten(self):
        current = {'full_description': PAGE, 'description': 'x' * 99}
        fields, notes = sync.pending_fields(PAGE, 'x' * 99 + '\u2014', current)
        self.assertEqual(fields, {})
        self.assertEqual(len(notes), 1)

    def test_about_line_at_the_hub_limit_is_written(self):
        current = {'full_description': PAGE, 'description': 'kept'}
        about = 'x' * 100
        fields, _ = sync.pending_fields(PAGE, about, current)
        self.assertEqual(fields, {'description': about})


README = '# demo\n\n<!-- hub-overview BEGIN -->\nA demo.\n<!-- hub-overview END -->\n'


def other(o: str) -> str:
    return next(k for k in owner.KNOWN_OWNERS if k != o)


class RenderOwner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        (Path(self.tmp.name) / 'README.md').write_text(README)

    def run_render(self, *args: str, context: dict[str, str]):
        env = {k: v for k, v in os.environ.items() if not k.startswith('GITHUB_')}
        return subprocess.run(
            [sys.executable, str(RENDERER), '--repo-root', self.tmp.name, *args],
            capture_output=True,
            text=True,
            env={**env, **context},
            check=False,
        )

    def assert_page_of(self, got, o: str):
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn(f'docker pull {o}/demo:latest', got.stdout)
        self.assertIn(f'`ghcr.io/{o}/demo`', got.stdout)
        self.assertIn(f'(https://github.com/{o}/demo/blob/main/README.md)', got.stdout)
        self.assertIn(f'(https://github.com/{o}/demo/releases)', got.stdout)
        self.assertNotIn(other(o), got.stdout)

    def test_each_owner_renders_its_own_repository_from_the_context(self):
        for o in owner.KNOWN_OWNERS:
            with self.subTest(owner=o):
                context = {'GITHUB_REPOSITORY_OWNER': o, 'GITHUB_REPOSITORY': f'{o}/demo'}
                self.assert_page_of(self.run_render(context=context), o)

    def test_the_owner_part_of_github_repository_serves_without_the_owner_variable(self):
        for o in owner.KNOWN_OWNERS:
            with self.subTest(owner=o):
                got = self.run_render(context={'GITHUB_REPOSITORY': f'{o}/demo'})
                self.assert_page_of(got, o)

    def test_an_owner_argument_names_the_owner(self):
        for o in owner.KNOWN_OWNERS:
            with self.subTest(owner=o):
                context = {'GITHUB_REPOSITORY_OWNER': other(o)}
                got = self.run_render('--owner', o, '--repo', 'demo', context=context)
                self.assert_page_of(got, o)

    def test_no_owner_fails_naming_the_variable(self):
        got = self.run_render('--repo', 'demo', context={})
        self.assertEqual(got.returncode, 1)
        self.assertIn('::error::GITHUB_REPOSITORY_OWNER is not set', got.stderr)
        self.assertEqual(got.stdout, '')

    def test_a_third_owner_is_refused_before_rendering(self):
        cases = {
            'GITHUB_REPOSITORY_OWNER': (['--repo', 'demo'], {'GITHUB_REPOSITORY_OWNER': 'evil'}),
            'GITHUB_REPOSITORY': ([], {'GITHUB_REPOSITORY': 'evil/demo'}),
            '--owner': (
                ['--owner', 'evil', '--repo', 'demo'],
                {'GITHUB_REPOSITORY_OWNER': 'cplieger'},
            ),
        }
        for source, (args, context) in cases.items():
            with self.subTest(source=source):
                got = self.run_render(*args, context=context)
                self.assertEqual(got.returncode, 1)
                self.assertIn(f"::error::{source} names 'evil', which is not one of", got.stderr)
                self.assertEqual(got.stdout, '')
        got = self.run_render('--owner', '', '--repo', 'demo', context={})
        self.assertEqual(got.returncode, 1)
        self.assertIn('::error::--owner is empty', got.stderr)


NO_CALLS = {'credentials': [], 'login': [], 'render': [], 'hub': [], 'about': []}


class SyncOwner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, image in (('demo', True), ('library', False)):
            repo = Path(self.tmp.name) / name
            repo.mkdir()
            (repo / 'README.md').write_text(README)
            if image:
                (repo / 'Dockerfile').write_text('FROM scratch\n')

    def run_sync(self, *args: str, context: dict[str, str]):
        """sync.main with every network call recorded; the exit code (or the
        SystemExit) and the calls."""
        calls: dict[str, list] = {key: [] for key in NO_CALLS}
        current = {'full_description': PAGE, 'description': ABOUT}
        argv = ['sync-hub-overviews.py', '--workspace', self.tmp.name, *args]
        with (
            unittest.mock.patch.dict(os.environ, context, clear=True),
            unittest.mock.patch.object(sys, 'argv', argv),
            unittest.mock.patch.object(
                sync,
                'hub_credentials',
                side_effect=lambda: calls['credentials'].append(()) or ('user', 'secret'),
            ),
            unittest.mock.patch.object(
                sync, 'hub_login', side_effect=lambda *a: calls['login'].append(a) or 'jwt'
            ),
            unittest.mock.patch.object(
                sync, 'render', side_effect=lambda *a: calls['render'].append(a) or PAGE
            ),
            unittest.mock.patch.object(
                sync, 'hub_get_repo', side_effect=lambda *a: calls['hub'].append(a) or current
            ),
            unittest.mock.patch.object(
                sync, 'github_about', side_effect=lambda *a: calls['about'].append(a) or ABOUT
            ),
            unittest.mock.patch.object(sync, 'hub_patch', side_effect=AssertionError('no write')),
            unittest.mock.patch('builtins.print'),
        ):
            try:
                return sync.main(), calls
            except SystemExit as exit_:
                return exit_, calls

    def test_each_owner_syncs_its_own_repository_and_image(self):
        for o in owner.KNOWN_OWNERS:
            with self.subTest(owner=o):
                code, calls = self.run_sync(context={'GITHUB_REPOSITORY_OWNER': o})
                self.assertEqual(code, 0)
                demo = Path(self.tmp.name) / 'demo'
                self.assertEqual(calls['render'], [(demo, o, 'main')])
                self.assertEqual(calls['hub'], [('jwt', f'{o}/demo')])
                self.assertEqual(calls['about'], [(o, 'demo')])

    def test_an_owner_argument_names_the_owner(self):
        for o in owner.KNOWN_OWNERS:
            with self.subTest(owner=o):
                context = {'GITHUB_REPOSITORY_OWNER': other(o)}
                code, calls = self.run_sync('--owner', o, context=context)
                self.assertEqual(code, 0)
                self.assertEqual(calls['hub'], [('jwt', f'{o}/demo')])
                self.assertEqual(calls['about'], [(o, 'demo')])

    def test_no_owner_fails_naming_the_variable_before_any_call(self):
        code, calls = self.run_sync(context={})
        self.assertIsInstance(code, SystemExit)
        self.assertIn('GITHUB_REPOSITORY_OWNER is not set', str(code.code))
        self.assertEqual(calls, NO_CALLS)

    def test_a_third_owner_is_refused_before_any_call(self):
        cases = {
            'GITHUB_REPOSITORY_OWNER': ((), {'GITHUB_REPOSITORY_OWNER': 'evil'}),
            'GITHUB_REPOSITORY': ((), {'GITHUB_REPOSITORY': 'evil/ci'}),
            '--owner': (('--owner', 'evil'), {'GITHUB_REPOSITORY_OWNER': 'cplieger'}),
        }
        for source, (args, context) in cases.items():
            with self.subTest(source=source):
                code, calls = self.run_sync(*args, context=context)
                self.assertIsInstance(code, SystemExit)
                self.assertIn(f"{source} names 'evil', which is not one of", str(code.code))
                self.assertEqual(calls, NO_CALLS)


# Answers owner.sh's account-type read and either listing with $LISTING, and the
# Dockerfile probe for every repository; git records each clone.
WORKFLOW_GH_STUB = """#!/usr/bin/env bash
printf 'gh %s\\n' "$*" >>"$STUB_LOG"
case "$*" in
  'api users/cplieger --jq .type') echo User ;;
  'api users/escarcelle --jq .type') echo Organization ;;
  'api --paginate user/repos?affiliation=owner' | 'api --paginate orgs/escarcelle/repos')
    cat "$LISTING" ;;
  */contents/Dockerfile*) exit 0 ;;
  *) exit 1 ;;
esac
"""
LISTING_READS = {
    'cplieger': 'api --paginate user/repos?affiliation=owner',
    'escarcelle': 'api --paginate orgs/escarcelle/repos',
}
# The Hub page describes the stable image, which main holds; the default branch is dev.
CLONE = 'git clone --quiet --depth 1 --branch main'
WORKFLOW_GIT_STUB = """#!/usr/bin/env bash
printf 'git %s\\n' "$*" >>"$STUB_LOG"
"""


class SyncWorkflow(unittest.TestCase):
    """sync-hub-overviews.yaml clones and syncs only its own owner's image repositories."""

    def replay(self, owner_: str, listing: list[dict], only: str = '', **args: str):
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        bindir = tmp / 'bin'
        bindir.mkdir()
        gh_stub.install(bindir, WORKFLOW_GH_STUB)
        (bindir / 'git').write_text(WORKFLOW_GIT_STUB)
        (bindir / 'git').chmod(0o755)
        (tmp / 'listing.json').write_text(json.dumps(listing))
        (tmp / 'cwd').mkdir()
        (tmp / 'cwd' / 'scripts').symlink_to(HERE)
        context = {
            'github': {
                'repository': f'{owner_}/ci',
                'repository_owner': owner_,
                'event': {'inputs': {'only': only, 'apply': False}},
            },
            'secrets': {'CI_SCHEDULE': 'tok'},
        }
        (tmp / 'ctx.json').write_text(json.dumps(context))
        argv = ['--workflow', str(HERE.parent / '.github/workflows/sync-hub-overviews.yaml')]
        argv += ['--job', 'sync', '--context', str(tmp / 'ctx.json'), '--cwd', str(tmp / 'cwd')]
        argv += ['--out', str(tmp / 'out.json')]
        for flag, step in args.items():
            argv += [f'--{flag.replace("_", "-")}', step]
        log = tmp / 'stub.log'
        env = {
            'PATH': f'{bindir}:{os.environ["PATH"]}',
            'STUB_LOG': str(log),
            'LISTING': str(tmp / 'listing.json'),
        }
        with unittest.mock.patch.dict(os.environ, env), unittest.mock.patch('sys.stderr'):
            rc = workflow_replay.main(argv)
        result = json.loads((tmp / 'out.json').read_text())
        return rc, result, log.read_text().splitlines() if log.exists() else []

    def test_two_owners_each_clone_only_their_own_image_repository(self):
        for owner_, own in owner_fixture.OWN_REPO.items():
            with self.subTest(owner_):
                rc, result, log = self.replay(
                    owner_,
                    owner_fixture.TWO_OWNER_LISTING,
                    stop_before='Sync overviews to Docker Hub',
                )
                self.assertEqual(rc, 0, result.get('failed'))
                name = own.split('/')[1]
                self.assertEqual(
                    log,
                    [
                        f'gh api users/{owner_} --jq .type',
                        f'gh {LISTING_READS[owner_]}',
                        f'gh api repos/{own}/contents/Dockerfile?ref=main',
                        f'{CLONE} https://github.com/{own}.git {result["runner_temp"]}/hubsync/{name}',
                    ],
                )

    def test_the_only_filter_takes_names_of_the_own_owner(self):
        rc, result, log = self.replay(
            'cplieger',
            owner_fixture.TWO_OWNER_LISTING,
            only='mine',
            stop_before='Sync overviews to Docker Hub',
        )
        self.assertEqual(rc, 0, result.get('failed'))
        self.assertEqual(
            [line for line in log if line.startswith('git ')],
            [f'{CLONE} https://github.com/cplieger/mine.git {result["runner_temp"]}/hubsync/mine'],
        )
        rc, result, log = self.replay(
            'cplieger',
            owner_fixture.TWO_OWNER_LISTING,
            only='theirs',
            stop_before='Sync overviews to Docker Hub',
        )
        self.assertEqual(rc, 1)
        self.assertIn('Clone the image repos', result['failed'])
        self.assertFalse([line for line in log if line.startswith(('git ', 'gh api repos/'))], log)

    def test_a_third_owner_or_none_is_refused_before_any_call(self):
        for owner_, words in (
            ('evil', 'github.repository_owner names evil, which is not one of the known owners'),
            ('', 'github.repository_owner is empty'),
        ):
            with self.subTest(owner_):
                rc, result, log = self.replay(
                    owner_,
                    owner_fixture.TWO_OWNER_LISTING,
                    stop_before='Sync overviews to Docker Hub',
                )
                self.assertEqual(rc, 1)
                self.assertIn('Clone the image repos', result['failed'])
                self.assertIn(words, result['failed'])
                self.assertEqual(log, [])

    def test_missing_hub_credentials_name_the_running_ci(self):
        for owner_ in owner.KNOWN_OWNERS:
            with self.subTest(owner_):
                rc, result, _ = self.replay(owner_, [], skip='Clone the image repos')
                self.assertEqual(rc, 1)
                self.assertIn(
                    f'DOCKERHUB_USERNAME and DOCKERHUB_TOKEN must be set on {owner_}/ci',
                    result['failed'],
                )


if __name__ == '__main__':
    unittest.main()
