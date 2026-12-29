import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from codex_session_controls.update import UpdateError, update_project


def git(repo, *args):
    return subprocess.check_output(
        ["git", "-C", str(repo), "-c", "user.name=Test", "-c", "user.email=test@example.org", *args],
        text=True,
    ).strip()


class UpdateTests(unittest.TestCase):
    def setUp(self):
        config = patch.dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        config.start()
        self.addCleanup(config.stop)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.origin = self.root / "origin"
        self.local = self.root / "local"
        git(self.root, "init", "-q", "-b", "main", "origin")
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "base")
        git(self.root, "clone", "-q", "origin", "local")
        self.base = git(self.local, "rev-parse", "HEAD")

    def test_refuse_non_origin_upstream(self):
        git(self.root, "clone", "-q", "origin", "other")
        git(self.root / "other", "commit", "-q", "--allow-empty", "-m", "other")
        git(self.local, "remote", "add", "other", str(self.root / "other"))
        git(self.local, "fetch", "-q", "other")
        git(self.local, "branch", "--set-upstream-to=other/main")
        for check_only in (True, False):
            with self.assertRaisesRegex(UpdateError, "origin"):
                update_project(self.local, check_only=check_only)
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), self.base)

    def test_follow_origin_branch_and_keep_local_changes(self):
        git(self.local, "branch", "-m", "local-name")
        git(self.origin, "commit", "-q", "--allow-empty", "-m", "next")
        self.assertIn("available", update_project(self.local, check_only=True))
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), self.base)
        self.assertIn("updated", update_project(self.local))
        self.assertEqual(git(self.local, "rev-parse", "HEAD"), git(self.origin, "rev-parse", "HEAD"))
        git(self.local, "commit", "-q", "--allow-empty", "-m", "local change")
        with self.assertRaisesRegex(UpdateError, "local branch"):
            update_project(self.local)

    def test_untracked_branch_uses_matching_origin_head_and_rejects_stale_refs(self):
        git(self.local, "branch", "--unset-upstream")
        self.assertIn("up to date", update_project(self.local))
        git(self.origin, "branch", "-m", "renamed")
        with self.assertRaises(UpdateError):
            update_project(self.local)
