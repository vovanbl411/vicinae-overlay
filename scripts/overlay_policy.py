"""Stable Vicinae packaging, versioned patches and localized version tables."""

import re
from pathlib import Path
from typing import NamedTuple

from npm_distfiles import npm_blocks, replace_block

PKG = Path('gui-apps/vicinae')
BEGIN = '<!-- vicinae-versions:start -->'
END = '<!-- vicinae-versions:end -->'
HEADERS = {'README.md': '| Пакет | Текущая версия | Резервная версия |',
           'README.en.md': '| Package | Current | Fallback |'}
SOURCE_URI = '''SRC_URI="https://github.com/vicinaehq/vicinae/archive/refs/tags/v${PV}.tar.gz -> ${P}.tar.gz
	https://github.com/vicinaehq/numen/archive/refs/tags/v0.8.1.tar.gz -> ${P}-numen-0.8.1.tar.gz"'''
COMMIT = re.compile(r'^\s*-DVICINAE_GIT_COMMIT_HASH="([0-9a-f]{40})"$', re.M)
SUFFIXES = ('wayland-only.patch', 'destdir-install.patch')


class OverlayPolicyError(RuntimeError):
    pass


class Package(NamedTuple):
    version: tuple[int, ...]
    pv: str
    path: Path
    commit: str


def parse_version(value):
    if not re.fullmatch(r'(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}', value):
        raise OverlayPolicyError(f'Unsupported Vicinae version: {value!r}')
    return tuple(map(int, value.split('.')))


def patches(pv):
    return [PKG / 'files' / f'vicinae-{pv}-{suffix}' for suffix in SUFFIXES]


def read_ebuild_patches(ebuild):
    match = re.search(r'^PATCHES=\(\n(.*?)^\)$', ebuild.read_text(), re.M | re.S)
    if not match:
        raise OverlayPolicyError(f'Cannot read PATCHES from {ebuild}')
    lines = match[1].splitlines()
    suffixes = [m[1] for line in lines if (m := re.fullmatch(r'\s*"\$\{FILESDIR\}/\$\{P\}-([\w.-]+\.patch)"\s*', line))]
    if not suffixes or len(suffixes) != len(lines):
        raise OverlayPolicyError(f'Unsupported PATCHES in {ebuild}')
    return suffixes


def updated_readme(path, current, fallback):
    text = path.read_text(encoding='utf-8')
    if text.count(BEGIN) != 1 or text.count(END) != 1 or text.index(BEGIN) >= text.index(END):
        raise OverlayPolicyError(f'Invalid version markers in {path.name}')
    table = f'{BEGIN}\n{HEADERS[path.name]}\n| --- | --- | --- |\n| {PKG} | {current} | {fallback} |\n{END}'
    return text.split(BEGIN)[0] + table + text.split(END)[1]


def validate_overlay(root):
    package = root / PKG
    entries = []
    expected = set()
    for path in package.glob('*.ebuild'):
        if path.is_symlink() or not path.is_file() or not path.name.startswith('vicinae-'):
            raise OverlayPolicyError(f'Unexpected ebuild: {path}')
        pv = path.stem.removeprefix('vicinae-')
        text = path.read_text()
        commits = COMMIT.findall(text)
        required = {'EAPI=8', 'KEYWORDS="~amd64"', 'IUSE="abi_x86_x32 typescript-extensions"',
                    'NPM_REGISTRY_URI="https://registry.npmjs.org"', '-DWAYLAND_LAYER_SHELL=ON',
                    'typescript-extensions? ( ${NPM_SRC_URI} )"'}
        if (len(commits) != 1 or SOURCE_URI not in text or not required <= set(map(str.strip, text.splitlines()))
                or tuple(read_ebuild_patches(path)) != SUFFIXES):
            raise OverlayPolicyError(f'Unexpected source, Wayland policy or patches: {path.name}')
        entries.append(Package(parse_version(pv), pv, path, commits[0]))
        expected.update(root / p for p in patches(pv))
    entries.sort()
    if not 1 <= len(entries) <= 2:
        raise OverlayPolicyError('Expected one or two stable Vicinae ebuilds')
    files = package / 'files'
    if files.is_symlink() or set(files.iterdir()) != expected:
        raise OverlayPolicyError('Missing or unexpected versioned patches')
    seen = {}
    for path in expected:
        if path.is_symlink() or not path.is_file():
            raise OverlayPolicyError(f'Unsafe patch: {path}')
        suffix = path.name.split('-', 2)[2]
        if seen.setdefault(path.read_bytes(), suffix) != suffix:
            raise OverlayPolicyError('Only copies of the same versioned patch may be identical')
    fallback = entries[0].pv if len(entries) == 2 else '—'
    for name in HEADERS:
        path = root / name
        if path.is_symlink() or path.read_text() != updated_readme(path, entries[-1].pv, fallback):
            raise OverlayPolicyError(f'{name} does not match packaged versions')
    return entries


def rotation_files(root, current, version, commit, packages):
    """Derive the only admissible additions and README edits from trusted inputs."""
    if parse_version(version) <= current.version or not re.fullmatch('[0-9a-f]{40}', commit):
        raise OverlayPolicyError('Invalid rotation target')
    text = current.path.read_text().replace(f'-DVICINAE_GIT_COMMIT_HASH="{current.commit}"',
                                           f'-DVICINAE_GIT_COMMIT_HASH="{commit}"')
    for name, block in zip(('NPM_DISTFILES', 'NPM_SRC_URI'), npm_blocks(packages)):
        text = replace_block(text, name, block)
    expected = {PKG / f'vicinae-{version}.ebuild': text.encode()}
    for old, new in zip(patches(current.pv), patches(version)):
        expected[new] = (root / old).read_bytes()
    for name in HEADERS:
        expected[Path(name)] = updated_readme(root / name, version, current.pv).encode()
    return expected


def rotate(root, state, expected):
    for path, content in expected.items():
        (root / path).write_bytes(content)
    if len(state) == 2:
        state[0].path.unlink()
        for path in patches(state[0].pv):
            (root / path).unlink()
