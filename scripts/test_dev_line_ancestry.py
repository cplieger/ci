"""`release-state.sh dev-line`, the gate every stable-tag-creation path reaches.

A stable tag must be cut from a commit containing every dev tag of its own base. Semver ranks
v2.0.0 above every v2.0.0-dev.N, so a tag that is not a descendant publishes older behaviour under
a higher version, which Renovate and `go get` both read as an upgrade. The cases are the tags this
shipped on in cplieger/go, the near misses in plexapi, arrapi and langtag that must pass, the two
mis-cuts measured outside cplieger/go in seadex-scout and docker-renovate-scheduler, and the
orphaned dev lines in subflux and seadex-scout that a history rewrite left off every branch and
that must pass with a notice."""

from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import tempfile
import unittest

import yaml

SCRIPTS = pathlib.Path(__file__).resolve().parent
SCRIPT = SCRIPTS / 'release-state.sh'
WORKFLOWS = SCRIPTS.parent / '.github/workflows'
# A line that calls the funnel, or self-release.yaml's direct gate call. Anchored, so a comment
# naming one of them is not a call.
FUNNEL_CALL = re.compile(
    r'^\s*(claim_version|tag_ref_or_handoff|tag_ref)\s'
    r'|^\s*bash\s+\S*release-state\.sh"?\s+(renumber|dev-line)\b',
    re.MULTILINE,
)
GIT_ENV = {
    'GIT_CONFIG_GLOBAL': '/dev/null',
    'GIT_CONFIG_SYSTEM': '/dev/null',
    'GIT_AUTHOR_NAME': 't',
    'GIT_AUTHOR_EMAIL': 't@example.invalid',
    'GIT_COMMITTER_NAME': 't',
    'GIT_COMMITTER_EMAIL': 't@example.invalid',
}

# tag_ref's create, so the funnel's dev-tag case reaches its own answer rather than a retry loop.
# Every call is logged, so a case can assert the create was sent, or that none was.
GH_STUB = r"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >>"${GH_LOG:?}"
case "$*" in
  *"git/ref/tags/"*) printf 'gh: Not Found (HTTP 404)\n' >&2; exit 1 ;;
  *"git/refs "*) printf '{}\n' ;;
  *) printf 'gh stub: unexpected %s\n' "$*" >&2; exit 64 ;;
esac
"""


class DevLineAncestry(unittest.TestCase):
    def setUp(self):
        self.temp = pathlib.Path(tempfile.mkdtemp(prefix='dev-line-'))
        self.addCleanup(shutil.rmtree, self.temp, ignore_errors=True)
        self.repo = self.temp / 'repo'
        self.repo.mkdir()
        (self.temp / 'gh').write_text(GH_STUB)
        (self.temp / 'gh').chmod(0o755)
        self.git('init', '-q', '-b', 'main')

    def env(self) -> dict[str, str]:
        return {
            **os.environ,
            'PATH': f'{self.temp}:{os.environ["PATH"]}',
            'GITHUB_OUTPUT': str(self.temp / 'outputs'),
            'GITHUB_STEP_SUMMARY': str(self.temp / 'summary'),
            'GH_LOG': str(self.temp / 'gh-calls'),
            'READBACK_SLEEP': '0',
        }

    def gh_calls(self) -> str:
        log = self.temp / 'gh-calls'
        return log.read_text() if log.exists() else ''

    def git(self, *args: str) -> str:
        return self.git_in(self.repo, *args)

    def git_in(self, cwd: pathlib.Path, *args: str) -> str:
        run = subprocess.run(
            ['git', *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            env={**os.environ, **GIT_ENV},
            check=True,
        )
        return run.stdout.strip()

    def commit(self, subject: str) -> str:
        (self.repo / 'f').write_text(subject)
        self.git('add', 'f')
        self.git('commit', '-qm', subject)
        return self.git('rev-parse', 'HEAD')

    def dev_line(
        self, lane: str, tag: str, sha: str, cwd: pathlib.Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ['bash', str(SCRIPT), 'dev-line', lane, tag, sha],
            capture_output=True,
            text=True,
            cwd=cwd or self.repo,
            env=self.env(),
        )

    def test_a_stable_tag_containing_its_whole_dev_line_passes(self):
        first = self.commit('feat: one')
        self.git('tag', 'v1.0.0-dev.1', first)
        head = self.commit('fix: two')
        self.git('tag', 'v1.0.0-dev.2', head)
        run = self.dev_line('.', 'v1.0.0', head)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_a_stable_tag_cut_behind_its_dev_line_is_refused_naming_what_it_drops(self):
        """envx/v2.0.0 and httpserver/v2.0.0: cut from a commit that does not contain the dev tags
        carrying a security fix, so the fix is dropped under a higher version."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        dropped = self.commit('sec: refuse a blank KEY_FILE')
        self.git('tag', 'v2.0.0-dev.2', dropped)
        self.git('checkout', '-q', 'main')
        run = self.dev_line('.', 'v2.0.0', base)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('does not contain every dev tag of v2.0.0', run.stderr)
        self.assertIn('sec: refuse a blank KEY_FILE', run.stderr)

    def test_the_whole_dev_line_is_tested_and_not_only_its_highest_tag(self):
        """sealed/v1.0.0, the case sampling misses: the top dev tag IS contained, and an earlier
        one, whose work a revert took off the line, is not."""
        self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        dropped = self.commit('fix: prove key-file writes durable')
        self.git('tag', 'v1.0.0-dev.5', dropped)
        self.git('checkout', '-q', 'main')
        head = self.commit('chore: carry on without it')
        self.git('tag', 'v1.0.0-dev.6', head)
        run = self.dev_line('.', 'v1.0.0', head)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('v1.0.0-dev.5', run.stderr)
        self.assertIn('fix: prove key-file writes durable', run.stderr)

    def test_a_dependency_only_commit_is_dropped_work_like_any_other(self):
        """chartdata/v1.0.0 and ownersock/v1.0.0 dropped dependency-only commits. The gate holds no
        opinion about which commits matter, so they refuse exactly as the three that dropped
        security fixes do."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        dropped = self.commit('chore(deps): update module example.org/dep to v1.3.2')
        self.git('tag', 'v1.0.0-dev.13', dropped)
        self.git('checkout', '-q', 'main')
        run = self.dev_line('.', 'v1.0.0', base)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('chore(deps): update module example.org/dep', run.stderr)

    def test_a_lanes_own_dev_line_is_the_one_tested(self):
        """A lane's tags carry its prefix, and a sibling's dev tag of the same base is not its own
        line, so it neither holds the lane back nor hides a tag that does."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        dropped = self.commit('feat(httpserver): export the matchers')
        self.git('tag', 'httpserver/v2.0.0-dev.14', dropped)
        self.git('tag', 'other/v2.0.0-dev.1', dropped)
        self.git('tag', 'v2.0.0-dev.1', dropped)
        self.git('checkout', '-q', 'main')
        run = self.dev_line('httpserver', 'httpserver/v2.0.0', base)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('httpserver/v2.0.0-dev.14', run.stderr)
        self.assertNotIn('other/v2.0.0-dev.1', run.stderr)
        # The other side of the same rule: with only the siblings off the line, the cut passes.
        self.git('tag', '-d', 'httpserver/v2.0.0-dev.14')
        passes = self.dev_line('httpserver', 'httpserver/v2.0.0', base)
        self.assertEqual(passes.returncode, 0, passes.stdout + passes.stderr)

    def test_a_lane_that_does_not_own_the_tag_is_refused(self):
        """The lane and the tag are two inputs that must agree. A lane that does not own the tag
        filters the tag's whole dev line out of the comparison, so every dropped commit would pass
        unseen; the gate refuses the pair instead of answering about a line it did not read."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        self.git('tag', 'envx/v2.0.0-dev.2', self.commit('sec: refuse a blank KEY_FILE'))
        self.git('checkout', '-q', 'main')
        for lane in ('.', 'other', 'envx/v2.0.0'):
            run = self.dev_line(lane, 'envx/v2.0.0', base)
            self.assertNotEqual(run.returncode, 0, f'lane {lane}: {run.stdout + run.stderr}')
            self.assertIn('belongs to lane envx', run.stderr)
        # The pair the funnel and self-release.yaml both pass does answer, and refuses.
        own = self.dev_line('envx', 'envx/v2.0.0', base)
        self.assertNotEqual(own.returncode, 0, own.stdout + own.stderr)
        self.assertIn('sec: refuse a blank KEY_FILE', own.stderr)

    def test_a_shallow_checkout_is_refused_rather_than_read_as_no_prereleases(self):
        """The dev line is read from the checkout's own tags, so a checkout that cannot be known to
        hold them is refused: absent dev tags answer exactly as a base with no prereleases does,
        and that answer passes. The precondition is a fetch-depth 0 checkout, and the message says
        so. Without this the fixture below passes while dropping a security fix."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        self.git('tag', 'v2.0.0-dev.2', self.commit('sec: refuse a blank KEY_FILE'))
        self.git('checkout', '-q', 'main')
        shallow = self.temp / 'shallow'
        self.git_in(
            self.temp,
            'clone',
            '-q',
            '--depth',
            '1',
            '-b',
            'main',
            f'file://{self.repo}',
            str(shallow),
        )
        self.assertEqual(self.git_in(shallow, 'tag', '--list', 'v2.0.0-dev.*'), '')
        run = self.dev_line('.', 'v2.0.0', base, cwd=shallow)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('shallow', run.stderr)
        self.assertIn('fetch-depth 0', run.stderr)

    def test_a_dev_tag_a_rewrite_left_off_every_branch_is_excluded_and_noticed(self):
        """subflux/v0.9.0, whose base carries 56 orphaned dev tags (measured live-and-dropped 0),
        and seadex-scout/v2.21.0, which carries 5 of the same kind. A rebuild rewrote the dev
        branch, so those prereleases sit on commits the rewritten branch no longer reaches and no
        other branch reaches either. No stable tag can contain a commit that no line of development
        has, so "the stable does not contain it" is expected there and is not dropped work: the tag
        is excluded from the comparison and named in a notice, because nobody may silently rely on
        an orphaned prerelease. The first half is the same fixture before the rewrite, where dev
        still carries the prereleases and the comparison refuses, so the pass is an answer about
        reachability rather than a vacuous one; the last half deletes the dev branch, where the same
        fixture refuses, because a checkout that cannot see the dev line may not call it orphaned."""
        self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'dev')
        pre = self.commit('feat: the pre-rewrite dev line')
        self.git('tag', 'v0.9.0-dev.1', pre)
        self.git('tag', 'v0.9.0-dev.56', pre)
        self.git('checkout', '-q', 'main')
        head = self.commit('refactor: rebuild the line')
        refused = self.dev_line('.', 'v0.9.0', head)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn('v0.9.0-dev.1', refused.stderr)
        self.assertIn('feat: the pre-rewrite dev line', refused.stderr)
        # The rewrite: dev is rebuilt onto the new line and nothing reaches the old commits.
        self.git('branch', '-f', 'dev', head)
        self.assertEqual(
            self.git(
                'for-each-ref',
                '--contains',
                'v0.9.0-dev.1',
                '--format=%(refname)',
                'refs/heads',
                'refs/remotes',
            ),
            '',
        )
        run = self.dev_line('.', 'v0.9.0', head)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('::notice::', run.stderr)
        self.assertIn('no branch ref of this checkout reaches', run.stderr)
        # Named one by one, since a base like subflux's excludes 56 of them in the one notice.
        self.assertIn('v0.9.0-dev.1, v0.9.0-dev.56', run.stderr)
        self.assertIn('(compared: 0)', run.stderr)
        # The reference the exclusion rests on, and the whole of it: the checkout has branch refs
        # either way, so an emptiness test would read this half as the orphan case above.
        self.git('branch', '-D', 'dev')
        self.assertNotEqual(self.git('for-each-ref', '--format=x', 'refs/heads'), '')
        gone = self.dev_line('.', 'v0.9.0', head)
        self.assertNotEqual(gone.returncode, 0, gone.stdout + gone.stderr)
        self.assertIn('holds no refs/heads/dev', gone.stderr)
        self.assertNotIn('::notice::', gone.stderr)

    def test_a_checkout_with_no_branch_ref_is_refused_rather_than_read_as_an_orphaned_line(self):
        """The exclusion above asks whether any branch ref reaches the dev tag's commit, so a
        checkout holding none answers "nothing does" for every dev tag alike: the whole dev line
        would be excluded and every dropped commit would pass unseen. That is the fail-open this
        gate exists to prevent, so the reference being absent is refused exactly as a shallow
        checkout is, naming the ref it needed. A tag-only fetch is not shallow, so the shallow
        guard does not already cover this."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        self.git('tag', 'v2.0.0-dev.2', self.commit('sec: refuse a blank KEY_FILE'))
        self.git('checkout', '-q', 'main')
        self.git('tag', 'v2.0.0', base)
        norefs = self.temp / 'norefs'
        norefs.mkdir()
        self.git_in(norefs, 'init', '-q', '-b', 'main')
        self.git_in(
            norefs, 'fetch', '-q', '--no-tags', f'file://{self.repo}', 'refs/tags/*:refs/tags/*'
        )
        # The premise the case rests on, asserted so a fetch that changed shape cannot pass it.
        self.assertEqual(self.git_in(norefs, 'rev-parse', '--is-shallow-repository'), 'false')
        self.assertEqual(
            self.git_in(
                norefs, 'for-each-ref', '--format=%(refname)', 'refs/heads', 'refs/remotes'
            ),
            '',
        )
        self.assertIn('v2.0.0-dev.2', self.git_in(norefs, 'tag', '--list'))
        run = self.dev_line('.', 'v2.0.0', base, cwd=norefs)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('holds no refs/heads/dev', run.stderr)
        self.assertNotIn('::notice::', run.stderr)

    def test_a_single_branch_clone_is_refused_rather_than_reading_the_dev_line_as_orphaned(self):
        """A clone given one branch: not shallow, every tag fetched, the dropped commit's object
        present, and no ref for the dev line. Every commit the stable tag drops is then reachable
        from no held ref and reads exactly like an artefact, so a guard that only tested the ref
        list for emptiness would exclude a genuinely mis-cut tag's whole dev line and pass it. What
        the guard requires instead is the dev branch's own ref, refs/remotes/origin/dev where the
        checkout has an origin, which this clone never fetched. The full clone of the same fixture
        is the other half, so the refusal is about the clone's shape and not about a fixture that
        cannot answer at all."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'dev')
        dropped = self.commit('sec: refuse a blank KEY_FILE')
        self.git('tag', 'v2.0.0-dev.2', dropped)
        self.git('checkout', '-q', 'main')
        self.git('tag', 'v2.0.0', base)
        full = self.temp / 'full'
        self.git_in(self.temp, 'clone', '-q', str(self.repo), str(full))
        self.assertEqual(
            self.git_in(full, 'rev-parse', 'refs/remotes/origin/dev'),
            dropped,
        )
        refused = self.dev_line('.', 'v2.0.0', base, cwd=full)
        self.assertNotEqual(refused.returncode, 0, refused.stdout + refused.stderr)
        self.assertIn('sec: refuse a blank KEY_FILE', refused.stderr)
        single = self.temp / 'single'
        self.git_in(
            self.temp,
            'clone',
            '-q',
            '--single-branch',
            '--branch',
            'main',
            '--no-tags',
            str(self.repo),
            str(single),
        )
        self.git_in(single, 'fetch', '-q', 'origin', 'refs/tags/*:refs/tags/*')
        # The premises: not shallow, the dropped commit present, the tag present and no ref
        # reaching it, so the exclusion is exactly what would fire here.
        self.assertEqual(self.git_in(single, 'rev-parse', '--is-shallow-repository'), 'false')
        self.git_in(single, 'cat-file', '-e', f'{dropped}^{{commit}}')
        self.assertIn('v2.0.0-dev.2', self.git_in(single, 'tag', '--list'))
        self.assertEqual(
            self.git_in(
                single,
                'for-each-ref',
                '--contains',
                'v2.0.0-dev.2',
                '--format=%(refname)',
                'refs/heads',
                'refs/remotes',
            ),
            '',
        )
        run = self.dev_line('.', 'v2.0.0', base, cwd=single)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn('holds no refs/remotes/origin/dev', run.stderr)
        self.assertNotIn('::notice::', run.stderr)

    def test_a_partial_fetch_that_leaves_the_wide_refspec_is_refused(self):
        """The shape no declared refspec can catch, and the one both call sites' own mechanism
        produces: git init, git remote add, then a fetch of one head, which is the sequence
        actions/checkout performs. git remote add writes
        +refs/heads/*:refs/remotes/<name>/* whatever is fetched afterwards, so a remote's refspec
        records what a later fetch would bring and says nothing about what this checkout holds.
        Here it holds every tag, the dropped commit and one head, is not shallow, and has no ref for
        the dev branch, so every commit the stable tag drops reads as an artefact. The gate requires
        the dev branch's ref, which is absent however wide the refspec, so the mis-cut tag refuses.
        The second shape is the same fetch through a remote that is not origin, where the reference
        is refs/heads/dev and another remote's heads are not a substitute for it."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'dev')
        dropped = self.commit('sec: refuse a blank KEY_FILE')
        self.git('tag', 'v2.0.0-dev.2', dropped)
        self.git('checkout', '-q', 'main')
        self.git('tag', 'v2.0.0', base)
        for remote, needed in (
            ('origin', 'refs/remotes/origin/dev'),
            ('upstream', 'refs/heads/dev'),
        ):
            part = self.temp / f'partial-{remote}'
            part.mkdir()
            self.git_in(part, 'init', '-q', '-b', 'main')
            self.git_in(part, 'remote', 'add', remote, f'file://{self.repo}')
            self.git_in(
                part,
                'fetch',
                '-q',
                '--no-tags',
                remote,
                f'+refs/heads/main:refs/remotes/{remote}/main',
            )
            self.git_in(part, 'fetch', '-q', '--no-tags', remote, 'refs/tags/*:refs/tags/*')
            # The premises, the last of which is what defeats a guard reading the refspec.
            self.assertEqual(self.git_in(part, 'rev-parse', '--is-shallow-repository'), 'false')
            self.git_in(part, 'cat-file', '-e', f'{dropped}^{{commit}}')
            self.assertIn('v2.0.0-dev.2', self.git_in(part, 'tag', '--list'))
            self.assertEqual(
                self.git_in(
                    part,
                    'for-each-ref',
                    '--contains',
                    'v2.0.0-dev.2',
                    '--format=%(refname)',
                    'refs/heads',
                    'refs/remotes',
                ),
                '',
            )
            self.assertEqual(
                self.git_in(part, 'config', '--get-all', f'remote.{remote}.fetch'),
                f'+refs/heads/*:refs/remotes/{remote}/*',
            )
            run = self.dev_line('.', 'v2.0.0', base, cwd=part)
            self.assertNotEqual(run.returncode, 0, f'{remote}: {run.stdout + run.stderr}')
            self.assertIn(f'holds no {needed}', run.stderr)
            self.assertNotIn('::notice::', run.stderr)

    def test_a_reachability_walk_git_cannot_answer_is_refused_rather_than_read_as_an_orphan(self):
        """The exclusion reads "no branch reaches this commit" off git's own answer, so a walk git
        cannot perform must not produce it: for-each-ref --contains exits 129 on a commit-ish it
        cannot resolve, and an error read as a verdict would exclude the tag and publish. The git
        log arm beside it refuses the same class of failure the same way. A ref written by hand is
        how the fixture reaches that state, but a dev tag whose commit object is absent reaches it
        in a repository too."""
        base = self.commit('feat: base')
        self.git('tag', 'v2.0.0', base)
        (self.repo / '.git/refs/tags/v2.0.0-dev.4').write_text('f' * 40 + '\n')
        self.assertIn('v2.0.0-dev.4', self.git('tag', '--list'))
        run = self.dev_line('.', 'v2.0.0', base)
        self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn("cannot walk this checkout's branch refs", run.stderr)
        self.assertNotIn('::notice::', run.stderr)

    def test_the_genuine_mis_cuts_outside_the_go_module_repository_still_refuse(self):
        """seadex-scout/v2.17.0 and docker-renovate-scheduler/v4.1.0, the two mis-cut stable tags
        measured outside cplieger/go: the dev tags they drop are on origin/dev, so they are live
        work and refuse. Every other fixture here came from one repository, which is how the orphan
        false positive reached a release, so both of these lanes carry their own case."""
        base = self.commit('feat: base')
        for branch, stable, devs, subjects in (
            (
                'seadex-dev',
                'v2.17.0',
                ('v2.17.0-dev.13', 'v2.17.0-dev.14'),
                (
                    "refactor: remove the dashboard's Upgrades tab and the feed-poll alert",
                    'fix(deps): update module github.com/cplieger/keyenc to v1.1.0-dev.1',
                ),
            ),
            (
                'drs-dev',
                'v4.1.0',
                ('v4.1.0-dev.20', 'v4.1.0-dev.21'),
                (
                    'chore(deps): update renovate/renovate docker tag to v44.243.1',
                    'chore(deps): update renovate/renovate docker tag to v44.244.2',
                ),
            ),
        ):
            self.git('checkout', '-q', '-b', branch, base)
            for dev, subject in zip(devs, subjects, strict=True):
                self.git('tag', dev, self.commit(subject))
            self.git('checkout', '-q', 'main')
            run = self.dev_line('.', stable, base)
            self.assertNotEqual(run.returncode, 0, f'{stable}: {run.stdout + run.stderr}')
            for dev in devs:
                self.assertIn(dev, run.stderr)
            for subject in subjects:
                self.assertIn(subject, run.stderr)
            # The branch still carries them, so they are read as live work and not as orphans.
            self.assertNotIn('no branch ref of this checkout reaches', run.stderr)
            self.assertIn('(compared: 2)', run.stderr)

    def test_a_base_with_no_prereleases_of_its_own_passes_though_dev_is_ahead(self):
        """plexapi/v3.0.0, arrapi/v3.1.2 and langtag/v3.2.0: two-branch libraries whose module
        major matches their newest stable tag, so every major-raising commit is already inside a
        released version and a deps release computes a patch. main is behind dev, which is the
        normal state of a two-branch repository and not the defect, and the base being cut has no
        prereleases, so there is nothing for this gate to compare."""
        base = self.commit('feat: released at v3.1.2')
        self.git('tag', 'arrapi/v3.1.2', base)
        self.git('tag', 'arrapi/v3.2.0-dev.1', self.commit('feat!: the next major line, on dev'))
        self.git('checkout', '-q', base)
        patch = self.commit('chore(deps): update module example.org/dep')
        run = self.dev_line('arrapi', 'arrapi/v3.1.3', patch)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def test_a_dev_tag_of_another_base_is_no_part_of_this_line(self):
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        self.git('tag', 'v1.1.0-dev.1', self.commit('feat: the next minor'))
        self.git('checkout', '-q', 'main')
        run = self.dev_line('.', 'v1.0.0', base)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)

    def tag_ref(self, tag: str, sha: str) -> subprocess.CompletedProcess[str]:
        """tag-ref.sh's funnel, which eleven of the twelve stable-tag-creation paths reach."""
        script = (
            'set -euo pipefail\n'
            f'. "{SCRIPTS}/retry.sh"\n'
            f'. "{SCRIPTS}/tag-ref.sh"\n'
            f'tag_ref o/app {tag} {sha}\n'
            'printf "TAG_CREATED=%s\\n" "$TAG_CREATED"\n'
        )
        return subprocess.run(
            ['bash', '-c', script],
            capture_output=True,
            text=True,
            cwd=self.repo,
            env=self.env(),
        )

    def test_the_funnel_every_stable_tag_creation_path_reaches_refuses_too(self):
        """The gate is on tag-ref.sh's funnel rather than at any one decision, because none of the
        tags it exists to stop came from a promotion anyone chose."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        self.git('tag', 'v2.0.0-dev.2', self.commit('sec: refuse a blank KEY_FILE'))
        self.git('checkout', '-q', 'main')
        run = self.tag_ref('v2.0.0', base)
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertIn('sec: refuse a blank KEY_FILE', run.stderr)
        # The refusal is before the write, not after it: no ref create was sent.
        self.assertNotIn('git/refs ', self.gh_calls())

    def test_the_funnel_leaves_a_dev_tag_alone(self):
        head = self.commit('feat: base')
        run = self.tag_ref('v1.0.0-dev.1', head)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertNotIn('dev tag', run.stderr)
        self.assertIn('TAG_CREATED=true', run.stdout)
        self.assertIn(
            f'api repos/o/app/git/refs -f ref=refs/tags/v1.0.0-dev.1 -f sha={head}', self.gh_calls()
        )

    def test_a_checkout_of_another_repository_is_refused(self):
        """tag_ref names the repository the create is sent to and reads the dev line from the cwd:
        two names for one repository, agreeing today only because of how the callers are arranged.
        Where origin says they differ, the gate would answer from the wrong repository's tags, so
        the funnel refuses and names both. An origin naming no GitHub repository proceeds, as a
        cwd with no origin does, and that is the one mismatch the guard cannot see."""
        head = self.commit('feat: base')
        self.git('remote', 'add', 'origin', 'https://github.com/o/other.git')
        run = self.tag_ref('v1.0.0', head)
        self.assertEqual(run.returncode, 3, run.stdout + run.stderr)
        self.assertIn('A tag of o/app is being created from a checkout of o/other', run.stdout)
        self.assertNotIn('git/refs ', self.gh_calls())
        # The same fixture with origin naming the repository the tag belongs to: the create is sent.
        self.git('remote', 'set-url', 'origin', 'git@github.com:o/app.git')
        passes = self.tag_ref('v1.0.0', head)
        self.assertEqual(passes.returncode, 0, passes.stdout + passes.stderr)
        self.assertIn('TAG_CREATED=true', passes.stdout)
        # A local-path origin names no repository to disagree with, and a URL ending .git/ names
        # this one: a reader that takes the last two components of anything refuses both.
        for url in (str(self.temp / 'elsewhere'), 'https://github.com/o/app.git/'):
            self.git('remote', 'set-url', 'origin', url)
            unread = self.tag_ref('v1.0.0', head)
            self.assertEqual(unread.returncode, 0, f'{url}: {unread.stdout + unread.stderr}')

    def claim_version(self, tag: str, sha: str) -> subprocess.CompletedProcess[str]:
        """A stable release job's step body: claim_version to tag_ref_or_handoff to tag_ref, the
        chain all eleven funnel paths take. Nothing between them swallows the refusal."""
        script = (
            'set -euo pipefail\n'
            f'. "{SCRIPTS}/retry.sh"\n'
            f'. "{SCRIPTS}/tag-ref.sh"\n'
            f'claim_version o/app main {tag} {sha} stable\n'
            'printf "claimed=%s\\n" "$CLAIMED"\n'
        )
        return subprocess.run(
            ['bash', '-c', script],
            capture_output=True,
            text=True,
            cwd=self.repo,
            env=self.env(),
        )

    def test_the_refusal_fails_the_step_through_claim_version(self):
        """The production paths reach the gate as claim_version, which maps every code but 0 and a
        handoff's 2 to 1, so the refusal ends the step before the version's first write. Were it
        read as a handoff instead, the step would pass with claimed=false and publish nothing under
        a tag nobody refused."""
        base = self.commit('feat: base')
        self.git('checkout', '-q', '-b', 'side')
        contains = self.commit('sec: refuse a blank KEY_FILE')
        self.git('tag', 'v2.0.0-dev.2', contains)
        self.git('checkout', '-q', 'main')
        run = self.claim_version('v2.0.0', base)
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertIn('sec: refuse a blank KEY_FILE', run.stderr)
        self.assertNotIn('claimed=', run.stdout)
        self.assertNotIn('git/refs ', self.gh_calls())
        # The same claim from the commit that holds the dev tag claims the version and creates it.
        passes = self.claim_version('v2.0.0', contains)
        self.assertEqual(passes.returncode, 0, passes.stdout + passes.stderr)
        self.assertIn('claimed=true', passes.stdout)
        self.assertIn('git/refs ', self.gh_calls())

    def test_every_stable_tag_creation_path_checks_out_the_whole_dev_line(self):
        """The gate reads the job's own checkout, so every job that reaches it takes the repository
        at fetch-depth 0, which fetches all of refs/tags. A job on the default depth of 1 holds no
        dev tags, and before the shallow refusal above that read as a clean dev line."""
        reached = []
        for wf in sorted(WORKFLOWS.glob('*.y*ml')):
            doc = yaml.safe_load(wf.read_text())
            if not isinstance(doc, dict):
                continue
            for job, body in (doc.get('jobs') or {}).items():
                steps = body.get('steps') or []
                if not any(FUNNEL_CALL.search(s.get('run') or '') for s in steps):
                    continue
                # The repository's own checkout, not the pinned ci source beside it.
                own = [
                    s.get('with') or {}
                    for s in steps
                    if str(s.get('uses', '')).startswith('actions/checkout@')
                    and not (s.get('with') or {}).get('path')
                ]
                self.assertEqual(
                    len(own), 1, f'{wf.name} {job}: {len(own)} checkouts of the repository'
                )
                self.assertEqual(own[0].get('fetch-depth'), 0, f'{wf.name} {job} fetch-depth')
                reached.append(f'{wf.name}:{job}')
        self.assertLessEqual(
            {
                'release.yaml:claim',
                'release.yaml:go',
                'release.yaml:go-nested',
                'release.yaml:renumber-tag',
                'self-release.yaml:release',
            },
            set(reached),
            reached,
        )


if __name__ == '__main__':
    unittest.main()
