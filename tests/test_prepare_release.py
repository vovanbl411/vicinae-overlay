import gzip
import io
import json
import os
import tarfile
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import prepare_release as prepare
from overlay_policy import HEADERS, PKG, SOURCE_URI, SUFFIXES, OverlayPolicyError, updated_readme
from npm_distfiles import npm_blocks
from prepare_release import apply_patches, validate_packaging_stability
from release_handoff import MANIFEST, archive_integrity, git
from test_release_handoff import PACKAGES, dist_line

COMMIT = 'a' * 40
TAG_OBJECT = 'b' * 40


def source_evidence():
    return {'tag': 'v5.7.0', 'target_commit_sha': COMMIT, 'tag_object_sha': TAG_OBJECT,
            'previous_commit_sha': 'c' * 40}


def download(tag, commit, path):
    path.write_bytes(archive_bytes(tag[1:]))
    return archive_integrity(path)


def archive_bytes(pv):
    lock = {"lockfileVersion": 3, "packages": {"example": {
        "resolved": next(iter(PACKAGES)), "integrity": "sha512-" + "A" * 86 + "=="}}}
    files = {"CMakeLists.txt": "project(vicinae)\n", "file": "before\n"}
    for name in ("api", "extension-manager"):
        files[f"src/typescript/{name}/package.json"] = "{}"
        files[f"src/typescript/{name}/package-lock.json"] = json.dumps(lock)
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w') as archive:
        for name, text in files.items():
            info = tarfile.TarInfo(f'vicinae-{pv}/{name}')
            info.size = len(text)
            archive.addfile(info, io.BytesIO(text.encode()))
    return gzip.compress(buf.getvalue(), mtime=0)


def copy_overlay(root, versions=('5.5.0', '5.6.0')):
    package = root / PKG
    (package / 'files').mkdir(parents=True)
    manifest = b''
    for pv in versions:
        name = f'vicinae-{pv}'
        names, urls = npm_blocks(PACKAGES)
        text = f'''EAPI=8
{SOURCE_URI}
NPM_REGISTRY_URI="https://registry.npmjs.org"
NPM_DISTFILES="
{names}
"
NPM_SRC_URI="
{urls}
"
SRC_URI+="
    typescript-extensions? ( ${{NPM_SRC_URI}} )"
KEYWORDS="~amd64"
IUSE="abi_x86_x32 typescript-extensions"
PATCHES=(
    "${{FILESDIR}}/${{P}}-wayland-only.patch"
    "${{FILESDIR}}/${{P}}-destdir-install.patch"
)
-DVICINAE_GIT_COMMIT_HASH="{'c' * 40}"
-DWAYLAND_LAYER_SHELL=ON
'''
        (package / (name + '.ebuild')).write_text(text)
        for suffix, old, new in zip(SUFFIXES, ('before', 'middle'), ('middle', 'after')):
            (package / 'files' / f'{name}-{suffix}').write_text(
                f'--- a/file\n+++ b/file\n@@ -1 +1 @@\n-{old}\n+{new}\n')
        import hashlib
        data = archive_bytes(pv)
        manifest += dist_line(pv, {'size': len(data), 'blake2b': hashlib.blake2b(data).hexdigest(),
                                   'sha512': hashlib.sha512(data).hexdigest()})
    (root / MANIFEST).write_bytes(manifest)
    for name in HEADERS:
        path = root / name
        path.write_text('<!-- vicinae-versions:start -->\n<!-- vicinae-versions:end -->\n')
        path.write_text(updated_readme(path, versions[-1], versions[0] if len(versions) == 2 else '—'))
    git(root, 'init', '--object-format=sha1', '-q')
    git(root, 'add', '-A')
    git(root, '-c', 'user.name=test', '-c', 'user.email=test@example.invalid', 'commit', '-qm', 'base')
    return git(root, 'rev-parse', 'HEAD').decode().strip()


class PrepareTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'base'
        self.env = {'GITHUB_SHA': copy_overlay(self.root), 'RUNNER_TEMP': tmp.name,
                    'GITHUB_STEP_SUMMARY': tmp.name + '/summary', 'GITHUB_RUN_ID': '1', 'GITHUB_RUN_ATTEMPT': '1'}

    def test_dry_run_and_downgrade(self):
        with patch.object(prepare, 'inspect_upstream', return_value=source_evidence()), \
             patch.object(prepare, 'download_source') as download:
            prepare.prepare(self.root, 'v5.7.0', COMMIT, TAG_OBJECT, True, self.env)
            with self.assertRaises(OverlayPolicyError):
                prepare.prepare(self.root, 'v5.6.0', COMMIT, TAG_OBJECT, False, self.env)
            download.assert_not_called()
        self.assertEqual(git(self.root, 'status', '--porcelain'), b'')
        self.assertFalse((self.root.parent / 'release-handoff').exists())

    def test_gentoo_failure_blocks_handoff(self):
        with patch.object(prepare, 'inspect_upstream', return_value=source_evidence()), \
             patch.object(prepare, 'download_source', side_effect=download), \
             patch.object(prepare, 'validate_candidate', side_effect=subprocess.CalledProcessError(1, 'pkgcheck')), \
             self.assertRaises(subprocess.CalledProcessError):
            prepare.prepare(self.root, 'v5.7.0', COMMIT, TAG_OBJECT, False, self.env)
        self.assertFalse((self.root.parent / 'release-handoff').exists())

    def test_gentoo_checks_are_isolated(self):
        with patch.dict(os.environ, GH_TOKEN='fixture'), patch.object(subprocess, 'check_output', return_value='volume'), \
             patch.object(subprocess, 'run') as run:
            prepare.validate_candidate(self.root, self.root.parent)
        commands = [call.args[0] for call in run.call_args_list]
        for call in run.call_args_list:
            self.assertNotIn('GH_TOKEN', call.kwargs['env'])
            self.assertTrue(call.kwargs['check'])
        self.assertEqual(commands[1][:2], ['pkgdev', 'manifest'])
        self.assertEqual(commands[2][-2:], ['--exit=error,warning,-DuplicateFiles', str(PKG)])

    def test_incompatible_patch_stops_without_fuzz(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            package = root / "gui-apps/vicinae"
            (source / "src").mkdir(parents=True)
            (package / "files").mkdir(parents=True)
            (source / "src/file.txt").write_text("candidate content\n", encoding="utf-8")
            ebuild = package / "vicinae-0.30.0.ebuild"
            ebuild.write_text('PATCHES=(\n "${FILESDIR}/${P}-change.patch"\n)\n', encoding="utf-8")
            (package / "files/vicinae-0.30.0-change.patch").write_text(
                "--- a/src/file.txt\n+++ b/src/file.txt\n@@ -1 +1 @@\n-old content\n+patched\n",
                encoding="utf-8",
            )
            with self.assertRaisesRegex(OverlayPolicyError, "does not apply cleanly"):
                apply_patches(source, package, ebuild)

    def test_changed_pinned_dependency_stops_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = root / "old"
            new = root / "new"
            for source, version in ((old, "0.8.1"), (new, "0.9.0")):
                source.mkdir(parents=True)
                (source / "CMakeLists.txt").write_text(
                    "cmake_minimum_required(VERSION 3.16)\nproject(vicinae VERSION 1.0.0 LANGUAGES C CXX)\n",
                    encoding="utf-8",
                )
                (source / "src/server").mkdir(parents=True)
                (source / "src/server/CMakeLists.txt").write_text(
                    f"FetchContent_Declare(numen GIT_TAG v{version})\n", encoding="utf-8"
                )
                (source / "src/typescript/api").mkdir(parents=True)
                (source / "src/typescript/extension-manager").mkdir(parents=True)
                (source / "src/typescript/api/package-lock.json").write_text("{}", encoding="utf-8")
                (source / "src/typescript/extension-manager/package-lock.json").write_text("{}", encoding="utf-8")
                for package in ("api", "extension-manager"):
                    (source / f"src/typescript/{package}/package.json").write_text(
                        '{"scripts":{"install":"node install.js"}}', encoding="utf-8"
                    )
            with self.assertRaisesRegex(OverlayPolicyError, "pinned or fetched dependency declarations changed"):
                validate_packaging_stability(old, new)

    def test_changed_npm_lifecycle_stops_preparation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            old = root / "old"
            new = root / "new"
            for source in (old, new):
                source.mkdir(parents=True)
                (source / "CMakeLists.txt").write_text(
                    "cmake_minimum_required(VERSION 3.16)\nproject(vicinae VERSION 1.0.0 LANGUAGES C CXX)\n",
                    encoding="utf-8",
                )
                (source / "src/typescript/api").mkdir(parents=True)
                (source / "src/typescript/extension-manager").mkdir(parents=True)
                (source / "src/typescript/api/package-lock.json").write_text("{}", encoding="utf-8")
                (source / "src/typescript/extension-manager/package-lock.json").write_text("{}", encoding="utf-8")
                (source / "src/server").mkdir(parents=True)
                (source / "src/server/CMakeLists.txt").write_text("", encoding="utf-8")
            for package in ("api", "extension-manager"):
                (old / f"src/typescript/{package}/package.json").write_text('{"scripts":{}}', encoding="utf-8")
                (new / f"src/typescript/{package}/package.json").write_text(
                    '{"scripts":{"prepare":"node prepare.js"}}', encoding="utf-8"
                )
            with self.assertRaisesRegex(OverlayPolicyError, "npm install method or lifecycle"):
                validate_packaging_stability(old, new)


if __name__ == "__main__":
    unittest.main()
