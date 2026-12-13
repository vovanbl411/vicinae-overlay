#!/usr/bin/env python3
"""Discover a stable upstream release and report its immutable Git identity."""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

from overlay_policy import OverlayPolicyError, parse_version, validate_overlay

UPSTREAM = "vicinaehq/vicinae"
SHA = re.compile(r"[0-9a-f]{40}")
REPOSITORY = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")


def gh_api(endpoint: str, *fields: str, paginate: bool = False) -> object:
    """Run a read-only GitHub API request and reject errors or invalid JSON."""
    command = ["gh", "api", "--method", "GET", endpoint]
    if paginate:
        command.extend(("--paginate", "--slurp"))
    for field in fields:
        command.extend(("-f", field))
    try:
        result = subprocess.run(command, check=True, capture_output=True, text=True, timeout=30)
        return json.loads(result.stdout)
    except subprocess.CalledProcessError as error:
        raise ValueError(f"gh API request failed for {endpoint}: {error.stderr.strip()}") from error
    except (OSError, subprocess.TimeoutExpired, ValueError) as error:
        raise ValueError(f"gh API request failed for {endpoint}: {error}") from error


def resolve_tag(tag: str) -> dict:
    """Resolve a lightweight or annotated Vicinae release tag."""
    ref = gh_api(f"repos/{UPSTREAM}/git/ref/tags/{tag}")
    if not isinstance(ref, dict) or ref.get("ref") != f"refs/tags/{tag}" or not isinstance(ref.get("object"), dict):
        raise ValueError("Upstream tag ref response is invalid.")
    obj = ref["object"]
    sha = obj.get("sha")
    if not isinstance(sha, str) or SHA.fullmatch(sha) is None:
        raise ValueError("Upstream tag SHA is invalid.")
    tag_sha = None
    for _ in range(7):
        if obj.get("type") != "tag":
            break
        if tag_sha is None:
            tag_sha = sha
        annotated = gh_api(f"repos/{UPSTREAM}/git/tags/{sha}")
        if (not isinstance(annotated, dict) or annotated.get("sha") != sha
                or (sha == tag_sha and annotated.get("tag") != tag) or not isinstance(annotated.get("object"), dict)):
            raise ValueError("Upstream annotated tag response is invalid.")
        obj = annotated["object"]
        sha = obj.get("sha")
        if not isinstance(sha, str) or not SHA.fullmatch(sha):
            raise ValueError("Invalid upstream object SHA.")
    if obj.get("type") != "commit" or not isinstance(sha, str) or SHA.fullmatch(sha) is None:
        raise ValueError("Upstream tag does not identify a commit.")

    return {"tag_object_sha": tag_sha, "target_commit_sha": sha}


def listing(endpoint, *fields):
    pages = gh_api(endpoint, *fields, "per_page=100", paginate=True)
    if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
        raise ValueError(f"Incomplete listing for {endpoint}.")
    return [item for page in pages for item in page]


def latest_stable():
    release = gh_api(f"repos/{UPSTREAM}/releases/latest")
    tag = release["tag_name"]
    if release.get("draft") is not False or release.get("prerelease") is not False or not tag.startswith("v"):
        raise OverlayPolicyError("Expected a published stable vX.Y.Z release.")
    parse_version(tag[1:])
    return tag


def inspect_upstream(tag, current, commit, tag_object):
    if latest_stable() != tag:
        raise OverlayPolicyError("Requested release is not the latest stable release.")
    identity = resolve_tag(tag)
    if commit and (commit != identity["target_commit_sha"] or tag_object != (identity["tag_object_sha"] or "")):
        raise OverlayPolicyError("Upstream tag moved.")
    previous = resolve_tag("v" + current)["target_commit_sha"]
    return {"tag": tag, "target_commit_sha": identity["target_commit_sha"],
            "tag_object_sha": identity["tag_object_sha"], "previous_commit_sha": previous}


def watch(root: Path, repository: str, *, dry_run: bool) -> dict:
    if REPOSITORY.fullmatch(repository) is None:
        raise ValueError("GITHUB_REPOSITORY has an invalid format.")
    current = validate_overlay(root)[-1]
    tag = latest_stable()
    result = {"packaged_version": current.pv, "release": {}}
    identity = resolve_tag(tag)
    result["release"] = {"tag": tag, "url": f"https://github.com/{UPSTREAM}/releases/tag/{tag}",
                         "tag_object_sha": identity["tag_object_sha"], "target_commit_sha": identity["target_commit_sha"]}
    if parse_version(tag[1:]) <= current.version:
        result["outcome"] = "up-to-date"
        return result
    pulls = listing(f"repos/{repository}/pulls", "state=open")
    if any(p["head"]["ref"].startswith("automation/vicinae-") or
           p["title"] == f"[release-bump] vicinae {tag}" for p in pulls):
        result["outcome"] = "already-reported"
        return result
    branches = listing(f"repos/{repository}/branches")
    if any(b["name"].startswith("automation/vicinae-") for b in branches):
        raise OverlayPolicyError("Automation branch without an open PR; inspect before retrying Publish.")
    result["outcome"] = "dry-run" if dry_run else "release-available"
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--result-json", type=Path, required=True)
    parser.add_argument("--github-output", type=Path)
    parser.add_argument("--summary", type=Path)
    args = parser.parse_args()
    try:
        result = watch(args.repository_root, os.environ.get("GITHUB_REPOSITORY", ""), dry_run=args.dry_run)
        args.result_json.write_text(json.dumps(result, sort_keys=True) + "\n", encoding="utf-8")
        outcome, release = result["outcome"], result["release"]
        if args.github_output:
            with args.github_output.open("a", encoding="utf-8") as output:
                output.write(f"has_update={str(outcome in {'release-available', 'dry-run'}).lower()}\noutcome={outcome}\nrelease_tag={release['tag']}\n"
                             f"target_commit_sha={release['target_commit_sha']}\ntag_object_sha={release['tag_object_sha'] or ''}\n")
        if args.summary:
            with args.summary.open("a", encoding="utf-8") as summary:
                summary.write(f"## Vicinae release watcher\n\n- Packaged version: `{result['packaged_version']}`\n- Latest release: [`{release['tag']}`]({release['url']})\n- Target commit: `{release['target_commit_sha']}`\n- Result: `{outcome}`\n")
        print(f"Watcher result: {outcome}.")
        return 0
    except (OverlayPolicyError, ValueError, OSError, TypeError, KeyError, SyntaxError) as error:
        print(f"Watcher error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
