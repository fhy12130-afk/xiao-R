"""Tests for xiaor-github-sync autonomous evolution attribution and privacy gate."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parents[1]
SYNC_BIN = REPO_ROOT / "xiaor-cluster/control-plane/xiaor-github-sync"


def _git(cwd: Path, *args: str) -> str:
    p = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True, check=True)
    return p.stdout.strip()


class XiaorGithubSyncTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="xiaor-ghsync-")
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.bare = self.root / "origin.git"
        self.clone = self.root / "clone"
        subprocess.run(["git", "init", "--bare", "-b", "main", str(self.bare)], check=True, capture_output=True)
        subprocess.run(["git", "clone", str(self.bare), str(self.clone)], check=True, capture_output=True)
        _git(self.clone, "config", "user.name", "Owner")
        _git(self.clone, "config", "user.email", "owner@example.com")
        (self.clone / "xiaor-cluster/router-core").mkdir(parents=True)
        (self.clone / "xiaor-cluster/router-core/inbox_review.py").write_text("V = 1\n", encoding="utf-8")
        _git(self.clone, "add", ".")
        _git(self.clone, "commit", "-m", "initial")
        _git(self.clone, "push", "-u", "origin", "main")

    def tearDown(self):
        self.tmp.cleanup()

    def _stage_release(self, sha: str, files: dict[str, str], queue_item: dict) -> Path:
        rel_dir = self.home / "router/releases" / sha
        for name, content in files.items():
            dest = rel_dir / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        qdir = self.home / "router/evolve/public_queue"
        qdir.mkdir(parents=True, exist_ok=True)
        qpath = qdir / f"{sha}.json"
        qpath.write_text(json.dumps(queue_item, ensure_ascii=False, indent=2), encoding="utf-8")
        return qpath

    def test_pushes_attributed_auto_evolve_commit_and_excludes_private_files(self):
        # Leave dirty worktree in clone to verify isolated temporary worktree does NOT touch owner's edits
        (self.clone / "owner_wip.txt").write_text("do not touch\n", encoding="utf-8")
        qpath = self._stage_release(
            "sha-auto-1",
            {
                "inbox_review.py": "V = 2\n",
                "tests/test_inbox_review.py": "import unittest\n",
                "persona.md": "PRIVATE PERSONA\n",
            },
            {
                "status": "pending",
                "auto_evolved": True,
                "sha": "sha-auto-1",
                "proposal_id": "20261220-inbox",
                "proposal_title": "修复滞后重播旧回执",
                "day": "2026-12-20",
                "modules": ["inbox_review.py", "tests/test_inbox_review.py", "persona.md"],
                "reviewed_engines": ["gemini-agy", "claude-api"],
                "tested_on": "fhy-center",
            },
        )
        env = {**os.environ, "XIAOR_PUBLIC_GIT_DIR": str(self.clone)}
        p = subprocess.run(
            [sys.executable, str(SYNC_BIN), "--home", str(self.home)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout)
        self.assertEqual(res["processed"][0]["status"], "pushed")
        self.assertEqual(json.loads(qpath.read_text())["status"], "pushed")

        # Verify commit pushed to bare origin has explicit Xiao-R attribution & report, and NO persona.md
        log_msg = _git(self.bare, "log", "-1", "--format=%an|%ae|%B", "main")
        self.assertIn("Xiao-R Auto-Evolve", log_msg)
        self.assertIn("[小r自主迭代]", log_msg)
        self.assertIn("Auto-Evolved-By: Xiao-R (小r自主迭代)", log_msg)
        changed = _git(self.bare, "show", "--name-only", "--format=", "main").splitlines()
        self.assertIn("xiaor-cluster/router-core/inbox_review.py", changed)
        self.assertIn("xiaor-cluster/router-core/tests/test_inbox_review.py", changed)
        self.assertIn("xiaor-cluster/evolve/auto-reports/2026-12-20-20261220-inbox.md", changed)
        self.assertNotIn("xiaor-cluster/router-core/persona.md", changed)
        report_txt = _git(self.bare, "show", "main:xiaor-cluster/evolve/auto-reports/2026-12-20-20261220-inbox.md")
        self.assertIn("小r自主迭代", report_txt)
        # Owner's dirty file remains untouched
        self.assertEqual((self.clone / "owner_wip.txt").read_text(), "do not touch\n")

    def test_privacy_scanner_blocks_secret_and_home_paths(self):
        fake_sk = "sk-" + "z" * 24
        qpath = self._stage_release(
            "sha-leak-1",
            {"inbox_review.py": f'TOKEN = "{fake_sk}"\n'},
            {
                "status": "pending",
                "auto_evolved": True,
                "sha": "sha-leak-1",
                "proposal_id": "20261220-leak",
                "proposal_title": "bad",
                "day": "2026-12-20",
                "modules": ["inbox_review.py"],
                "reviewed_engines": ["gemini-agy", "claude-api"],
                "tested_on": "fhy-center",
            },
        )
        env = {**os.environ, "XIAOR_PUBLIC_GIT_DIR": str(self.clone)}
        p = subprocess.run(
            [sys.executable, str(SYNC_BIN), "--home", str(self.home)],
            capture_output=True, text=True, env=env, timeout=30,
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout)
        self.assertEqual(res["processed"][0]["status"], "blocked_privacy")
        self.assertEqual(json.loads(qpath.read_text())["status"], "blocked_privacy")
        # Bare repo must still be at initial commit
        self.assertEqual(_git(self.bare, "log", "-1", "--format=%s", "main"), "initial")


if __name__ == "__main__":
    unittest.main()
