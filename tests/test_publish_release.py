import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / "scripts"))
import prepare_release as prepare
import publish_release as publish
from overlay_policy import OverlayPolicyError
from release_handoff import MANIFEST, archive_integrity, git, read_artifact
from test_prepare_release import COMMIT, TAG_OBJECT, download, copy_overlay, source_evidence
from test_release_handoff import dist_line

TAG = "v5.7.0"
BRANCH = f"automation/vicinae-{TAG}"
REF = f"refs/heads/{BRANCH}"


class PublishTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.root = self.temp / "overlay"
        self.root.mkdir()
        self.base = copy_overlay(self.root)
        for module, name, value in ((prepare, "resolve_tag", source_evidence()), (publish, "resolve_tag", source_evidence()),
                                    (publish, "inspect_upstream", source_evidence())):
            mock = patch.object(module, name, return_value=value)
            mock.start()
            self.addCleanup(mock.stop)
        self.remote = self.temp / "remote.git"
        subprocess.run(["git", "init", "--object-format=sha1", "--bare", "-q", str(self.remote)], check=True)
        git(self.root, "remote", "add", "origin", str(self.remote))
        git(self.root, "push", "origin", "HEAD:refs/heads/main")
        git(self.root, "checkout", "--detach", self.base)
        self.env = {"GITHUB_SHA": self.base, "RUNNER_TEMP": str(self.temp), "GITHUB_RUN_ID": "100",
                    "GITHUB_RUN_ATTEMPT": "1", "GITHUB_STEP_SUMMARY": str(self.temp / "summary"),
                    "PREPARE_ATTEMPT": "1", "GITHUB_REPOSITORY": publish.REPOSITORY, "GITHUB_REF": publish.MAIN_REF,
                    "GITHUB_WORKFLOW_REF": f"{publish.REPOSITORY}/.github/workflows/release-watcher.yml@{publish.MAIN_REF}",
                    "GITHUB_EVENT_NAME": "schedule", "PREPARE_RESULT": "success", "DRY_RUN": "false",
                    "ARTIFACT_ID": "200", "RELEASE_TAG": TAG}

    def test_origin_matches_checkout_and_rejects_rewrites(self):
        correct = publish.REMOTE_URL.removesuffix(".git")
        for url in (correct, publish.REMOTE_URL):
            git(self.root, "remote", "set-url", "origin", url)
            publish.verify_origin(self.root, publish.REMOTE_URL, None)
        for url in ("https://github.com/other/repo", "https://user@github.com/vovanbl411/vicinae-overlay"):
            git(self.root, "remote", "set-url", "origin", url)
            with self.assertRaises(OverlayPolicyError):
                publish.verify_origin(self.root, publish.REMOTE_URL, None)
        git(self.root, "remote", "set-url", "origin", correct)
        git(self.root, "config", "url.https://evil.invalid/.insteadOf", correct)
        with self.assertRaises(OverlayPolicyError):
            publish.verify_origin(self.root, publish.REMOTE_URL, None)
        git(self.root, "config", "--unset", "url.https://evil.invalid/.insteadOf")
        git(self.root, "remote", "set-url", "origin", "https://evil.invalid/repo")
        git(self.root, "config", f"url.{correct}.insteadOf", "https://evil.invalid/repo")
        with self.assertRaises(OverlayPolicyError):
            publish.verify_origin(self.root, publish.REMOTE_URL, None)
        git(self.root, "config", "--unset", f"url.{correct}.insteadOf")
        git(self.root, "remote", "set-url", "origin", correct)
        git(self.root, "remote", "set-url", "--add", "--push", "origin", correct)
        git(self.root, "remote", "set-url", "--add", "--push", "origin", publish.REMOTE_URL)
        with self.assertRaises(OverlayPolicyError):
            publish.verify_origin(self.root, publish.REMOTE_URL, None)

    def make_artifact(self):
        def gentoo(workspace, distdir):
            self.assertTrue((workspace / ".git").is_dir())
            self.assertEqual(git(workspace, "remote"), b"")
            cache = workspace / "metadata/md5-cache/gui-apps/vicinae-5.7.0"
            cache.parent.mkdir(parents=True)
            cache.write_text("generated cache")
            integrity = archive_integrity(self.temp / "vicinae-distfiles/vicinae-5.7.0.tar.gz")
            fallback = b"".join(line for line in (self.root / MANIFEST).read_bytes().splitlines(keepends=True)
                                if line.startswith(b"DIST vicinae-5.6.0"))
            (workspace / MANIFEST).write_bytes(fallback + dist_line("5.7.0", integrity))

        with patch.object(prepare, "inspect_upstream", return_value=source_evidence()), \
             patch.object(prepare, "download_source", side_effect=download), patch.object(prepare, "validate_candidate", side_effect=gentoo):
            prepare.prepare(self.root, TAG, COMMIT, TAG_OBJECT, False, self.env)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        evidence, candidate_patch = read_artifact(self.temp / "release-handoff")
        mock = patch.object(publish, "download_source", side_effect=download)
        mock.start()
        self.addCleanup(mock.stop)
        self.assertNotIn(b"metadata/md5-cache", candidate_patch)
        self.assertNotIn(b"metadata/md5-cache", git(self.temp / "vicinae-overlay", "ls-tree", "-r", evidence["tree"]))
        return evidence, candidate_patch

    def stage(self, evidence, candidate_patch):
        return publish.stage_candidate(self.root, evidence, candidate_patch, self.env)

    def test_preflight_validates_original_attempt_not_current_attempt(self):
        env = {**self.env, "GITHUB_RUN_ATTEMPT": "2", "ARTIFACT_DIGEST": "a" * 64}
        jobs = {"total_count": 1, "jobs": [{"name": "Update / Prepare", "head_sha": self.base,
                                             "run_id": 100, "run_attempt": 1, "conclusion": "success"}]}
        artifact = {"id": 200, "name": "release-handoff-100-1", "digest": "sha256:" + "a" * 64,
                    "expired": False, "workflow_run": {"id": 100, "head_sha": self.base, "head_branch": "main"}}
        with patch.object(publish, "verify_origin"), patch.object(publish, "gh_api", side_effect=[jobs, artifact]) as api:
            publish.publication_preflight(self.root, env, None)
        self.assertIn("/attempts/1/jobs", api.call_args_list[0].args[0])
        for changed in ({"expired": True}, {"name": "release-handoff-100-2"}, {"digest": "sha256:" + "b" * 64}):
            with self.subTest(changed=changed), patch.object(publish, "verify_origin"), \
                 patch.object(publish, "gh_api", side_effect=[jobs, {**artifact, **changed}]), self.assertRaises(OverlayPolicyError):
                publish.publication_preflight(self.root, env, None)
        jobs["jobs"][0]["conclusion"] = "failure"
        with patch.object(publish, "verify_origin"), patch.object(publish, "gh_api", return_value=jobs), self.assertRaises(OverlayPolicyError):
            publish.publication_preflight(self.root, env, None)

    def test_dry_run_and_untrusted_context_rejected(self):
        for changed in ({"DRY_RUN": "true"}, {"GITHUB_REF": "refs/heads/feature"},
                        {"PREPARE_RESULT": "failure"}, {"GITHUB_WORKFLOW_REF": "untrusted"}):
            with self.subTest(changed=changed), patch.object(publish, "gh_api") as api, self.assertRaises(OverlayPolicyError):
                publish.publication_preflight(self.root, {**self.env, **changed}, None)
            api.assert_not_called()

    def test_candidate_tree_or_patch_tampering_is_rejected(self):
        evidence, candidate_patch = self.make_artifact()
        evidence["tree"] = "0" * 40
        with self.assertRaisesRegex(OverlayPolicyError, "Candidate tree"):
            self.stage(evidence, candidate_patch)
        self.assertIsNone(publish.remote_ref(self.root, REF, None))

    def test_changed_patch_is_rejected_by_tree(self):
        evidence, candidate_patch = self.make_artifact()
        clone = self.temp / "changed-candidate"
        subprocess.run(["git", "clone", "--no-local", "-q", str(self.root), str(clone)], check=True)
        subprocess.run(["git", "-C", str(clone), "apply", "--index", "-"], input=candidate_patch, check=True)
        with (clone / "README.md").open("a") as readme:
            readme.write("altered candidate\n")
        git(clone, "add", "README.md")
        changed_patch = git(clone, "diff", "--cached", "--binary", "--full-index", "--no-renames")
        with self.assertRaisesRegex(OverlayPolicyError, "Candidate tree"):
            self.stage(evidence, changed_patch)
        self.assertIsNone(publish.remote_ref(self.root, REF, None))

    def test_extra_path_and_file_type_are_rejected(self):
        evidence, candidate_patch = self.make_artifact()
        for name, mode in (("unexpected", "100644"), ("README.md", "100755")):
            with self.subTest(name=name):
                clone = self.temp / ("clone-" + mode)
                subprocess.run(["git", "clone", "--no-local", "-q", str(self.root), str(clone)], check=True)
                subprocess.run(["git", "-C", str(clone), "apply", "--index", "-"], input=candidate_patch, check=True)
                if name == "unexpected":
                    (clone / name).write_text("unexpected\n")
                    git(clone, "add", name)
                else:
                    git(clone, "update-index", "--chmod=+x", name)
                bad_patch = git(clone, "diff", "--cached", "--binary", "--full-index", "--no-renames")
                with self.assertRaisesRegex(OverlayPolicyError, f"Unexpected staged.*{name}"):
                    target = self.temp / ("target-" + mode)
                    subprocess.run(["git", "clone", "--no-local", "-q", str(self.root), str(target)], check=True)
                    publish.stage_candidate(target, evidence, bad_patch, self.env)
        self.assertIsNone(publish.remote_ref(self.root, REF, None))

    def test_changed_base_rejects_candidate_before_apply(self):
        evidence, candidate_patch = self.make_artifact()
        evidence["base"] = "c" * 40
        with self.assertRaisesRegex(OverlayPolicyError, "identity"):
            self.stage(evidence, candidate_patch)
        self.assertEqual(git(self.root, "status", "--porcelain"), b"")
        self.assertIsNone(publish.remote_ref(self.root, REF, None))

    def test_conflicting_title_from_fork_with_same_branch(self):
        title = f"[release-bump] vicinae {TAG}"
        foreign = {"state": "open", "title": title, "head": {"ref": BRANCH, "repo": {"full_name": "fork/vicinae-overlay"}}}
        own = {"state": "open", "title": title, "head": {"ref": BRANCH, "repo": {"full_name": publish.REPOSITORY}}}
        with patch.object(publish, "gh_api", side_effect=[[[own]], [[own, foreign]]]):
            exact, conflicts = publish.pull_requests(BRANCH, title)
        self.assertEqual(exact, [own])
        self.assertEqual(conflicts, [foreign])
        with patch.object(publish, "gh_api", side_effect=ValueError("API failed")), self.assertRaisesRegex(ValueError, "API failed"):
            publish.pull_requests(BRANCH, title)

    def test_stale_base_and_conflict_do_not_create_branch(self):
        evidence, candidate_patch = self.make_artifact()
        tag, tree = self.stage(evidence, candidate_patch)
        with patch.object(publish, "pull_requests", return_value=([], [{"title": "conflict"}])):
            with self.assertRaisesRegex(OverlayPolicyError, "conflicts"):
                publish.publish_candidate(self.root, tag, tree, evidence, None)
        with self.assertRaisesRegex(OverlayPolicyError, "Remote main differs"):
            publish.publish_candidate(self.root, tag, tree, {**evidence, "base": "c" * 40}, None)
        self.assertIsNone(publish.remote_ref(self.root, REF, None))

    def test_closed_pr_does_not_block_creation_or_retry(self):
        evidence, candidate_patch = self.make_artifact()
        tag, tree = self.stage(evidence, candidate_patch)
        title = f"[release-bump] vicinae {TAG}"
        closed = {"state": "closed", "title": title, "head": {"ref": BRANCH,
                  "repo": {"full_name": publish.REPOSITORY}}}
        prs = [closed]
        real_run = subprocess.run
        fail_first = True

        def api(endpoint, *fields, paginate=False):
            self.assertEqual(endpoint, f"repos/{publish.REPOSITORY}/pulls")
            self.assertTrue(paginate)
            self.assertIn("state=open", fields)
            return [[pr for pr in prs if pr["state"] == "open"]]

        def run(command, *args, **kwargs):
            nonlocal fail_first
            if command[:3] == ["gh", "pr", "create"]:
                if fail_first:
                    fail_first = False
                    raise subprocess.CalledProcessError(1, command)
                head = publish.remote_ref(self.root, REF, None)
                prs.append({"state": "open", "title": title, "draft": True,
                            "head": {"sha": head, "ref": BRANCH, "repo": {"full_name": publish.REPOSITORY}},
                            "base": {"ref": "main", "sha": self.base, "repo": {"full_name": publish.REPOSITORY}},
                            "html_url": "https://github.com/example/repo/pull/2"})
                return subprocess.CompletedProcess(command, 0, "", "")
            return real_run(command, *args, **kwargs)

        with patch.object(publish, "gh_api", side_effect=api), \
             patch.object(publish.subprocess, "run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                publish.publish_candidate(self.root, tag, tree, evidence, None)
            head = publish.remote_ref(self.root, REF, None)
            self.assertIsNotNone(head)
            git(self.root, "checkout", "--detach", self.base)
            tag, tree = self.stage(evidence, candidate_patch)
            self.assertEqual(publish.publish_candidate(self.root, tag, tree, evidence, None), prs[-1]["html_url"])
            self.assertEqual(publish.publish_candidate(self.root, tag, tree, evidence, None), prs[-1]["html_url"])
        self.assertEqual(len(prs), 2)
        self.assertEqual(prs[0]["state"], "closed")
        self.assertEqual(publish.remote_ref(self.root, REF, None), head)

    def test_conflicting_existing_branch_is_not_overwritten(self):
        git(self.root, "push", "origin", f"HEAD:{REF}")
        existing = publish.remote_ref(self.root, REF, None)
        evidence, candidate_patch = self.make_artifact()
        tag, tree = self.stage(evidence, candidate_patch)
        with patch.object(publish, "pull_requests", return_value=([], [])), \
             self.assertRaisesRegex(OverlayPolicyError, "Existing branch differs"):
            publish.publish_candidate(self.root, tag, tree, evidence, None)
        self.assertEqual(publish.remote_ref(self.root, REF, None), existing)

    def test_prepare_publish_and_retry_after_branch_creation(self):
        evidence, candidate_patch = self.make_artifact()
        tag, tree = self.stage(evidence, candidate_patch)
        real_run = subprocess.run
        prs = []
        def run(command, *args, **kwargs):
            if command[:3] == ["gh", "pr", "create"]:
                raise subprocess.CalledProcessError(1, command)
            return real_run(command, *args, **kwargs)
        with patch.object(publish, "pull_requests", return_value=([], [])), patch.object(publish.subprocess, "run", side_effect=run):
            with self.assertRaises(subprocess.CalledProcessError):
                publish.publish_candidate(self.root, tag, tree, evidence, None)
        head = publish.remote_ref(self.root, REF, None)
        self.assertIsNotNone(head)
        # A fresh checkout of the same original SHA applies the same patch; no Prepare rerun.
        git(self.root, "checkout", "--detach", self.base)
        self.env["GITHUB_RUN_ATTEMPT"] = "2"
        tag, new_tree = self.stage(evidence, candidate_patch)
        self.assertEqual(tree, new_tree)
        def retry(command, *args, **kwargs):
            if command[:3] == ["gh", "pr", "create"]:
                self.assertIn("--draft", command)
                self.assertEqual(command[command.index("--head") + 1], BRANCH)
                prs.append({"state": "open", "draft": True, "head": {"sha": head},
                            "base": {"ref": "main", "sha": self.base, "repo": {"full_name": publish.REPOSITORY}},
                            "html_url": "https://github.com/example/repo/pull/1"})
                return subprocess.CompletedProcess(command, 0, "", "")
            return real_run(command, *args, **kwargs)
        with patch.object(publish, "pull_requests", side_effect=lambda *args: (list(prs), [])), \
             patch.object(publish.subprocess, "run", side_effect=retry):
            self.assertEqual(publish.publish_candidate(self.root, tag, tree, evidence, None), prs[0]["html_url"])
            self.assertEqual(publish.publish_candidate(self.root, tag, tree, evidence, None), prs[0]["html_url"])
        self.assertEqual(len(prs), 1)
        self.assertEqual(publish.remote_ref(self.root, REF, None), head)
        self.assertEqual(publish.remote_ref(self.root, publish.MAIN_REF, None), self.base)

    def test_initial_release_and_retained_manifest(self):
        root = self.temp / 'first'
        self.base = copy_overlay(root, ('5.6.0',))
        self.root = root
        self.env['GITHUB_SHA'] = self.base
        retained = (root / MANIFEST).read_bytes()
        evidence, candidate_patch = self.make_artifact()
        self.stage(evidence, candidate_patch)
        self.assertIn(retained, (root / MANIFEST).read_bytes())
        self.assertNotIn(b'deleted file', candidate_patch)

    def test_missing_checks_wrong_attempt_or_changed_archive_block_admission(self):
        evidence, candidate_patch = self.make_artifact()
        for change in ({'checks': []}, {'attempt': '2'}, {'archive': {}}, {'tree': 'a' * 64},
                       {'source': dict(evidence['source'], target_commit_sha='f' * 40)}):
            with self.subTest(change=change), self.assertRaises(OverlayPolicyError):
                self.stage({**evidence, **change}, candidate_patch)
        self.assertEqual(git(self.root, 'status', '--porcelain'), b'')

    def test_forged_tree_cannot_change_ebuild_patch_or_manifest(self):
        evidence, _ = self.make_artifact()
        workspace = self.temp / 'vicinae-overlay'
        for path in ('gui-apps/vicinae/files/vicinae-5.7.0-wayland-only.patch',
                     'gui-apps/vicinae/vicinae-5.7.0.ebuild', str(MANIFEST)):
            with self.subTest(path=path), tempfile.TemporaryDirectory() as tmp:
                target = Path(tmp) / 'base'
                git(self.root, 'clone', '-q', '--no-local', str(self.root), str(target))
                original = (workspace / path).read_bytes()
                (workspace / path).write_bytes(original + b'altered\n')
                git(workspace, 'add', path)
                forged = {**evidence, 'tree': git(workspace, 'write-tree').decode().strip()}
                candidate = git(workspace, 'diff', '--cached', '--binary', '--full-index', '--no-renames')
                with self.assertRaisesRegex(OverlayPolicyError, 'rotation content|Manifest'):
                    publish.stage_candidate(target, forged, candidate, self.env)
                (workspace / path).write_bytes(original)
                git(workspace, 'add', path)

    def test_other_release_branch_and_unknown_ref_fail_closed(self):
        git(self.root, 'push', 'origin', 'HEAD:refs/heads/automation/vicinae-v5.8.0')
        with self.assertRaisesRegex(OverlayPolicyError, 'Other automation'):
            publish.check_other_branches(self.root, REF, None)
        with patch.object(publish, 'git', return_value=b'unknown\n'), self.assertRaises(OverlayPolicyError):
            publish.remote_ref(self.root, REF, None)
        with patch.object(publish, 'git', side_effect=OverlayPolicyError('network')), self.assertRaises(OverlayPolicyError):
            publish.remote_ref(self.root, REF, None)

    def test_unconfirmed_draft_fails_after_branch_creation(self):
        evidence, candidate_patch = self.make_artifact()
        tag, tree = self.stage(evidence, candidate_patch)
        real_run = subprocess.run

        def run(command, *args, **kwargs):
            if command[:3] == ["gh", "pr", "create"]:
                return subprocess.CompletedProcess(command, 0)
            return real_run(command, *args, **kwargs)

        with patch.object(publish, "pull_requests", return_value=([], [])), \
             patch.object(publish.subprocess, "run", side_effect=run), \
             self.assertRaisesRegex(OverlayPolicyError, "Draft PR could not be confirmed"):
            publish.publish_candidate(self.root, tag, tree, evidence, None)
        self.assertIsNotNone(publish.remote_ref(self.root, REF, None))
        self.assertEqual(publish.remote_ref(self.root, publish.MAIN_REF, None), self.base)
