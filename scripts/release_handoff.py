#!/usr/bin/env python3
"""Shared checks for release candidates and their handoff."""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import subprocess
from pathlib import Path

from overlay_policy import OverlayPolicyError, parse_version, PKG, patches
from npm_distfiles import manifest_hashes

MANIFEST = PKG / "Manifest"
ARCHIVE_LIMIT = 1024 * 1024
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def require(condition: bool, message: str) -> None:
    if not condition:
        raise OverlayPolicyError(message)


def git(root: Path, *args: str, env: dict | None = None, input: bytes | None = None) -> bytes:
    result = subprocess.run(["git", "-C", str(root), *args], env=env, input=input, capture_output=True)
    if result.returncode:
        message = f"Git {args[0]} failed (exit {result.returncode})"
        if env is None and args[0] not in {"fetch", "push", "ls-remote", "clone", "pull", "remote", "config"}:
            output = (result.stdout + b"\n" + result.stderr).decode("utf-8", errors="replace").strip()
            if output:
                message += f": {output}"
        else:
            message += ": authenticated or remote operation; output suppressed"
        raise OverlayPolicyError(message)
    return result.stdout


def verify_checkout(root: Path, sha: str) -> None:
    require(git(root, "rev-parse", "--show-object-format").strip() == b"sha1", "Unsupported overlay object format.")
    require(bool(SHA.fullmatch(sha)), "Invalid base SHA.")
    require(git(root, "rev-parse", "HEAD").decode().strip() == sha, "Checkout differs from base.")
    require(not git(root, "status", "--porcelain", "--untracked-files=all"), "Checkout is not clean.")


def canonical_version(tag: str) -> str:
    require(isinstance(tag, str) and tag.startswith("v"), "Invalid release tag.")
    parse_version(tag[1:])
    return tag[1:]


def ebuild(version: str) -> Path:
    return MANIFEST.parent / f"vicinae-{version}.ebuild"


def distfile(version: str) -> str:
    return f"vicinae-{version}.tar.gz"


def archive_integrity(path: Path) -> dict:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        hashes = {}
        for name in ("blake2b", "sha512"):
            stream.seek(0)
            hashes[name] = hashlib.file_digest(stream, name).hexdigest()
    return {"size": size, **hashes}


def manifest_entries(data: bytes) -> dict[str, str]:
    entries = {}
    for line in data.decode().splitlines():
        fields = line.split()
        require(len(fields) == 7 and fields[0] == "DIST" and fields[1] not in entries
                and re.fullmatch(r"[1-9][0-9]*", fields[2]) is not None
                and fields[3] == "BLAKE2B" and fields[5] == "SHA512"
                and all(re.fullmatch(r"[0-9a-f]{128}", fields[i]) for i in (4, 6)),
                "Invalid Manifest DIST entry.")
        entries[fields[1]] = line
    return entries


def verify_source(entries, version, archive, packages):
    name = distfile(version)
    expected = ["DIST", name, str(archive["size"]), "BLAKE2B", archive["blake2b"], "SHA512", archive["sha512"]]
    require(entries.get(name, "").split() == expected, "Manifest differs from verified archive.")
    prefix = f"vicinae-{version}"
    npm = manifest_hashes(packages, prefix)
    for filename, digest in npm.items():
        require(entries.get(filename, "").split()[-1:] == [digest], f"Manifest differs from lockfile: {filename}")
    return {name, prefix + "-numen-0.8.1.tar.gz", *npm}


def verify_manifest(data, base, candidate, fallback, archive, packages):
    entries = manifest_entries(data)
    names = verify_source(entries, candidate, archive, packages)
    retained = {k: v for k, v in manifest_entries(base).items()
                if k == distfile(fallback) or k.startswith(f"vicinae-{fallback}-")}
    require(set(entries) == names | retained.keys(), "Unexpected Manifest entry set.")
    require(all(entries[k] == v for k, v in retained.items()), "Retained DIST changed.")
    numen = f"vicinae-{fallback}-numen-0.8.1.tar.gz"
    require(distfile(fallback) in retained and numen in retained and
            entries[numen.replace(fallback, candidate, 1)].split()[2:] == retained[numen].split()[2:],
            "Manifest changed pinned numen.")


def verify_candidate_index(root: Path, version: str, entries: list) -> str:
    expected = {(b"M", b"README.md"), (b"M", b"README.en.md"), (b"M", str(MANIFEST).encode())}
    expected.update((b"A", str(p).encode()) for p in [ebuild(version), *patches(version)])
    if len(entries) == 2:
        old = entries[0].pv
        expected.update((b"D", str(p).encode()) for p in [ebuild(old), *patches(old)])
    entries = git(root, "diff", "--cached", "--no-renames", "--name-status", "-z").split(b"\0")
    actual = set(zip(entries[::2], entries[1::2]))
    if entries[-1] != b"" or len(entries) != 2 * len(expected) + 1 or actual != expected:
        missing = sorted(expected - actual)
        unexpected = sorted(actual - expected)
        raise OverlayPolicyError(f"Unexpected staged candidate changes: missing {missing!r}; unexpected {unexpected!r}.")
    git(root, "diff", "--cached", "--check")
    for status, name in expected:
        path = name.decode()
        if status == b"D":
            mode = git(root, "ls-tree", "HEAD", "--", path)
            require(mode.startswith(b"100644 blob "), f"Unexpected base file mode: {path} (D).")
        else:
            mode = git(root, "ls-files", "--stage", "--", path)
            require(mode.startswith(b"100644 "), f"Unexpected staged file mode: {path} ({status.decode()}).")
    return git(root, "write-tree").decode().strip()


def read_artifact(download: Path) -> tuple[dict, bytes]:
    require(stat.S_ISDIR(download.lstat().st_mode), "Artifact download is not a regular directory.")
    paths = {path.name: path for path in download.iterdir()}
    require(set(paths) == {"release.json", "candidate.patch"}, "Unexpected artifact paths.")
    for path in paths.values():
        require(stat.S_ISREG(path.lstat().st_mode) and path.stat().st_size <= ARCHIVE_LIMIT,
                "Invalid artifact file.")
    return json.loads(paths["release.json"].read_bytes(), object_pairs_hook=unique_fields), paths["candidate.patch"].read_bytes()


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "Duplicate artifact metadata field.")
    return fields
