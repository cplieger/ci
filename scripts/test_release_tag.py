"""The release tag grammar has one home per language, and the two agree.

scripts/release-tag.sh owns it for shell, release_channels.py for Python. The copies that cannot
read either (move-major-tag.yaml's trigger filter, the cliff configs' tag_pattern) are pinned to
it here, and any other spelling of it in ci's code fails.
"""

from __future__ import annotations

import os
import pathlib
import re
import subprocess
import sys
import tempfile
import tomllib
import unittest

import yaml

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import release_channels as rc

SCRIPTS = pathlib.Path(__file__).resolve().parent
ROOT = SCRIPTS.parent
HOME = SCRIPTS / 'release-tag.sh'
CLIFF_CONFIGS = ('.github/cliff-ci.toml', 'configs/cliff-stable.toml', 'configs/cliff-alpha.toml')
CONSTANTS = ('RELEASE_VERSION', 'RELEASE_DEV_MARK', 'RELEASE_DEV', 'RELEASE_LANE')
# What a copy of the grammar looks like in an ERE, a Python regex or a git tag glob: a dev
# suffix, a tag anchored at its `v`, a whole anchored X.Y.Z, a lane-prefixed tag, a tag listing
# glob. An unanchored X.Y.Z is any semver (a Go module's, a third-party pin's), not this grammar.
_N = r'\(?(?:\[0-9\]\+|\\d\+)\)?'
_DOT = r'\\{1,2}\.'
SPELLINGS = re.compile(
    r'-dev\\{1,2}\.(?:\[0-9\]|\\d)'
    rf'|\^v?{_N}{_DOT}{_N}{_DOT}{_N}\$'
    r'|\^v(?:\[0-9\]\+|\\d\+|\(\\d\+\))'
    r'|/v(?:\[0-9\]\+|\\d\+)\\{1,2}\.'
    r"""|(?:--list|--match)\s+\S*v\[0-9\]"""
)
# The dev suffix as a literal (a glob, an expansion, a split, a minted tag). A digit after it is
# a version value, N or <N> a prose placeholder and a backtick prose quoting it.
DEV_LITERAL = re.compile(r'-dev\.(?![0-9N<`])')


def is_copy(line: str) -> bool:
    """Whether a line spells the grammar; comment and description lines are prose."""
    if SPELLINGS.search(line):
        return True
    return not line.lstrip().startswith(('#', 'description:')) and bool(DEV_LITERAL.search(line))


CORPUS = (
    'v1.2.3',
    'v10.0.25',
    'v1.2.3-dev.4',
    'v1.2.3-dev.14',
    'v1.2',
    'v1.2.3.4',
    'v1.2.3-rc.1',
    'v1.2.3-dev.x',
    'v1.2.3-dev.1-dev.2',
    '1.2.3',
    'vv1.2.3',
    'v1.2.3 ',
    'yamlenv/v1.0.0',
    'yamlenv/v1.0.0-dev.2',
    'a.b/v2.0.0',
    'aXb/v2.0.0',
    'a.b/v2.0.0-dev.3',
    'nested/dir/v3.1.4',
    'nested/dir/v3.1.4-dev.1',
    'yamlenv/1.0.0',
    'bad lane/v1.0.0',
)


def bash(script: str, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, 'GIT_CONFIG_GLOBAL': '/dev/null', 'GIT_CONFIG_NOSYSTEM': '1'}
    return subprocess.run(
        ['bash', '-c', f'. "$0"; {script}', str(HOME), *args],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        check=False,
    )


def python_matches(channel: str, lane: str, name: str) -> bool:
    """The Python home's answer to release_tag_re <channel> <lane>."""
    regexes = {
        'stable': [rc.LANE_STABLE_TAG_RE],
        'dev': [rc.LANE_DEV_TAG_RE],
        'any': [rc.LANE_STABLE_TAG_RE, rc.LANE_DEV_TAG_RE],
    }[channel]
    for regex in regexes:
        m = regex.fullmatch(name)
        if m and (lane == '*' or (m.group('lane') or '.') == lane):
            return True
    return False


class OneHome(unittest.TestCase):
    def test_the_shell_and_python_constants_are_equal(self):
        run = bash('printf "%s\\n" ' + ' '.join(f'"${k}"' for k in CONSTANTS))
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertEqual(run.stdout.splitlines(), [getattr(rc, k) for k in CONSTANTS])

    def test_release_tag_re_answers_as_release_channels_does(self):
        for channel in ('stable', 'dev', 'any'):
            for lane in ('.', 'yamlenv', 'a.b', 'nested/dir', '*'):
                with self.subTest(channel=channel, lane=lane):
                    run = bash(
                        're=$(release_tag_re "$1" "$2") || exit 9; '
                        'for n in "${@:3}"; do [[ $n =~ $re ]] && printf "%s\\n" "$n"; done; true',
                        channel,
                        lane,
                        *CORPUS,
                    )
                    self.assertEqual(run.returncode, 0, run.stderr)
                    want = [n for n in CORPUS if python_matches(channel, lane, n)]
                    self.assertEqual(run.stdout.splitlines(), want)
                    self.assertTrue(want, 'the corpus holds no tag of this channel and lane')

    def test_an_empty_lane_is_the_root(self):
        run = bash('[ "$(release_tag_re dev)" = "$(release_tag_re dev .)" ]')
        self.assertEqual(run.returncode, 0, run.stderr)

    def test_an_unknown_channel_is_refused(self):
        run = bash('release_tag_re beta')
        self.assertEqual(run.returncode, 2)
        self.assertIn('channel must be stable, dev or any, not beta', run.stderr)
        self.assertEqual(run.stdout, '')


class GitReads(unittest.TestCase):
    TAGS = (
        'v1.0.0',
        'v1.0.0-dev.1',
        'v1.0.0-dev.2',
        'v1.0.0-rc.1',
        'v1.0.0-dev.x',
        'v1.0.0x',
        'v1.0.0-dev.10',
        'v1.0.0-devX1',
        'yamlenv/v1.0.0',
        'yamlenv/v1.0.0-dev.1',
        'v1.0',
    )

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tags = ' '.join(f'"{t}"' for t in self.TAGS)
        made = bash(
            'git init -q . && git -c user.name=t -c user.email=t@t commit -q --allow-empty -m a '
            f'&& for t in {tags}; do git tag "$t"; done '
            '&& git -c user.name=t -c user.email=t@t commit -q --allow-empty -m b && git tag v2.0.0-dev.1',
            cwd=self.tmp.name,
        )
        self.assertEqual(made.returncode, 0, made.stderr)

    def test_release_tags_at_lists_one_channel_of_one_lane(self):
        cases = {
            ('stable', '.'): ['v1.0.0'],
            ('dev', '.'): ['v1.0.0-dev.1', 'v1.0.0-dev.10', 'v1.0.0-dev.2'],
            ('stable', 'yamlenv'): ['yamlenv/v1.0.0'],
            ('dev', 'yamlenv'): ['yamlenv/v1.0.0-dev.1'],
            ('stable', 'other'): [],
        }
        for (channel, lane), want in cases.items():
            with self.subTest(channel=channel, lane=lane):
                run = bash('release_tags_at "$1" "$2" HEAD~1', channel, lane, cwd=self.tmp.name)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.splitlines(), want)

    def test_release_dev_tags_of_lists_a_stable_tags_dev_tags(self):
        cases = {
            'v1.0.0': ['v1.0.0-dev.1', 'v1.0.0-dev.10', 'v1.0.0-dev.2'],
            'yamlenv/v1.0.0': ['yamlenv/v1.0.0-dev.1'],
            'v2.0.0': ['v2.0.0-dev.1'],
            'v3.0.0': [],
        }
        for tag, want in cases.items():
            with self.subTest(tag=tag):
                run = bash('release_dev_tags_of "$1"', tag, cwd=self.tmp.name)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.splitlines(), want)

    def test_a_git_failure_is_a_failure_not_no_tags(self):
        with tempfile.TemporaryDirectory() as bare:
            for call in ('release_tags_at stable . HEAD', 'release_dev_tags_of v1.0.0'):
                with self.subTest(call=call):
                    run = bash(f'GIT_DIR="$PWD/none" {call}', cwd=bare)
                    self.assertNotEqual(run.returncode, 0, run.stdout)
                    self.assertEqual(run.stdout, '')


class Pinned(unittest.TestCase):
    def test_move_major_tag_triggers_on_a_root_stable_tag(self):
        doc = yaml.safe_load((ROOT / '.github/workflows/move-major-tag.yaml').read_text())
        # A filter pattern: `+` repeats the character before it, and `.` is literal.
        want = 'v' + rc.RELEASE_VERSION.replace('\\.', '.')
        self.assertEqual(doc[True]['push']['tags'], [want])

    def test_every_cliff_config_reads_root_stable_tags(self):
        for path in CLIFF_CONFIGS:
            with self.subTest(config=path):
                config = tomllib.loads((ROOT / path).read_text())
                self.assertEqual(config['git']['tag_pattern'], f'^v{rc.RELEASE_VERSION}$')


class NoCopy(unittest.TestCase):
    def test_no_code_spells_the_grammar_outside_its_homes(self):
        out = subprocess.run(
            ['git', 'ls-files', '-z', '--', '*.sh', '*.py', '*.yaml', '*.yml', '*.toml'],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        homes = {HOME, SCRIPTS / 'release_channels.py'}
        hits = []
        for rel in filter(None, out.split('\0')):
            path = ROOT / rel
            if (
                path in homes
                or path.name.startswith(('test_', 'test-'))
                or 'testdata' in path.parts
            ):
                continue
            for n, line in enumerate(path.read_text().splitlines(), 1):
                pinned = rel in CLIFF_CONFIGS and line.startswith('tag_pattern = ')
                if is_copy(line) and not pinned:
                    hits.append(f'{rel}:{n}: {line.strip()}')
        self.assertEqual(hits, [], 'build it from scripts/release-tag.sh or release_channels.py')

    def test_the_scan_sees_each_spelling(self):
        for line in (
            "grep -E '^v[0-9]+\\.[0-9]+\\.[0-9]+-dev\\.[0-9]+$'",
            'PATTERN="^${esc}/v[0-9]+\\\\.[0-9]+\\\\.[0-9]+\\$"',
            "re.compile(r'^v(\\d+)\\.(\\d+)\\.(\\d+)$')",
            "r'(?P<major>\\d+)\\.\\d+\\.\\d+-dev\\.\\d+$'",
            'git tag --points-at HEAD --list "$LANE/v[0-9]*"',
            "git describe --tags --match 'v[0-9]*.[0-9]*.[0-9]*'",
            "STABLE_VERSION = re.compile(r'^(\\d+)\\.(\\d+)\\.(\\d+)$')",
            '  printf \'%s-dev.%s\' "$1" "$((n + 1))"',
            '  case "$1" in *-dev.*) printf 0 ;; esac',
            '  [ "${1##*-dev.}" -gt "${2##*-dev.}" ]',
            "    base, number = tag.split('-dev.')",
            "            if first_party(r.identity) and '-dev.' in r.value",
        ):
            with self.subTest(line=line):
                self.assertTrue(is_copy(line))
        for line in (
            '"$base"/v[0-9]*)',
            "grep -lZE 'cplieger/(go/)?wiregen(/v[0-9]+)?([^/[:alnum:]]|$)'",
            "'@(?P<ver>v\\d+\\.\\d+\\.\\d+)'",
            '[[ ! ${gover} =~ ^[0-9]+\\.[0-9]+(\\.[0-9]+)?$ ]]',
            "  # a dev tag's '-dev.' suffix, *-dev.* in a glob",
            '    description: "`<base>-dev.<N>`, one more than the `<base>-dev.*` tags."',
            '  DEADSET_VERSION: v2.0.0-dev.59',
            '"""A first-party dependency pinned at a `-dev.` version."""',
            "            '-dev.N counter and, for a Go lane, the change anchor'",
        ):
            with self.subTest(line=line):
                self.assertFalse(is_copy(line))


if __name__ == '__main__':
    unittest.main()
