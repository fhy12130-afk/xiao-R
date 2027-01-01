"""Tests for xiaor-github-sync autonomous evolution attribution and privacy gate."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import runpy
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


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

    def _enable_ci(self):
        fixtures = {
            ".github/workflows/ci.yml": "name: CI\n",
            "scripts/scan_secrets.py": (
                "import os\nfrom pathlib import Path\n"
                "assert not any(k.startswith(('ROUTER_', 'AGY_', 'CODEX_TASK_')) for k in os.environ)\n"
                "assert os.environ['HOME'] == os.environ['TMPDIR']\n"
                "Path('scan-ok').touch()\n"
            ),
            "xiaor-cluster/router-core/tests/test_delivery.py": (
                "import unittest\nfrom pathlib import Path\nimport inbox_review\n"
                "class Delivery(unittest.TestCase):\n"
                "    def test_companion(self):\n"
                "        self.assertTrue(Path('scan-ok').exists())\n"
                "        self.assertGreater(inbox_review.V, 0)\n"
                "        Path('unittest-ok').touch()\n"
            ),
            "tests/test_xiaor_cluster_core.py": (
                "import os\nfrom pathlib import Path\n"
                "def test_public_contract():\n"
                "    assert Path('unittest-ok').exists()\n"
                "    assert os.environ['XIAOR_SKIP_PUBLIC_CI_GATE'] == '1'\n"
                "    assert 'PYTHONPATH' not in os.environ and 'XIAOR_HOME' not in os.environ\n"
                "    assert Path('xiaor-cluster/router-core/inbox_review.py').read_text().strip() == 'V = 2'\n"
            ),
        }
        for name, data in fixtures.items():
            path = self.clone / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(data, encoding="utf-8")
        _git(self.clone, "add", ".")
        _git(self.clone, "commit", "-m", "add CI contracts")
        _git(self.clone, "push", "origin", "main")
        return _git(self.bare, "rev-parse", "main")

    def _queue_version(self, version):
        sha = f"release-{version}"
        return self._stage_release(
            sha, {"inbox_review.py": f"V = {version}\n"},
            {"status": "pending", "auto_evolved": True, "sha": sha, "modules": ["inbox_review.py"]},
        )

    def _ci_env(self):
        return {**os.environ, "XIAOR_PUBLIC_GIT_DIR": str(self.clone),
                "XIAOR_HOME": str(self.home), "XIAOR_CI_PYTHON": sys.executable,
                "ROUTER_BACKEND": "test", "AGY_TEST": "1", "CODEX_TASK_TEST": "1",
                "XIAOR_GITHUB_SYNC_SKIP_CI": "0", "XIAOR_SKIP_PUBLIC_CI_GATE": "1"}

    def _sync(self, *flags):
        proc = subprocess.run(
            [sys.executable, str(SYNC_BIN), "--home", str(self.home), *flags],
            capture_output=True, text=True, env=self._ci_env(), timeout=30, check=True,
        )
        return json.loads(proc.stdout)["processed"]

    def test_pre_push_ci_checks_committed_release_before_pushing(self):
        initial = self._enable_ci()
        path = self._queue_version(2)
        result, = self._sync()
        self.assertEqual(result["status"], "pushed", result)
        self.assertEqual(json.loads(path.read_text())["status"], "pushed")
        self.assertNotEqual(result["commit"], initial)
        self.assertEqual(_git(self.bare, "rev-parse", "main"), result["commit"])
        self.assertEqual(_git(self.bare, "show", "main:xiaor-cluster/router-core/inbox_review.py"), "V = 2")
        self.assertEqual(_git(self.clone, "status", "--porcelain"), "")

    def test_pre_push_failure_blocks_once_without_changing_origin(self):
        initial = self._enable_ci()
        path = self._queue_version(3)
        before = path.read_bytes()
        self.assertEqual(self._sync("--dry-run")[0]["status"], "blocked_ci")
        self.assertEqual(path.read_bytes(), before)
        result, = self._sync()
        self.assertEqual(result["status"], "blocked_ci", result)
        self.assertIn("test_public_contract", result["reason"])
        queued = json.loads(path.read_text())
        self.assertEqual(queued["status"], "blocked_ci")
        self.assertEqual(queued["error"], result["reason"])
        self.assertTrue(queued["updated_at"])
        self.assertEqual(self._sync(), [])
        self.assertEqual(_git(self.bare, "rev-parse", "main"), initial)
        self.assertEqual(_git(self.clone, "worktree", "list", "--porcelain").count("worktree "), 1)

    def test_pre_push_gate_requires_pytest_and_at_least_one_contract(self):
        self._enable_ci()
        gate = runpy.run_path(str(SYNC_BIN))["_run_pre_push_ci"]
        with patch("shutil.which", return_value=None):
            result = gate(self.clone)
        self.assertTrue(result["blocked_ci"])
        self.assertIn("no Python interpreter with pytest", result["reason"])
        (self.clone / "tests/test_xiaor_cluster_core.py").unlink()
        with patch.dict(os.environ, self._ci_env()):
            result = gate(self.clone)
        self.assertTrue(result["blocked_ci"])
        self.assertIn("no cluster contract tests", result["reason"])

    def test_ci_python_rejects_python39_and_uses_main_venv_from_worktree(self):
        ci = runpy.run_path(str(SYNC_BIN))["_ci"]
        wt = self.root / "wt"
        _git(self.clone, "worktree", "add", "--detach", str(wt), "HEAD")
        python = shlex.quote(sys.executable)
        legacy = self.root / "python3.9"
        # Run the real probe with pytest available but a simulated older version.
        legacy.write_text(
            '#!/bin/sh\ntouch "$0.probed"\n'
            f"exec {python} -c 'import sys, pytest; sys.version_info = (3, 9); exec(sys.argv[1])' \"$2\"\n"
        )
        legacy.chmod(0o755)
        venv = self.clone / ".venv/bin/python"
        venv.parent.mkdir(parents=True)
        venv.write_text(f'#!/bin/sh\nexec {python} "$@"\n')
        venv.chmod(0o755)
        # Ignore any CI interpreters installed globally on the host (e.g. fhy-center's ci-venv).
        available = {str(legacy), str(venv)}
        with (
            patch.dict(os.environ, XIAOR_CI_PYTHON=str(legacy)),
            patch("shutil.which", side_effect=lambda name: name if name in available else None),
        ):
            self.assertEqual(ci["find_ci_python"](self.home, wt), str(venv))
        self.assertTrue((self.root / "python3.9.probed").exists())

    def test_host_tool_prefers_path_then_real_home_then_ci_venv(self):
        find_tool = runpy.run_path(str(SYNC_BIN))["_ci"]["find_host_tool"]
        name = "xiaor-fixture-tool"
        ci_py = self.clone / ".venv/bin/python"
        paths = (self.root / "bin", self.home / "opt/bin", self.home / ".local/bin", ci_py.parent)
        for directory in paths:
            directory.mkdir(parents=True)
            (directory / name).touch(mode=0o755)
        with (
            patch.dict(os.environ, PATH=str(paths[0]), HOME=str(self.root / "isolated")),
            patch("pwd.getpwuid") as lookup,
        ):
            lookup.return_value.pw_dir = str(self.home)
            for directory in paths:
                tool = directory / name
                self.assertEqual(find_tool(name, str(ci_py)), str(tool))
                tool.chmod(0o644)
            self.assertEqual(find_tool(name, str(ci_py)), "")

    def test_missing_workflow_tools_fail_closed_as_infrastructure_errors(self):
        ci = runpy.run_path(str(SYNC_BIN))["_ci"]
        self._enable_ci()
        workflow = self.clone / ".github/workflows/ci.yml"
        with patch.dict(os.environ, XIAOR_DISABLE_RUFF_LINT="0", XIAOR_REQUIRE_GITLEAKS="1"):
            for tool, step in (("ruff", "ruff check"), ("gitleaks", "gitleaks")):
                with self.subTest(tool=tool):
                    workflow.write_text(f"- run: {step}\n")
                    result = ci["run_contracts"](self.clone, sys.executable, ruff_bin="", gitleaks_bin="")
                    self.assertEqual(result, {
                        "ok": False,
                        "output": f"Public CI gate failed-closed: {tool} required by workflow is missing",
                    })
                    self.assertTrue(ci["is_ci_infra_error"](result["output"]))
        workflow.write_text("- run: ruff check\n- run: gitleaks\n")
        (self.clone / "xiaor-cluster/router-core/inbox_review.py").write_text("V = 2\n")
        with patch.dict(os.environ, XIAOR_DISABLE_RUFF_LINT="1", XIAOR_REQUIRE_GITLEAKS="0"):
            result = ci["run_contracts"](self.clone, sys.executable, ruff_bin="", gitleaks_bin="")
        self.assertTrue(result["ok"], result)

    def test_gitleaks_blocks_staged_overlay_and_latest_commit(self):
        ci = runpy.run_path(str(SYNC_BIN))["_ci"]
        workflow = self.clone / ".github/workflows/ci.yml"
        workflow.parent.mkdir(parents=True)
        workflow.write_text("- uses: gitleaks/gitleaks-action@v2\n")
        (self.clone / "tests").mkdir()
        (self.clone / "tests/test_xiaor_cluster_core.py").write_text("def test_ok(): pass\n")
        (self.clone / "xiaor-cluster/router-core/inbox_review.py").write_text("# fixture-leak\n")
        scanner = self.root / "gitleaks"
        scanner.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$@\" > gitleaks.args\n"
            'case "$2" in\n'
            "  --staged) git diff --cached ;;\n"
            "  --log-opts=-1) git show HEAD ;;\n"
            "esac | grep -F '+# fixture-leak' || exit 0\n"
            "exit 1\n"
        )
        scanner.chmod(0o755)
        for overlay, flag in ((True, "--staged"), (False, "--log-opts=-1")):
            with self.subTest(flag=flag):
                if not overlay:
                    _git(self.clone, "commit", "-am", "fixture leak")
                result = ci["run_contracts"](
                    self.clone, sys.executable, ruff_bin="", gitleaks_bin=str(scanner), stage_overlay=overlay,
                )
                self.assertFalse(result["ok"], result)
                self.assertIn("gitleaks failed (1)", result["output"])
                self.assertIn("fixture-leak", result["output"])
                self.assertEqual(
                    (self.clone / "gitleaks.args").read_text().splitlines(),
                    ["git", flag, "--redact", "--no-banner", str(self.clone)],
                )

    def test_installed_cli_loads_protected_checks_from_home_argument(self):
        initial = self._enable_ci()
        self._queue_version(3)
        installed = self.root / "bin" / SYNC_BIN.name
        installed.parent.mkdir()
        shutil.copy(SYNC_BIN, installed)
        protected = self.home / "router/protected"
        protected.mkdir()
        shutil.copy(REPO_ROOT / "xiaor-cluster/evolve/public_ci.py", protected)
        proc = subprocess.run(
            [sys.executable, str(installed), "--home", str(self.home)],
            capture_output=True, text=True, timeout=30, check=True,
            env={**self._ci_env(), "XIAOR_HOME": str(self.root / "other")},
        )
        result, = json.loads(proc.stdout)["processed"]
        self.assertEqual(result["status"], "blocked_ci", result)
        self.assertIn("test_public_contract", result["reason"])
        self.assertEqual(_git(self.bare, "rev-parse", "main"), initial)

    def test_remote_script_blocks_failed_companion_and_top_level_checks(self):
        # Exercise the exact SSH program over stdin against a local, disposable bare origin.
        initial = self._enable_ci()
        sync = runpy.run_path(str(SYNC_BIN))
        for version, failed_check in [(0, "test_companion"), (3, "test_public_contract"), (2, None)]:
            payload = {
                "repo_dir": str(self.clone), "bot_name": sync["BOT_NAME"], "bot_email": sync["BOT_EMAIL"],
                "commit_msg": "fixture", "files": {"xiaor-cluster/router-core/inbox_review.py": f"V = {version}\n"},
            }
            proc = subprocess.run(
                [sys.executable, "-c", sync["REMOTE_APPLY_SCRIPT"]],
                input=base64.b64encode(json.dumps(payload).encode()).decode(),
                capture_output=True, text=True, env=self._ci_env(), timeout=30, check=True,
            )
            result = json.loads(proc.stdout)
            if failed_check:
                self.assertFalse(result["ok"])
                self.assertTrue(result["blocked_ci"])
                self.assertIn(failed_check, result["reason"])
                self.assertEqual(_git(self.bare, "rev-parse", "main"), initial)
            else:
                self.assertTrue(result["ok"], result)
                self.assertNotEqual(initial, _git(self.bare, "rev-parse", "main"))
            self.assertEqual(_git(self.clone, "worktree", "list", "--porcelain").count("worktree "), 1)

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
