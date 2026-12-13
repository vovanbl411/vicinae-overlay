import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).parents[1] / 'scripts'))
import watch_release as watcher
from overlay_policy import OverlayPolicyError
from test_prepare_release import COMMIT, TAG_OBJECT, copy_overlay, source_evidence

TAG = 'v5.7.0'
RELEASE = {'tag_name': TAG, 'draft': False, 'prerelease': False}
REPO = 'vovanbl411/vicinae-overlay'


class WatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'base'
        copy_overlay(self.root)

    def test_latest_must_be_stable(self):
        for change in ({'draft': True}, {'prerelease': True}, {'tag_name': 'v5.7.0-rc1'}):
            with patch.object(watcher, 'gh_api', return_value={**RELEASE, **change}), self.assertRaises(OverlayPolicyError):
                watcher.latest_stable()

    def test_up_to_date_and_downgrade(self):
        for tag in ('v5.6.0', 'v5.4.0'):
            with patch.object(watcher, 'latest_stable', return_value=tag), \
                 patch.object(watcher, 'resolve_tag', return_value=source_evidence()):
                self.assertEqual(watcher.watch(self.root, REPO, dry_run=False)['outcome'], 'up-to-date')

    def test_open_pr_or_leftover_branch_blocks_update(self):
        branch = 'automation/vicinae-v5.7.0'
        with patch.object(watcher, 'latest_stable', return_value=TAG), \
             patch.object(watcher, 'resolve_tag', return_value=source_evidence()), \
             patch.object(watcher, 'gh_api', side_effect=[[[], [{'head': {'ref': branch}}]], [[]], [[{'name': branch}]]]):
            self.assertEqual(watcher.watch(self.root, REPO, dry_run=False)['outcome'], 'already-reported')
            with self.assertRaisesRegex(OverlayPolicyError, 'without an open PR'):
                watcher.watch(self.root, REPO, dry_run=False)

    def test_dry_run_outputs_and_no_checkout_writes(self):
        output = self.root.parent / 'output'
        args = ['watch_release.py', '--repository-root', str(self.root), '--dry-run', '--result-json',
                str(self.root.parent / 'result'), '--github-output', str(output)]
        with patch.object(watcher, 'gh_api', side_effect=[RELEASE, [[]], [[]]]), \
             patch.object(watcher, 'resolve_tag', return_value=source_evidence()), \
             patch.object(sys, 'argv', args), \
             patch.dict(os.environ, GITHUB_REPOSITORY=REPO):
            self.assertEqual(watcher.main(), 0)
        self.assertEqual(dict(line.split('=', 1) for line in output.read_text().splitlines()),
                         {'outcome': 'dry-run', 'has_update': 'true', 'release_tag': TAG,
                          'tag_object_sha': TAG_OBJECT, 'target_commit_sha': COMMIT})
        from release_handoff import git
        self.assertEqual(git(self.root, 'status', '--porcelain'), b'')

    def test_tag_identity_and_movement(self):
        ref = {'ref': 'refs/tags/' + TAG, 'object': {'type': 'tag', 'sha': TAG_OBJECT}}
        obj = {'tag': TAG, 'sha': TAG_OBJECT, 'object': {'type': 'commit', 'sha': COMMIT}}
        with patch.object(watcher, 'gh_api', side_effect=[ref, obj]):
            self.assertEqual(watcher.resolve_tag(TAG), {'target_commit_sha': COMMIT, 'tag_object_sha': TAG_OBJECT})
        with patch.object(watcher, 'latest_stable', return_value=TAG), \
             patch.object(watcher, 'gh_api', side_effect=[ref, obj]), self.assertRaisesRegex(OverlayPolicyError, 'moved'):
            watcher.inspect_upstream(TAG, '5.6.0', COMMIT, '')
        with patch.object(watcher, 'gh_api', return_value=dict(ref, object={'type': 'commit', 'sha': 'a' * 64})), \
             self.assertRaises(ValueError):
            watcher.resolve_tag(TAG)
