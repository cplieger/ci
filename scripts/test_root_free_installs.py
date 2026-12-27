"""The shared CI workflows install their tools without root.

A self-hosted runner's job user cannot write /usr/local/bin or use sudo, so
each install writes to $RUNNER_TEMP/bin and puts it on $GITHUB_PATH.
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
WORKFLOWS = ROOT / '.github' / 'workflows'
CI_WORKFLOWS = (
    'ci.yaml',
    'go-ci.yaml',
    'ts-ci.yaml',
    'shell-ci.yaml',
    'deadset-ci.yaml',
    'security-scan.yaml',
    'perf-ci.yaml',
    'perf-measure.yaml',
)
ACTION = re.compile(r'^(?:\./\.cplieger-ci/actions/|\./actions/|cplieger/ci/actions/)([\w-]+)')
ROOT_ONLY = re.compile(r'\bsudo\b|/usr/local\b')

CURL_STUB = """#!/usr/bin/env bash
out='' url=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out=$2; shift ;;
    https://*) url=$1 ;;
  esac
  shift
done
printf '%s %s\\n' "${out:--}" "$url" >> "$STUB_LOG"
src="$FIXTURES/${url##*/}"
[ -f "$src" ] || exit 22
if [ -n "$out" ]; then cp "$src" "$out"; else cat "$src"; fi
"""

SUDO_STUB = """#!/usr/bin/env bash
echo "sudo $*" >> "$STUB_LOG"
exit 1
"""

NPM_STUB = """#!/usr/bin/env bash
echo "npm $*" >> "$STUB_LOG"
prefix='' pkg=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    --prefix) prefix=$2; shift ;;
    -*) ;;
    *) pkg=$1 ;;
  esac
  shift
done
[ -n "$prefix" ] || { echo "EACCES: the default global prefix is root-owned" >&2; exit 243; }
mkdir -p "$prefix/bin"
printf '#!/bin/sh\necho %s\n' "$pkg" > "$prefix/bin/${pkg%@*}"
chmod +x "$prefix/bin/${pkg%@*}"
"""


def jobs(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text())['jobs']


def step(workflow: str, job: str, name: str) -> dict:
    for s in jobs(workflow)[job]['steps']:
        if s.get('name') == name:
            return s
    raise AssertionError(f'{workflow} {job} has no step {name!r}')


def fake_tool(name: str) -> bytes:
    return f'#!/bin/sh\necho {name} fake\n'.encode()


def tgz(member: str, name: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as tar:
        data = fake_tool(name)
        info = tarfile.TarInfo(member)
        info.size, info.mode = len(data), 0o755
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def fixture(tool: str, version: str) -> tuple[str, bytes]:
    """The release asset each install step downloads, by its URL basename."""
    match tool:
        case 'actionlint':
            return f'actionlint_{version[1:]}_linux_amd64.tar.gz', tgz('actionlint', tool)
        case 'lychee':
            target = 'lychee-x86_64-unknown-linux-gnu'
            return f'{target}.tar.gz', tgz(f'{target}/lychee', tool)
        case 'shellcheck':
            member = f'shellcheck-{version}/shellcheck'
            return f'shellcheck-{version}.linux.x86_64.tar.gz', tgz(member, tool)
        case 'shfmt':
            return f'shfmt_{version}_linux_amd64', fake_tool(tool)
        case 'gitleaks':
            return f'gitleaks_{version[1:]}_linux_x64.tar.gz', tgz('gitleaks', tool)
        case 'cosign':
            return 'cosign-linux-amd64', fake_tool(tool)
        case 'golangci-lint':
            target = f'golangci-lint-{version[1:]}-linux-amd64'
            return f'{target}.tar.gz', tgz(f'{target}/golangci-lint', tool)
        case 'markdownlint-cli2':
            return '', b''
    raise AssertionError(tool)


INSTALLS = (
    ('ci.yaml', 'repo', 'actionlint'),
    ('ci.yaml', 'repo', 'shellcheck'),
    ('ci.yaml', 'markdown', 'lychee'),
    ('ci.yaml', 'scripts', 'shellcheck'),
    ('ci.yaml', 'scripts', 'shfmt'),
    ('shell-ci.yaml', 'validate', 'shellcheck'),
    ('shell-ci.yaml', 'validate', 'shfmt'),
    ('go-ci.yaml', 'validate', 'golangci-lint'),
    ('go-ci.yaml', 'validate', 'gitleaks'),
    ('security-scan.yaml', 'trivy', 'cosign'),
    ('security-scan.yaml', 'published-image', 'cosign'),
    ('security-scan.yaml', 'trivy-published', 'cosign'),
    ('ci.yaml', 'markdown', 'markdownlint-cli2'),
)
NO_DOWNLOAD = ('markdownlint-cli2',)
INSTALL_TOOL = ROOT / 'scripts' / 'install-tool.sh'
# A pinned version, and the digest literal a replay rewrites to its fixture's.
PIN_VERSION = re.compile(r'^\s*[A-Z_]*VERSION=(\S+)$', re.MULTILINE)
PIN_DIGEST = re.compile(r'^(\s*[A-Z_]*SHA256=)[a-f0-9]{64}$', re.MULTILINE)


def install_tool_pin(tool: str) -> str:
    """The `<TOOL>_` prefix of tool's pins in scripts/install-tool.sh."""
    return tool.upper().replace('-', '_') + '_'


NPM_GLOBAL = re.compile(r'^.*\bnpm (?:install|i)\b.*(?:\s-g\b|--global\b).*$', re.MULTILINE)
SETUP_NODE = 'actions/setup-node@'


def fetch(case: unittest.TestCase, url: str, dest: Path) -> None:
    """Download url, skipping the calling test where the network is unreachable."""
    got = subprocess.run(
        [
            'curl',
            '-fsSL',
            '--retry',
            '7',
            '--retry-max-time',
            '150',
            '--retry-all-errors',
            '-o',
            str(dest),
            url,
        ],
        capture_output=True,
        text=True,
    )
    if got.returncode != 0:
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            case.fail(f'{url}: {got.stderr}')
        case.skipTest(f'{url} is unreachable here: {got.stderr.strip()}')


class NoRootInstalls(unittest.TestCase):
    def test_no_shared_ci_job_uses_sudo_or_writes_usr_local(self):
        for workflow in CI_WORKFLOWS:
            for job, spec in jobs(workflow).items():
                for s in spec.get('steps', []):
                    with self.subTest(workflow=workflow, job=job, step=s.get('name')):
                        self.assertIsNone(ROOT_ONLY.search(s.get('run', '')))

    def test_a_global_npm_install_without_setup_node_names_a_job_prefix(self):
        seen = 0
        for workflow in CI_WORKFLOWS:
            for job, spec in jobs(workflow).items():
                node = False
                for s in spec.get('steps', []):
                    node = node or s.get('uses', '').startswith(SETUP_NODE)
                    for line in NPM_GLOBAL.findall(s.get('run', '')):
                        seen += 1
                        if not node:
                            with self.subTest(workflow=workflow, job=job, step=s.get('name')):
                                self.assertIn('--prefix "$RUNNER_TEMP"', line)
        self.assertGreater(seen, 0)

    def test_no_action_the_shared_ci_jobs_run_uses_sudo_or_writes_usr_local(self):
        names = set()
        for workflow in CI_WORKFLOWS:
            for spec in jobs(workflow).values():
                for s in spec.get('steps', []):
                    if m := ACTION.match(s.get('uses', '')):
                        names.add(m.group(1))
        self.assertIn('alert-rules', names)
        for name in sorted(names):
            for path in sorted((ROOT / 'actions' / name).rglob('*')):
                if path.suffix in ('.yml', '.yaml', '.sh', '.py') and 'test' not in path.name:
                    with self.subTest(file=str(path.relative_to(ROOT))):
                        self.assertIsNone(ROOT_ONLY.search(path.read_text()))


class Replay:
    """Runs an install step's body against stubbed curl, npm and sudo."""

    def replay(self, workflow: str, job: str, tool: str, digest: str | None) -> tuple:
        """Replay a step; `digest` stands in for the digest literal it pins.

        A step that checks its download pins the digest of a published asset,
        which no fixture can carry: None takes the fixture's own sha256, and a
        value of the caller's choosing stands in for a tarball the pin must
        refuse.
        """
        body = step(workflow, job, f'Install {tool}')['run']
        tmp = Path(tempfile.mkdtemp(prefix='root-free-'))
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        stubs, fixtures, runner_temp = tmp / 'stubs', tmp / 'fixtures', tmp / 'runner'
        tools = tmp / 'ci-scripts'
        for d in (stubs, fixtures, runner_temp, tools):
            d.mkdir()
        for name, text in (('curl', CURL_STUB), ('sudo', SUDO_STUB), ('npm', NPM_STUB)):
            (stubs / name).write_text(text)
            (stubs / name).chmod(0o755)
        shutil.copy(ROOT / 'scripts' / 'gha-log.sh', tools)
        installer = INSTALL_TOOL.read_text()
        prefix = install_tool_pin(tool)
        if 'install-tool.sh' in body:
            version = re.search(rf'^{prefix}VERSION=(\S+)$', installer, re.MULTILINE).group(1)
        else:
            version = PIN_VERSION.search(body).group(1)
        asset, data = fixture(tool, version)
        if asset:
            (fixtures / asset).write_bytes(data)
        pinned = hashlib.sha256(data).hexdigest() if digest is None else digest
        if PIN_DIGEST.search(body):
            body = PIN_DIGEST.sub(lambda m: m.group(1) + pinned, body)
        installer = re.sub(
            rf'^({prefix}SHA256_LINUX_AMD64=)[a-f0-9]{{64}}',
            rf'\g<1>{pinned}',
            installer,
            flags=re.MULTILINE,
        )
        (tools / 'install-tool.sh').write_text(installer)
        script = tmp / 'step.sh'
        script.write_text(body)
        env = {
            'PATH': os.pathsep.join([str(stubs), '/usr/bin', '/bin']),
            'HOME': str(tmp),
            'RUNNER_TEMP': str(runner_temp),
            'GITHUB_PATH': str(tmp / 'github_path'),
            'FIXTURES': str(fixtures),
            'STUB_LOG': str(tmp / 'log'),
            'CI_TOOLS': str(tools),
            'RUNNER_ARCH': 'X64',
        }
        proc = subprocess.run(
            ['bash', '-e', str(script)], cwd=tmp, env=env, capture_output=True, text=True
        )
        return proc, runner_temp / 'bin', tmp

    def run_install(self, workflow: str, job: str, tool: str) -> tuple[Path, Path, str]:
        proc, bindir, tmp = self.replay(workflow, job, tool, None)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        log = (tmp / 'log').read_text()
        self.assertNotIn('sudo', log)
        return bindir, tmp / 'github_path', log


class InstallSteps(Replay, unittest.TestCase):
    def test_each_install_lands_in_the_job_temp_bin_on_the_path(self):
        for workflow, job, tool in INSTALLS:
            with self.subTest(workflow=workflow, job=job, tool=tool):
                bindir, github_path, _ = self.run_install(workflow, job, tool)
                self.assertEqual(github_path.read_text().splitlines(), [str(bindir)])
                installed = sorted(p.name for p in bindir.iterdir() if not p.name.startswith('.'))
                self.assertEqual(installed, [tool])
                later = os.pathsep.join([str(bindir), '/usr/bin', '/bin'])
                found = shutil.which(tool, path=later)
                self.assertEqual(found, str(bindir / tool))
                ran = subprocess.run([found], capture_output=True, text=True)
                self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_each_archive_is_downloaded_to_a_file_with_the_retry_recipe(self):
        for workflow, job, tool in INSTALLS:
            if tool in NO_DOWNLOAD:
                continue
            with self.subTest(workflow=workflow, job=job, tool=tool):
                body = step(workflow, job, f'Install {tool}')['run']
                if 'install-tool.sh' in body:
                    body = INSTALL_TOOL.read_text()
                self.assertIn('--retry 7 --retry-max-time 150 --retry-all-errors', body)
                self.assertNotRegex(body, r'curl[^\n]*\|')
                _, _, log = self.run_install(workflow, job, tool)
                self.assertNotRegex(log, r'^- ', 'a download went to stdout')

    def test_a_mismatched_download_installs_nothing(self):
        for workflow, job, tool in INSTALLS:
            if tool in NO_DOWNLOAD:
                continue
            with self.subTest(workflow=workflow, job=job, tool=tool):
                proc, bindir, tmp = self.replay(workflow, job, tool, '0' * 64)
                self.assertNotEqual(proc.returncode, 0)
                self.assertFalse(bindir.exists() and any(bindir.iterdir()))
                self.assertFalse((tmp / 'github_path').exists())


def pin(tool: str, line: str) -> str:
    """The value of install-tool.sh's `<TOOL>_<line>` pin."""
    text = INSTALL_TOOL.read_text()
    return re.search(rf'^{install_tool_pin(tool)}{line}=(\S+)', text, re.MULTILINE).group(1)


def install_steps(tool: str):
    """Every workflow step named after installing tool, with the job it runs in."""
    for path in sorted(WORKFLOWS.glob('*.y*ml')):
        for job, spec in jobs(path.name).items():
            for s in spec.get('steps', []):
                if (s.get('name') or '').lower() == f'install {tool}':
                    yield path.name, job, s


# The self-tests step whose cosign verifies install-tool.sh's pinned cosign.
VERIFIER = ('self-tests.yaml', 'release-channel-scripts')


class CosignInstall(unittest.TestCase):
    """cosign comes from install-tool.sh's one pin, and an independent verifier checks it."""

    def test_every_cosign_install_runs_install_tool(self):
        steps = [(w, j, s) for w, j, s in install_steps('cosign') if (w, j) != VERIFIER]
        self.assertGreater(len(steps), 10)
        for workflow, job, s in steps:
            with self.subTest(workflow=workflow, job=job):
                self.assertNotIn('uses', s)
                self.assertRegex(s['run'], r'install-tool\.sh"? "\$RUNNER_TEMP/bin" cosign\n')

    def test_self_tests_installs_the_independent_verifier_before_the_signature_test_runs(self):
        steps = jobs('self-tests.yaml')['release-channel-scripts']['steps']
        names = [s.get('name') for s in steps]
        install = steps[names.index('Install cosign')]
        self.assertTrue(install['uses'].startswith('sigstore/cosign-installer@'))
        self.assertNotIn('with', install, 'the verifier is the installer default release')
        self.assertLess(
            names.index('Install cosign'), names.index('Probe the release-channel scripts')
        )
        users = [
            (w, j)
            for path in sorted(WORKFLOWS.glob('*.y*ml'))
            for w in [path.name]
            for j, spec in jobs(w).items()
            for s in spec.get('steps', [])
            if 'cosign-installer' in s.get('uses', '')
        ]
        self.assertEqual(users, [VERIFIER])

    def test_the_pinned_digest_is_the_published_asset_s_and_its_signature_verifies(self):
        # The digest cannot catch a swapped release asset, since Renovate reads
        # it from the same release; the keyless signature can, checked by a
        # cosign that does not come from this pin. self-tests installs it first.
        version, digest = pin('cosign', 'VERSION'), pin('cosign', 'SHA256_LINUX_AMD64')
        url = f'https://github.com/sigstore/cosign/releases/download/{version}/cosign-linux-amd64'
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='cosign-pin-')))
        binary, bundle = tmp / 'cosign', tmp / 'cosign.sigstore.json'
        fetch(self, url, binary)
        got_digest = hashlib.sha256(binary.read_bytes()).hexdigest()
        self.assertEqual(got_digest, digest, 'move COSIGN_SHA256_LINUX_AMD64 with the version')
        fetch(self, f'{url}.sigstore.json', bundle)
        cosign = shutil.which('cosign')
        if cosign is None:
            if os.environ.get('GITHUB_ACTIONS') == 'true':
                self.fail('cosign is not on PATH')
            self.skipTest('cosign is not installed')
        verified = subprocess.run(
            [
                cosign,
                'verify-blob',
                '--certificate-identity=keyless@projectsigstore.iam.gserviceaccount.com',
                '--certificate-oidc-issuer=https://accounts.google.com',
                '--bundle',
                str(bundle),
                str(binary),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(verified.returncode, 0, verified.stderr)


# Every step that runs gitleaks, by the job it runs in.
GITLEAKS_SITES = (
    ('ci.yaml', 'repo', 'Scan for secrets (gitleaks)'),
    ('security-scan.yaml', 'gitleaks-history', 'Scan full git history (gitleaks, advisory)'),
    ('go-ci.yaml', 'validate', 'Install gitleaks'),
)


class GitleaksInstall(unittest.TestCase):
    """Each gitleaks site installs install-tool.sh's one pinned release."""

    def test_every_site_installs_through_install_tool(self):
        for workflow, job, name in GITLEAKS_SITES:
            with self.subTest(workflow=workflow, job=job):
                body = step(workflow, job, name)['run']
                self.assertRegex(body, r'install-tool\.sh" "\$RUNNER_TEMP/bin" gitleaks\)?\s')

    def test_the_pinned_digest_is_the_published_asset_s(self):
        version = pin('gitleaks', 'VERSION')
        digest = pin('gitleaks', 'SHA256_LINUX_AMD64')
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix='gitleaks-pin-')))
        asset = f'gitleaks_{version[1:]}_linux_x64.tar.gz'
        tarball = tmp / asset
        url = f'https://github.com/gitleaks/gitleaks/releases/download/{version}/{asset}'
        fetch(self, url, tarball)
        got = hashlib.sha256(tarball.read_bytes()).hexdigest()
        self.assertEqual(got, digest, 'move GITLEAKS_SHA256_LINUX_AMD64 with GITLEAKS_VERSION')


if __name__ == '__main__':
    unittest.main()
