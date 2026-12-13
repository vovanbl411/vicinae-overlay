#!/usr/bin/env python3
"""Publish the verified rotation using Git and GitHub CLI."""
from __future__ import annotations

import argparse
import base64
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

from npm_distfiles import npm_packages
from overlay_policy import OverlayPolicyError, parse_version, rotation_files, validate_overlay
from prepare_release import VALIDATIONS, download_source, extract_source, source_url
from release_handoff import (MANIFEST, SHA, DIGEST, canonical_version, git, read_artifact,
                             require, verify_candidate_index, verify_checkout, verify_manifest)
from watch_release import UPSTREAM, gh_api, inspect_upstream, resolve_tag

REPOSITORY = "vovanbl411/vicinae-overlay"
REMOTE_URL = f"https://github.com/{REPOSITORY}.git"
MAIN_REF = "refs/heads/main"
WORKFLOW_REFS = {f"{REPOSITORY}/.github/workflows/{name}@{MAIN_REF}"
                 for name in ("release-watcher.yml", "release-update.yml")}


def verify_origin(root: Path, remote_url: str, git_env: dict[str, str] | None) -> None:
    allowed = {remote_url}
    if remote_url == REMOTE_URL:
        allowed.add(REMOTE_URL.removesuffix(".git"))
    configured = git(
        root, "config", "--get-regexp", r"^remote\.origin\.(url|pushurl)$", env=git_env
    ).decode("utf-8").splitlines()
    fetch = [line.removeprefix("remote.origin.url ") for line in configured
             if line.startswith("remote.origin.url ")]
    push = [line.removeprefix("remote.origin.pushurl ") for line in configured
            if line.startswith("remote.origin.pushurl ")]
    if len(fetch) != 1 or fetch[0] not in allowed or len(push) > 1 or any(url not in allowed for url in push):
        raise OverlayPolicyError("Origin is not the intended release publication remote.")
    for args in (("get-url", "--all", "origin"), ("get-url", "--push", "--all", "origin")):
        urls = git(root, "remote", *args, env=git_env).decode("utf-8").splitlines()
        if len(urls) != 1 or urls[0] not in allowed:
            raise OverlayPolicyError("Origin is not the intended release publication remote.")


def remote_ref(root: Path, ref: str, git_env: dict[str, str] | None) -> str | None:
    result = git(root, "ls-remote", "--refs", "origin", ref, env=git_env)
    if not result:
        return None
    match = re.fullmatch(rb"([0-9a-f]{40})\t" + re.escape(ref.encode()) + rb"\n", result)
    if not match:
        raise OverlayPolicyError(f"Remote returned inconclusive state for {ref}.")
    return match[1].decode("ascii")


def verify_remote_base(root: Path, base: str, git_env: dict[str, str] | None) -> None:
    if remote_ref(root, MAIN_REF, git_env) != base:
        raise OverlayPolicyError("Remote main differs from the validated handoff base.")


def authenticated_git_environment(token: str) -> dict[str, str]:
    credentials = base64.b64encode(f"x-access-token:{token}".encode()).decode("ascii")
    return {
        **os.environ,
        "LC_ALL": "C",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "http.https://github.com/.extraheader",
        "GIT_CONFIG_VALUE_0": f"Authorization: Basic {credentials}",
    }


def positive_id(value: str) -> bool:
    return re.fullmatch(r"[1-9][0-9]*", value) is not None


def publication_preflight(root: Path, env: dict, git_env: dict) -> None:
    require(env.get("GITHUB_REPOSITORY") == REPOSITORY and env.get("GITHUB_REF") == MAIN_REF
            and env.get("GITHUB_WORKFLOW_REF") in WORKFLOW_REFS
            and env.get("GITHUB_EVENT_NAME") in {"schedule", "workflow_dispatch"}
            and env.get("DRY_RUN") == "false" and env.get("PREPARE_RESULT") == "success",
            "Untrusted publication context or unsuccessful Prepare.")
    verify_checkout(root, env["GITHUB_SHA"])
    verify_origin(root, REMOTE_URL, git_env)
    verify_remote_base(root, env["GITHUB_SHA"], git_env)
    run, attempt, current = (env[key] for key in ("GITHUB_RUN_ID", "PREPARE_ATTEMPT", "GITHUB_RUN_ATTEMPT"))
    artifact_id, digest = env["ARTIFACT_ID"], env["ARTIFACT_DIGEST"]
    require(all(positive_id(value) for value in (run, attempt, current, artifact_id))
            and int(attempt) <= int(current) and DIGEST.fullmatch(digest) is not None,
            "Invalid Prepare attempt or artifact identity.")
    # The original successful Prepare may belong to an earlier attempt of this run.
    result = gh_api(f"repos/{REPOSITORY}/actions/runs/{run}/attempts/{attempt}/jobs", "per_page=100")
    require(isinstance(result, dict) and isinstance(result.get("jobs"), list)
            and result.get("total_count") == len(result["jobs"]), "Incomplete Prepare job listing.")
    jobs = [job for job in result["jobs"] if job.get("name") in {"Prepare", "Update / Prepare"}]
    require(len(jobs) == 1 and jobs[0].get("conclusion") == "success"
            and jobs[0].get("head_sha") == env["GITHUB_SHA"]
            and str(jobs[0].get("run_id")) == run and str(jobs[0].get("run_attempt")) == attempt, "Original Prepare is not confirmed successful.")
    artifact = gh_api(f"repos/{REPOSITORY}/actions/artifacts/{artifact_id}")
    origin = artifact.get("workflow_run") if isinstance(artifact, dict) else None
    require(isinstance(origin, dict) and str(origin.get("id")) == run
            and origin.get("head_sha") == env["GITHUB_SHA"] and origin.get("head_branch") == "main"
            and str(artifact.get("id")) == artifact_id
            and artifact.get("name") == f"release-handoff-{run}-{attempt}"
            and artifact.get("expired") is False and artifact.get("digest") == f"sha256:{digest}",
            "Artifact does not belong to the successful Prepare attempt.")


def stage_candidate(root: Path, evidence: dict, patch: bytes, env: dict) -> tuple[str, str]:
    fields = {"base", "tree", "run", "attempt", "tag", "source", "archive", "checks"}
    require(isinstance(evidence, dict) and set(evidence) == fields and evidence["checks"] == VALIDATIONS,
            "Invalid candidate evidence.")
    require((evidence["base"], evidence["run"], evidence["attempt"]) ==
            (env["GITHUB_SHA"], env["GITHUB_RUN_ID"], env["PREPARE_ATTEMPT"]), "Candidate identity mismatch.")
    tag = evidence["tag"]
    version = canonical_version(tag)
    require(tag == env["RELEASE_TAG"], "Unexpected release tag.")
    source = evidence["source"]
    require(isinstance(source, dict) and source.get("tag") == tag
            and isinstance(source.get("target_commit_sha"), str) and SHA.fullmatch(source["target_commit_sha"])
            and (source.get("tag_object_sha") is None or
                 isinstance(source["tag_object_sha"], str) and SHA.fullmatch(source["tag_object_sha"])),
            "Invalid source identity.")
    require(isinstance(evidence["tree"], str) and SHA.fullmatch(evidence["tree"]), "Invalid candidate tree.")
    verify_checkout(root, env["GITHUB_SHA"])
    state = validate_overlay(root)
    current = state[-1]
    require(parse_version(version) > current.version, "Candidate is not newer than the base.")
    observed = inspect_upstream(tag, current.pv, source["target_commit_sha"], source["tag_object_sha"] or "")
    require(observed == source and observed["previous_commit_sha"] == current.commit, "Source evidence changed after Prepare.")
    with tempfile.TemporaryDirectory() as temp:
        path = Path(temp) / "archive.tar.gz"
        archive = download_source(tag, source["target_commit_sha"], path)
        require(archive == evidence["archive"], "Archive differs from Prepare.")
        packages = npm_packages(extract_source(path, Path(temp), version))
    latest = resolve_tag(tag)
    require(all(latest[k] == source[k] for k in ("target_commit_sha", "tag_object_sha")), "Upstream tag moved.")
    base_manifest = (root / MANIFEST).read_bytes()
    expected = rotation_files(root, current, version, source["target_commit_sha"], packages)
    git(root, "apply", "--index", "--whitespace=error", "-", input=patch)
    tree = verify_candidate_index(root, version, state)
    require(tree == evidence["tree"], "Candidate tree differs from Prepare.")
    for path, content in expected.items():
        require((root / path).read_bytes() == content, f"Unexpected rotation content: {path}.")
    verify_manifest((root / MANIFEST).read_bytes(), base_manifest, version, current.pv, archive, packages)
    validate_overlay(root)
    return tag, tree


def pull_requests(branch: str, title: str) -> tuple[list, list]:
    # gh paginates the real REST collection; no search-index lag or custom HTTP client.
    def list_pulls(*fields: str) -> list:
        pages = gh_api(f"repos/{REPOSITORY}/pulls", "per_page=100", *fields, paginate=True)
        require(isinstance(pages, list) and pages and all(isinstance(page, list) for page in pages), "Incomplete PR listing.")
        return [pull for page in pages for pull in page]
    exact = list_pulls("state=open", f"head={REPOSITORY.split('/')[0]}:{branch}")
    opened = list_pulls("state=open")
    require(all(pull["state"] == "open" for pull in opened + exact), "Inconclusive PR state.")
    require(all(pull in opened for pull in exact), "Inconsistent open PR listings.")
    conflicts = [pull for pull in opened if pull not in exact and
                 (pull["title"] == title or pull["head"]["ref"].startswith("automation/vicinae-"))]
    require(all(pull["head"]["ref"] == branch and pull["head"]["repo"] is not None
                and pull["head"]["repo"]["full_name"] == REPOSITORY for pull in exact), "Inconclusive exact-head PR lookup.")
    return exact, conflicts


def matches_pr(pull: dict, commit: str, base: str) -> bool:
    return (pull.get("state") == "open" and pull.get("draft") is True
            and pull["head"]["sha"] == commit and pull["base"]["ref"] == "main"
            and pull["base"]["sha"] == base and pull["base"]["repo"]["full_name"] == REPOSITORY)


def check_other_branches(root, ref, git_env):
    # Vicinae allows only one pending release across all versions.
    refs = git(root, "ls-remote", "--refs", "origin", "refs/heads/automation/vicinae-*", env=git_env)
    for line in refs.splitlines():
        require(re.fullmatch(rb"[0-9a-f]{40}\t" + re.escape(ref.encode()), line),
                "Other automation branch or inconclusive remote state; owner review required.")


def publish_candidate(root: Path, tag: str, tree: str, evidence: dict, git_env: dict) -> str:
    base = evidence["base"]
    branch, title = f"automation/vicinae-{tag}", f"[release-bump] vicinae {tag}"
    ref = f"refs/heads/{branch}"
    verify_remote_base(root, base, git_env)
    exact, conflicts = pull_requests(branch, title)
    require(not conflicts, "Another open PR conflicts with this release.")
    check_other_branches(root, ref, git_env)
    head = remote_ref(root, ref, git_env)
    if head is not None:
        # Never overwrite an existing branch. Only reuse the exact verified tree on the exact base.
        git(root, "fetch", "--no-tags", "--no-recurse-submodules", "origin", ref, env=git_env)
        actual = git(root, "rev-parse", "FETCH_HEAD", "FETCH_HEAD^{tree}").decode().splitlines()
        parents = git(root, "rev-list", "--parents", "-n", "1", "FETCH_HEAD").decode().split()
        require(actual == [head, tree] and parents == [head, base], "Existing branch differs from verified candidate; owner review required.")
        commit = head
        print(f"Reusing verified {ref} at {commit}", flush=True)
        if exact:
            require(len(exact) == 1 and matches_pr(exact[0], commit, base), "Existing PR requires owner review.")
            return exact[0]["html_url"]
    else:
        require(not exact, "Open PR for candidate branch requires owner review.")
        git(root, "-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            "commit", "-m", f"update: vicinae {tag}")
        commit = git(root, "rev-parse", "HEAD").decode().strip()
        require(git(root, "rev-parse", "HEAD^{tree}", "HEAD^").decode().splitlines() == [tree, base], "Local commit differs from candidate.")
        verify_remote_base(root, base, git_env)
        require(not any(pull_requests(branch, title)), "PR state changed before push.")
        check_other_branches(root, ref, git_env)
        output = git(root, "push", "--porcelain", f"--force-with-lease={ref}:", "origin", f"HEAD:{ref}", env=git_env)
        require([line for line in output.splitlines() if b"\t" in line] == [f"*\tHEAD:{ref}\t[new branch]".encode()],
                "Push did not confirm creation of a new branch.")
        print(f"Created {ref} at {commit}", flush=True)
    verify_remote_base(root, base, git_env)
    check_other_branches(root, ref, git_env)
    require(remote_ref(root, ref, git_env) == commit, "Candidate branch changed before PR creation.")
    require(not any(pull_requests(branch, title)), "PR state changed before creation.")
    source = evidence["source"]
    body = (f"Upstream: https://github.com/{UPSTREAM}/releases/tag/{tag}\n"
            f"Archive: {source_url(tag)}\nCommit: `{source['target_commit_sha']}`\n"
            f"Base: `{base}`\nPrepare: https://github.com/{REPOSITORY}/actions/runs/{evidence['run']}/attempts/{evidence['attempt']}\n\n"
            "Source, rotation, Manifest, compatibility, patches, npm and pkgcheck: passed. Unit tests: separate CI.\n\n"
            "Owner: review packaging and CI on the exact head; verify build, installation, ELF dependencies and Wayland runtime before merging.")
    subprocess.run(["gh", "pr", "create", "--repo", REPOSITORY, "--head", branch, "--base", "main",
                    "--title", title, "--body", body, "--draft"], check=True, capture_output=True, text=True, timeout=60)
    exact, conflicts = pull_requests(branch, title)
    require(not conflicts and len(exact) == 1 and matches_pr(exact[0], commit, base), "Draft PR could not be confirmed; inspect remote state.")
    return exact[0]["html_url"]


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repository-root", type=Path, default=Path.cwd())
    parser.add_argument("--download", type=Path, required=True)
    args = parser.parse_args()
    env = dict(os.environ)
    try:
        auth = authenticated_git_environment(env["GH_TOKEN"])
        publication_preflight(args.repository_root, env, auth)
        evidence, candidate_patch = read_artifact(args.download)
        tag, tree = stage_candidate(args.repository_root, evidence, candidate_patch, env)
        try:
            url = publish_candidate(args.repository_root, tag, tree, evidence, auth)
        except (OverlayPolicyError, OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError):
            # After an inconclusive write, observe rather than guess or delete anything.
            branch = f"automation/vicinae-{tag}"
            try:
                print(f"Remote branch: {remote_ref(args.repository_root, 'refs/heads/' + branch, auth) or 'absent'}")
                exact, conflicts = pull_requests(branch, f"[release-bump] vicinae {tag}")
                print(f"PRs: {[pull['html_url'] for pull in exact + conflicts] or 'none'}")
            except (OverlayPolicyError, OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError):
                print("Remote state unknown; inspect branch and PRs before retrying.")
            raise
        print(f"Draft PR confirmed: {url}")
        with Path(env["GITHUB_STEP_SUMMARY"]).open("a") as summary:
            print(f"Draft PR confirmed: {url}", file=summary)
        return 0
    except (OverlayPolicyError, OSError, ValueError, KeyError, TypeError, SyntaxError, subprocess.SubprocessError) as error:
        print(f"Publish failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
