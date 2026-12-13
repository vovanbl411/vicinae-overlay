#!/usr/bin/env python3
"""Prepare and validate one stable release in a disposable workspace."""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zlib
from pathlib import Path

from npm_distfiles import npm_blocks, npm_packages, replace_block
from overlay_policy import (PKG, OverlayPolicyError, parse_version, read_ebuild_patches,
                            rotate, rotation_files, validate_overlay)
from release_handoff import (MANIFEST, archive_integrity, canonical_version, distfile, ebuild, git,
                             manifest_entries, verify_source,
                             require, verify_candidate_index, verify_checkout, verify_manifest)
from watch_release import UPSTREAM, inspect_upstream, resolve_tag

VALIDATIONS = ["upstream", "archive", "packaging-stability", "patches", "npm", "manifest", "pkgcheck"]


def cmake_signatures(source):
    signatures = {"dependencies": set(), "fetched": set(), "options": set(), "install": set(), "build": set()}
    relevant_option = re.compile(r"USE_SYSTEM_|WAYLAND_LAYER_SHELL|TYPESCRIPT_EXTENSIONS|VICINAE_NODE_RUNTIME|INSTALL_NODE_MODULES|AUTO_ENABLE_AUTOSTART")
    for path in sorted(source.rglob("CMakeLists.txt")) + sorted(source.rglob("*.cmake")):
        relpath = path.relative_to(source).as_posix()
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        index = 0
        while index < len(lines):
            line = lines[index]
            match = re.search(r"\b(find_package|pkg_check_modules|find_library|find_program|target_link_libraries|FetchContent_Declare|FetchContent_MakeAvailable|ExternalProject_Add|option|set|install|cmake_minimum_required|project)\s*\(", line, re.I)
            if not match:
                index += 1
                continue
            call = [line.strip()]
            depth = line.count("(") - line.count(")")
            while depth > 0 and index + 1 < len(lines):
                index += 1
                call.append(lines[index].strip())
                depth += lines[index].count("(") - lines[index].count(")")
            normalized = re.sub(r"\s+", " ", " ".join(call))
            function = match.group(1).lower()
            if "catch2" in normalized.lower():
                index += 1
                continue
            if function in {"find_package", "pkg_check_modules", "find_library", "find_program", "target_link_libraries"}:
                signatures["dependencies"].add(f"{relpath}:{normalized}")
            elif function in {"fetchcontent_declare", "fetchcontent_makeavailable", "externalproject_add"}:
                signatures["fetched"].add(f"{relpath}:{normalized}")
            elif function == "install":
                signatures["install"].add(f"{relpath}:{normalized}")
            elif function in {"cmake_minimum_required", "project"}:
                if relpath == "CMakeLists.txt":
                    signatures["build"].add(f"{relpath}:{normalized}")
            elif relevant_option.search(normalized):
                signatures["options"].add(f"{relpath}:{normalized}")
            index += 1
    return {key: tuple(sorted(value)) for key, value in signatures.items()}


def npm_method_signature(source):
    signatures = {}
    for relative in ("src/typescript/api/package.json", "src/typescript/extension-manager/package.json"):
        try:
            data = json.loads((source / relative).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as error:
            raise OverlayPolicyError(f"stop condition: cannot read npm preparation input {relative}: {error}") from error
        scripts = data.get("scripts", {})
        signatures[relative] = {
            "packageManager": data.get("packageManager"),
            "workspaces": data.get("workspaces"),
            "lifecycle": {name: scripts.get(name) for name in ("preinstall", "install", "postinstall", "prepare")},
        }
    return signatures


def license_files(source):
    files = []
    for path in source.rglob("*"):
        if path.is_file() and path.name.lower() in {"license", "license.md", "license.txt", "copying", "copying.md", "copying.txt"}:
            files.append((path.relative_to(source).as_posix(), path.read_bytes()))
    return tuple(sorted(files))


def validate_packaging_stability(old_source, new_source):
    if not (old_source / "CMakeLists.txt").is_file() or not (new_source / "CMakeLists.txt").is_file():
        raise OverlayPolicyError("stop condition: upstream CMake build entry point changed")
    old = cmake_signatures(old_source)
    new = cmake_signatures(new_source)
    labels = {
        "dependencies": "system dependency declarations changed (find_package/pkg_check_modules)",
        "fetched": "upstream pinned or fetched dependency declarations changed (including numen)",
        "options": "CMake packaging or USE mapping options changed",
        "install": "CMake install layout or packaging declarations changed",
        "build": "CMake build requirements or project declaration changed",
    }
    for kind, message in labels.items():
        if old[kind] != new[kind]:
            raise OverlayPolicyError(f"stop condition: {message}; manual packaging review is required")
    if license_files(old_source) != license_files(new_source):
        raise OverlayPolicyError("stop condition: upstream license files changed; manual license review is required")
    if npm_method_signature(old_source) != npm_method_signature(new_source):
        raise OverlayPolicyError("stop condition: npm install method or lifecycle requirements changed")
    for relative in ("src/typescript/api/package-lock.json", "src/typescript/extension-manager/package-lock.json"):
        if not (new_source / relative).is_file():
            raise OverlayPolicyError(f"stop condition: npm preparation inputs changed; missing {relative}")


def apply_patches(source, package_dir, ebuild):
    for suffix in read_ebuild_patches(ebuild):
        patch = package_dir / "files" / f"{ebuild.stem}-{suffix}"
        if not patch.is_file():
            raise OverlayPolicyError(f"ebuild patch file is missing: {patch}")
        result = subprocess.run(
            ["patch", "--batch", "--forward", "--fuzz=0", "-p1", "-d", str(source)],
            input=patch.read_bytes(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            check=False,
        )
        if result.returncode:
            raise OverlayPolicyError(
                f"stop condition: patch {patch.name} does not apply cleanly to candidate sources\n"
                + result.stdout.decode(errors="replace")
            )


def verify_git_archive(path: Path, commit: str) -> None:
    """Read the whole gzip and tar before accepting Git's early commit-ID result."""
    try:
        with tempfile.TemporaryFile() as tar, gzip.open(path, "rb") as compressed:
            shutil.copyfileobj(compressed, tar)
            tar.seek(0)
            with tarfile.open(fileobj=tar, mode="r:") as archive:
                initial_comment = archive.pax_headers.get("comment")
                for _member in archive:
                    pass
                final_comment = archive.pax_headers.get("comment")
                tar.seek(archive.offset)
                # tarfile can stop at an invalid header or EOF. Require the tar
                # terminator and zero-only padding beyond the last parsed member.
                if tar.read(1024) != bytes(1024) or any(
                    any(block) for block in iter(lambda: tar.read(65536), b"")
                ):
                    raise OverlayPolicyError("Source tar is incomplete or has invalid trailing data.")
            tar.seek(0)
            # Git intentionally reads only a prefix. A seekable file avoids SIGPIPE.
            result = subprocess.run(
                ["git", "get-tar-commit-id"], stdin=tar, capture_output=True, check=False
            )
    except (EOFError, OSError, tarfile.TarError, zlib.error) as error:
        raise OverlayPolicyError("Source gzip/tar integrity check failed.") from error
    if (
        result.returncode or result.stdout != (commit + "\n").encode("ascii")
        or initial_comment != commit or final_comment != commit
    ):
        raise OverlayPolicyError("Source tar commit ID is missing, malformed or different from discovery.")


def source_url(tag: str) -> str:
    return f"https://github.com/{UPSTREAM}/archive/refs/tags/{tag}.tar.gz"


def download_source(tag: str, commit: str, path: Path) -> dict:
    url = source_url(tag)
    result = subprocess.run(["curl", "--disable", "--fail", "--silent", "--show-error", "--location",
                             "--max-redirs", "3", "--proto", "=https", "--proto-redir", "=https",
                             "--max-time", "180", "--max-filesize", "104857600", "--output", str(path), "--write-out", "%{url_effective}", url],
                            check=True, capture_output=True, text=True)
    require(result.stdout in {url, f"https://codeload.github.com/{UPSTREAM}/tar.gz/refs/tags/{tag}",
                              f"https://codeload.github.com/{UPSTREAM}/tar.gz/{tag}"}, "Unexpected archive URL.")
    verify_git_archive(path, commit)
    return archive_integrity(path)


def extract_source(path, destination, version):
    with tarfile.open(path, 'r:gz') as archive:
        prefix = f'vicinae-{version}'
        for member in archive:
            if (member.name.split('/', 1)[0] != prefix or '..' in Path(member.name).parts
                    or not (member.isdir() or member.isfile() or member.issym())):
                raise OverlayPolicyError(f'Unexpected archive member: {member.name}')
        archive.extractall(destination, filter='data')
    return destination / prefix


def check_package(root, package, temp, entries):
    path = temp / distfile(package.pv)
    integrity = download_source('v' + package.pv, package.commit, path)
    source = extract_source(path, temp, package.pv)
    packages = npm_packages(source)
    text = package.path.read_text()
    for name, block in zip(('NPM_DISTFILES', 'NPM_SRC_URI'), npm_blocks(packages)):
        require(replace_block(text, name, block) == text, f'{package.pv}: {name} differs from lockfiles.')
    names = verify_source(entries, package.pv, integrity, packages)
    print(f'{package.pv}: archive commit and hashes verified; {len(packages)} npm distfiles.')
    return source, names


def check_repository(root):
    state = validate_overlay(root)
    entries = manifest_entries((root / MANIFEST).read_bytes())
    names = set()
    with tempfile.TemporaryDirectory() as temp:
        for package in state:
            source, expected = check_package(root, package, Path(temp), entries)
            names.update(expected)
            apply_patches(source, root / PKG, package.path)
            print(f'{package.pv}: PATCHES apply without fuzz.')
    require(names == entries.keys(), 'Unexpected Manifest contents.')


def validate_candidate(workspace: Path, distdir: Path) -> None:
    # Do not pass the GitHub token or runner credentials to package tools.
    env = {key: os.environ[key] for key in ("PATH", "HOME", "USER", "LANG", "LC_ALL", "TMPDIR", "PYTHONDONTWRITEBYTECODE") if key in os.environ}
    subprocess.run(["pmaint", "sync", "--import-masters", "."], cwd=workspace, env=env, check=True)
    subprocess.run(["pkgdev", "manifest", "--force", "--distdir", str(distdir), "gui-apps/vicinae"], cwd=workspace, env=env, check=True)
    subprocess.run(["pkgcheck", "scan", "--exit=error,warning,-DuplicateFiles", "gui-apps/vicinae"],
                   cwd=workspace, env=env, check=True)


def prepare(root: Path, tag: str, commit: str, tag_object: str, dry_run: bool, env: dict) -> None:
    base = env["GITHUB_SHA"]
    verify_checkout(root, base)
    version = canonical_version(tag)
    state = validate_overlay(root)
    current = state[-1].pv
    require(parse_version(version) > parse_version(current), "Release is not newer than the packaged version.")
    require(not tag_object or bool(commit), "Tag object requires an expected commit.")
    if "/release-watcher.yml@" in env.get("GITHUB_WORKFLOW_REF", ""):
        require(bool(commit), "Watcher must provide the expected commit.")
    source = inspect_upstream(tag, current, commit, tag_object)
    require(source["previous_commit_sha"] == state[-1].commit, "Current tag differs from packaged commit.")
    print(f"Candidate {tag} at {source['target_commit_sha']}; retain {current}")
    if dry_run:
        with Path(env["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            print(f"Dry-run: retain {current}, add {version}.", file=summary)
            print("Source archive, Gentoo validation, artifact and Publish: not run.", file=summary)
        return
    temp = Path(env["RUNNER_TEMP"])
    workspace = temp / "vicinae-overlay"
    # Check out the verified local commit without carrying the checkout's remote or credentials.
    subprocess.run(["git", "clone", "--no-local", "--no-checkout", str(root.resolve()), str(workspace)],
                   check=True, capture_output=True)
    git(workspace, "remote", "remove", "origin")
    git(workspace, "checkout", "--detach", base)
    verify_checkout(workspace, base)
    distdir = temp / "vicinae-distfiles"
    distdir.mkdir()
    base_manifest = (root / MANIFEST).read_bytes()
    old_source, _ = check_package(root, state[-1], temp, manifest_entries(base_manifest))
    path = distdir / distfile(version)
    integrity = download_source(tag, source["target_commit_sha"], path)
    candidate = extract_source(path, temp, version)
    print(f"Checking packaging compatibility: {current} -> {version}", flush=True)
    validate_packaging_stability(old_source, candidate)
    packages = npm_packages(candidate)
    expected = rotation_files(root, state[-1], version, source["target_commit_sha"], packages)
    rotate(workspace, validate_overlay(workspace), expected)
    apply_patches(candidate, workspace / PKG, workspace / ebuild(version))
    require(npm_packages(candidate) == packages, "Patches changed npm inputs.")
    git(workspace, "add", "-A", "--", ".", ":(exclude)metadata/md5-cache/**")
    rotation_tree = git(workspace, "write-tree").decode().strip()
    print("Validating Manifest and package metadata with pkgdev and pkgcheck", flush=True)
    validate_candidate(workspace, distdir)
    latest = resolve_tag(tag)
    require(all(latest[k] == source[k] for k in ("target_commit_sha", "tag_object_sha")), "Upstream tag moved.")
    require(archive_integrity(path) == integrity, "Distfile changed during pkgcore checks.")
    verify_manifest((workspace / MANIFEST).read_bytes(), base_manifest, version, current, integrity, packages)
    # Validation may create metadata cache, but must not change the prepared files.
    for options in ((), ("--cached", rotation_tree)):
        changes = git(workspace, "diff", "--no-renames", "--name-status", "-z", *options, "--", ".",
                      ":(exclude)gui-apps/vicinae/Manifest", ":(exclude)metadata/md5-cache/**")
        if changes:
            entries = changes.split(b"\0")[:-1]
            raise OverlayPolicyError(f"Validation changed prepared paths and operations: {entries!r}.")
    git(workspace, "add", "-A", "--", ".", ":(exclude)metadata/md5-cache/**")
    tree = verify_candidate_index(workspace, version, state)
    validate_overlay(workspace)
    evidence = {"base": base, "tree": tree, "run": env["GITHUB_RUN_ID"],
                "attempt": env["GITHUB_RUN_ATTEMPT"], "tag": tag, "source": source,
                "archive": integrity, "checks": VALIDATIONS}
    handoff = temp / "release-handoff"
    handoff.mkdir()
    (handoff / "release.json").write_text(json.dumps(evidence, indent=2) + "\n")
    (handoff / "candidate.patch").write_bytes(git(workspace, "diff", "--cached", "--binary", "--full-index", "--no-renames", "--no-ext-diff", "--no-textconv"))
    with Path(env["GITHUB_STEP_SUMMARY"]).open("a") as summary:
        summary.write(f"\nSource, rotation, Manifest, compatibility, patches, npm and pkgcheck: passed.\n\n```json\n{json.dumps(evidence, indent=2)}\n```\n")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--release-tag")
    mode.add_argument("--check-repository", action="store_true")
    parser.add_argument("--commit", default="")
    parser.add_argument("--tag-object", default="")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    try:
        if args.check_repository:
            check_repository(args.repository_root)
            return 0
        prepare(args.repository_root, args.release_tag, args.commit, args.tag_object, args.dry_run, dict(os.environ))
        return 0
    except (OverlayPolicyError, OSError, ValueError, KeyError, TypeError, tarfile.TarError, subprocess.SubprocessError) as error:
        print(f"Prepare failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
