#!/usr/bin/env python3
"""Render the Docker Hub overview page for an image repo.

Docker Hub caps a full description at 25,000 bytes and the publish action
truncates anything longer, so the page is built short rather than mirroring
the README: the README's marked summary region, the pull command,
compose.yaml, links to the docs on GitHub, and the License section. Its only
variable inputs are the region and the compose file, so its size does not
follow the README's.

Usage:
    render-hub-overview.py --repo-root . --owner cplieger --repo docker-radvd \
        --image cplieger/docker-radvd -o hub-overview.md

The owner is --owner, else GITHUB_REPOSITORY_OWNER (or the owner part of
GITHUB_REPOSITORY), and must be a known one. Exits 1 when it is unknown, and when
the README carries no summary markers, so a release keeps the previous Hub page;
audit.py checks the markers for every image repo.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'scripts'))
import owner
import workflow_commands as wc

# A page built from these inputs lands near 5 KB, so reaching this cap is a
# defect in the summary region, not a budget to manage.
HUB_MAX_BYTES = 25000
HUB_WARN_BYTES = 20000

MARKER_BEGIN = '<!-- hub-overview BEGIN -->'
MARKER_END = '<!-- hub-overview END -->'

# A link target already carrying a scheme (https:, mailto:) or a protocol-relative
# host is left alone; everything else is repo-relative and needs absolutizing.
ABSOLUTE_TARGET = re.compile(r'^(?:[a-z][a-z0-9+.\-]*:|//)', re.IGNORECASE)
INLINE_LINK = re.compile(r'(!?\[(?:[^\]\\]|\\.)*\])\(\s*<?([^)\s>]+)>?((?:\s+"[^"]*")?)\s*\)')
REFERENCE_LINK = re.compile(r'^(\s{0,3}\[(?:[^\]\\]|\\.)+\]:\s*)(\S+)(.*)$')
FENCE = re.compile(r'^\s{0,3}(`{3,}|~{3,})')


def fail(msg: str) -> None:
    print(wc.command('error', msg), file=sys.stderr)
    sys.exit(1)


def absolutize(target: str, owner: str, repo: str, ref: str, readme: str, *, image: bool) -> str:
    """Resolve one repo-relative link target against the GitHub tree.

    An image needs the raw host: a `blob` URL serves GitHub's HTML viewer, which
    renders as a broken image wherever the page is mirrored.
    """
    if ABSOLUTE_TARGET.match(target):
        return target
    blob = f'https://github.com/{owner}/{repo}/blob/{ref}'
    raw = f'https://raw.githubusercontent.com/{owner}/{repo}/{ref}'
    if target.startswith('#'):
        # A bare fragment points into the README this text was extracted from,
        # not into the page being generated.
        return f'{blob}/{readme}{target}'
    path, _, fragment = target.partition('#')
    path = path.lstrip('./')
    if not path:
        return f'{blob}/{readme}' + (f'#{fragment}' if fragment else '')
    base = raw if image else blob
    return f'{base}/{path}' + (f'#{fragment}' if fragment else '')


def rewrite_links(text: str, owner: str, repo: str, ref: str, readme: str) -> str:
    """Absolutize every relative link outside fenced code blocks."""

    def one(target: str, *, image: bool) -> str:
        return absolutize(target, owner, repo, ref, readme, image=image)

    def inline(m: re.Match[str]) -> str:
        label = m.group(1)
        return f'{label}({one(m.group(2), image=label.startswith("!"))}{m.group(3)})'

    def reference(m: re.Match[str]) -> str:
        return f'{m.group(1)}{one(m.group(2), image=False)}{m.group(3)}'

    out: list[str] = []
    fence: str | None = None
    for line in text.split('\n'):
        marker = FENCE.match(line)
        if fence is not None:
            if marker and marker.group(1)[0] == fence[0] and len(marker.group(1)) >= len(fence):
                fence = None
            out.append(line)
            continue
        if marker:
            fence = marker.group(1)
            out.append(line)
            continue
        line = INLINE_LINK.sub(inline, line)
        line = REFERENCE_LINK.sub(reference, line)
        out.append(line)
    return '\n'.join(out)


def marked_region(readme_text: str) -> str | None:
    """Return the text between the summary markers, or None when absent."""
    start = readme_text.find(MARKER_BEGIN)
    end = readme_text.find(MARKER_END)
    if start < 0 or end < 0 or end < start:
        return None
    return readme_text[start + len(MARKER_BEGIN) : end].strip()


def named_section(readme_text: str, heading: str) -> str | None:
    """Return the body of a top-level `## <heading>` section, without its heading."""
    pattern = re.compile(
        rf'^##\s+{re.escape(heading)}\s*$(.*?)(?=^##\s|\Z)',
        re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(readme_text)
    return match.group(1).strip() if match else None


def page_title(page: Path) -> str:
    """A docs page's own H1, so the link text is the page's title not its filename."""
    for line in page.read_text().split('\n'):
        if line.startswith('# '):
            return line[2:].strip()
    stem = page.stem.replace('-', ' ').replace('_', ' ')
    return stem[:1].upper() + stem[1:]


def doc_links(root: Path, owner: str, repo: str, ref: str) -> list[str]:
    """Build the documentation link list from the files the repo actually has."""
    blob = f'https://github.com/{owner}/{repo}/blob/{ref}'
    readme = f'[Full documentation]({blob}/README.md)'
    links = [f'{readme}: setup, settings, troubleshooting and security']
    docs = root / 'docs'
    for page in sorted(docs.glob('*.md')) if docs.is_dir() else []:
        links.append(f'[{page_title(page)}]({blob}/docs/{page.name})')
    if (root / 'CONTRIBUTING.md').is_file():
        links.append(f'[Contributing]({blob}/CONTRIBUTING.md)')
    links.append(f'[Releases and changelog](https://github.com/{owner}/{repo}/releases)')
    return links


def render(args: argparse.Namespace) -> str:
    root = Path(args.repo_root)
    readme_path = root / args.readme
    if not readme_path.is_file():
        fail(f'{readme_path} not found')
    readme_text = readme_path.read_text()

    summary = marked_region(readme_text)
    if summary is None:
        fail(
            f'{args.readme} carries no `{MARKER_BEGIN}` / `{MARKER_END}` pair. '
            'Wrap the tagline and the first section in them so the Docker Hub '
            'overview can be built.'
        )
    if not summary:
        fail(f'the {MARKER_BEGIN} region in {args.readme} is empty')

    def links(text: str) -> str:
        return rewrite_links(text, args.owner, args.repo, args.ref, args.readme)

    parts = [f'# {args.repo}', '', links(summary), '', '## Pull', '']
    parts += ['```bash', f'docker pull {args.image}:latest', '```', '']
    parts += [
        (
            f'Also published to `ghcr.io/{args.owner}/{args.repo}` with identical images '
            'and tags. Release versions are tagged `vX.Y.Z` alongside `latest`.'
        ),
        '',
    ]

    compose = root / args.compose
    if compose.is_file():
        parts += ['## Quick start', '']
        parts += ['```yaml', compose.read_text().strip(), '```', '']

    parts += ['## Documentation', '']
    parts += [f'- {line}' for line in doc_links(root, args.owner, args.repo, args.ref)]
    parts += ['']

    license_body = named_section(readme_text, 'License')
    if license_body:
        parts += ['## License', '', links(license_body), '']

    return '\n'.join(parts).rstrip() + '\n'


def main() -> int:
    env_name = os.environ.get('GITHUB_REPOSITORY', '').partition('/')[2]

    p = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    p.add_argument('--repo-root', default='.', help='repo working tree (default: .)')
    p.add_argument('--owner', help='GitHub owner (default: GITHUB_REPOSITORY_OWNER)')
    p.add_argument('--repo', default=env_name, help='GitHub repo name')
    p.add_argument('--image', default='', help='Docker Hub image, e.g. cplieger/docker-radvd')
    p.add_argument('--ref', default=os.environ.get('GITHUB_REF_NAME') or 'main')
    p.add_argument('--readme', default='README.md')
    p.add_argument('--compose', default='compose.yaml')
    p.add_argument('-o', '--output', default='', help='write here instead of stdout')
    args = p.parse_args()

    try:
        args.owner = owner.argument_or_context(args.owner, '--owner')
    except owner.OwnerError as err:
        fail(str(err))
    if not args.repo:
        fail('--repo is required (or set GITHUB_REPOSITORY)')
    if not args.image:
        args.image = f'{args.owner}/{args.repo}'

    page = render(args)
    size = len(page.encode())
    if size > HUB_MAX_BYTES:
        fail(
            f"rendered overview is {size} bytes, over Docker Hub's {HUB_MAX_BYTES}-byte "
            'description limit. The summary region or compose example has grown far past '
            'what this page is for; shorten it rather than raising the limit.'
        )
    if size > HUB_WARN_BYTES:
        print(
            wc.command(
                'warning',
                f'rendered overview is {size} bytes, near the {HUB_MAX_BYTES}-byte Docker Hub limit',
            ),
            file=sys.stderr,
        )

    if args.output:
        Path(args.output).write_text(page)
        wc.say(t'wrote {args.output} ({size} bytes)', file=sys.stderr)
    else:
        sys.stdout.write(page)
    return 0


if __name__ == '__main__':
    sys.exit(main())
