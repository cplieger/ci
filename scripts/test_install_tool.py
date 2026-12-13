"""Every release binary ci downloads is checked against a digest pinned beside its version.

scripts/install-tool.sh holds each tool's version and per-platform sha256 lines;
Renovate moves both in one pull request through the managers mirrored below.
"""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
INSTALL_TOOL = ROOT / 'scripts' / 'install-tool.sh'
# The block shapes of cplieger/.github default.json's workflow + composite-action
# tool-pin manager and its github-release-attachments digest manager; keep in sync.
VERSION_PIN = re.compile(
    r'#\s*renovate:\s*datasource=(?P<datasource>[a-z-]+)\s+depName=(?P<dep>\S+)\s*\n'
    r'(?P<var>[A-Z_]*)VERSION=(?P<ver>\S+)'
)
DIGEST_PIN = re.compile(
    r'#\s*renovate:\s*datasource=github-release-attachments\s+depName=(?P<dep>\S+)\s*\n'
    r'(?P<var>[A-Z_]+?)_SHA256_[A-Z0-9_]+=(?P<digest>[a-f0-9]{64})\s+#\s*(?P<ver>\S+)'
)
DIGEST_LINE = re.compile(r'^[A-Z_]+_SHA256_[A-Z0-9_]+=', re.MULTILINE)
# What a download site runs before it extracts or runs the asset.
CHECKS = ('sha256sum -c', 'cosign verify-blob')

CURL_STUB = """#!/usr/bin/env bash
out='' url=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    https://*) url=$1 ;;
  esac
  shift
done
echo "curl $url" >> "$STUB_LOG"
cp "$FIXTURE" "$out"
"""
TAR_STUB = """#!/usr/bin/env bash
echo "tar $*" >> "$STUB_LOG"
exec /bin/tar "$@"
"""


def pinned_files() -> list[Path]:
    """Every script that pins a release-asset digest for Renovate to move."""
    return [
        p
        for p in sorted([*(ROOT / 'scripts').glob('*.sh'), *(ROOT / 'actions').glob('*/*.sh')])
        if 'datasource=github-release-attachments' in p.read_text()
    ]


def tgz(member: str) -> bytes:
    buf = io.BytesIO()
    data = b'#!/bin/sh\necho fake\n'
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        info = tarfile.TarInfo(member)
        info.size, info.mode = len(data), 0o755
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class Pins(unittest.TestCase):
    def test_every_digest_sits_under_its_marker_and_names_its_version(self):
        files = pinned_files()
        self.assertIn(INSTALL_TOOL, files)
        for path in files:
            text = path.read_text()
            versions = {m['var']: (m['dep'], m['ver']) for m in VERSION_PIN.finditer(text)}
            digests = list(DIGEST_PIN.finditer(text))
            with self.subTest(file=path.name):
                self.assertGreater(len(digests), 0)
                lines = text.splitlines()
                for i, line in enumerate(lines):
                    if DIGEST_LINE.match(line):
                        self.assertTrue(lines[i - 1].startswith('# renovate: datasource='), line)
            for m in digests:
                with self.subTest(file=path.name, pin=m.group(0).splitlines()[1][:40]):
                    var = m['var'] + '_'
                    self.assertIn(var, versions)
                    self.assertEqual(
                        versions[var], (m['dep'], m['ver']), 'move every sha256 with its version'
                    )

    def test_every_version_follows_its_release_tags(self):
        for path in pinned_files():
            for m in VERSION_PIN.finditer(path.read_text()):
                if m['datasource'] == 'github-releases':
                    with self.subTest(file=path.name, var=m['var']):
                        self.assertRegex(m['ver'], r'^(lychee-)?v\d+\.\d+\.\d+$')

    def test_each_tool_pins_a_version_and_both_linux_digests(self):
        text = INSTALL_TOOL.read_text()
        arms = re.findall(r'^ {4}([a-z-]+)\)\n {6}pin=([A-Z_]+) ', text, re.MULTILINE)
        self.assertEqual(
            [tool for tool, _ in arms],
            [
                'actionlint',
                'shellcheck',
                'shfmt',
                'lychee',
                'golangci-lint',
                'promtool',
                'lokitool',
            ],
        )
        for tool, pin in arms:
            with self.subTest(tool=tool):
                self.assertEqual(pin, tool.upper().replace('-', '_'))
                for line in ('VERSION', 'SHA256_LINUX_AMD64', 'SHA256_LINUX_ARM64'):
                    self.assertRegex(text, rf'(?m)^{pin}_{line}=')

    def test_no_other_site_pins_a_tool_install_tool_owns(self):
        deps = {m['dep'] for m in VERSION_PIN.finditer(INSTALL_TOOL.read_text())}
        others = [*(ROOT / '.github').rglob('*.y*ml'), *(ROOT / 'actions').rglob('*')]
        others += (ROOT / 'scripts').glob('*.sh')
        for path in others:
            if path.is_file() and path != INSTALL_TOOL:
                text = path.read_text(errors='replace')
                for dep in deps:
                    with self.subTest(file=str(path.relative_to(ROOT)), dep=dep):
                        self.assertNotIn(f'depName={dep}', text)


class DownloadSites(unittest.TestCase):
    def test_every_release_download_checks_a_digest_before_use(self):
        sites = 0
        for path in sorted(
            [*(ROOT / '.github' / 'workflows').glob('*.y*ml'), *(ROOT / 'actions').glob('*/*.y*ml')]
        ):
            doc = yaml.safe_load(path.read_text()) or {}
            steps = [s for job in (doc.get('jobs') or {}).values() for s in job.get('steps') or []]
            steps += (doc.get('runs') or {}).get('steps') or []
            for s in steps:
                run = s.get('run', '')
                if 'releases/download' in run:
                    sites += 1
                    with self.subTest(file=path.name, step=s.get('name')):
                        self.assertTrue(any(c in run for c in CHECKS))
        for path in sorted([*(ROOT / 'scripts').glob('*.sh'), *(ROOT / 'actions').rglob('*.sh')]):
            text = path.read_text()
            if 'releases/download' in text and path != INSTALL_TOOL:
                sites += 1
                with self.subTest(file=str(path.relative_to(ROOT))):
                    self.assertTrue(any(c in text for c in CHECKS))
        self.assertGreater(sites, 10)


class WrongDigest(unittest.TestCase):
    """install-tool.sh refuses a download whose sha256 is not the pinned one."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='install-tool-')))
        stubs = self.tmp / 'stubs'
        stubs.mkdir()
        for name, text in (('curl', CURL_STUB), ('tar', TAR_STUB)):
            (stubs / name).write_text(text)
            (stubs / name).chmod(0o755)
        self.fixture = self.tmp / 'asset.tar.gz'
        self.fixture.write_bytes(tgz('actionlint'))
        self.scripts = self.tmp / 'scripts'
        self.scripts.mkdir()
        shutil.copy(ROOT / 'scripts' / 'gha-log.sh', self.scripts)
        self.log = self.tmp / 'log'
        self.dest = self.tmp / 'bin'
        self.env = {
            'PATH': os.pathsep.join([str(stubs), '/usr/bin', '/bin']),
            'HOME': str(self.tmp),
            'RUNNER_ARCH': 'X64',
            'FIXTURE': str(self.fixture),
            'STUB_LOG': str(self.log),
        }

    def install(self, digest: str | None) -> subprocess.CompletedProcess:
        text = INSTALL_TOOL.read_text()
        if digest is not None:
            text = re.sub(
                r'^(ACTIONLINT_SHA256_LINUX_AMD64=)[a-f0-9]{64}',
                rf'\g<1>{digest}',
                text,
                flags=re.MULTILINE,
            )
        (self.scripts / 'install-tool.sh').write_text(text)
        return subprocess.run(
            ['bash', str(self.scripts / 'install-tool.sh'), str(self.dest), 'actionlint'],
            env=self.env,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_a_mismatched_download_fails_before_it_is_extracted_or_run(self):
        proc = self.install(None)
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn('not the pinned', proc.stderr)
        self.assertTrue(proc.stderr.startswith('::error::install-tool: actionlint '))
        log = self.log.read_text().splitlines()
        self.assertEqual(len(log), 1)
        self.assertTrue(log[0].startswith('curl https://github.com/rhysd/actionlint/'))
        self.assertFalse((self.dest / 'actionlint').exists())

    def test_the_pinned_digest_installs_and_a_rerun_downloads_nothing(self):
        digest = hashlib.sha256(self.fixture.read_bytes()).hexdigest()
        proc = self.install(digest)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout, f'{self.dest}/actionlint\n')
        self.assertEqual(
            [line.split()[0] for line in self.log.read_text().splitlines()], ['curl', 'tar']
        )
        again = self.install(digest)
        self.assertEqual((again.returncode, again.stdout), (0, proc.stdout))
        self.assertEqual(len(self.log.read_text().splitlines()), 2)

    def test_a_kept_binary_from_another_digest_is_replaced(self):
        digest = hashlib.sha256(self.fixture.read_bytes()).hexdigest()
        self.assertEqual(self.install(digest).returncode, 0)
        proc = self.install('0' * 64)
        self.assertEqual(proc.returncode, 1)
        self.assertEqual(len(self.log.read_text().splitlines()), 3)


if __name__ == '__main__':
    unittest.main()
